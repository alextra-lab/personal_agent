"""FRE-343 — recall_personal_history tool.

Retrieves the connected user's own past turns within a time window. Reachability
(FRE-1119) is property-authoritative with edge-fallback: a turn is the caller's
if its own `Turn.user_id` property says so; only when that property is absent
does a (:Person)-[:PARTICIPATED_IN]->(:Turn) edge count. This order matters —
a stale or conflicting edge can never override an authoritative property, which
matters because both signals are independently, imperfectly written elsewhere.
Use only when the user explicitly refers to their personal history; general
knowledge questions stay on search_memory.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Final, Literal

import httpx

from personal_agent.captains_log.turn_evidence import mark_truncated
from personal_agent.config import settings
from personal_agent.geo.geocoding import AGREE_KM, PlaceLookupError, lookup_place, normalize_name
from personal_agent.geo.turn_place import current_turn_place
from personal_agent.security import EgressBlockedError, create_guarded_http_client
from personal_agent.telemetry import get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.tools.weather import WeatherError, _geocode, _geocode_url

log = get_logger(__name__)

PersonalHistoryCode = Literal["missing_user_id", "invalid_days_ago", "memory_unavailable"]


class PersonalHistoryError(ToolError[PersonalHistoryCode]):
    """A ``recall_personal_history`` failure (ADR-0156 D6.1)."""


recall_personal_history_tool = ToolDefinition(
    name="recall_personal_history",
    description=(
        "Return the connected user's own past turns within a time window. "
        "Use it only when the user scopes to their own history: 'we talked about', 'what "
        "did I ask', 'I told you', 'remind me what I said', 'my conversation last week'. "
        "For a general question ('what do we know about X', 'tell me about Y') use "
        "search_memory, which searches the whole shared graph; this tool would hide what "
        "others contributed. "
        "days_ago: yesterday 1, earlier this week 3, last week 7, last month 30, last "
        "quarter 90; work out a weekday yourself (last Tuesday, seen from a Wednesday, is 8). "
        "topic ranks matching turns first but is not a filter and not a semantic search; "
        "for fuzzy recall use search_memory with recency_days. "
        "Each turn that has a stored place carries place (town, country, local_time): "
        "where the user was and what time it was there. A turn without place has none "
        "stored. "
        "place filters to the turns that took place in a town: 'what did we discuss in "
        "Lyon'. "
        "Examples: recall_personal_history(days_ago=8), "
        'recall_personal_history(days_ago=30, topic="Athens"), '
        'recall_personal_history(days_ago=365, place="Lyon").'
    ),
    category="memory",
    parameters=[
        ToolParameter(
            name="days_ago",
            type="number",
            description=(
                "How many days back to look. 1 = last 24 hours, 7 = past week. Range 1..365."
            ),
            required=True,
        ),
        ToolParameter(
            name="topic",
            type="string",
            description=(
                "Optional topic hint (case-insensitive, checked against the message, "
                "response, summary, and discussed entities). Matching turns are ranked "
                "first, but non-matching turns in the time window are still returned — "
                "this is not a semantic search, so an unrelated phrasing of the same "
                "topic may not rank first."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="place",
            type="string",
            description=(
                "Optional town name. Only turns that took place in that town are returned. "
                "A name that matches no stored town is looked up as a place, and turns "
                "that took place near it are returned. When nothing matches, no turns are "
                "returned and place_filter.matched_by is 'none'."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="limit",
            type="number",
            description="Max turns to return (1..50, default 10).",
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED", "LOCKDOWN", "RECOVERY"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=30,
    error_codes=error_codes(PersonalHistoryError),
    max_result_tokens=15_000,
    truncation_next_action=(
        "Call recall_personal_history again with a lower limit, fewer days_ago or a topic."
    ),
)


def _get_memory_service() -> Any:
    """Resolve the global MemoryService at call time.

    Indirection makes the dependency monkeypatch-able in tests. Returns Any
    rather than MemoryService to avoid an import cycle with service.app.
    """
    try:
        from personal_agent.service.app import memory_service as global_memory_service
    except ImportError, AttributeError:
        return None
    return global_memory_service


#: A turn counts as "in" a place that was found by geocoding when it took place this near it.
#: The same distance at which the shared lookup counts two candidates as one place.
_NEAR_PLACE_KM: Final = AGREE_KM


def _place_of(record: dict[str, Any]) -> dict[str, Any]:
    """Return ``{"place": {...}}`` with the stored town, country and local time, or ``{}``.

    A part that is not stored is left out. A turn with no part has no ``place`` key.
    """
    place = {
        key: record.get(column)
        for key, column in (
            ("town", "place_town"),
            ("country", "place_country"),
            ("local_time", "local_time"),
        )
        if record.get(column)
    }
    return {"place": place} if place else {}


async def _resolve_place(
    svc: Any, user_id: str, name: str, trace_id: str
) -> tuple[list[str] | None, tuple[float, float] | None, str]:
    """Decide which stored places a town name means.

    A stored town that matches by name (case, accents and punctuation do not count) wins, and
    nothing is looked up. Only when no stored town matches does the name go through the shared
    place lookup (``geo/geocoding.py``), and the turns near the place that it finds count.

    Args:
        svc: The memory service.
        user_id: The user whose turns are searched.
        name: The town name that the user gave.
        trace_id: Trace id for logging.

    Returns:
        ``(stored towns, None, "stored_town")``, ``(None, (lat, lon), "geocoded")`` or
        ``(None, None, "none")``.
    """
    wanted = normalize_name(name)
    async with svc.driver.session() as session:
        result = await session.run(
            """
            MATCH (t:Turn {user_id: $user_id})-[:OCCURRED_AT]->(l:Location)
            WHERE l.city IS NOT NULL
            RETURN DISTINCT l.city AS town
            """,
            user_id=user_id,
        )
        stored = [r["town"] for r in await result.data() if r.get("town")]
    matching = [town for town in stored if normalize_name(town) == wanted]
    if matching:
        return matching, None, "stored_town"

    async def fetch(candidate: str, count: int, language: str | None = None) -> list[object]:
        async with create_guarded_http_client(timeout=settings.weather_timeout_seconds) as client:
            url = _geocode_url(candidate, count, language)
            return await _geocode(client, url, trace_id=trace_id)

    here = current_turn_place.get()
    try:
        found = await lookup_place(
            name,
            fetch,
            turn_position=(here.latitude, here.longitude)
            if here is not None and here.latitude is not None and here.longitude is not None
            else None,
        )
    except (PlaceLookupError, WeatherError, httpx.HTTPError, EgressBlockedError) as exc:
        log.info(
            "personal_history_place_lookup_failed", trace_id=trace_id, error_type=type(exc).__name__
        )
        return None, None, "none"
    return None, (found.latitude, found.longitude), "geocoded"


async def recall_personal_history_executor(
    days_ago: int,
    topic: str | None = None,
    limit: int | None = None,
    ctx: Any = None,
    place: str | None = None,
) -> dict[str, Any]:
    """Retrieve the connected user's own past turns within a time window.

    Args:
        days_ago: How many days back to look (1..365).
        topic: Optional case-insensitive topic hint; ranks matching turns
            first without excluding non-matching ones.
        limit: Max turns to return (1..50, default 10).
        ctx: Trace context. ``ctx.user_id`` must be present — matched against
            each Turn's own ``user_id`` property, falling back to the
            PARTICIPATED_IN edge only when that property is absent (FRE-1119).
        place: Optional town name (FRE-1884). A stored town that matches by name wins. Only
            when none does, the name goes through the shared place lookup, and turns near the
            place found are returned.

    Returns:
        Dict with turns, total, window_days, and user_id (for trace correlation). Each turn
        has ``place`` (town, country, local_time) when the graph stores one. With ``place``
        set, ``place_filter`` says how the name matched.

    Raises:
        PersonalHistoryError: ctx.user_id missing, days_ago out of range, or
            memory service unavailable.
    """
    user_id = getattr(ctx, "user_id", None) if ctx else None
    trace_id = getattr(ctx, "trace_id", "unknown") if ctx else "unknown"

    if user_id is None:
        raise PersonalHistoryError(
            "missing_user_id",
            "missing_user_id — this is a bug; report it (FRE-343). "
            "recall_personal_history requires ctx.user_id.",
            retryable=False,
            next_action="Do not retry. Tell the user that personal history is not available.",
        )

    days_ago_int = int(days_ago)
    if days_ago_int < 1 or days_ago_int > 365:
        raise PersonalHistoryError(
            "invalid_days_ago",
            f"days_ago must be between 1 and 365, got {days_ago_int}",
            retryable=True,
            next_action="Call recall_personal_history again with days_ago from 1 to 365.",
        )

    effective_limit = min(max(int(limit) if limit is not None else 10, 1), 50)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days_ago_int)).isoformat()

    log.info(
        "recall_personal_history_called",
        trace_id=trace_id,
        user_id=str(user_id),
        days_ago=days_ago_int,
        topic_set=topic is not None,
        limit=effective_limit,
    )

    svc = _get_memory_service()
    if svc is None or not getattr(svc, "connected", False):
        raise PersonalHistoryError(
            "memory_unavailable",
            "Memory service unavailable or not connected.",
            retryable=True,
            next_action="Call recall_personal_history once more later; if it fails again, "
            "tell the user.",
        )

    towns: list[str] | None = None
    near: tuple[float, float] | None = None
    place_filter: dict[str, str] | None = None
    place_name = place.strip() if isinstance(place, str) and place.strip() else None
    if place_name is not None:
        towns, near, matched_by = await _resolve_place(svc, str(user_id), place_name, trace_id)
        place_filter = {"requested": place_name, "matched_by": matched_by}
        if matched_by == "none":
            log.info("personal_history_place_unmatched", trace_id=trace_id)
            return {
                "turns": [],
                "total": 0,
                "window_days": days_ago_int,
                "user_id": str(user_id),
                "place_filter": place_filter,
            }

    cypher = """
        CALL {
          MATCH (t:Turn {user_id: $user_id})
          RETURN t
          UNION ALL
          MATCH (:Person {user_id: $user_id})-[:PARTICIPATED_IN]->(t:Turn)
          WHERE t.user_id IS NULL
          RETURN t
        }
        WITH t
        WHERE t.timestamp >= $cutoff
        OPTIONAL MATCH (t)-[:OCCURRED_AT]->(l:Location)
        WITH t, l
        WHERE ($towns IS NULL AND $near_lat IS NULL)
           OR (l IS NOT NULL AND (
                 ($towns IS NOT NULL AND l.city IN $towns)
              OR ($near_lat IS NOT NULL AND l.point IS NOT NULL
                  AND point.distance(
                        l.point, point({latitude: $near_lat, longitude: $near_lon})
                      ) <= $near_m)))
        OPTIONAL MATCH (t)-[:DISCUSSES]->(e:Entity)
        WITH t, l, collect(DISTINCT e.name) AS entities
        WITH t, l, entities,
             $topic IS NULL
               OR toLower(t.user_message) CONTAINS toLower($topic)
               OR toLower(coalesce(t.assistant_response, '')) CONTAINS toLower($topic)
               OR toLower(coalesce(t.summary, '')) CONTAINS toLower($topic)
               OR any(name IN entities WHERE toLower(name) CONTAINS toLower($topic))
             AS topic_matched
        RETURN t.turn_id            AS turn_id,
               t.timestamp          AS timestamp,
               t.session_id         AS session_id,
               t.user_message       AS user_message,
               t.assistant_response AS assistant_response,
               t.summary            AS summary,
               entities             AS entities,
               topic_matched        AS topic_matched,
               l.city               AS place_town,
               l.country            AS place_country,
               t.local_time         AS local_time
        ORDER BY topic_matched DESC, t.timestamp DESC
        LIMIT $limit
    """

    async with svc.driver.session() as session:
        result = await session.run(
            cypher,
            user_id=str(user_id),
            cutoff=cutoff,
            topic=topic,
            limit=effective_limit,
            towns=towns,
            near_lat=near[0] if near else None,
            near_lon=near[1] if near else None,
            near_m=_NEAR_PLACE_KM * 1000.0,
        )
        records = await result.data()

    turns = [
        {
            "turn_id": r["turn_id"],
            "timestamp": r["timestamp"],
            "session_id": r["session_id"],
            "user_message": mark_truncated(r.get("user_message") or "", 400),
            "assistant_response": mark_truncated(r.get("assistant_response") or "", 400),
            "summary": r.get("summary") or "",
            "entities": r.get("entities") or [],
            **({"topic_matched": bool(r.get("topic_matched"))} if topic is not None else {}),
            **_place_of(r),
        }
        for r in records
    ]

    log.info(
        "personal_history_recalled",
        trace_id=trace_id,
        turn_count=len(turns),
        days_ago=days_ago_int,
        topic_set=topic is not None,
        user_id=str(user_id),
    )

    output: dict[str, Any] = {
        "turns": turns,
        "total": len(turns),
        "window_days": days_ago_int,
        "user_id": str(user_id),
    }
    if place_filter is not None:
        output["place_filter"] = place_filter
    return output
