"""Neo4j memory service for knowledge graph operations."""

import asyncio
import functools
import re
import statistics
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from urllib.parse import urlparse
from uuid import UUID, uuid4

import orjson
import structlog

from personal_agent.config._substrate_fingerprint import is_prod_neo4j_uri
from personal_agent.config.env_loader import Environment
from personal_agent.config.settings import get_settings
from personal_agent.events import (
    STREAM_MEMORY_ACCESSED,
    AccessContext,
    MemoryAccessedEvent,
    get_event_bus,
)
from personal_agent.exceptions import FactsWriteFailedError, RecallArmFailedError
from personal_agent.geo.places import Place, haversine_km
from personal_agent.geo.turn_place import TurnPlaceRecord, current_turn_place
from personal_agent.grounding.source_registry import USER_STATED_EXTRACTOR_SENTINEL
from personal_agent.llm_client import InferencePriority, ModelRole
from personal_agent.llm_client.cost_tracker import SYSTEM_SESSION_ID
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.token_counter import estimate_tokens
from personal_agent.memory.embeddings import (
    cosine_similarity,
    generate_embedding,
    generate_embeddings_batch,
)
from personal_agent.memory.entity_mentions import verify_mentions
from personal_agent.memory.fact import PromotionCandidate
from personal_agent.memory.facts import FactHit, fact_id_for, fact_visibility
from personal_agent.memory.freshness_aggregate import (
    GraphStalenessSummary,
    aggregate_graph_staleness,
)
from personal_agent.memory.fusion import (
    FusedResult,
    MultiPathRecallResult,
    RankedResult,
    reciprocal_rank_fusion,
)
from personal_agent.memory.models import (
    UNOWNED_MARK,
    Claim,
    Entity,
    EntityNode,
    MemoryQuery,
    MemoryQueryResult,
    RecalledPlace,
    Relationship,
    RelevanceValue,
    SessionNode,
    Stance,
    TurnNode,
    private_marker,
)
from personal_agent.memory.passages import (
    WEB_TOOL_NAMES,
    Piece,
    cut_passages,
    query_words,
    select_passages,
)
from personal_agent.memory.place_proximity import adjust_scores, reorder_by_proximity
from personal_agent.memory.provenance import SourceRecord
from personal_agent.memory.session_digest import (
    TERMINAL_ELIGIBLE_REASONS,
    SessionDigest,
    SessionDigestView,
    SessionWriteResult,
    parse_stored_digest,
    render_digest,
)
from personal_agent.memory.supersession import (
    ClaimRecord,
    SupersessionAction,
    adjudicate,
    matching_candidates,
    strongest_blocker,
)
from personal_agent.probe_context import is_probe_turn
from personal_agent.telemetry.redaction import redact_stored_text
from personal_agent.telemetry.trace import TraceContext

Neo4jAsyncGraphDatabase: Any = None
try:
    from neo4j import AsyncGraphDatabase as _Neo4jAsyncGraphDatabase

    Neo4jAsyncGraphDatabase = _Neo4jAsyncGraphDatabase
except ModuleNotFoundError:  # pragma: no cover - optional dependency in test environments
    pass

# Backward-compatibility alias
ConversationNode = TurnNode

log = structlog.get_logger()
settings = get_settings()

# FRE-711: legacy :Entity rows predate description confidence; treat a null stored
# confidence as this baseline so legacy descriptions are not mass-reset on the first
# post-deploy consolidation (a same-baseline write does not clear strict '>').
_DEFAULT_DESCRIPTION_CONFIDENCE = 0.8

# FRE-725: the extractor's per-entity description signal. FRE-711's strict-'>' gate never
# fires for same-source re-extraction (every conversation write is 0.8), so a thin non-empty
# description can never be enriched at equal confidence. An explicit "enrichment"/"correction"
# kind unlocks equal-confidence supersession (still archived, still eval-gated). Unlike the
# FRE-712 claim update_kind (a label applied AFTER safety checks), this signal is
# write-authorizing, so create_entity validates it server-side before it reaches Cypher.
_DEFAULT_DESCRIPTION_UPDATE_KIND = "new"
_EXPLICIT_DESCRIPTION_UPDATE_KINDS = ("enrichment", "correction")
_VALID_DESCRIPTION_UPDATE_KINDS = frozenset(
    {_DEFAULT_DESCRIPTION_UPDATE_KIND, *_EXPLICIT_DESCRIPTION_UPDATE_KINDS}
)

# FRE-1115: a description that records that a discussion happened rather than what the
# subject is ("A French dessert discussed as a cherry dish in the memory search context").
# The FRE-725 equal-confidence enrichment arm admits these over good descriptions because
# discussion-framing is *longer* than the definition it replaces, so the defect's own
# verbosity satisfies the anti-shrink guard — measured as 17 of 71 archived overwrites on
# the live graph. Declared once and used on BOTH sides of the gate (evaluated in Python for
# the incoming description, passed to Cypher for the stored one) so the two cannot drift.
# Leading/trailing '.*' because Cypher's '=~' is a full match, unlike Python's re.search.
_SELF_REFERENTIAL_DESCRIPTION_PATTERN = (
    r"(?is).*\b(?:was discussed|discussed as|discussed here|"
    r"was mentioned|mentioned as|mentioned here|reportedly|"
    r"in the memory search context)\b.*"
)


def _place_props(place: Place | None) -> dict[str, object]:
    """Return the :Location properties for a resolved town (FRE-1813).

    A null ``place_distance_km`` removes an older distance, so a commune from the API never
    keeps the distance of an earlier cities500 name.

    Args:
        place: The resolved place, or None.

    Returns:
        The properties to merge into the node, or an empty dict when there is no place.
    """
    if place is None:
        return {}
    return {
        "city": place.city,
        "country": place.country,
        "place_source": place.source,
        "place_distance_km": place.distance_km,
    }


def _is_self_referential_description(description: str | None) -> bool:
    """Return True when a description describes the occasion, not the subject.

    Args:
        description: The candidate description, possibly empty or ``None``.

    Returns:
        True when the text records that a discussion happened rather than stating
        what the entity is.
    """
    if not description:
        return False
    return re.fullmatch(_SELF_REFERENTIAL_DESCRIPTION_PATTERN, description) is not None


def _as_utc(value: datetime) -> datetime:
    """Attach UTC to a naive datetime, leaving aware ones untouched (FRE-1020).

    Args:
        value: A datetime that may or may not carry a timezone.

    Returns:
        The same instant, guaranteed timezone-aware.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _parse_iso(value: Any, *, fallback: datetime) -> datetime:
    """Parse a stored ISO-8601 string back to a datetime, tolerating bad data.

    Claim ``observed_at`` is written as an ISO string, so it reads back as a string;
    Neo4j native temporals expose ``.to_native()``. Anything unparseable falls back
    so a single corrupt row cannot break supersession ordering.

    A parsed value with no UTC offset is assumed UTC rather than returned naive
    (FRE-1020): every writer stamps offset-bearing ISO, but a legacy or
    hand-edited row without one would otherwise return naive and raise
    ``TypeError`` on the ``observed_at`` ordering comparison in
    :func:`~personal_agent.memory.supersession.adjudicate`.

    Args:
        value: The raw property value (str, native temporal, or None).
        fallback: The datetime to use when ``value`` cannot be parsed.

    Returns:
        A timezone-aware datetime.
    """
    if isinstance(value, str):
        try:
            return _as_utc(datetime.fromisoformat(value))
        except ValueError:
            return fallback
    to_native = getattr(value, "to_native", None)
    if callable(to_native):
        native = to_native()
        if isinstance(native, datetime):
            return _as_utc(native)
    if isinstance(value, datetime):
        return _as_utc(value)
    return fallback


def _mark_fragment(alias: str) -> str:
    """Return the Cypher test "the mark of ``alias`` allows the reader" (FRE-674).

    Args:
        alias: The Cypher alias of a node or relationship that carries ``visibility``.

    Returns:
        A boolean Cypher expression that uses ``$vis_authenticated`` and ``$vis_user_id``.
    """
    return (
        f"({alias}.visibility = 'public' "
        f"OR ({alias}.visibility = 'group' AND $vis_authenticated = true) "
        f"OR ($vis_user_id <> '' AND {alias}.visibility = 'private:' + $vis_user_id))"
    )


def _build_visibility_filter(
    alias: str,
    user_id: UUID | None,
    authenticated: bool,
) -> tuple[str, dict[str, Any]]:
    """Build a Cypher WHERE fragment for memory visibility scoping (FRE-229, FRE-674).

    This is the single chokepoint for all memory read access. Every MATCH on
    :Turn, :Session and :Entity in this module must merge the returned params and append
    the fragment to its WHERE clause (an :Entity read that returns only the name and the type
    may use :func:`_build_entity_read_filter` instead).
    ``tests/personal_agent/memory/test_fre674_filter_guard.py`` fails when a method of this
    module reads a visibility-bearing label without one of the two.

    The rule (the owner's words, FRE-674): a user reads ``group``, ``public`` and their own
    ``private:<user_id>``. A node with NO ``visibility`` property is read by nobody (a missing
    mark is a fault, not a permission; before FRE-674 it was read by everybody).

    Marks (FRE-674): a conversation (Turn, Session) carries ``private:<user_id>`` or, when its
    user chose "Group" before the first message, ``group``. An :Entity carries the mark of the
    conversation that created it, and its ``description`` belongs to that mark. A description
    that a conversation of another mark wrote is stored per mark (``create_entity``).

    Args:
        alias: The Cypher node alias to qualify (e.g. "c", "e", "t").
        user_id: Authenticated user UUID; None for unauthenticated paths.
        authenticated: True when the request carries a verified CF Access identity.

    Returns:
        Tuple of (cypher_fragment, params_dict). Params use unique keys
        (``vis_authenticated``, ``vis_user_id``) to avoid collisions.
    """
    user_id_str = str(user_id) if user_id else ""
    fragment = _mark_fragment(alias)
    params: dict[str, Any] = {"vis_authenticated": authenticated, "vis_user_id": user_id_str}
    return fragment, params


def _build_entity_read_filter(
    alias: str,
    user_id: UUID | None,
    authenticated: bool,
) -> tuple[str, dict[str, Any]]:
    """Build the WHERE fragment that lets a user read the name and the type of an entity.

    A user reads an entity when its mark allows it, or when a turn that the user may read
    discusses it (edge ``DISCUSSES``), also when another user named it first (FRE-674). The
    fragment gives the right to the name and the type only. The description, the properties
    and the sources need :func:`_entity_view`. The vector index needs the plain mark filter:
    the vector of an entity comes from the description of its own mark.

    Args:
        alias: The Cypher alias of the entity.
        user_id: Authenticated user UUID; None for unauthenticated paths.
        authenticated: True when the request carries a verified CF Access identity.

    Returns:
        Tuple of (cypher_fragment, params_dict), with the params of the plain filter.
    """
    mark, params = _build_visibility_filter(alias, user_id, authenticated)
    edge = f"EXISTS {{ MATCH ({alias})<-[:DISCUSSES]-(_vt:Turn) WHERE {_mark_fragment('_vt')} }}"
    return f"({mark} OR {edge})", params


def _entity_description_expr(alias: str) -> str:
    """Return the Cypher expression for the description that the reader may see (FRE-674).

    The order: the description that the reader wrote in their own conversation, the description
    of the entity when its mark allows the reader, then any description whose mark allows the
    reader (``group`` or ``public``). When none applies, the value is null: the description is
    left out, never replaced by a guess. Needs the params of the visibility filter.

    Args:
        alias: The Cypher alias of the entity.

    Returns:
        A Cypher expression.
    """
    own = (
        f"head([({alias})-[:HAS_MARK_DESCRIPTION]->(_od:EntityMarkDescription) "
        "WHERE $vis_user_id <> '' AND _od.visibility = 'private:' + $vis_user_id | _od.text])"
    )
    shared = (
        f"head([({alias})-[:HAS_MARK_DESCRIPTION]->(_sd:EntityMarkDescription) "
        f"WHERE {_mark_fragment('_sd')} | _sd.text])"
    )
    return (
        f"coalesce({own}, CASE WHEN {_mark_fragment(alias)} THEN {alias}.description END, {shared})"
    )


def _entity_view(alias: str) -> str:
    """Return the Cypher map projection of an entity for a reader (FRE-674).

    The map holds the properties of the node, with the description replaced by
    :func:`_entity_description_expr` and the ``properties`` blob left out when the mark does not
    allow the reader. ``_entity_node_from_record`` parses the map as it parses a node.

    Args:
        alias: The Cypher alias of the entity.

    Returns:
        A Cypher map projection.
    """
    return (
        f"{alias} {{.*, description: {_entity_description_expr(alias)}, "
        f"properties: CASE WHEN {_mark_fragment(alias)} THEN {alias}.properties END, "
        # The counts and the dates of an entity count the turns of all users. A reader that
        # reaches the entity through their own turn only gets none of them.
        f"mention_count: CASE WHEN {_mark_fragment(alias)} THEN {alias}.mention_count END, "
        f"first_seen: CASE WHEN {_mark_fragment(alias)} THEN {alias}.first_seen END, "
        f"last_seen: CASE WHEN {_mark_fragment(alias)} THEN {alias}.last_seen END}}"
    )


def _build_relationship_read_filter(alias: str) -> str:
    """Return the WHERE fragment for reading a relationship between two entities (FRE-674).

    A user reads a relationship when its mark allows it, or when one of the marks of the
    conversations that stated it allows it (``marks``, written by ``create_relationship``).
    Needs the params of the visibility filter. No recall path returns these relationships
    today; a reader that does must use this fragment.

    Args:
        alias: The Cypher alias of the relationship.

    Returns:
        A boolean Cypher expression.
    """
    return (
        f"({_mark_fragment(alias)} OR any(_m IN coalesce({alias}.marks, []) WHERE "
        "_m = 'public' OR (_m = 'group' AND $vis_authenticated = true) "
        "OR ($vis_user_id <> '' AND _m = 'private:' + $vis_user_id)))"
    )


# FRE-1041: bound on the entity-hint set handed to recall, preserving the ten-name cap
# the capitalisation heuristic it replaces applied.
MESSAGE_ENTITY_HINT_LIMIT = 10

_LUCENE_SPECIAL_CHARS = re.compile(r'([+\-!(){}\[\]^"~*?:\\/&|])')


def _escape_lucene_query(text: str) -> str:
    r"""Escape Lucene special characters so free text is a literal query.

    Neo4j's full-text index is Lucene-backed; unescaped punctuation (``: ( ) "
    / \\`` etc.) throws a parse error on ordinary sentences, not just
    adversarial input — this is a real system boundary (user text → Lucene
    query DSL), not speculative hardening.

    Args:
        text: Raw query text.

    Returns:
        Text with Lucene special characters backslash-escaped.
    """
    return _LUCENE_SPECIAL_CHARS.sub(r"\\\1", text)


def _redact_message(text: str) -> str:
    """Remove the secret shapes from a stored message before it is cut (FRE-2001).

    The redaction of a stored tool result (the log filter and the signed-URL shapes), with the
    addresses left in.

    Args:
        text: A user message or an answer of the assistant.

    Returns:
        The text with each secret replaced by a marker.

    Raises:
        ValueError: The filter failed. The turn then gives no passage.
    """
    return redact_stored_text(text)


def _used_web_tool(properties: Any) -> bool:
    """Say whether the turn called a tool that reads web pages (FRE-2001).

    Args:
        properties: The ``properties`` JSON of a Turn, or ``None``.

    Returns:
        True when ``tools_used`` names such a tool. False for any value that is not readable.
    """
    if not isinstance(properties, str) or not properties:
        return False
    try:
        parsed = orjson.loads(properties)
    except orjson.JSONDecodeError:
        return False
    used = parsed.get("tools_used") if isinstance(parsed, dict) else None
    return isinstance(used, list) and any(t in WEB_TOOL_NAMES for t in used)


#: The full-text index over ``Turn.user_message`` and ``Turn.assistant_response`` (FRE-2001).
MESSAGE_FULLTEXT_INDEX = "turn_message_fulltext"
#: The full-text index over the sentence of a fact (FRE-2002).
FACT_FULLTEXT_INDEX = "fact_content_fulltext"
#: How many facts the index brings to the fact search. A fact is short, so there are more of them.
FACT_CANDIDATES = 120
#: The facts that one write stores at most. The extraction already cuts at the same number.
_FACT_WRITE_LIMIT = 40
#: How many turns the index brings to the passage search.
MESSAGE_CANDIDATE_TURNS = 40
#: The index query asks for this many times the candidates, because the filters run after it.
_MESSAGE_FETCH_FACTOR = 4


_PARAPHRASE_SYSTEM_PROMPT = (
    "Rewrite the user's query as alternative phrasings using different vocabulary "
    "for the same meaning. Reply with exactly one paraphrase per line, no numbering, "
    "no commentary."
)


async def generate_query_paraphrases(
    query_text: str,
    count: int,
    *,
    trace_id: str | None = None,
    session_id: str | None = None,
) -> list[str]:
    """Generate up to `count` paraphrases of a query via the local SUB_AGENT model.

    Fails open (ADR-0104 / FRE-723): any error — timeout, slot exhaustion,
    malformed response, connection failure — returns []. Callers degrade to the
    dense arm alone on the original query; this function never raises and must
    never hard-fail recall.

    Args:
        query_text: The original query to paraphrase.
        count: Max paraphrases to request (not including the original).
        trace_id: Optional trace id for correlation.
        session_id: Optional session id for correlation.

    Returns:
        Up to `count` paraphrase strings, one per line of the model's reply.
        Empty on any failure or when count < 1 or query_text is blank.
    """
    if count < 1 or not query_text.strip():
        return []
    try:
        client = get_llm_client("sub_agent")
        trace_ctx = TraceContext(trace_id=trace_id or str(uuid4()), session_id=session_id)
        response = await client.respond(
            role=ModelRole.SUB_AGENT,
            messages=[{"role": "user", "content": query_text}],
            system_prompt=_PARAPHRASE_SYSTEM_PROMPT,
            max_tokens=200,
            max_retries=0,
            timeout_s=10.0,
            priority=InferencePriority.BACKGROUND,
            priority_timeout=10.0,
            trace_ctx=trace_ctx,
        )
        lines = [line.strip() for line in response["content"].splitlines() if line.strip()]
        return lines[:count]
    except Exception as exc:
        log.warning(
            "multiquery_paraphrase_generation_failed",
            error=str(exc),
            trace_id=trace_id,
            session_id=session_id,
        )
        return []


def _build_structural_arm_query(
    *,
    entity_types: Sequence[str] | None,
    type_predicate_enabled: bool,
    recency_days: int | None,
    anchor_names: Sequence[str] | None,
    entity_classes: Sequence[str] | None = None,
    class_predicate_enabled: bool = False,
    top_k: int,
    vis_fragment_e: str,
    vis_fragment_t: str,
    vis_fragment_a: str,
) -> tuple[str, dict[str, Any]]:
    """Build the closed-axis structural arm's Cypher and params (ADR-0104 AC-4).

    Pure function (no substrate) so the safe type predicate and the open-axis
    exclusion are unit-testable. Composes optional closed-axis predicates —
    entity type (safe), entity class (safe, ADR-0115 D6/FRE-866), recency-as-
    predicate, relationship hops — over entities. Never filters on the open axis
    (name/description): AC-4c.

    Args:
        entity_types: Requested entity types for the type predicate, or None.
        type_predicate_enabled: Whether the type sub-predicate is active (AC-4a).
        recency_days: Recency window in days for last_seen, or None for no window.
        anchor_names: Entity names to seed 1-hop co-occurrence traversal, or None.
        entity_classes: Requested entity classes (World/Personal) for the class
            predicate, or None.
        class_predicate_enabled: Whether the class sub-predicate is active
            (ADR-0115 D6 / FRE-866).
        top_k: Maximum entities to return.
        vis_fragment_e: Visibility WHERE fragment for the entity alias ``e`` (FRE-229).
        vis_fragment_t: Visibility fragment for the intermediate Turn alias ``t``.
        vis_fragment_a: Visibility fragment for the anchor entity alias ``a``.

    Returns:
        Tuple of (cypher, params). Params never include a name/description filter.
    """
    params: dict[str, Any] = {"top_k": top_k}
    e_where: list[str] = [vis_fragment_e]

    if type_predicate_enabled and entity_types:
        # SAFE type predicate (AC-4b): narrow to the requested types but keep
        # unenforced-type rows so none is silently dropped until FRE-637's
        # contract has back-filled the graph. The explicit IS NULL branch makes
        # the disjunction true for null-typed rows (Cypher null semantics).
        e_where.append(
            "(e.entity_type IN $entity_types "
            "OR e.entity_type IS NULL "
            "OR e.entity_type = '' "
            "OR e.entity_type = 'Unknown')"
        )
        params["entity_types"] = list(entity_types)

    if class_predicate_enabled and entity_classes:
        # SAFE class predicate (ADR-0115 D6 / FRE-866): narrow to the requested
        # classes but keep unclassified rows. Unlike entity_type, class has no
        # ''/'Unknown' placeholder history — its only writers are the classifier
        # (World/Personal, fail-open per ADR-0115 D4) and "never set" (NULL), so
        # only the NULL branch is needed to avoid silently dropping a row.
        e_where.append("(e.class IN $entity_classes OR e.class IS NULL)")
        params["entity_classes"] = list(entity_classes)

    if recency_days is not None:
        # last_seen is heterogeneous (ISO string on the mention path, Neo4j
        # datetime() on the create/access path); normalise both sides with
        # toString for a valid lexicographic, day-granular comparison. Rows with
        # a null last_seen are excluded by the window (NULL >= x is null).
        params["recency_cutoff"] = (
            datetime.now(timezone.utc) - timedelta(days=recency_days)
        ).isoformat()
        e_where.append("toString(e.last_seen) >= $recency_cutoff")

    e_where_clause = " AND ".join(e_where)

    if anchor_names:
        params["anchor_names"] = list(anchor_names)
        # 1-hop co-occurrence over the bipartite Turn-Entity graph. Scope a, t
        # AND e (FRE-229): never surface an entity reached through an anchor or
        # intermediate Turn the caller cannot see.
        cypher = f"""
        MATCH (a:Entity)<-[:DISCUSSES]-(t:Turn)-[:DISCUSSES]->(e:Entity)
        WHERE a.name IN $anchor_names AND e.name <> a.name
          AND {vis_fragment_a} AND {vis_fragment_t} AND {e_where_clause}
        WITH e, count(DISTINCT a) AS cooccur
        RETURN {_entity_view("e")} AS e, elementId(e) AS item_id
        ORDER BY cooccur DESC, toString(e.last_seen) DESC, e.name
        LIMIT $top_k
        """
    else:
        cypher = f"""
        MATCH (e:Entity)
        WHERE {e_where_clause}
        RETURN {_entity_view("e")} AS e, elementId(e) AS item_id
        ORDER BY toString(e.last_seen) DESC, e.name
        LIMIT $top_k
        """
    return cypher, params


def _entity_node_from_record(node: Any, source_referents: list[str] | None = None) -> EntityNode:
    """Build an EntityNode from a Neo4j entity node (shared parse).

    Handles the heterogeneous storage of the temporal fields (Neo4j
    ``DateTime`` objects vs ISO strings vs missing) and the JSON-string
    ``properties`` field. Extracted so the broad recall paths and the
    structural arm (FRE-707) parse entities identically.

    ``provenance_state`` and ``extractor_model`` (ADR-0098 Amendment A6 / FRE-1347) are flat
    properties already stamped on ``node`` itself, so every caller gets them for free with no
    Cypher change. ``source_referents`` is not a node property (it lives on the joined
    ``:Source`` nodes reached via ``SOURCED_FROM``) — callers that resolve it pass it in
    explicitly; callers that don't leave it empty, which is safe (entitlement only reads
    ``provenance_state``; ``source_referents`` is purely for surfacing the real address).

    Args:
        node: A Neo4j node (mapping of entity properties) from a query record.
        source_referents: This entity's distinct ``:Source.referent`` values, when the
            caller's query joined them. Defaults to empty.

    Returns:
        The parsed EntityNode. ``entity_type`` defaults to ``"Unknown"`` and
        timestamps default to now when absent.
    """
    # FRE-1918: a node without both dates gets the read time as a stand-in; flag it.
    dates_stored = node.get("first_seen") is not None and node.get("last_seen") is not None
    first_seen = node.get("first_seen")
    if hasattr(first_seen, "to_native"):
        first_seen = first_seen.to_native()
    elif isinstance(first_seen, str):
        first_seen = datetime.fromisoformat(first_seen)
    elif first_seen is None:
        first_seen = datetime.utcnow()

    last_seen = node.get("last_seen")
    if hasattr(last_seen, "to_native"):
        last_seen = last_seen.to_native()
    elif isinstance(last_seen, str):
        last_seen = datetime.fromisoformat(last_seen)
    elif last_seen is None:
        last_seen = datetime.utcnow()

    properties = node.get("properties", "{}")
    if isinstance(properties, str):
        properties = orjson.loads(properties)
    elif properties is None:
        properties = {}

    return EntityNode(
        entity_id=node.get("name", ""),
        name=node.get("name", ""),
        entity_type=node.get("entity_type", "Unknown"),
        description=node.get("description"),
        interest_weight=min((node.get("mention_count") or 0) / 100.0, 1.0),
        first_seen=first_seen,
        last_seen=last_seen,
        dates_stored=dates_stored,
        mention_count=node.get("mention_count") or 0,
        properties=properties,
        provenance_state=node.get("provenance_state") or "none",
        source_referents=source_referents or [],
        extractor_model=node.get("extractor_model"),
    )


def _rank_conversations_by_relevance(
    conversations: Sequence[TurnNode],
    relevance_scores: dict[str, float],
) -> list[TurnNode]:
    """Sort conversations by combined relevance score, descending (ADR-0100 defect 3).

    The legacy recall path returns turns in Cypher (timestamp) order even though
    relevance scores are computed; this applies those scores to the ordering.
    The sort is stable, so equal-score turns keep their input order, and a turn
    with no score is treated as 0.0.

    Args:
        conversations: Candidate turns to order.
        relevance_scores: Map of turn_id to combined relevance score (0.0-1.0).

    Returns:
        A new list ordered by descending relevance score.
    """
    return sorted(
        conversations,
        key=lambda c: relevance_scores.get(c.turn_id, 0.0),
        reverse=True,
    )


def _select_rerank_candidates(
    conversations: Sequence[TurnNode],
    vector_scores: dict[str, float],
    input_cap: int,
) -> list[int]:
    """Select indices of the top-N candidates by vector score for reranking (FRE-672).

    The cross-attention reranker cross-attends over every document it is sent, so its
    latency scales with the candidate count (FRE-656: ~4.4 s over the 500-turn set).
    Most candidates are low-vector-score distractors the reranker will not promote.
    This bounds the reranker input to the ``input_cap`` candidates with the highest
    vector score — where cross-attention adjudication adds value — and lets the rest
    pass through on their existing vector+recency score (they receive no reranker
    score, so ``_calculate_relevance_scores`` scores them on the non-reranker path).

    A conversation's vector score is the max cosine similarity across its
    ``key_entities`` (0.0 if none matched the vector query), mirroring
    ``_calculate_relevance_scores``. The sort is stable, so equal-score turns keep
    their input (candidate-query) order.

    Args:
        conversations: Candidate turns, in candidate-query order.
        vector_scores: Map of entity name to cosine similarity from the vector query.
        input_cap: Max number of candidate indices to return.

    Returns:
        Indices into ``conversations`` of the top-``input_cap`` candidates by vector
        score, in descending score order.
    """

    def _conv_vector_score(conv: TurnNode) -> float:
        hits = [vector_scores[e] for e in conv.key_entities if e in vector_scores]
        return max(hits) if hits else 0.0

    ranked = sorted(
        range(len(conversations)),
        key=lambda i: _conv_vector_score(conversations[i]),
        reverse=True,
    )
    return ranked[:input_cap]


def _filter_entities_by_floor(
    vector_results: Sequence[dict[str, Any]],
    floor: float,
) -> tuple[list[str], dict[str, float]]:
    """Keep only vector-matched entities at or above the similarity floor (ADR-0100).

    The floor is the safety gate that replaces the recency filter on the
    vector-expanded branch: entities whose cosine similarity is below it are
    dropped before turn expansion, so a relevance-keyed candidate set does not
    admit junk (AC-4). Malformed rows (missing name or score) are skipped.

    Args:
        vector_results: Rows from the entity_embedding vector query, each with
            ``name`` and ``score`` keys.
        floor: Minimum cosine similarity (0.0 = no floor).

    Returns:
        Tuple of (entity names at/above the floor, name->score map).
    """
    names: list[str] = []
    scores: dict[str, float] = {}
    for row in vector_results:
        name = row.get("name")
        score = row.get("score")
        if name is None or score is None:
            continue
        if float(score) >= floor:
            names.append(name)
            scores[name] = float(score)
    return names, scores


def _hard_recency_cutoff_iso(query: MemoryQuery) -> str | None:
    """ISO cutoff for an explicit hard recency window, or None (FRE-658).

    Used by the de-gated relevance-bounded path in ``query_memory`` to re-apply a
    hard ``c.timestamp >= cutoff`` bound when the caller supplied an explicit time
    window (``hard_recency_days``). The format matches the **naive**
    ``datetime.utcnow().isoformat()`` the legacy cutoff uses, so the string
    comparison against stored turn timestamps is byte-consistent. Returns ``None``
    when no explicit window is set (the automatic path), preserving ADR-0100 AC-1a
    invariance to ``recency_days``.

    Args:
        query: The memory query; only ``hard_recency_days`` is consulted.

    Returns:
        A naive ISO-8601 cutoff string, or ``None`` when no hard window applies.
    """
    if not query.hard_recency_days:
        return None
    return (datetime.utcnow() - timedelta(days=query.hard_recency_days)).isoformat()


def _filter_turns_by_hard_recency(
    turns: Sequence[TurnNode], hard_recency_days: int | None
) -> list[TurnNode]:
    """Drop turns older than an explicit hard recency window (FRE-658).

    The de-gated multi-path recall path (ADR-0104 / FRE-724) generates candidates
    by relevance and takes no recency predicate, so an explicit caller-supplied
    time window is enforced here as a hard **post-recall** filter (the fused arms
    would otherwise return all-time matches for a time-scoped query). A falsy
    ``hard_recency_days`` (the automatic path) is a no-op, so ADR-0100 AC-1a
    invariance is preserved. Naive turn timestamps are treated as UTC to avoid an
    aware/naive comparison error.

    Args:
        turns: Resolved turns from the fused recall set.
        hard_recency_days: Explicit hard window in days, or None/0 for no window.

    Returns:
        The turns within the window, in input order (all turns when no window).
    """
    if not hard_recency_days:
        return list(turns)
    cutoff = datetime.now(timezone.utc) - timedelta(days=hard_recency_days)
    kept: list[TurnNode] = []
    for turn in turns:
        ts = turn.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= cutoff:
            kept.append(turn)
    return kept


def _filter_entities_by_hard_recency(
    entities: Sequence[EntityNode], hard_recency_days: int | None
) -> list[EntityNode]:
    """Drop entities last seen before an explicit hard recency window (FRE-1021).

    Mirrors :func:`_filter_turns_by_hard_recency` for the entity-kind fused
    items introduced by FRE-1021's resolution fix, keyed on ``last_seen`` rather
    than a turn's ``timestamp``. Same no-op contract: a falsy ``hard_recency_days``
    (the automatic context-assembly path never sets it) returns every entity.

    Args:
        entities: Resolved entities from the fused recall set.
        hard_recency_days: Explicit hard window in days, or None/0 for no window.

    Returns:
        The entities within the window, in input order (all when no window).
    """
    if not hard_recency_days:
        return list(entities)
    cutoff = datetime.now(timezone.utc) - timedelta(days=hard_recency_days)
    kept: list[EntityNode] = []
    for entity in entities:
        ts = entity.last_seen
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= cutoff:
            kept.append(entity)
    return kept


def relevance_value_key(kind: str, identity: str) -> str:
    """Namespace one item's relevance-value key by its kind (ADR-0148 D4, FRE-1480).

    ``MemoryQueryResult.relevance_values`` holds turns and entities in one mapping, and
    their identifier spaces are **not** disjoint: ``EntityNode.entity_id`` is populated
    from the node's name, while a turn's identity is its ``turn_id``. An unnamespaced key
    therefore lets an entity whose name equals some turn's id take that turn's score and
    provenance, or the reverse -- one item silently gated on another item's measurement.
    The same namespacing discipline ``captains_log.turn_evidence`` already applies to
    stance targets, and for the same reason.

    Args:
        kind: ``"turn"`` or ``"entity"``.
        identity: The item's identity within that kind.

    Returns:
        The namespaced key.
    """
    return f"{kind}:{identity}"


def _record_relevance_value(
    values: dict[str, RelevanceValue],
    kind: str,
    identity: str,
    item: FusedResult,
) -> None:
    """Record one item's relevance value, when a model actually produced one.

    Both halves must be present. ``_rerank_fused_items`` leaves ``rerank_score`` None
    whenever nothing scored the item, and leaves ``rerank_model`` None when the score came
    from ``rerank()``'s passthrough -- rank order wearing the score field, which is the
    FRE-1170 degradation this must never record as a measurement. An item failing either
    check is **absent** from the mapping rather than present with a default, so the
    consumer can tell "not scored" from "scored low" (ADR-0148 D4's no-score rule).

    Args:
        values: The mapping to record into, mutated in place.
        kind: ``"turn"`` or ``"entity"``.
        identity: The item's identity within that kind.
        item: The fused item the core resolved.
    """
    if item.rerank_score is None or item.rerank_model is None:
        return
    values[relevance_value_key(kind, identity)] = RelevanceValue(
        score=item.rerank_score, model=item.rerank_model
    )


def _build_memory_recall_event(
    returned: Sequence[TurnNode],
    candidate_set_size: int,
    vector_scores: dict[str, float],
    vector_entity_count: int,
    recall_latency_ms: float,
    similarity_floor: float,
    relevance_bounded_enabled: bool,
) -> dict[str, Any]:
    """Assemble the ``memory_recall`` telemetry event payload (ADR-0100).

    Mirrors the FRE-435 harness metrics into the live recall path so recall
    regressions — chiefly the "no prior discussions" false negative — are
    visible in production. The ``empty_result`` flag is derived from the actual
    returned payload (AC-6), not asserted independently.

    Args:
        returned: The turns actually returned after ranking and limiting.
        candidate_set_size: Number of candidate turns before ranking/limit.
        vector_scores: Map of entity name to cosine score from the vector query.
        vector_entity_count: Number of entities that passed the similarity floor.
        recall_latency_ms: Wall-clock latency of the recall, in milliseconds.
        similarity_floor: The similarity floor in effect for this recall.
        relevance_bounded_enabled: Whether the relevance-bounded flag was on.

    Returns:
        A dict of event fields for ``log.info("memory_recall", ...)``.
    """
    scores = list(vector_scores.values())
    top_vector_score = max(scores) if scores else 0.0
    median_vector_score = statistics.median(scores) if scores else 0.0

    recency_span_seconds = 0.0
    if len(returned) > 1:
        timestamps = [
            c.timestamp.astimezone(timezone.utc).replace(tzinfo=None)
            if c.timestamp.tzinfo is not None
            else c.timestamp
            for c in returned
        ]
        recency_span_seconds = (max(timestamps) - min(timestamps)).total_seconds()

    recalled_token_count = sum(estimate_tokens(c.summary or c.user_message or "") for c in returned)

    return {
        "candidate_set_size": candidate_set_size,
        "result_count": len(returned),
        "empty_result": len(returned) == 0,
        "top_vector_score": round(top_vector_score, 4),
        "median_vector_score": round(median_vector_score, 4),
        "vector_entity_count": vector_entity_count,
        "recency_span_seconds": round(recency_span_seconds, 3),
        "recall_latency_ms": round(recall_latency_ms, 3),
        "recalled_token_count": recalled_token_count,
        "similarity_floor": round(similarity_floor, 4),
        "relevance_bounded_enabled": relevance_bounded_enabled,
    }


def _blind_to_probe[F: Callable[..., Coroutine[Any, Any, Any]]](
    empty: Callable[[], Any],
) -> Callable[[F], F]:
    """Make a memory read return ``empty()`` in a probe context, before any query runs (FRE-1886).

    A probe turn reads no memory: the owner's facts must not reach its prompt, its answer or its
    session. Every read that a turn can reach carries this decorator, so a new caller of the
    read cannot forget the gate. The result names the skip as a failed arm where the shape has
    one, so that no layer above reads the empty result as "memory holds nothing".

    Args:
        empty: Factory of the empty result, with the same shape as the method's own
            not-connected result.

    Returns:
        The decorator. It keeps the signature of the method.
    """

    def decorate(fn: F) -> F:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if is_probe_turn():
                log.info("memory_read_skipped_probe_turn", method=fn.__name__)
                return empty()
            return await fn(*args, **kwargs)

        return cast(F, wrapper)

    return decorate


class MemoryService:
    """Neo4j-based memory service for persistent knowledge graph.

    Usage:
        service = MemoryService()
        await service.connect()
        await service.create_conversation(conversation_node, user_id=user_id)
        results = await service.query_memory(MemoryQuery(entity_names=["France"]))
        await service.disconnect()
    """

    def __init__(self) -> None:  # noqa: D107
        """Initialize memory service with Neo4j connection settings."""
        self.driver: Any | None = None
        self.connected = False
        self._query_feedback_by_key: dict[str, dict[str, Any]] = {}

    async def connect(self) -> bool:
        """Connect to Neo4j database.

        Returns:
            True if connected successfully, False otherwise
        """
        if Neo4jAsyncGraphDatabase is None:
            log.error("neo4j_dependency_missing")
            self.connected = False
            return False

        try:
            uri = settings.neo4j_uri
            user = settings.neo4j_user
            password = settings.neo4j_password

            if (
                settings.environment == Environment.TEST
                and is_prod_neo4j_uri(uri)
                and not settings.allow_test_writes_to_prod_substrate
            ):
                _parsed = urlparse(uri)
                log.error(
                    "memory_service_refused_prod_uri_in_test_env",
                    uri_host=_parsed.hostname,
                    uri_port=_parsed.port,
                    hint=(
                        "Set AGENT_NEO4J_URI=bolt://localhost:7688 (test stack) "
                        "or AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 to bypass."
                    ),
                )
                self.connected = False
                return False

            self.driver = Neo4jAsyncGraphDatabase.driver(uri, auth=(user, password))
            await self.driver.verify_connectivity()
            self.connected = True
            log.info("neo4j_connected", uri=uri)
            return True
        except Exception as e:
            log.error("neo4j_connection_failed", error=str(e), exc_info=True)
            self.connected = False
            return False

    async def disconnect(self) -> None:
        """Close Neo4j connection."""
        if self.driver:
            await self.driver.close()
            self.driver = None
            self.connected = False
            log.info("neo4j_disconnected")

    async def turn_exists(self, turn_id: str, trace_id: str | None = None) -> bool:
        """Check if a Turn node already exists (i.e. already consolidated).

        Args:
            turn_id: Turn ID (equals trace_id for the originating request).
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3). Defaults to ``turn_id`` when omitted because
                Turn IDs are themselves trace IDs for consolidation flows.

        Returns:
            True if a Turn node with this id exists, False otherwise.
        """
        effective_trace_id = trace_id if trace_id is not None else turn_id
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    "MATCH (t:Turn {turn_id: $turn_id}) RETURN t LIMIT 1",
                    turn_id=turn_id,
                )
                record = await result.single()
                return record is not None
        except Exception as e:
            log.warning("turn_exists_check_failed", error=str(e), trace_id=effective_trace_id)
            return False

    async def existing_turn_ids(
        self, turn_ids: Sequence[str], trace_id: str | None = None
    ) -> set[str]:
        """Return which of the given ids already name a Turn, in one query per 500 ids (FRE-2002).

        The consolidation uses it to find the captures that are not consolidated yet without one
        query per capture.

        Args:
            turn_ids: Turn ids (equal to capture trace ids).
            trace_id: Optional trace id for log correlation.

        Returns:
            The ids that exist. Empty when the service is disconnected or the query fails: then no
            capture counts as consolidated, which is what a failed ``turn_exists`` also says.
        """
        if not turn_ids or not self.connected or not self.driver:
            return set()
        found: set[str] = set()
        try:
            async with self.driver.session() as session:
                for start in range(0, len(turn_ids), 500):
                    result = await session.run(
                        "MATCH (t:Turn) WHERE t.turn_id IN $ids RETURN t.turn_id AS turn_id",
                        ids=list(turn_ids[start : start + 500]),
                    )
                    found.update(str(row["turn_id"]) for row in await result.data())
        except Exception as e:
            log.warning("existing_turn_ids_failed", error_type=type(e).__name__, trace_id=trace_id)
            return set()
        return found

    async def conversation_exists(self, conversation_id: str) -> bool:
        """Backward-compatible alias for turn_exists.

        Args:
            conversation_id: Conversation/turn ID (trace_id).

        Returns:
            True if the Turn node exists.
        """
        return await self.turn_exists(conversation_id)

    @_blind_to_probe(list)
    async def fetch_session_discussed_entity_names(
        self,
        session_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
        trace_id: str | None = None,
    ) -> list[str]:
        """Return distinct Entity names linked to turns in the given session.

        Args:
            session_id: Session identifier (matches ``Turn.session_id``).
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).

        Returns:
            Sorted entity names; empty if unavailable or on error.
        """
        if not session_id or not self.connected or not self.driver:
            return []
        vis_frag, vis_params = _build_visibility_filter("t", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    MATCH (t:Turn {{session_id: $session_id}})-[:DISCUSSES]->(e:Entity)
                    WHERE {vis_frag}
                    RETURN collect(DISTINCT e.name) AS names
                    """,
                    session_id=session_id,
                    **vis_params,
                )
                rec = await result.single()
                if not rec:
                    return []
                raw = rec.get("names") or []
                return sorted({str(n) for n in raw if n})
        except Exception as e:
            log.warning(
                "fetch_session_discussed_entity_names_failed",
                session_id=session_id,
                error=str(e),
                trace_id=trace_id,
            )
            return []

    @_blind_to_probe(list)
    async def resolve_message_entity_names(
        self,
        message: str,
        *,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
        limit: int = MESSAGE_ENTITY_HINT_LIMIT,
    ) -> list[str]:
        """Return graph entity names the message literally mentions (FRE-1041).

        Replaces the capitalisation heuristic that decided which entity names reached
        recall. That heuristic was a naive proper-noun detector: it could not see any
        lowercase subject (measured over 90 real turns, 74.4 % yielded no usable name),
        and it passed sentence-initial stopwords downstream as entity names (32.2 % of
        turns). This inverts the question — instead of guessing which words look like
        entities, ask the graph which of *its* entities the message names.

        Two stages. The existing ``turn_entity_fulltext`` index (ADR-0104) supplies
        recall; :func:`~personal_agent.memory.entity_mentions.verify_mentions` supplies
        precision by keeping only literal, contiguous token-run mentions. The stopword
        guard is therefore structural rather than a list: only names the graph already
        holds can be returned.

        Args:
            message: The verbatim user message.
            trace_id: Request trace identifier for log correlation (ADR-0074 §I3).
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            limit: Maximum names to return, best-first.

        Returns:
            Mentioned entity names in full-text rank order, in the graph's own casing —
            ``memory.proactive._overlap_subscore`` intersects case-sensitively, so a
            re-cased name would silently contribute nothing. Empty when the service is
            disconnected, the message is blank, or the index read fails.
        """
        if not message.strip() or not self.connected or not self.driver:
            # FRE-1060: this early return logs too, or the "emitted unconditionally"
            # contract below would be false on exactly the paths where the cause is an
            # infrastructure fault rather than a scoring one — a dropped Neo4j connection
            # would leave no event, and a later investigation would read that silence as
            # "the resolver was never reached" and go hunting upstream. ``skipped_reason``
            # names which guard fired so the two causes stay distinguishable.
            log.info(
                "entity_mentions_resolved",
                trace_id=trace_id,
                resolved_names=[],
                resolved_count=0,
                fulltext_candidate_count=0,
                skipped_reason="blank_message" if not message.strip() else "not_connected",
            )
            return []

        vis_frag, vis_params = _build_entity_read_filter("node", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    CALL db.index.fulltext.queryNodes('turn_entity_fulltext', $query_text)
                    YIELD node, score
                    WITH node, score
                    WHERE node:Entity AND {vis_frag}
                    RETURN node.name AS name
                    ORDER BY score DESC
                    LIMIT $top_k
                    """,
                    query_text=_escape_lucene_query(message),
                    top_k=get_settings().multipath_arm_top_k,
                    **vis_params,
                )
                rows = await result.data()
        except Exception as e:
            # Degrades to the pre-FRE-1041 behaviour of no hints rather than failing the
            # turn, matching the fail-open posture of every read on this path. Logged so
            # the degradation is observable instead of silent.
            log.warning(
                "entity_mention_resolve_failed",
                error=str(e),
                trace_id=trace_id,
            )
            return []

        candidates = [str(row["name"]) for row in rows if row.get("name")]
        resolved = verify_mentions(message, candidates)[:limit]
        # FRE-1060: emitted unconditionally, including the empty result. The resolver had
        # no success-path log at all, so during the melon-turn investigation its silence
        # was not evidence in either direction and the only way to establish whether it
        # had run was to call it directly against the graph — unavailable to anyone
        # reading logs after the fact. Logging only non-empty results would preserve that
        # ambiguity exactly where it hurts: "resolved nothing" must be distinguishable
        # from "never ran".
        log.info(
            "entity_mentions_resolved",
            trace_id=trace_id,
            resolved_names=resolved,
            resolved_count=len(resolved),
            fulltext_candidate_count=len(candidates),
            skipped_reason=None,
        )
        return resolved

    @_blind_to_probe(list)
    async def suggest_proactive_raw(
        self,
        query_embedding: list[float],
        current_session_id: str,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
        query_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """Vector entity retrieval plus best cross-session turn per entity (ADR-0039).

        Args:
            query_embedding: Query embedding (zero vector yields no rows).
            current_session_id: Exclude turns from this session.
            trace_id: For error logging.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            query_text: Original query text (FRE-724). When provided and
                ``multipath_recall_enabled`` is on, the proactive candidate set is
                broadened with the lexical arm's entity hits (multi-path candidacy),
                entering at the noise-guard baseline score. Proactive keeps its own
                cosine scoring and min-score/budget gates — it is deliberately NOT
                run through the rerank/operating point (proactive is not the AC-5
                "no prior discussions" surface). FRE-1545 reranks the candidates
                afterwards, in the adapter, for the relevance gate only; ordering and
                scoring here are unchanged. None / flag off = unchanged.

        Returns:
            Row dicts for :func:`personal_agent.memory.proactive.build_proactive_suggestions`.
            Empty when disconnected or the embedding is a zero vector -- each an
            outcome, never a failure.

        Raises:
            Exception: The database query did not complete (logged as
                "suggest_proactive_raw_failed" before re-raising; FRE-1481,
                ADR-0148 D1 -- the single caller, ``suggest_relevant``, reports this
                as a failure rather than an honest empty result).
        """
        cfg = get_settings()
        top_k = cfg.proactive_memory_vector_top_k
        if not self.connected or not self.driver:
            return []
        if not query_embedding or not any(x != 0.0 for x in query_embedding):
            return []
        sid = current_session_id or ""
        node_vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        turn_vis_frag, _ = _build_visibility_filter("t", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    CALL db.index.vector.queryNodes('entity_embedding', $top_k, $embedding)
                    YIELD node, score
                    WITH node, score
                    WHERE {node_vis_frag}
                    ORDER BY score DESC
                    LIMIT $top_k
                    OPTIONAL MATCH (node)<-[:DISCUSSES]-(t:Turn)
                    WHERE (t IS NULL OR coalesce(t.session_id, '') <> $current_session)
                      AND (t IS NULL OR {turn_vis_frag})
                    WITH node, score, t
                    ORDER BY node, t.timestamp DESC
                    WITH node, score, collect(t)[0] AS t
                    RETURN node.name AS name,
                           node.entity_type AS entity_type,
                           {_entity_description_expr("node")} AS description,
                           CASE WHEN {_mark_fragment("node")} THEN node.mention_count END AS mention_count,
                           CASE WHEN {_mark_fragment("node")} THEN toString(node.first_seen) END AS first_seen,
                           CASE WHEN {_mark_fragment("node")} THEN toString(node.last_seen) END AS last_seen,
                           score AS vector_score,
                           t.turn_id AS turn_id,
                           t.session_id AS session_id,
                           t.timestamp AS timestamp,
                           t.user_message AS user_message,
                           t.summary AS summary,
                           t.key_entities AS key_entities
                    """,
                    top_k=top_k,
                    embedding=query_embedding,
                    current_session=sid,
                    **vis_params,
                )
                rows = await result.data()
        except Exception as e:
            log.warning(
                "suggest_proactive_raw_failed",
                trace_id=trace_id,
                error=str(e),
            )
            raise

        out: list[dict[str, Any]] = []
        for row in rows:
            ts = row.get("timestamp")
            ts_iso: str | None
            if ts is None:
                ts_iso = None
            elif isinstance(ts, datetime):
                ts_iso = ts.isoformat()
            else:
                ts_iso = str(ts)

            out.append(
                {
                    "name": row.get("name"),
                    "entity_type": row.get("entity_type"),
                    "description": row.get("description"),
                    "vector_score": float(row.get("vector_score") or 0.0),
                    # FRE-1477 (ADR-0148 D4): this score is the vector index's own
                    # measurement of the query against the entity, so the relevance gate
                    # may compare it against a calibrated bound. The lexical augment below
                    # sets this False -- see the note there.
                    "vector_score_measured": True,
                    "turn_id": row.get("turn_id"),
                    "session_id": row.get("session_id"),
                    "timestamp_iso": ts_iso,
                    "user_message": row.get("user_message"),
                    "summary": row.get("summary"),
                    "key_entities": list(row.get("key_entities") or []),
                    # FRE-1061: the graph's real count (create_entity maintains it), or
                    # None when the node lacks the property. The previous hardcoded 0 was
                    # invisible while entities never rendered; now that they do, the
                    # renderer omits an absent count but would print a fabricated one.
                    "mention_count": row.get("mention_count"),
                    # FRE-1918: the dates the graph stored, as text; None when it holds none.
                    "first_seen": row.get("first_seen"),
                    "last_seen": row.get("last_seen"),
                }
            )

        if query_text and cfg.multipath_recall_enabled:
            out = await self._augment_proactive_with_lexical(
                out,
                query_text,
                current_session_id=sid,
                trace_id=trace_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        return out

    async def _augment_proactive_with_lexical(
        self,
        rows: list[dict[str, Any]],
        query_text: str,
        *,
        current_session_id: str,
        trace_id: str,
        user_id: UUID | None,
        authenticated: bool,
    ) -> list[dict[str, Any]]:
        """Broaden proactive candidacy with the lexical arm's entity hits (FRE-724).

        Multi-path candidacy for the proactive path: lexical-arm entity hits not
        already surfaced by the dense vector query are appended, resolved to the
        proactive row shape (best cross-session turn), entering at the noise-guard
        baseline score (``recall_similarity_floor``) so they remain subject to
        proactive's own min-score/budget gates. Turn-kind lexical hits are ignored
        here (proactive is entity-centric). Fails open to the input rows.

        Args:
            rows: The dense-arm proactive rows already assembled.
            query_text: The recall query for the lexical arm.
            current_session_id: Session to exclude from cross-session turns.
            trace_id: Request trace id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            The rows augmented with lexical-only entity candidates.
        """
        try:
            lexical = await self.lexical_recall_arm(
                query_text,
                trace_id=trace_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception as exc:
            log.warning("proactive_lexical_augment_failed", error=str(exc), trace_id=trace_id)
            return rows
        entity_ids = [r.item_id for r in lexical if r.kind == "entity"]
        if not entity_ids or not self.driver:
            return rows

        existing_names = {r.get("name") for r in rows}
        baseline = get_settings().recall_similarity_floor
        node_vis, vis_params = _build_entity_read_filter("e", user_id, authenticated)
        turn_vis, _ = _build_visibility_filter("t", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    UNWIND $ids AS eid
                    MATCH (e:Entity) WHERE elementId(e) = eid AND {node_vis}
                    OPTIONAL MATCH (e)<-[:DISCUSSES]-(t:Turn)
                    WHERE (t IS NULL OR coalesce(t.session_id, '') <> $current_session)
                      AND (t IS NULL OR {turn_vis})
                    WITH e, t ORDER BY t.timestamp DESC
                    WITH e, collect(t)[0] AS t
                    RETURN e.name AS name, e.entity_type AS entity_type,
                           {_entity_description_expr("e")} AS description,
                           CASE WHEN {_mark_fragment("e")} THEN e.mention_count END AS mention_count,
                           CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                           CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                           t.turn_id AS turn_id, t.session_id AS session_id,
                           t.timestamp AS timestamp, t.user_message AS user_message,
                           t.summary AS summary, t.key_entities AS key_entities
                    """,
                    ids=entity_ids,
                    current_session=current_session_id,
                    **vis_params,
                )
                lex_rows = await result.data()
        except Exception as exc:
            log.warning("proactive_lexical_resolve_failed", error=str(exc), trace_id=trace_id)
            return rows

        for row in lex_rows:
            name = row.get("name")
            if not name or name in existing_names:
                continue
            existing_names.add(name)
            ts = row.get("timestamp")
            ts_iso = ts.isoformat() if isinstance(ts, datetime) else (str(ts) if ts else None)
            rows.append(
                {
                    "name": name,
                    "entity_type": row.get("entity_type"),
                    "description": row.get("description"),
                    "vector_score": float(baseline),
                    # FRE-1477 (ADR-0148 D4): `baseline` is `recall_similarity_floor`, a
                    # configuration constant standing in for a score this arm never
                    # computed. It orders the candidate into the proactive gates; it is
                    # NOT a measurement of this query against this entity. Comparing it to
                    # a calibrated relevance bound would decide admission on a number that
                    # measured nothing, and would silently change the gate's behaviour for
                    # this whole arm whenever the floor is recalibrated. The flag keeps the
                    # two apart, and the gate treats an unmeasured score as no relevance
                    # evidence -- exactly as it treats a zero entity overlap.
                    "vector_score_measured": False,
                    "turn_id": row.get("turn_id"),
                    "session_id": row.get("session_id"),
                    "timestamp_iso": ts_iso,
                    "user_message": row.get("user_message"),
                    "summary": row.get("summary"),
                    "key_entities": list(row.get("key_entities") or []),
                    # FRE-1061: real count or None — see the dense-arm assembly above.
                    "mention_count": row.get("mention_count"),
                    # FRE-1918: the dates the graph stored, as text; None when it holds none.
                    "first_seen": row.get("first_seen"),
                    "last_seen": row.get("last_seen"),
                }
            )
        return rows

    async def create_conversation(
        self,
        conversation: TurnNode,
        user_id: UUID | None = None,
        visibility: str | None = None,
        place: TurnPlaceRecord | None = None,
    ) -> bool:
        """Create a Turn node in the graph and (optionally) link the participating user.

        Args:
            conversation: Turn node to create (accepts TurnNode or legacy ConversationNode).
            user_id: UUID of the connected user. Written two ways, with different
                guarantees (FRE-998, ADR-0107):

                1. As the ``user_id`` **property** on the Turn — the authoritative
                   identity record. It has no dependency on any other node, so it
                   is written whether or not a matching :Person exists.
                2. As a (:Person {user_id})-[:PARTICIPATED_IN]->(:Turn) edge per
                   FRE-343 — a best-effort traversal affordance. MATCH (not MERGE)
                   on :Person, chosen to avoid silently creating a name-less
                   :Person on every Turn; when the :Person is missing the MERGE
                   writes no edge and ``participated_in_person_missing`` is logged.

                The edge alone was not enough: it fails open, and a 2026-05-30
                replay run that stamped random UUIDs left 1828 turns with neither
                an edge nor any other record of who they belonged to. The property
                closes that. The production consolidator path always provides
                user_id (TaskCapture invariant); other callers (store_episode)
                pass it from their own context, and passing ``None`` preserves any
                existing value rather than erasing it.
            visibility: Visibility scope for the Turn node (FRE-229). ``None`` (the default)
                marks the turn ``private:<user_id>`` (FRE-674), or ``private:none`` (readable
                by nobody) when the user is not known. A caller passes ``group`` or
                ``public`` only to share a turn on purpose. The bare entities that the turn
                creates for its ``key_entities`` get the same mark.
            place: Where the turn took place, as the capture stored it at the time of the turn
                (FRE-1884, ADR-0035 P2). ``None`` means the capture has no place record (it
                predates the field): the Turn gets no place property and no edge. A record
                with ``place_status="unknown"`` sets ``place_status`` and writes no edge. A
                known place also links ``(:Turn)-[:OCCURRED_AT]->(:Location)``. This method
                never reads the current position.

        Returns:
            True if successful, False otherwise.
        """
        visibility = visibility or private_marker(user_id)
        # Support both TurnNode (turn_id) and legacy ConversationNode (conversation_id)
        turn_id = getattr(conversation, "turn_id", None) or getattr(
            conversation, "conversation_id", None
        )
        if not turn_id:
            log.warning(
                "create_conversation_missing_id",
                trace_id=getattr(conversation, "trace_id", None),
            )
            return False

        if not self.connected or not self.driver:
            log.warning(
                "neo4j_not_connected",
                trace_id=getattr(conversation, "trace_id", None),
            )
            return False

        try:
            async with self.driver.session() as session:
                await session.run(
                    """
                    MERGE (t:Turn {turn_id: $turn_id})
                    SET t.user_id = COALESCE($user_id_str, t.user_id),
                        t.trace_id = $trace_id,
                        t.session_id = $session_id,
                        t.sequence_number = $sequence_number,
                        t.timestamp = $timestamp,
                        t.summary = $summary,
                        t.user_message = $user_message,
                        t.assistant_response = $assistant_response,
                        t.key_entities = $key_entities,
                        t.properties = $properties,
                        t.visibility = $visibility,
                        t.originating_trace_id = $originating_trace_id,
                        t.originating_session_id = $originating_session_id
                    """,
                    turn_id=turn_id,
                    user_id_str=str(user_id) if user_id is not None else None,
                    trace_id=conversation.trace_id,
                    session_id=conversation.session_id,
                    sequence_number=getattr(conversation, "sequence_number", 0),
                    timestamp=conversation.timestamp.isoformat(),
                    summary=conversation.summary,
                    user_message=conversation.user_message,
                    assistant_response=conversation.assistant_response,
                    key_entities=conversation.key_entities,
                    properties=orjson.dumps(conversation.properties).decode(),
                    visibility=visibility,
                    originating_trace_id=conversation.trace_id,
                    originating_session_id=conversation.session_id,
                )

                if place is not None:
                    # The place must never cost a memory: the Turn is written, and the user
                    # edge and the entities below still have to be. Log the error type only.
                    try:
                        await self._write_turn_place(
                            session,
                            turn_id=turn_id,
                            timestamp=conversation.timestamp,
                            place=place,
                            trace_id=conversation.trace_id,
                        )
                    except Exception as place_exc:
                        log.warning(
                            "turn_place_write_failed",
                            turn_id=turn_id,
                            trace_id=conversation.trace_id,
                            error_type=type(place_exc).__name__,
                        )

                # FRE-343: provenance edge linking the user to this Turn.
                # MATCH (not MERGE) on :Person — the node must exist
                # (get_or_provision_user_person bootstraps it on first auth request).
                if user_id is not None:
                    edge_result = await session.run(
                        """
                        MATCH (p:Person {user_id: $user_id})
                        MATCH (t:Turn {turn_id: $turn_id})
                        MERGE (p)-[r:PARTICIPATED_IN]->(t)
                        ON CREATE SET r.created_at = $timestamp
                        RETURN 1 AS ok
                        """,
                        user_id=str(user_id),
                        turn_id=turn_id,
                        timestamp=conversation.timestamp.isoformat(),
                    )
                    # FRE-998: report what actually happened. A returned row covers
                    # both "created" and "already existed" — the correct success
                    # condition for a MERGE. No row means the :Person was absent, so
                    # no edge was written; logging success there produced a false
                    # identity signal that hid 1828 unattributed historical turns.
                    if await edge_result.single() is None:
                        log.warning(
                            "participated_in_person_missing",
                            turn_id=turn_id,
                            user_id=str(user_id),
                            trace_id=conversation.trace_id,
                            reason="no :Person node carries this user_id; no edge written",
                        )
                    else:
                        log.info(
                            "participated_in_edge_written",
                            turn_id=turn_id,
                            user_id=str(user_id),
                            trace_id=conversation.trace_id,
                            was_backfilled=False,
                        )

                # Create Turn→Entity DISCUSSES edges.
                # entity_types_map lets us set entity_type on the node when we know it;
                # falls back to preserving any existing type if unknown.
                entity_types_map: dict[str, str] = {}
                for entity_data in getattr(conversation, "_entity_data", []):
                    if isinstance(entity_data, dict) and entity_data.get("name"):
                        entity_types_map[entity_data["name"]] = entity_data.get("type", "")

                for entity_name in conversation.key_entities:
                    entity_type = entity_types_map.get(entity_name, "")
                    await session.run(
                        """
                        MERGE (e:Entity {name: $name})
                        ON CREATE SET e.visibility = $visibility,
                                      e.originating_trace_id = $originating_trace_id,
                                      e.originating_session_id = $originating_session_id
                        SET e.last_seen = datetime($timestamp),
                            e.mention_count = COALESCE(e.mention_count, 0) + 1,
                            e.first_seen = COALESCE(e.first_seen, datetime($timestamp)),
                            e.entity_type = CASE WHEN $entity_type <> '' THEN $entity_type
                                                 ELSE COALESCE(e.entity_type, '') END,
                            // ADR-0098 A5 (FRE-1346): this bare MERGE can CREATE an :Entity,
                            // and the consolidator deliberately falls through to it when
                            // create_entity fails. Without the stamp those nodes carry no
                            // provenance_state at all — the silent third state A5 forbids,
                            // on a post-change write rather than a legacy row. COALESCE keeps
                            // the transition one-way: never demotes an already-provenanced node.
                            e.provenance_state = COALESCE(e.provenance_state, 'none'),
                            // ADR-0098 A6 (FRE-1347): this node is unambiguously agent/system
                            // -derived (a Turn's extracted key_entities, never owner-typed), so
                            // it must never read back with no extractor_model at all -- that is
                            // indistinguishable from create_entity's USER_STATED_EXTRACTOR_
                            // SENTINEL absence-vs-presence collapse (Neo4j has no persisted
                            // null) and would let the entitlement gate mistake it for a
                            // store_fact write. COALESCE never overwrites a real model id.
                            e.extractor_model = COALESCE(e.extractor_model, $fallback_extractor_model)
                        WITH e
                        MATCH (t:Turn {turn_id: $turn_id})
                        MERGE (t)-[:DISCUSSES]->(e)
                        """,
                        name=entity_name,
                        entity_type=entity_type,
                        timestamp=conversation.timestamp.isoformat(),
                        turn_id=turn_id,
                        visibility=visibility,
                        originating_trace_id=conversation.trace_id,
                        originating_session_id=conversation.session_id,
                        fallback_extractor_model="key_entity_extraction",
                    )

                log.info(
                    "turn_created",
                    turn_id=turn_id,
                    session_id=conversation.session_id,
                    entity_count=len(conversation.key_entities),
                    trace_id=conversation.trace_id,
                )
                return True
        except Exception as e:
            log.error(
                "turn_creation_failed",
                error=str(e),
                exc_info=True,
                trace_id=getattr(conversation, "trace_id", None),
            )
            return False

    async def create_session(
        self,
        session_node: SessionNode,
        trace_id: str | None = None,
        *,
        user_id: UUID | None = None,
        visibility: str = "private",
    ) -> bool:
        """Create or update a Session node in the graph.

        Owns only the properties derived from the turn stream itself: timestamps,
        ``turn_count`` and ``dominant_entities``.

        It also clears ``summary_evidence_failure_count`` (FRE-992). New turns mean new
        captures, so a session previously written off as unreadable has materially
        changed and earns a fresh retry budget. Without this the exclusion is
        self-reinforcing: an excluded session is never selected again, and only a
        successful read — the very thing the exclusion prevents — could reset it.

        It deliberately does **not** write ``session_summary``, ``session_label``,
        ``session_digest`` or ``summary_generated_at`` (ADR-0124 D1). Those belong to
        the idle sweep, which publishes them through
        :meth:`write_session_digest`'s conditional write. Setting them here — as this
        method did for ``session_summary`` before FRE-947 — makes every turn clobber
        the previous digest, so a transient generation failure erased a good summary
        and a fresh sweep result survived only until the session's next turn.

        Args:
            session_node: Session to create or update. Its digest-related fields are
                ignored by this method.
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3). Callers should pass the consolidation/request
                trace_id when available; ``None`` is acceptable for batch flows.
            user_id: UUID of the user this session belongs to (FRE-998, ADR-0107).
                Written as the authoritative ``user_id`` property — the graph could
                not previously answer whose session a session was. Written through
                ``COALESCE``, so passing ``None`` preserves any existing value
                rather than erasing it: this node is re-MERGEd on every
                consolidation that brings new turns, and a bare assignment would
                wipe a previously-attributed session on the next turn it received.
            visibility: The value of the conversation, ``private`` or ``group`` (FRE-674).
                The node is marked ``private:<user_id>`` or ``group``; with no known user it
                is marked unreadable (``private:none``).

        Returns:
            True if successful, False otherwise.
        """
        if not self.connected or not self.driver:
            log.warning(
                "neo4j_not_connected",
                trace_id=trace_id,
                session_id=session_node.session_id,
            )
            return False

        try:
            async with self.driver.session() as db_session:
                await db_session.run(
                    """
                    MERGE (s:Session {session_id: $session_id})
                    SET s.user_id = COALESCE($user_id, s.user_id),
                        // FRE-674: a session belongs to its user. A known user always wins;
                        // an unknown user keeps an existing mark, or marks the node
                        // unreadable (never absent, never shared).
                        s.visibility = CASE
                            WHEN $user_id IS NOT NULL AND $conversation = 'group' THEN 'group'
                            WHEN $user_id IS NOT NULL THEN 'private:' + $user_id
                            ELSE coalesce(s.visibility, $unowned_mark) END,
                        s.started_at = $started_at,
                        s.ended_at = $ended_at,
                        s.turn_count = $turn_count,
                        s.dominant_entities = $dominant_entities,
                        s.summary_evidence_failure_count = 0,
                        s.summary_retry_after = null
                    """,
                    session_id=session_node.session_id,
                    user_id=str(user_id) if user_id is not None else None,
                    unowned_mark=UNOWNED_MARK,
                    conversation=visibility,
                    started_at=session_node.started_at.isoformat(),
                    ended_at=session_node.ended_at.isoformat(),
                    turn_count=session_node.turn_count,
                    dominant_entities=session_node.dominant_entities,
                )
                log.info(
                    "session_created",
                    session_id=session_node.session_id,
                    turn_count=session_node.turn_count,
                    trace_id=trace_id,
                )
                return True
        except Exception as e:
            log.error(
                "session_creation_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_node.session_id,
            )
            return False

    async def write_session_digest(
        self,
        session_id: str,
        *,
        expected_ended_at: datetime,
        generated_at: datetime,
        turn_count: int,
        label: str | None = None,
        digest: SessionDigest | None = None,
        trace_id: str | None = None,
    ) -> SessionWriteResult:
        """Publish a digest, but only if the session has not moved (ADR-0124 D1/AC-6).

        The comparison against the captured ``ended_at`` and the mutation are the
        **same Cypher statement**. A read-then-write pair is not sufficient:
        re-reading before writing leaves a time-of-check-to-time-of-use window in
        which a new turn can land, and the write would then publish a digest built
        from captures that are already stale. Cross-database locking is not an
        option either — a Postgres row lock cannot serialise a Neo4j mutation.

        **What this does and does not guarantee.** It prevents publishing once a
        *known* newer turn has landed, i.e. once consolidation has advanced
        ``ended_at``. It cannot prevent a race against a turn captured but not yet
        consolidated, because ``ended_at`` does not yet reflect it. That residual
        window is the consolidation lag (seconds) against the idle threshold
        (minutes), and the next sweep corrects it because the session becomes dirty
        again. This is a **staleness bound, not linearisability**.

        **Only for a successful generation.** A below-floor or unregenerable session
        goes through :meth:`mark_session_projection_clean` instead. Routing a skip
        through here would write ``label=None``/``digest=None`` over a previously good
        digest and overwrite ``turn_count`` with a deflated recount — reintroducing
        the exact clobber bug ADR-0124 exists to remove, in a new field. That is not
        hypothetical: captures age out under retention while ``Session`` nodes persist
        forever, so a resumed session normally has fewer captures on disk than turns
        in the graph.

        Args:
            session_id: Session to publish for.
            expected_ended_at: ``ended_at`` as captured when the sweep read the
                session. The write is refused if it no longer matches.
            generated_at: Freshness stamp to publish.
            turn_count: Recount from the captures this digest was built from
                (ADR-0124 AC-7).
            label: The session label.
            digest: The structured digest.
            trace_id: Trace identifier for log correlation (ADR-0074 §I3).

        Returns:
            ``ACCEPTED``; ``REFUSED`` when the session advanced, which is a normal
            outcome and not an error; or ``UNAVAILABLE`` when nothing could be written
            at all. The sweep must be able to tell the last two apart (FRE-987): a
            refusal is self-correcting on the next quiet period, whereas an unavailable
            store leaves a paid-for digest unrecorded and the session eligible again on
            the next tick.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id, session_id=session_id)
            return SessionWriteResult.UNAVAILABLE

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    """
                    MATCH (s:Session {session_id: $session_id})
                    WHERE s.ended_at = $expected_ended_at
                    SET s.session_label = $label,
                        s.session_digest = $digest,
                        s.summary_generated_at = $generated_at,
                        s.turn_count = $turn_count,
                        s.summary_failure_reason = null,
                        s.summary_attempt_count = 0,
                        s.summary_evidence_failure_count = 0,
                        s.summary_retry_after = null
                    RETURN s.session_id AS session_id
                    """,
                    session_id=session_id,
                    expected_ended_at=expected_ended_at.isoformat(),
                    generated_at=generated_at.isoformat(),
                    turn_count=turn_count,
                    label=label,
                    digest=orjson.dumps(digest.model_dump(mode="json")).decode()
                    if digest is not None
                    else None,
                )
                accepted = await result.single() is not None
        except Exception as e:
            log.error(
                "session_digest_write_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            return SessionWriteResult.UNAVAILABLE

        if accepted:
            log.info(
                "session_digest_written",
                session_id=session_id,
                trace_id=trace_id,
                turn_count=turn_count,
                has_digest=digest is not None,
            )
        else:
            # Loud, because a silently-dropped write is indistinguishable from a
            # sweep that never ran.
            log.info(
                "session_digest_write_refused",
                session_id=session_id,
                trace_id=trace_id,
                reason="session advanced since the sweep read it",
                expected_ended_at=expected_ended_at.isoformat(),
            )
        return SessionWriteResult.ACCEPTED if accepted else SessionWriteResult.REFUSED

    async def get_session_digest_views(
        self,
        session_ids: Sequence[str],
        *,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> dict[str, SessionDigestView]:
        """Batch-read display-ready label + rendered digest for a page of sessions.

        One query for the whole page (ADR-0124 Phase 1) rather than a round trip
        per session. A session absent from the graph, never digested, or whose
        stored digest fails to parse is simply missing from the returned mapping —
        the caller treats an absent id exactly like "no digest yet." A malformed
        stored digest never suppresses a valid label: they were written
        independently (write_session_digest sets both in one statement, but as two
        separate properties) and are parsed independently here. Never raises.

        Args:
            session_ids: Postgres session ids for the current page.
            trace_id: Trace identifier for log correlation (ADR-0074 §I3).
            user_id: The caller (FRE-674). The page comes from the caller's own sessions, and
                the visibility filter checks it again, so a label or digest of another user
                is never returned.
            authenticated: Whether the request carries a verified identity.

        Returns:
            ``{session_id: SessionDigestView}`` for sessions with a usable label
            and/or a well-formed digest. Empty when Neo4j is unavailable, no id
            matches, the query fails, or ``session_ids`` is empty.
        """
        unique_ids = list(dict.fromkeys(session_ids))
        if not unique_ids:
            return {}

        if not self.connected or not self.driver:
            log.warning(
                "session_digest_view_read_unavailable",
                trace_id=trace_id,
                reason="neo4j_not_connected",
            )
            return {}

        vis_frag, vis_params = _build_visibility_filter("s", user_id, authenticated)
        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    f"""
                    MATCH (s:Session)
                    WHERE s.session_id IN $session_ids AND {vis_frag}
                    RETURN s.session_id AS session_id,
                           s.session_label AS session_label,
                           s.session_digest AS session_digest
                    """,
                    session_ids=unique_ids,
                    **vis_params,
                )
                rows = await result.data()
        except Exception as e:
            log.error(
                "session_digest_view_read_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return {}

        views: dict[str, SessionDigestView] = {}
        for row in rows:
            session_id = row.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                log.warning(
                    "session_digest_view_row_skipped",
                    trace_id=trace_id,
                    reason="malformed_session_id",
                    raw_session_id=repr(row.get("session_id")),
                )
                continue

            raw_label = row.get("session_label")
            label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else None

            digest_text: str | None = None
            raw_digest = row.get("session_digest")
            if raw_digest is not None:
                try:
                    digest = parse_stored_digest(orjson.loads(raw_digest))
                    digest_text = render_digest(digest) or None
                except Exception as e:  # noqa: BLE001 — one malformed row must not drop the page
                    log.warning(
                        "session_digest_view_parse_failed",
                        session_id=session_id,
                        error=str(e),
                        trace_id=trace_id,
                    )

            if label is not None or digest_text is not None:
                views[session_id] = SessionDigestView(label=label, digest_text=digest_text)

        return views

    async def mark_session_projection_clean(
        self,
        session_id: str,
        *,
        expected_ended_at: datetime,
        generated_at: datetime,
        trace_id: str | None = None,
    ) -> SessionWriteResult:
        """Advance freshness for a session that yielded no digest, touching nothing else.

        Two cases reach here, and neither is a failure:

        * **Below the minimum-turns floor** — a genuine single-turn session, which
          ADR-0124 D2 deliberately gives no digest because every ``Turn`` already
          carries its own summary and a one-turn session digest would be a diverging
          artifact describing the same event.
        * **Unregenerable** — the session's captures are no longer on disk. Retention
          purges captures while ``Session`` nodes persist indefinitely, so this is the
          normal state of any older session, not an edge case.

        Both are *completed projections with an empty result*, so freshness advances —
        otherwise they stay dirty forever and AC-2 can never pass. But this writes
        **only** freshness and the failure state. It deliberately touches neither
        ``session_label``/``session_digest`` nor ``turn_count``:

        * Writing None over a previously good digest is data loss dressed as a clean
          projection — the clobber bug ADR-0124 exists to remove, in a new field.
        * A below-floor read is **not a reliable recount**. One surviving capture from
          a six-turn session reads as "1", and writing that would shrink a correct
          ``turn_count``. The stored value comes from consolidation, which saw the
          turns when they were still on disk, and is the better number. This failure
          would also be self-concealing, since AC-7 compares ``turn_count`` against a
          recount and this write would have corrupted both sides of that comparison.

        ``turn_count`` is written only by :meth:`write_session_digest`, where the read
        genuinely produced the digest it describes.

        Args:
            session_id: Session to mark clean.
            expected_ended_at: ``ended_at`` as captured when the sweep read it. Uses
                the same predicate as the digest write, so a turn landing mid-sweep
                refuses this too.
            generated_at: Freshness stamp to publish.
            trace_id: Trace identifier for log correlation (ADR-0074 §I3).

        Returns:
            ``ACCEPTED``, ``REFUSED`` (the session advanced), or ``UNAVAILABLE`` when
            nothing could be written — see :meth:`write_session_digest` for why the last
            two must not be the same answer.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id, session_id=session_id)
            return SessionWriteResult.UNAVAILABLE

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    """
                    MATCH (s:Session {session_id: $session_id})
                    WHERE s.ended_at = $expected_ended_at
                    SET s.summary_generated_at = $generated_at,
                        s.summary_failure_reason = null,
                        s.summary_attempt_count = 0,
                        s.summary_evidence_failure_count = 0,
                        s.summary_retry_after = null
                    RETURN s.session_id AS session_id
                    """,
                    session_id=session_id,
                    expected_ended_at=expected_ended_at.isoformat(),
                    generated_at=generated_at.isoformat(),
                )
                accepted = await result.single() is not None
        except Exception as e:
            log.error(
                "session_projection_clean_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            return SessionWriteResult.UNAVAILABLE

        log.info(
            "session_projection_marked_clean" if accepted else "session_projection_clean_refused",
            session_id=session_id,
            trace_id=trace_id,
        )
        return SessionWriteResult.ACCEPTED if accepted else SessionWriteResult.REFUSED

    async def record_session_summary_failure(
        self,
        session_id: str,
        *,
        expected_ended_at: datetime,
        failure_reason: str,
        evidence_failure: bool = False,
        retry_after: datetime | None = None,
        spend_attempt: bool = True,
        trace_id: str | None = None,
    ) -> SessionWriteResult:
        """Record a failed generation attempt — inert and loud (ADR-0124 AC-4).

        Deliberately does **not** touch ``session_label``, ``session_digest`` or
        ``summary_generated_at``. The stored artifacts stay exactly as they were, and
        freshness does not advance, so the session remains dirty and eligible for
        retry. Advancing freshness here would mark a failed session clean forever —
        the precise failure AC-4 exists to catch.

        Predicated on ``expected_ended_at`` for the same reason the success path is:
        a failure record must not clobber a concurrent successful write.

        Args:
            session_id: Session whose attempt failed.
            expected_ended_at: ``ended_at`` as captured when the sweep read it.
            failure_reason: A :class:`SummaryFailureReason` value.
            evidence_failure: Whether the attempt failed because the session's evidence
                could not be read whole (FRE-992). Bumps a **second, reason-specific**
                counter as well as the shared one. ``summary_attempt_count`` is shared
                across every reason while terminality tests only the *current* reason,
                so a shared bound cannot express "give up after N failed evidence
                reads" — two unrelated model errors would spend the budget and retire
                the session on its first genuine evidence failure.
            retry_after: When this session may next be attempted (FRE-987). Stored
                UTC-normalised: eligibility compares ISO strings lexicographically, as
                ``ended_at`` already does, and that ordering is only sound while every
                stored instant carries the same offset. ``None`` leaves the previous
                stamp in place rather than clearing it — a caller that cannot compute a
                delay must not accidentally release the session.
            spend_attempt: Whether this failure spends the shared retry budget. False
                for a budget denial: nothing was ever sent to the model, so the failure
                is evidence about the *cap*, not about this session. Since
                ``summary_attempt_count`` is shared across reasons while terminality
                tests only the current one, letting denials spend it would leave a
                session that its first genuine deterministic failure retires.
            trace_id: Trace identifier for log correlation (ADR-0074 §I3).

        Returns:
            ``ACCEPTED``, ``REFUSED`` (the session advanced), or ``UNAVAILABLE`` when
            the record could not be written — the case that must stand the sweep down,
            since an unrecorded failure is one that repeats on the next tick.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id, session_id=session_id)
            return SessionWriteResult.UNAVAILABLE

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    """
                    MATCH (s:Session {session_id: $session_id})
                    WHERE s.ended_at = $expected_ended_at
                    SET s.summary_failure_reason = $failure_reason,
                        s.summary_attempt_count =
                            coalesce(s.summary_attempt_count, 0)
                            + (CASE WHEN $spend_attempt THEN 1 ELSE 0 END),
                        s.summary_evidence_failure_count =
                            coalesce(s.summary_evidence_failure_count, 0)
                            + (CASE WHEN $evidence_failure THEN 1 ELSE 0 END),
                        s.summary_retry_after =
                            coalesce($retry_after, s.summary_retry_after)
                    RETURN s.summary_attempt_count AS attempts,
                           s.summary_evidence_failure_count AS evidence_attempts
                    """,
                    session_id=session_id,
                    expected_ended_at=expected_ended_at.isoformat(),
                    failure_reason=failure_reason,
                    evidence_failure=evidence_failure,
                    spend_attempt=spend_attempt,
                    retry_after=(
                        retry_after.astimezone(timezone.utc).isoformat()
                        if retry_after is not None
                        else None
                    ),
                )
                row = await result.single()
        except Exception as e:
            log.error(
                "session_summary_failure_record_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            return SessionWriteResult.UNAVAILABLE

        if row is None:
            return SessionWriteResult.REFUSED

        log.warning(
            "session_summary_failure_recorded",
            session_id=session_id,
            trace_id=trace_id,
            failure_reason=failure_reason,
            attempt_count=row["attempts"],
            evidence_attempt_count=row["evidence_attempts"],
            retry_after=retry_after.isoformat() if retry_after is not None else None,
        )
        return SessionWriteResult.ACCEPTED

    async def find_dirty_idle_sessions(
        self,
        *,
        idle_threshold_seconds: float,
        max_attempts: int,
        limit: int = 25,
        trace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find sessions whose digest projection is stale and whose turns have stopped.

        Dirty is ``summary_generated_at IS NULL OR summary_generated_at < ended_at``.
        **The ``IS NULL`` disjunct is required** (ADR-0124 AC-2): in Cypher a
        comparison against NULL yields NULL and the row is silently dropped, so a
        never-summarised session escapes a bare ``<`` scan entirely.

        Sessions carrying a **recorded terminal failure** are excluded — a stored
        deterministic reason *and* an attempt count at or above the retry limit.
        Transient reasons (a budget denial above all) are never terminal, so those
        sessions keep coming back until they succeed.

        Sessions whose **evidence** could not be read are excluded on their own counter
        (FRE-992), not on the shared one: ``summary_attempt_count`` is spent by every
        reason while terminality tests only the current reason, so a session that hit
        two model errors before its first unreadable sweep would otherwise be retired
        after a single evidence failure.

        Sessions carrying a **retry stamp still in the future are held, not excluded**
        (FRE-987). This is the bound the incident found missing: transient reasons stay
        retryable forever, but "forever" used to mean *on every 300-second tick*, and
        every tick was a wholesale regeneration at up to two model calls. The stamp
        delays; once its instant passes the session is selected exactly as before. The
        explicit ``IS NULL`` disjunct is required for the same reason AC-2's is — a NULL
        comparison yields NULL, which would silently drop every session that has never
        failed.

        Each row carries ``graph_turn_count`` — a count of the session's ``Turn`` nodes.
        This is the only independent signal of how many turns a session actually had,
        and it is deliberately not ``s.turn_count``: that property is overwritten by
        :meth:`create_session` with the count from **one** consolidation batch, so a
        session consolidated across two windows carries the second window's number.
        ``Turn`` nodes are ``MERGE``-d one per capture and accumulate, making the count
        a *lower bound on turns that genuinely existed* — it can undercount a turn
        consolidation never saw, but it can never overcount, because a ``Turn`` node is
        proof its capture existed. That asymmetry is what lets a caller use it to
        prove evidence is missing without ever falsely accusing a complete read.

        Args:
            idle_threshold_seconds: How long a session must be quiet to be eligible.
            max_attempts: Attempt count at which a deterministic failure goes terminal,
                and the bound on consecutive unreadable-evidence sweeps.
            limit: Maximum sessions to return in one sweep.
            trace_id: Trace identifier for log correlation (ADR-0074 §I3).

        Returns:
            Rows of ``session_id``, ``started_at``, ``ended_at``, ``graph_turn_count``
            and ``summary_attempt_count`` (which sizes the next backoff)
            — fewest-attempts
            first, then oldest-stale, so a backlog drains in the order it accumulated
            **without** letting repeatedly-failing sessions monopolise the window.
            Ordering by ``ended_at`` alone lets a session that fails for a
            transient-classified reason it will never recover from sit at the head of
            the queue forever, starving every newer session and re-sending its full
            payload on every sweep.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id)
            return []

        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(seconds=idle_threshold_seconds)).isoformat()

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    """
                    MATCH (s:Session)
                    WHERE s.ended_at < $cutoff
                      AND (s.summary_generated_at IS NULL
                           OR s.summary_generated_at < s.ended_at)
                      AND NOT (s.summary_failure_reason IN $terminal_reasons
                               AND coalesce(s.summary_attempt_count, 0) >= $max_attempts)
                      AND coalesce(s.summary_evidence_failure_count, 0) < $max_attempts
                      AND (s.summary_retry_after IS NULL
                           OR s.summary_retry_after <= $now)
                    WITH s
                    ORDER BY coalesce(s.summary_attempt_count, 0) ASC, s.ended_at ASC
                    LIMIT $limit
                    OPTIONAL MATCH (t:Turn {session_id: s.session_id})
                    WITH s, count(t) AS graph_turn_count
                    RETURN s.session_id AS session_id,
                           s.started_at  AS started_at,
                           s.ended_at    AS ended_at,
                           graph_turn_count,
                           coalesce(s.summary_attempt_count, 0) AS summary_attempt_count
                    ORDER BY coalesce(s.summary_attempt_count, 0) ASC, s.ended_at ASC
                    """,
                    cutoff=cutoff,
                    now=now.isoformat(),
                    terminal_reasons=sorted(TERMINAL_ELIGIBLE_REASONS),
                    max_attempts=max_attempts,
                    limit=limit,
                )
                return list(await result.data())
        except Exception as e:
            log.error(
                "find_dirty_idle_sessions_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return []

    async def link_session_turns(self, session_id: str, trace_id: str | None = None) -> int:
        """Wire all Turn nodes for a session into an ordered sequence.

        Creates:
        - (Session)-[:CONTAINS {sequence}]->(Turn) for every turn
        - (Turn)-[:NEXT]->(Turn) chain ordered by timestamp
        - (Session)-[:DISCUSSES]->(Entity) aggregated from all turns

        Args:
            session_id: Session ID to link.
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).

        Returns:
            Number of turns linked.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id, session_id=session_id)
            return 0

        try:
            async with self.driver.session() as db_session:
                # CONTAINS + sequence_number update (ordered by timestamp)
                await db_session.run(
                    """
                    MATCH (s:Session {session_id: $session_id})
                    MATCH (t:Turn {session_id: $session_id})
                    WITH s, t ORDER BY t.timestamp ASC
                    WITH s, collect(t) AS turns
                    UNWIND range(0, size(turns)-1) AS idx
                    WITH s, turns[idx] AS t, idx+1 AS seq
                    SET t.sequence_number = seq
                    MERGE (s)-[:CONTAINS {sequence: seq}]->(t)
                    """,
                    session_id=session_id,
                )

                # NEXT chain between consecutive turns
                await db_session.run(
                    """
                    MATCH (t:Turn {session_id: $session_id})
                    WITH t ORDER BY t.timestamp ASC
                    WITH collect(t) AS turns
                    UNWIND range(0, size(turns)-2) AS idx
                    WITH turns[idx] AS t1, turns[idx+1] AS t2
                    MERGE (t1)-[:NEXT]->(t2)
                    """,
                    session_id=session_id,
                )

                # Session DISCUSSES entities — aggregate from all turns
                await db_session.run(
                    """
                    MATCH (s:Session {session_id: $session_id})
                    MATCH (t:Turn {session_id: $session_id})-[:DISCUSSES]->(e:Entity)
                    WITH s, e, count(t) AS turn_count
                    MERGE (s)-[r:DISCUSSES]->(e)
                    SET r.turn_count = turn_count
                    """,
                    session_id=session_id,
                )

                # Count linked turns
                result = await db_session.run(
                    "MATCH (:Session {session_id: $session_id})-[:CONTAINS]->(t:Turn) RETURN count(t) AS cnt",
                    session_id=session_id,
                )
                record = await result.single()
                count: int = record["cnt"] if record else 0
                log.info(
                    "session_turns_linked",
                    session_id=session_id,
                    turn_count=count,
                    trace_id=trace_id,
                )
                return count
        except Exception as e:
            log.error(
                "link_session_turns_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            return 0

    @staticmethod
    def _source_merge_clause(alias: str | None, *, only_if: str | None = None) -> str:
        """Return the Cypher that mints this write's ``:Source`` nodes (ADR-0098 A4b).

        Two callers, two shapes, because a Neo4j relationship cannot be the endpoint of
        another relationship:

        * ``alias`` names a node — the clause also MERGEs ``(alias)-[:SOURCED_FROM]->(src)``,
          append-only, so a canonical entity seen from three distinct sources carries three
          references and corroboration becomes countable by distinct source rather than by
          repetition.
        * ``alias`` is ``None`` — the clause only mints the nodes, for the relationship path,
          which then carries their ids in a ``source_ids`` list property. Minting them here
          is what keeps every stored id resolvable to exactly one ``:Source``.

        A unit ``CALL`` subquery with an empty ``$source_records`` preserves the outer row,
        so every existing caller's statement is unchanged in behaviour.

        Args:
            alias: The node variable to attach ``SOURCED_FROM`` to, or ``None`` to mint the
                ``:Source`` nodes without an edge.
            only_if: A boolean variable already in scope. When given, the clause mints the
                sources only when it is true (FRE-674: a conversation of another mark never
                attaches its sources to the entity).

        Returns:
            The Cypher fragment, ready to concatenate into the calling statement.
        """
        importing = (
            f"    WITH {alias}, {only_if}\n"
            if alias and only_if
            else (f"    WITH {alias}\n" if alias else "")
        )
        records = (
            f"CASE WHEN {only_if} THEN $source_records ELSE [] END"
            if only_if
            else "$source_records"
        )
        edge = f"    MERGE ({alias})-[:SOURCED_FROM]->(src)\n" if alias else ""
        return (
            "CALL {\n"
            f"{importing}"
            f"    UNWIND {records} AS _src\n"
            "    MERGE (src:Source {source_id: _src.source_id})\n"
            "    ON CREATE SET src.referent = _src.referent,\n"
            "                  src.authority = _src.authority,\n"
            "                  src.retrieved_at = _src.retrieved_at,\n"
            "                  src.content_hash = _src.content_hash,\n"
            "                  src.content_hash_scope = _src.content_hash_scope,\n"
            "                  src.retained_pointer = _src.retained_pointer\n"
            f"{edge}"
            "}\n"
        )

    async def create_entity(
        self,
        entity: Entity,
        visibility: str | None = None,
        originating_trace_id: str | None = None,
        originating_session_id: str | None = None,
        extractor_model: str | None = None,
        description_confidence: float = _DEFAULT_DESCRIPTION_CONFIDENCE,
        eval_mode: bool = False,
        description_update_kind: str = _DEFAULT_DESCRIPTION_UPDATE_KIND,
        source_records: Sequence[SourceRecord] = (),
    ) -> str:
        """Create or update an entity node with dedup and optional embedding.

        The World-fact ``description`` is a **living** value (ADR-0098 D2 / FRE-711):
        first-write-wins is retired for it. A later extraction with a *strictly higher*
        confidence corrects it (the prior value is archived to a ``HAD_DESCRIPTION`` ->
        ``EntityDescriptionVersion`` node, never deleted); an ``eval_mode`` write never
        overwrites a non-eval description (this replaces the FRE-375 freeze as the
        anti-test-overwrite guard). ``entity_type``/``properties`` stay first-write-wins.

        Args:
            entity: Entity to create.
            visibility: Visibility scope for the Entity node (FRE-229). Uses ON CREATE SET
                semantics — an existing entity's visibility is never overwritten on merge,
                preserving first-write semantics. ``None`` marks the entity ``private:none``
                (readable by nobody): FRE-674 gives no writer a default that shares. The
                consolidator passes the mark of the conversation (``private:<user_id>`` or
                ``group``). The description is written only when the entity carries the same
                mark, so a private conversation never changes or publishes a shared
                description, and a later conversation of another user never replaces it.
            originating_trace_id: Trace identifier of the request that produced this
                entity (ADR-0074 §I5). Written as ``e.originating_trace_id`` on first
                creation — preserved on subsequent merges to keep first-write semantics.
            originating_session_id: Session identifier of the originating request
                (ADR-0074 §I5). Written as ``e.originating_session_id`` on first creation.
            extractor_model: Identifier of the LLM that produced this entity's
                description / extraction (ADR-0074 §I5). ``None`` for user-provided
                facts (gateway ``store_fact`` path); set for entity-extraction outputs.
                Written ON CREATE as ``e.extractor_model``: the real identifier when
                given, else :data:`~personal_agent.grounding.source_registry.
                USER_STATED_EXTRACTOR_SENTINEL` (ADR-0098 Amendment A6 / FRE-1347) --
                never left unset, since an unset property is indistinguishable from a
                genuinely-agent-derived legacy node on read.
            description_confidence: Confidence of this write's description; a correction
                lands only when it is *strictly greater* than the stored one (FRE-711).
            eval_mode: Whether this write originates from eval/test traffic; an eval write
                never overwrites a non-eval description (FRE-711, preserving FRE-375).
            description_update_kind: The extractor's per-entity description signal (FRE-725) —
                ``"enrichment"``/``"correction"`` unlock a correction at *equal* confidence
                (which FRE-711's strict ``>`` gate would otherwise block), still archiving the
                prior value and still eval-gated; ``"enrichment"`` may only land if it does not
                shrink the description. ``"new"`` (the default) keeps the strict ``>`` behaviour.
                Off-vocabulary/``None`` values are coerced to ``"new"`` here (the signal is
                write-authorizing, so validation is server-side, not caller-trusted).
            source_records: External artifacts whose retrieved content contains this
                entity's name (ADR-0098 Amendment A · A4). Written as append-only
                ``SOURCED_FROM`` edges in this same statement, never a side channel with an
                independent lifetime. The default — every caller outside the extraction
                pipeline — writes no edge and stamps ``provenance_state='none'``, the honest
                value for a fact the agent was handed rather than read. Association is
                decided in Python by the caller and never read from the extractor's output
                (D6 / FRE-1020): a model permitted to declare its own provenance can mint the
                credential that makes its output authoritative.

        Returns:
            Entity ID (name-based, may be canonical name if deduplicated).
        """
        if not self.connected or not self.driver:
            log.warning(
                "neo4j_not_connected",
                trace_id=originating_trace_id,
                session_id=originating_session_id,
            )
            return ""

        visibility = visibility or UNOWNED_MARK
        try:
            # Generate embedding if not provided
            embedding = entity.embedding
            if embedding is None and entity.description:
                embed_text = f"{entity.name}: {entity.description}"
                embedding = await generate_embedding(
                    embed_text,
                    trace_id=originating_trace_id,
                    session_id=originating_session_id,
                )

            # Single session for dedup check + MERGE write (atomicity)
            effective_name = entity.name
            async with self.driver.session() as session:
                # Dedup check
                if embedding and any(x != 0.0 for x in embedding):
                    from personal_agent.memory.dedup import (  # noqa: PLC0415
                        DedupDecision,
                        check_entity_duplicate,
                    )

                    dedup_result = await check_entity_duplicate(
                        name=entity.name,
                        entity_type=entity.entity_type,
                        embedding=embedding,
                        neo4j_session=session,
                        visibility=visibility,
                    )
                    if (
                        dedup_result.decision == DedupDecision.MERGE_EXISTING
                        and dedup_result.canonical_name
                    ):
                        effective_name = dedup_result.canonical_name
                        log.info(
                            "entity_deduplicated",
                            original_name=entity.name,
                            canonical_name=effective_name,
                            similarity=dedup_result.similarity_score,
                            trace_id=originating_trace_id,
                        )

                # MERGE using effective_name
                set_clauses = [
                    "e.entity_id = COALESCE(e.entity_id, $entity_id)",
                    # entity_type: first-write-wins (FRE-375 — prevent test overwrites)
                    "e.entity_type = CASE WHEN e.entity_type IS NULL OR e.entity_type = '' THEN $entity_type ELSE e.entity_type END",
                    # properties: first-write-wins (FRE-375 — prevent test overwrites)
                    # FRE-674: a conversation of another mark never writes the blob.
                    "e.properties = CASE WHEN _desc_ok AND (e.properties IS NULL OR e.properties = '{}') THEN $properties ELSE e.properties END",
                    # description: living value (FRE-711) — apply the gated correction
                    # computed in the WITH block above; ON CREATE sets the first value.
                    "e.description = CASE WHEN _do_correct OR _do_fill THEN $description ELSE e.description END",
                    "e.description_confidence = CASE WHEN _do_correct OR _do_fill THEN $description_confidence ELSE e.description_confidence END",
                    "e.description_eval_mode = CASE WHEN _do_correct OR _do_fill THEN $eval_mode ELSE e.description_eval_mode END",
                    "e.description_set_at = CASE WHEN _do_correct OR _do_fill THEN datetime() ELSE e.description_set_at END",
                    "e.last_seen = datetime()",
                    "e.mention_count = COALESCE(e.mention_count, 0) + 1",
                    "e.first_seen = COALESCE(e.first_seen, datetime())",
                    # Access tracking (FRE-161: KG Freshness)
                    "e.first_accessed_at = COALESCE(e.first_accessed_at, datetime())",
                    "e.last_accessed_at = datetime()",
                    "e.access_count = COALESCE(e.access_count, 0)",
                    "e.last_access_context = COALESCE(e.last_access_context, 'created')",
                    # ADR-0098 A5 (FRE-1346): two states, never a silent third and never a
                    # null. The `none -> provenanced` transition is expected and allowed, in
                    # that direction only — an item written without a source legitimately
                    # gains one from a later turn whose fetched page contains it. The
                    # coalesce is what makes it one-way: a sourceless write can never demote
                    # an already-provenanced node.
                    "e.provenance_state = CASE WHEN _desc_ok AND size($source_records) > 0 "
                    "THEN 'provenanced' "
                    "ELSE coalesce(e.provenance_state, 'none') END",
                ]
                params: dict[str, Any] = {
                    "name": effective_name,
                    "entity_id": effective_name,
                    "entity_type": entity.entity_type,
                    "description": entity.description,
                    "properties": orjson.dumps(entity.properties).decode(),
                    # FRE-711 living-description gate inputs.
                    "description_confidence": description_confidence,
                    "eval_mode": eval_mode,
                    "default_description_confidence": _DEFAULT_DESCRIPTION_CONFIDENCE,
                    "proposed_name": entity.name,
                    "description_source_trace_id": originating_trace_id,
                    # FRE-725 equal-confidence enrichment/correction signal. Validated here
                    # (write-authorizing) so an off-vocabulary/None kind from any caller is
                    # coerced to "new" before it can reach the correction gate.
                    "description_update_kind": (
                        description_update_kind
                        if description_update_kind in _VALID_DESCRIPTION_UPDATE_KINDS
                        else _DEFAULT_DESCRIPTION_UPDATE_KIND
                    ),
                    "explicit_description_update_kinds": list(_EXPLICIT_DESCRIPTION_UPDATE_KINDS),
                    # FRE-1115 anti-framing guard inputs (see the pattern's declaration).
                    "new_is_self_referential": _is_self_referential_description(entity.description),
                    "self_referential_pattern": _SELF_REFERENTIAL_DESCRIPTION_PATTERN,
                    # ADR-0098 A4: the provenance write is in the same statement as the node
                    # it justifies, never a side channel with an independent lifetime.
                    "source_records": [record.to_cypher_map() for record in source_records],
                }

                # FRE-659: never persist a zero-vector embedding. When the embedder is
                # unreachable ``generate_embedding`` degrades to a zero vector; writing it
                # bakes an unrecallable node into the ``entity_embedding`` index. Persist
                # only a real vector — a missing embedding is repaired by the periodic
                # backfill (``backfill_missing_embeddings``) once the embedder returns.
                if embedding is not None and any(x != 0.0 for x in embedding):
                    # FRE-674: the vector comes from the description of the mark of the entity,
                    # so a conversation of another mark leaves it alone.
                    set_clauses.append(
                        "e.embedding = CASE WHEN _desc_ok THEN $embedding ELSE e.embedding END"
                    )
                    params["embedding"] = embedding

                if entity.coordinates is not None:
                    # FRE-674: location and geocoding come from the mark of the entity too.
                    set_clauses.append(
                        "e.location = CASE WHEN _desc_ok "
                        "THEN point({latitude: $latitude, longitude: $longitude}) "
                        "ELSE e.location END"
                    )
                    params["latitude"] = entity.coordinates[0]
                    params["longitude"] = entity.coordinates[1]

                if entity.geocoded:
                    set_clauses.append(
                        "e.geocoded = CASE WHEN _desc_ok THEN $geocoded ELSE e.geocoded END"
                    )
                    params["geocoded"] = entity.geocoded

                # ADR-0115 D2: first-write-wins e.class, mirroring entity_type/properties
                # (FRE-375). Conditionally appended — a caller outside the extraction
                # pipeline (e.g. gateway store_fact) that never classifies the fact writes
                # no class param at all, rather than a stray null. Applied here (not only
                # ON CREATE) because create_conversation's inline DISCUSSES-edge MERGE
                # (below) can create this :Entity node first, without a class, before this
                # call runs — first-write-wins still needs to land on that existing node.
                if entity.knowledge_class is not None:
                    set_clauses.append(
                        "e.class = CASE WHEN e.class IS NULL OR e.class = '' "
                        "THEN $class ELSE e.class END"
                    )
                    params["class"] = entity.knowledge_class

                params["visibility"] = visibility
                # ADR-0074 §I5: origination written ON CREATE SET so first-write
                # semantics preserve the originating request even across merges.
                # FRE-711: the first description write also stamps its confidence/eval
                # provenance here (ON CREATE); later corrections flow through the SET gate.
                on_create_clauses = [
                    "e.visibility = $visibility",
                    "e.description = $description",
                    "e.description_confidence = $description_confidence",
                    "e.description_eval_mode = $eval_mode",
                    "e.description_set_at = datetime()",
                ]
                if originating_trace_id is not None:
                    on_create_clauses.append("e.originating_trace_id = $originating_trace_id")
                    params["originating_trace_id"] = originating_trace_id
                if originating_session_id is not None:
                    on_create_clauses.append("e.originating_session_id = $originating_session_id")
                    params["originating_session_id"] = originating_session_id
                # ADR-0098 Amendment A6 / FRE-1347: always stamp a non-null value, never leave
                # the property unset on a caller passing extractor_model=None. Neo4j has no
                # persisted null -- an unset property and one deliberately written as null are
                # indistinguishable on read, so "absent" cannot be the signal for "user-stated
                # via store_fact" (it's also what a legacy or bare-MERGE-created node looks
                # like). USER_STATED_EXTRACTOR_SENTINEL is the one value the entitlement gate
                # (_entity_entitlement_of) treats as a positive owner-statement terminus; any
                # other non-null value, including this one, denies to AGENT_DERIVED.
                on_create_clauses.append("e.extractor_model = $extractor_model")
                params["extractor_model"] = (
                    extractor_model
                    if extractor_model is not None
                    else USER_STATED_EXTRACTOR_SENTINEL
                )
                # FRE-711: the description-correction gate is evaluated inside the MERGE
                # against the freshly-matched node (no app-side stale read → race-safe:
                # two concurrent consolidations cannot double-archive), then the old value
                # is archived to a HAD_DESCRIPTION history node BEFORE the SET overwrites it.
                query = (
                    "MERGE (e:Entity {name: $name})\n"  # trace-allow: dynamic on_create_clauses set origination; static analyzer can't see joined props (FRE-657 FP)
                    "ON CREATE SET " + ",\n    ".join(on_create_clauses) + "\n"
                    "WITH e, e.description AS _old_desc, e.description_confidence AS _old_conf,\n"
                    "     e.description_eval_mode AS _old_eval, e.description_set_at AS _old_set_at,\n"
                    # FRE-674: the entity carries the mark of the conversation that created
                    # it, and e.description belongs to that mark. A conversation of another
                    # mark writes its description to an EntityMarkDescription node (below),
                    # so a private description never changes or publishes a shared one and a
                    # user never replaces the description of another user.
                    "     coalesce(e.visibility = $visibility, false) AS _desc_ok\n"
                    "WITH e, _old_desc, _old_conf, _old_eval, _old_set_at, _desc_ok,\n"
                    "     (_desc_ok AND $description <> '' AND (_old_desc IS NULL OR _old_desc = '')) AS _do_fill,\n"
                    "     (_desc_ok AND $description <> '' AND _old_desc IS NOT NULL AND _old_desc <> ''\n"
                    "      AND $description <> _old_desc\n"
                    "      AND NOT ($eval_mode AND coalesce(_old_eval, false) = false)\n"
                    # FRE-1115: never let a description of the discussion replace a
                    # description of the subject. Framed-over-framed and any repair
                    # toward a clean description stay allowed; only the degrading
                    # direction is refused.
                    "      AND NOT ($new_is_self_referential\n"
                    "               AND NOT coalesce(_old_desc =~ $self_referential_pattern, false))\n"
                    # FRE-711 strict-'>' arm OR FRE-725 equal-confidence signal arm. The
                    # signal arm needs an explicit enrichment/correction kind at >= confidence
                    # (never a downgrade); an 'enrichment' must additionally not shrink the
                    # description, so it can only add information — 'correction' is length-free.
                    "      AND ($description_confidence > coalesce(_old_conf, $default_description_confidence)\n"
                    "           OR ($description_update_kind IN $explicit_description_update_kinds\n"
                    "               AND $description_confidence >= coalesce(_old_conf, $default_description_confidence)\n"
                    "               AND ($description_update_kind = 'correction' OR size($description) >= size(_old_desc))))\n"
                    "     ) AS _do_correct\n"
                    "FOREACH (_ IN CASE WHEN _do_correct THEN [1] ELSE [] END |\n"
                    "    CREATE (e)-[:HAD_DESCRIPTION]->(:EntityDescriptionVersion {\n"
                    "        text: _old_desc, confidence: _old_conf,\n"
                    "        eval_mode: coalesce(_old_eval, false),\n"
                    "        valid_from: _old_set_at, valid_to: datetime(),\n"
                    "        source_trace_id: $description_source_trace_id, proposed_name: $proposed_name\n"
                    "    })\n"
                    ")\n"
                    "SET " + ",\n    ".join(set_clauses) + "\n"
                    "WITH e, coalesce(_desc_ok, false) AS _same\n"
                    + self._source_merge_clause("e", only_if="_same")
                    + "RETURN e.name as entity_id"
                )

                result = await session.run(query, **params)
                record = await result.single()
                entity_id: str = record["entity_id"] if record else effective_name
                if entity.description:
                    # FRE-674: the description of a conversation whose mark differs from the
                    # mark of the entity. One node for each mark (the smallest per-mark
                    # store): readable by the users that the mark allows, and filled or
                    # corrected under the same confidence rule as e.description.
                    await session.run(
                        "MATCH (e:Entity {name: $name})\n"
                        "WHERE e.visibility IS NULL OR e.visibility <> $visibility\n"
                        "MERGE (e)-[:HAS_MARK_DESCRIPTION]->(d:EntityMarkDescription "
                        "{visibility: $visibility})\n"
                        "ON CREATE SET d.text = $description, "
                        "d.confidence = $description_confidence, d.set_at = datetime()\n"
                        "WITH d, ($description_confidence > coalesce(d.confidence, 0.0)\n"
                        "    OR ($description_update_kind IN $explicit_description_update_kinds\n"
                        "        AND $description_confidence >= coalesce(d.confidence, 0.0))) AS _better\n"
                        "SET d.text = CASE WHEN _better THEN $description ELSE d.text END,\n"
                        "    d.confidence = CASE WHEN _better THEN $description_confidence "
                        "ELSE d.confidence END,\n"
                        "    d.set_at = CASE WHEN _better THEN datetime() ELSE d.set_at END",
                        **{
                            k: params[k]
                            for k in (
                                "name",
                                "visibility",
                                "description",
                                "description_confidence",
                                "description_update_kind",
                                "explicit_description_update_kinds",
                            )
                        },
                    )
                log.info(
                    "entity_created",
                    entity_id=entity_id,
                    entity_type=entity.entity_type,
                    trace_id=originating_trace_id,
                )
                return entity_id
        except Exception as e:
            log.error(
                "entity_creation_failed",
                error=str(e),
                exc_info=True,
                trace_id=originating_trace_id,
            )
            return ""

    async def backfill_missing_embeddings(
        self,
        *,
        batch_size: int = 100,
        trace_id: str | None = None,
    ) -> int:
        """Re-embed Entity/Claim nodes whose embedding is missing or zero-vectored.

        Idempotent, outage-safe remediation for the zero-vector corruption (FRE-659
        Entity path; FRE-768 extends this to the Claim substrate). ``batch_size`` bounds
        each substrate independently — one run repairs up to ``batch_size`` entities
        *and* up to ``batch_size`` Claims, not a combined ``batch_size`` total.

        Args:
            batch_size: Max nodes repaired per substrate per run (bounds one scheduler
                tick's cost per substrate).
            trace_id: System-scoped scheduler trace id for log correlation (ADR-0074 §I3).

        Returns:
            Total number of nodes (entities + Claims) whose embedding was populated.
        """
        if not self.connected or not self.driver:
            return 0

        entity_filled = await self._backfill_entity_embeddings(
            batch_size=batch_size, trace_id=trace_id
        )
        claim_filled = await self._backfill_claim_embeddings(
            batch_size=batch_size, trace_id=trace_id
        )
        return entity_filled + claim_filled

    async def _backfill_entity_embeddings(
        self,
        *,
        batch_size: int,
        trace_id: str | None,
    ) -> int:
        """Re-embed entities whose embedding is missing or zero-vectored (FRE-659).

        An entity created while the embedder was unreachable is either missing
        ``e.embedding`` (post-guard write path) or carries a baked-in zero vector
        (pre-guard corruption). This pass finds such entities (bounded to
        ``batch_size``, deterministic ``ORDER BY e.name`` so successive runs converge
        rather than re-selecting the same page), batch-regenerates their embeddings in
        one call, and persists ONLY the non-zero results — so a run during a continuing
        embedder outage is a safe no-op rather than re-poisoning the index.

        The write is guarded (``WHERE e.embedding IS NULL OR none(...)``) so it never
        clobbers a fresher non-zero embedding a concurrent :meth:`create_entity` may have
        written between the read and the write.

        Returns:
            Number of entities whose embedding was populated this run.
        """
        try:
            async with self.driver.session() as session:  # type: ignore[union-attr]
                read = await session.run(
                    "MATCH (e:Entity)\n"
                    "WHERE e.description IS NOT NULL AND e.description <> ''\n"
                    "  AND (e.embedding IS NULL OR none(x IN e.embedding WHERE x <> 0.0))\n"
                    "RETURN e.name AS name, e.description AS description\n"
                    "ORDER BY e.name\n"
                    "LIMIT $batch_size",
                    batch_size=batch_size,
                )
                candidates = await read.data()
                if not candidates:
                    return 0

                texts = [f"{c['name']}: {c['description']}" for c in candidates]
                embeddings = await generate_embeddings_batch(
                    texts, trace_id=trace_id, session_id=SYSTEM_SESSION_ID
                )
                updates = [
                    {"name": c["name"], "embedding": emb}
                    for c, emb in zip(candidates, embeddings, strict=True)
                    if any(x != 0.0 for x in emb)
                ]
                if not updates:
                    log.info(
                        "embedding_backfill_skipped_embedder_down",
                        candidates=len(candidates),
                        trace_id=trace_id,
                    )
                    return 0

                write = await session.run(
                    "UNWIND $updates AS u\n"
                    "MATCH (e:Entity {name: u.name})\n"
                    "WHERE e.embedding IS NULL OR none(x IN e.embedding WHERE x <> 0.0)\n"
                    "SET e.embedding = u.embedding\n"
                    "RETURN count(*) AS filled",
                    updates=updates,
                )
                record = await write.single()
                filled = int(record["filled"]) if record else 0
                log.info(
                    "embedding_backfill_completed",
                    candidates=len(candidates),
                    filled=filled,
                    trace_id=trace_id,
                )
                return filled
        except Exception as exc:
            log.warning(
                "embedding_backfill_error",
                error=str(exc),
                exc_info=True,
                trace_id=trace_id,
            )
            return 0

    async def _backfill_claim_embeddings(
        self,
        *,
        batch_size: int,
        trace_id: str | None,
    ) -> int:
        """Re-embed Claims whose embedding is missing or zero-vectored (FRE-768).

        Claim-substrate twin of :meth:`_backfill_entity_embeddings`. A Claim asserted
        while the embedder was unreachable is either missing ``cl.embedding`` (post-guard
        write path in :meth:`assert_claim`) or carries a baked-in zero vector (pre-guard
        corruption). Re-embeds from ``cl.content`` alone — matching how
        :meth:`assert_claim` computes the embedding (no name-prefixing, unlike the
        Entity path) — keyed by ``claim_id`` (a Claim's stable natural key, set once at
        assertion and never reused, in place of Entity's ``name``).

        Note: this does not re-run supersession adjudication — a Claim repaired here
        keeps whatever current/superseded state it already had. Two Claims about the
        same fact-slot that both went "current" during the same outage (because a
        zero-vector new-claim embedding never matches an existing current Claim by
        cosine — see ``test_zero_vector_new_claim_never_matches_an_identical_current_claim``)
        are NOT retroactively collapsed by this backfill; that is a separate, out-of-scope
        follow-up (outage-mode re-adjudication).

        Returns:
            Number of Claims whose embedding was populated this run.
        """
        try:
            async with self.driver.session() as session:  # type: ignore[union-attr]
                read = await session.run(
                    "MATCH (cl:Claim)\n"
                    "WHERE cl.content IS NOT NULL AND cl.content <> ''\n"
                    "  AND (cl.embedding IS NULL OR none(x IN cl.embedding WHERE x <> 0.0))\n"
                    "RETURN cl.claim_id AS claim_id, cl.content AS content\n"
                    "ORDER BY cl.claim_id\n"
                    "LIMIT $batch_size",
                    batch_size=batch_size,
                )
                candidates = await read.data()
                if not candidates:
                    return 0

                texts = [c["content"] for c in candidates]
                embeddings = await generate_embeddings_batch(
                    texts, trace_id=trace_id, session_id=SYSTEM_SESSION_ID
                )
                updates = [
                    {"claim_id": c["claim_id"], "embedding": emb}
                    for c, emb in zip(candidates, embeddings, strict=True)
                    if any(x != 0.0 for x in emb)
                ]
                if not updates:
                    log.info(
                        "claim_embedding_backfill_skipped_embedder_down",
                        candidates=len(candidates),
                        trace_id=trace_id,
                    )
                    return 0

                write = await session.run(
                    "UNWIND $updates AS u\n"
                    "MATCH (cl:Claim {claim_id: u.claim_id})\n"
                    "WHERE cl.embedding IS NULL OR none(x IN cl.embedding WHERE x <> 0.0)\n"
                    "SET cl.embedding = u.embedding\n"
                    "RETURN count(*) AS filled",
                    updates=updates,
                )
                record = await write.single()
                filled = int(record["filled"]) if record else 0
                log.info(
                    "claim_embedding_backfill_completed",
                    candidates=len(candidates),
                    filled=filled,
                    trace_id=trace_id,
                )
                return filled
        except Exception as exc:
            log.warning(
                "claim_embedding_backfill_error",
                error=str(exc),
                exc_info=True,
                trace_id=trace_id,
            )
            return 0

    async def assert_stance(
        self,
        stance: Stance,
        *,
        user_id: UUID | None,
        trace_id: str | None = None,
    ) -> bool:
        """Assert a Stance as a native ``HAS_STANCE`` edge from the asserting user (ADR-0098 D2/D3).

        FRE-674: the edge starts at the Person node of the ``user_id`` (as a Claim does,
        ADR-0107 §2), no longer at the one ``is_owner`` node. With no user the write is
        skipped: a stance of an unknown user would be readable by nobody and by the owner's
        node alike. Writes a native edge to the target World ``:Entity`` —
        the crown-jewel traversal stays inside Core (AC-5). A stance is the most
        temporal class (ADR-0098 D4): a new stance to the same concept unconditionally
        supersedes the prior current edge (its ``valid_to``/``invalid_at`` are set and
        it is retained), so exactly one stance to a concept is ever current.

        The write is a single atomic statement. It is skipped (logged) when the owner
        node or the target ``:Entity`` is absent — a stance is never written dangling.

        Args:
            stance: The stance to assert (target, affect, mastery, provenance).
            user_id: The user who asserted it (the Person node that holds the edge).
            trace_id: Request/consolidation trace id for log correlation (ADR-0074 §I3).

        Returns:
            True if a HAS_STANCE edge was created, False if skipped or on error.
        """
        if not self.connected or not self.driver:
            log.warning("assert_stance_skipped_not_connected", trace_id=trace_id)
            return False
        if user_id is None:
            log.warning("assert_stance_skipped_no_user", trace_id=trace_id)
            return False

        now = datetime.now(timezone.utc)
        # ADR-0074 identity threading: trace_id/session_id ride on the edge.
        # FRE-674 (amends ADR-0107 §3): a stance is anchored on the Person of the asserting
        # user, like a Claim. One owner node held the stances of every user and showed them
        # to every user.
        query = (
            "MATCH (o:Person {user_id: $user_id})\n"
            "MATCH (c:Entity {name: $target})\n"
            "WITH o, c\n"
            "CALL {\n"
            "    WITH o, c\n"
            "    MATCH (o)-[cur:HAS_STANCE]->(c)\n"
            "    WHERE cur.valid_to IS NULL AND cur.invalid_at IS NULL\n"
            "    SET cur.valid_to = $valid_from, cur.invalid_at = $now\n"
            "    RETURN count(*) AS superseded\n"
            "}\n"
            "CREATE (o)-[s:HAS_STANCE {\n"
            "    affect: $affect, mastery: $mastery, review_due: $review_due,\n"
            "    class: 'Stance', valid_from: $valid_from, valid_to: null, invalid_at: null,\n"
            "    trace_id: $trace_id, session_id: $session_id, source_type: $source_type,\n"
            "    asserted_by: $asserted_by,\n"
            "    observed_at: $observed_at, extracted_at: $extracted_at\n"
            "}]->(c)\n"
            "RETURN superseded"
        )
        params: dict[str, Any] = {
            "user_id": str(user_id),
            "target": stance.target,
            "affect": stance.affect,
            "mastery": stance.mastery,
            "review_due": stance.review_due.isoformat() if stance.review_due else None,
            "valid_from": stance.observed_at.isoformat(),
            "now": now.isoformat(),
            "trace_id": stance.trace_id or trace_id,
            "session_id": stance.session_id,
            "source_type": stance.source_type,
            "asserted_by": stance.asserted_by,
            "observed_at": stance.observed_at.isoformat(),
            "extracted_at": stance.extracted_at.isoformat() if stance.extracted_at else None,
        }
        try:
            async with self.driver.session() as session:
                result = await session.run(query, **params)
                record = await result.single()
                if record is None:
                    log.warning(
                        "assert_stance_skipped_no_owner_or_target",
                        target=stance.target,
                        trace_id=trace_id,
                    )
                    return False
                log.info(
                    "stance_asserted",
                    target=stance.target,
                    superseded=record["superseded"],
                    trace_id=trace_id,
                )
                return True
        except Exception as e:
            log.error(
                "assert_stance_failed",
                target=stance.target,
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return False

    async def assert_claim(
        self,
        claim: Claim,
        *,
        user_id: UUID,
        trace_id: str | None = None,
        source_records: Sequence[SourceRecord] = (),
    ) -> str:
        """Assert a durable Claim under the acting User, killing first-write-wins.

        Durable facts are living: a new Claim about the same fact-slot (matched by
        content-embedding similarity, :data:`CLAIM_MATCH_THRESHOLD`) either supersedes
        the current one (correction/evolution — AC-1/AC-2) or is rejected as a weaker/
        stale re-assertion (retained as a non-current audit record — *not* naive
        last-write-wins). Superseded Claims are retained with ``valid_to``/``invalid_at``/
        ``superseded_by`` set; the current Claim is the one with both temporal bounds null.

        Resolves the subject Person by ``user_id`` (ADR-0107 §2), mirroring the
        existing ``PARTICIPATED_IN`` precedent (ADR-0052) — never by name, and never
        the ``is_owner`` sentinel, so every authenticated user's Personal claims
        attach to their own Person node instead of silently collapsing onto the
        owner. Matching/supersession is likewise scoped to that user's own current
        Claims: a claim never matches or supersedes a different user's claim.

        User-resolution and the full write are one atomic statement. Skipped
        (logged) when the target Person node is absent — a Claim is never written
        orphaned, and this method never provisions a Person (that is
        ``get_or_provision_user_person``'s job, run earlier in the request).

        Args:
            claim: The Claim to assert (content, class, confidence, provenance).
            user_id: The acting authenticated user's UUID (ADR-0107 §2).
            trace_id: Request/consolidation trace id for log correlation (ADR-0074 §I3).
            source_records: External artifacts whose retrieved content contains this
                claim's content (ADR-0098 Amendment A · A4), written as append-only
                ``SOURCED_FROM`` edges in this same statement.

        Returns:
            The new Claim's id, or "" if skipped or on error.
        """
        if not self.connected or not self.driver:
            log.warning("assert_claim_skipped_not_connected", trace_id=trace_id)
            return ""

        embedding = await generate_embedding(
            claim.content, trace_id=trace_id, session_id=SYSTEM_SESSION_ID
        )
        now = datetime.now(timezone.utc)
        claim_id = str(uuid4())
        user_id_str = str(user_id)

        try:
            async with self.driver.session() as session:
                # Fetch this user's current Claims (bounded set) for similarity matching.
                current = await session.run(
                    "MATCH (o:Person {user_id: $user_id})-[:HAS_FACT]->(cl:Claim)\n"
                    "WHERE cl.valid_to IS NULL AND cl.invalid_at IS NULL\n"
                    "RETURN cl.claim_id AS claim_id, cl.content AS content,\n"
                    "       cl.confidence AS confidence, cl.observed_at AS observed_at,\n"
                    "       cl.embedding AS embedding, cl.facet AS facet,\n"
                    "       cl.asserted_by AS asserted_by",
                    user_id=user_id_str,
                )
                candidates: list[ClaimRecord] = []
                async for row in current:
                    if row["embedding"] is None or row["claim_id"] is None:
                        continue
                    candidates.append(
                        ClaimRecord(
                            claim_id=row["claim_id"],
                            content=row["content"] or "",
                            confidence=float(row["confidence"] or 0.0),
                            observed_at=_parse_iso(row["observed_at"], fallback=claim.observed_at),
                            embedding=list(row["embedding"]),
                            # Legacy rows predate facet → property reads back None; "" is
                            # neutral in the facet-weighted matcher (FRE-712, Codex #5).
                            facet=row["facet"] or "",
                            # Pre-FRE-1020 rows carry no authorship; "" reads as unknown
                            # and is diagnostics-only (their confidence already ranks them
                            # at the agent tier, so adjudication is unaffected).
                            asserted_by=row["asserted_by"] or "",
                        )
                    )

                # Facet-aware matching (FRE-712): adjudicate against the strongest blocker
                # so a weaker new claim never supersedes past a higher-confidence one, and
                # invalidate ALL matches on supersede so ≤1-current-per-slot self-heals.
                matches = matching_candidates(claim.facet, embedding, candidates)
                blocker = strongest_blocker(matches)
                decision = adjudicate(
                    new_confidence=claim.confidence,
                    new_observed_at=claim.observed_at,
                    candidate=blocker,
                    new_update_kind=claim.update_kind,
                )
                if decision.action is SupersessionAction.REJECT and blocker is not None:
                    # FRE-1020: no REJECT of any kind had ever fired in production (live:
                    # 94 claims, zero non-current-on-arrival rows) — the weaker-claim guard
                    # was unreachable on constant confidence, and no stale claim had
                    # arrived. Emit the adjudication inputs: a REJECT permanently retains
                    # the incoming claim as non-current, so a wrong one must be measurable
                    # rather than silent (an attribution miss on a genuine user correction
                    # is the known residual risk). ``cause`` mirrors adjudicate()'s
                    # evaluation order so it names the branch that actually fired, rather
                    # than re-deriving a condition that may also be true.
                    log.info(
                        "claim_rejected",
                        cause=(
                            "weaker_provenance"
                            if claim.confidence < blocker.confidence
                            else "stale_observation"
                        ),
                        claim_facet=claim.facet,
                        new_confidence=claim.confidence,
                        new_asserted_by=claim.asserted_by,
                        blocker_claim_id=blocker.claim_id,
                        blocker_confidence=blocker.confidence,
                        blocker_asserted_by=blocker.asserted_by,
                        trace_id=trace_id,
                    )
                supersede_ids: list[str] = []
                new_valid_to: str | None = None
                new_invalid_at: str | None = None
                if decision.action is SupersessionAction.SUPERSEDE:
                    supersede_ids = [c.claim_id for c in matches]
                elif decision.action is SupersessionAction.REJECT:
                    # New claim arrives already non-current (retained for audit).
                    new_valid_to = claim.observed_at.isoformat()
                    new_invalid_at = now.isoformat()

                write_lines = [
                    "MATCH (o:Person {user_id: $user_id})\n"
                    "WITH o\n"
                    "CALL {\n"
                    "    WITH o\n"
                    "    UNWIND $supersede_ids AS sid\n"
                    "    MATCH (o)-[:HAS_FACT]->(old:Claim {claim_id: sid})\n"
                    "    SET old.valid_to = $valid_from, old.invalid_at = $now,\n"
                    "        old.superseded_by = $claim_id, old.supersession_reason = $reason\n"
                    "    RETURN count(*) AS invalidated\n"
                    "}\n"
                    "CREATE (o)-[:HAS_FACT]->(cl:Claim {\n"
                    "    claim_id: $claim_id, content: $content, class: $knowledge_class,\n"
                    "    facet: $facet, update_kind: $update_kind,\n"
                    "    confidence: $confidence,\n"
                    "    valid_from: $valid_from, valid_to: $new_valid_to, invalid_at: $new_invalid_at,\n"
                    "    superseded_by: null, supersession_reason: null,\n"
                    "    trace_id: $trace_id, session_id: $session_id, source_type: $source_type,\n"
                    "    asserted_by: $asserted_by,\n"
                    "    observed_at: $observed_at, extracted_at: $extracted_at,\n"
                    # ADR-0098 A5: stamped on the CREATE map, since a Claim node is always
                    # new here (supersession retains the old one rather than mutating it).
                    "    provenance_state: $provenance_state\n"
                    "})\n"
                    "WITH cl, invalidated\n" + self._source_merge_clause("cl")
                ]
                params: dict[str, Any] = {
                    "user_id": user_id_str,
                    "supersede_ids": supersede_ids,
                    "claim_id": claim_id,
                    "content": claim.content,
                    "knowledge_class": claim.knowledge_class,
                    "facet": claim.facet,
                    "update_kind": claim.update_kind,
                    "confidence": claim.confidence,
                    "valid_from": claim.observed_at.isoformat(),
                    "new_valid_to": new_valid_to,
                    "new_invalid_at": new_invalid_at,
                    "now": now.isoformat(),
                    "reason": decision.reason,
                    "trace_id": claim.trace_id or trace_id,
                    "session_id": claim.session_id,
                    "source_type": claim.source_type,
                    "asserted_by": claim.asserted_by,
                    "observed_at": claim.observed_at.isoformat(),
                    "extracted_at": claim.extracted_at.isoformat() if claim.extracted_at else None,
                    "source_records": [record.to_cypher_map() for record in source_records],
                    "provenance_state": "provenanced" if source_records else "none",
                }

                # FRE-768 (mirrors FRE-659): never persist a zero-vector embedding. When
                # the embedder is unreachable ``generate_embedding`` degrades to a zero
                # vector; writing it bakes an unrecallable Claim into vector recall and
                # degrades facet-aware dedup matching. Persist only a real vector — a
                # missing embedding is repaired by the periodic backfill
                # (``backfill_missing_embeddings``) once the embedder returns.
                if any(x != 0.0 for x in embedding):
                    write_lines.append("SET cl.embedding = $embedding\n")
                    params["embedding"] = embedding

                write_lines.append("RETURN cl.claim_id AS claim_id, invalidated")
                write = await session.run("".join(write_lines), **params)
                record = await write.single()
                if record is None:
                    log.warning(
                        "assert_claim_skipped_no_user_person",
                        trace_id=trace_id,
                        user_id=user_id_str,
                    )
                    return ""
                log.info(
                    "claim_asserted",
                    claim_id=claim_id,
                    action=decision.action.value,
                    reason=decision.reason,
                    superseded=record["invalidated"],
                    trace_id=trace_id,
                )
                return claim_id
        except Exception as e:
            log.error(
                "assert_claim_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return ""

    @_blind_to_probe(list)
    async def query_claims(
        self,
        query_text: str,
        *,
        user_id: UUID | None,
        authenticated: bool,
        limit: int = 10,
        trace_id: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Pull-only Claim retrieval for ``search_memory`` (ADR-0126 D4).

        Claims are never injected into assembled context (D4); this is their only read
        surface. Current claims only (``valid_to IS NULL AND invalid_at IS NULL``, D5) —
        the supersession chain is a separate pull (ADR-0126 T4), not this method's job.
        Ranked by content-embedding cosine similarity to ``query_text``, computed in
        Python: 91 claims at today's scale does not justify a dedicated vector index
        (ADR-0126 implementation note; mirrors the existing scan in
        ``memory/supersession.py``).

        Claims carry no ``visibility`` property, so the entity-path visibility filter
        does not apply (ADR-0126 implementation note). Scoping is the owning
        ``:Person.user_id`` on ``HAS_FACT`` (ADR-0107) — an unauthenticated or
        identity-less call returns nothing rather than guessing a person.

        Args:
            query_text: Free-text query to match against claim content.
            user_id: The acting authenticated user's UUID. None returns [].
            authenticated: Whether the request carries a verified identity. False
                returns [] — Claims are personal facts with no visibility gate of
                their own, so scoping requires a verified identity, not just a UUID.
            limit: Maximum claims to return.
            trace_id: Request trace id, for log correlation and embedding cost
                attribution.
            session_id: Session id, for embedding cost attribution.

        Returns:
            Current claims ranked by descending similarity, each a dict with
            ``claim_id``, ``content``, ``confidence``, ``knowledge_class``,
            ``observed_at``, and ``asserted_by`` (FRE-1302 -- "user" or "agent",
            canonicalized by exact match so a legacy claim with no property, or any
            off-vocabulary value, reads back "agent" rather than passing through
            unclassified; mirrors :meth:`query_current_stances`'s FRE-1299
            canonicalization) — keys distinct from the entity/turn rows the tool
            returns today (ADR-0126 AC-4).
        """
        if not self.connected or not self.driver:
            return []
        if user_id is None or not authenticated:
            return []
        if not query_text or not query_text.strip():
            return []

        query_embedding = await generate_embedding(
            query_text, mode="query", trace_id=trace_id, session_id=session_id
        )
        if not any(x != 0.0 for x in query_embedding):
            # Embedder unavailable/degraded: a zero vector scores every current claim
            # identically, which would return an arbitrary slice of the user's personal
            # facts rather than nothing (mirrors the query_memory zero-vector guard).
            return []

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    "MATCH (:Person {user_id: $user_id})-[:HAS_FACT]->(cl:Claim)\n"
                    "WHERE cl.valid_to IS NULL AND cl.invalid_at IS NULL\n"
                    "RETURN cl.claim_id AS claim_id, cl.content AS content,\n"
                    "       cl.confidence AS confidence, cl.class AS knowledge_class,\n"
                    "       cl.observed_at AS observed_at, cl.embedding AS embedding,\n"
                    "       cl.asserted_by AS asserted_by",
                    user_id=str(user_id),
                )
                scored: list[tuple[float, dict[str, Any]]] = []
                async for row in result:
                    embedding = row["embedding"]
                    if embedding is None or row["claim_id"] is None:
                        continue
                    score = cosine_similarity(query_embedding, list(embedding))
                    scored.append(
                        (
                            score,
                            {
                                "claim_id": row["claim_id"],
                                "content": row["content"] or "",
                                "confidence": float(row["confidence"] or 0.0),
                                "knowledge_class": row["knowledge_class"] or "Personal",
                                "observed_at": row["observed_at"],
                                # FRE-1302: exact-match canonicalization -- a legacy claim
                                # with no asserted_by property reads back None here, which
                                # must deny like any other off-vocabulary value, not pass
                                # through unclassified (mirrors query_current_stances).
                                "asserted_by": "user" if row["asserted_by"] == "user" else "agent",
                            },
                        )
                    )
        except Exception as e:
            log.warning("query_claims_failed", error=str(e), trace_id=trace_id)
            return []

        scored.sort(key=lambda pair: pair[0], reverse=True)
        log.info(
            "claims_queried",
            trace_id=trace_id,
            candidate_count=len(scored),
            result_count=min(limit, len(scored)),
        )
        return [item for _, item in scored[:limit]]

    @_blind_to_probe(list)
    async def query_stance_history(
        self,
        target: str,
        *,
        authenticated: bool,
        user_id: UUID | None,
        trace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Full Stance supersession chain for one target, current + superseded (ADR-0126 D5).

        Pull-only: the chain is reachable on demand through ``search_memory``, never pushed
        (D5's pull half). FRE-674 (amends ADR-0107 §3): a Stance belongs to the user who
        asserted it, as a Claim does, so the read starts at the Person of ``user_id``. With no
        user it returns nothing. Also gated on ``authenticated`` (fail closed).

        Stance carries no stored "reason" for a supersession (unlike Claims) — the link between
        entries is structural: both share the same ``(owner)-[:HAS_STANCE]->(target)`` pair,
        ordered by ``valid_from``, with ``is_current`` distinguishing them.

        Args:
            target: The World Entity name the stance chain is about (e.g. "Sorbet").
            authenticated: Whether the request carries a verified identity. False returns [].
            user_id: The caller. ``None`` returns [].
            trace_id: Request trace id for log correlation.

        Returns:
            Every HAS_STANCE edge from the caller to ``target``, oldest first, each a dict with
            ``target``, ``affect``, ``mastery``, ``observed_at``, ``valid_from``, ``valid_to``,
            ``invalid_at``, ``is_current``. Empty list if the owner has no stance toward
            ``target``, or on any guard failure.
        """
        if not self.connected or not self.driver:
            return []
        if not authenticated or user_id is None:
            return []
        if not target or not target.strip():
            return []

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    "MATCH (:Person {user_id: $user_id})-[s:HAS_STANCE]->(:Entity {name: $target})\n"
                    "RETURN s.affect AS affect, s.mastery AS mastery, s.observed_at AS observed_at,\n"
                    "       s.valid_from AS valid_from, s.valid_to AS valid_to,\n"
                    "       s.invalid_at AS invalid_at\n"
                    "ORDER BY s.valid_from ASC",
                    target=target,
                    user_id=str(user_id),
                )
                chain: list[dict[str, Any]] = []
                async for row in result:
                    chain.append(
                        {
                            "target": target,
                            "affect": row["affect"] or "",
                            "mastery": row["mastery"],
                            "observed_at": row["observed_at"],
                            "valid_from": row["valid_from"],
                            "valid_to": row["valid_to"],
                            "invalid_at": row["invalid_at"],
                            "is_current": row["valid_to"] is None,
                        }
                    )
        except Exception as e:
            log.warning(
                "query_stance_history_failed", target=target, error=str(e), trace_id=trace_id
            )
            return []

        log.info(
            "stance_history_queried", target=target, chain_length=len(chain), trace_id=trace_id
        )
        return chain

    @_blind_to_probe(list)
    async def query_current_stances(
        self,
        targets: list[str],
        *,
        authenticated: bool,
        user_id: UUID | None,
        trace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Current-only, batched Stance retrieval, for two independent push surfaces (ADR-0126 D1/D2/D5/D6).

        Two callers, both push surfaces: topic-scoped enrichment (T1 -- once per turn for
        every entity the recall path already selected, in ``request_gateway/context.py``
        and the pre-gateway fallback in ``orchestrator/executor.py``) and the standing
        behavioural profile (T2 -- once per turn for the fixed, owner-curated target set in
        ``request_gateway/context.CURATED_BEHAVIOURAL_STANCE_TARGETS``, unrelated to
        recall). The query itself does not distinguish them -- it is a pure batched lookup
        by target name either way. Current stances only (``valid_to IS NULL AND
        invalid_at IS NULL``, D5) -- a superseded original is never returned here; the chain is
        :meth:`query_stance_history`'s job (pull-only, ADR-0126 T4). No emptiness filtering:
        D6 requires filtering to happen at render, not fetch, so an empty-affect row (e.g.
        ``Barrage républicain``) is returned like any other and the renderer is what proves it
        never reaches the model.

        FRE-674 (amends ADR-0107 §3): a Stance belongs to the user who asserted it, as a Claim
        does. The read starts at the Person of ``user_id``; with no user it returns nothing.

        Authorship filter (FRE-1752): a stance labeled ``asserted_by = 'agent'`` is not
        returned, because only the assistant said it. The edge stays in the graph. A stance
        with no label is returned and reads back as ``"agent"``, because the store cannot show
        who said it.

        Args:
            targets: Entity names to look up -- either entity names already selected by
                the recall path this turn (T1), or the fixed curated set (T2). Empty
                returns [] without a query.
            authenticated: Whether the request carries a verified identity. False returns [].
            user_id: The caller. ``None`` returns [].
            trace_id: Request trace id for log correlation.

        Returns:
            One dict per target with a current stance, each with ``target``, ``affect``,
            ``mastery``, ``asserted_by`` (FRE-1299 -- "user" or "agent", canonicalized by
            exact match so a legacy edge with no property reads back "agent" rather than
            passing through unclassified; after FRE-1752 it is the only way "agent"
            appears). Targets with no
            current stance are simply absent -- never a placeholder row. Order is not
            guaranteed to match ``targets``' order (callers that need order-preservation
            must re-key by ``target`` themselves).
        """
        if not self.connected or not self.driver:
            return []
        if not authenticated or user_id is None:
            return []
        if not targets:
            return []

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    "UNWIND $targets AS target\n"
                    "MATCH (:Person {user_id: $user_id})-[s:HAS_STANCE]->(:Entity {name: target})\n"
                    "WHERE s.valid_to IS NULL AND s.invalid_at IS NULL\n"
                    # FRE-1752: a stance that only the assistant asserted must not reach
                    # memory as a stance of the owner. Keep "user" edges. Also keep edges with
                    # no label: they predate FRE-1299 and the store cannot show who said them,
                    # so dropping them would silently remove the owner's older stances. Cypher
                    # needs the explicit IS NULL, because NULL = 'user' is null, not false.
                    # Any other value is dropped, like the off-vocabulary rule of FRE-1299.
                    "  AND (s.asserted_by IS NULL OR s.asserted_by = 'user')\n"
                    "RETURN target, s.affect AS affect, s.mastery AS mastery,\n"
                    "       s.asserted_by AS asserted_by",
                    targets=targets,
                    user_id=str(user_id),
                )
                stances: list[dict[str, Any]] = []
                async for row in result:
                    stances.append(
                        {
                            "target": row["target"],
                            "affect": row["affect"] or "",
                            "mastery": row["mastery"],
                            # FRE-1299: exact-match canonicalization -- a legacy edge with
                            # no asserted_by property reads back None here, which must
                            # deny like any other off-vocabulary value, not pass through.
                            "asserted_by": "user" if row["asserted_by"] == "user" else "agent",
                        }
                    )
        except Exception as e:
            log.warning("query_current_stances_failed", error=str(e), trace_id=trace_id)
            return []

        log.info(
            "current_stances_queried",
            trace_id=trace_id,
            target_count=len(targets),
            result_count=len(stances),
        )
        return stances

    @_blind_to_probe(list)
    async def query_claims_history(
        self,
        query_text: str,
        *,
        user_id: UUID | None,
        authenticated: bool,
        trace_id: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Full Claim supersession chain for the best-matching fact-slot (ADR-0126 D5).

        Pull-only, on demand: ranks every claim (current AND superseded) by similarity to
        ``query_text``, walks forward from the best match to its chain's current head (so a
        query that best matches a superseded ancestor still surfaces the whole chain), then
        walks backward collecting every ancestor transitively. The backward walk is fan-in
        aware: ``assert_claim``'s facet-aware matching can supersede several current claims in
        one write, all pointing at the same new ``superseded_by`` — a single-valued predecessor
        map would silently drop all but one. Never pushed. Same identity gating as
        :meth:`query_claims` — Claims are per-user personal facts (ADR-0107 §2), unlike Stance.

        Args:
            query_text: Free-text query to match against any claim in the chain.
            user_id: The acting authenticated user's UUID. None returns [].
            authenticated: Whether the request carries a verified identity. False returns [].
            trace_id: Request trace id for log correlation and embedding cost attribution.
            session_id: Session id for embedding cost attribution.

        Returns:
            The full chain for the best-matching fact-slot, oldest first, each a dict with
            ``claim_id``, ``content``, ``confidence``, ``observed_at``, ``valid_to``,
            ``invalid_at``, ``superseded_by``, ``supersession_reason``, ``is_current``, and
            ``asserted_by`` (FRE-1302 -- canonicalized the same way as :meth:`query_claims`).
            Empty list if nothing matches, or on any guard failure.
        """
        if not self.connected or not self.driver:
            return []
        if user_id is None or not authenticated:
            return []
        if not query_text or not query_text.strip():
            return []

        query_embedding = await generate_embedding(
            query_text, mode="query", trace_id=trace_id, session_id=session_id
        )
        if not any(x != 0.0 for x in query_embedding):
            return []

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(
                    "MATCH (:Person {user_id: $user_id})-[:HAS_FACT]->(cl:Claim)\n"
                    "RETURN cl.claim_id AS claim_id, cl.content AS content,\n"
                    "       cl.confidence AS confidence, cl.observed_at AS observed_at,\n"
                    "       cl.valid_to AS valid_to, cl.invalid_at AS invalid_at,\n"
                    "       cl.superseded_by AS superseded_by,\n"
                    "       cl.supersession_reason AS supersession_reason,\n"
                    "       cl.embedding AS embedding, cl.asserted_by AS asserted_by",
                    user_id=str(user_id),
                )
                rows: dict[str, dict[str, Any]] = {}
                # Rank ALL claims (current + superseded), not just current — the query may
                # best-match a superseded ancestor whose current descendant has drifted
                # semantically; scoring only current rows would miss that chain entirely.
                candidates: list[tuple[float, str]] = []
                async for row in result:
                    claim_id = row["claim_id"]
                    if claim_id is None or row["embedding"] is None:
                        continue
                    rows[claim_id] = dict(row)
                    score = cosine_similarity(query_embedding, list(row["embedding"]))
                    candidates.append((score, claim_id))
        except Exception as e:
            log.warning("query_claims_history_failed", error=str(e), trace_id=trace_id)
            return []

        if not candidates:
            return []
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        _, best_match_id = candidates[0]

        # Walk FORWARD to the chain's current head, whichever generation matched best. Guards
        # against a dangling superseded_by pointer (a concurrent write mid-query naming a row
        # not in this fetch) by requiring the next id to actually be a known row before
        # following it, rather than dereferencing it and raising KeyError.
        head_id = best_match_id
        seen_forward: set[str] = set()
        while head_id not in seen_forward:
            seen_forward.add(head_id)
            next_id = rows[head_id].get("superseded_by")
            if not next_id or next_id not in rows:
                break
            head_id = next_id

        # Fan-in aware: assert_claim can supersede MULTIPLE current claims in one write (all
        # stamped with the SAME new superseded_by), so a claim can have more than one
        # predecessor. Collect every ancestor transitively via BFS rather than assuming a
        # single linear predecessor per step.
        predecessors_of: dict[str, list[str]] = {}
        for cid, r in rows.items():
            sup_by = r.get("superseded_by")
            if sup_by:
                predecessors_of.setdefault(sup_by, []).append(cid)

        chain_ids: list[str] = []
        seen: set[str] = set()
        frontier = [head_id]
        while frontier:
            next_frontier: list[str] = []
            for cid in frontier:
                if cid in seen:
                    continue
                seen.add(cid)
                chain_ids.append(cid)
                next_frontier.extend(predecessors_of.get(cid, []))
            frontier = next_frontier

        chain = [
            {
                "claim_id": cid,
                "content": rows[cid]["content"] or "",
                "confidence": float(rows[cid]["confidence"] or 0.0),
                "observed_at": rows[cid]["observed_at"],
                "valid_to": rows[cid]["valid_to"],
                "invalid_at": rows[cid]["invalid_at"],
                "superseded_by": rows[cid]["superseded_by"],
                "supersession_reason": rows[cid]["supersession_reason"],
                "is_current": rows[cid]["valid_to"] is None,
                # FRE-1302: same exact-match canonicalization as query_claims.
                "asserted_by": "user" if rows[cid]["asserted_by"] == "user" else "agent",
            }
            for cid in chain_ids
        ]
        chain.sort(key=lambda c: c["observed_at"])  # oldest first; a DAG has no single linear order
        log.info(
            "claims_history_queried",
            head_claim_id=head_id,
            chain_length=len(chain),
            trace_id=trace_id,
        )
        return chain

    async def ensure_vector_index(self) -> bool:
        """Create Neo4j vector index on Entity.embedding, recreating if dimensions changed.

        Drops and recreates the index when the configured embedding dimensions differ
        from what is already indexed (e.g. after switching from 768-dim to 1024-dim
        embeddings). Requires Neo4j 5.11+.

        Returns:
            True if index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False

        try:
            current_settings = get_settings()
            target_dims = current_settings.embedding_dimensions

            async with self.driver.session() as session:
                # Check existing index dimensions
                result = await session.run(
                    """
                    SHOW VECTOR INDEXES
                    YIELD name, options
                    WHERE name = 'entity_embedding'
                    RETURN options
                    """,
                )
                rows = await result.data()
                if rows:
                    existing_dims = (
                        rows[0].get("options", {}).get("indexConfig", {}).get("vector.dimensions")
                    )
                    if existing_dims is not None and int(existing_dims) != target_dims:
                        log.warning(
                            "vector_index_dimension_mismatch",
                            existing_dims=existing_dims,
                            target_dims=target_dims,
                            action="drop_and_recreate",
                        )
                        await session.run("DROP INDEX entity_embedding IF EXISTS")

                await session.run(
                    """
                    CREATE VECTOR INDEX entity_embedding IF NOT EXISTS
                    FOR (e:Entity)
                    ON (e.embedding)
                    OPTIONS {
                        indexConfig: {
                            `vector.dimensions`: $dimensions,
                            `vector.similarity_function`: 'cosine'
                        }
                    }
                    """,
                    dimensions=target_dims,
                )
                log.info(
                    "vector_index_ensured",
                    index_name="entity_embedding",
                    dimensions=target_dims,
                )
                return True
        except Exception as e:
            log.error("vector_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_fulltext_index(self) -> bool:
        """Create the Turn/Entity full-text index (ADR-0104 / FRE-723 lexical arm).

        Idempotent (IF NOT EXISTS). Mirrors ensure_vector_index()'s pattern.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    """
                    CREATE FULLTEXT INDEX turn_entity_fulltext IF NOT EXISTS
                    FOR (n:Turn|Entity)
                    ON EACH [n.user_message, n.name]
                    """
                )
            log.info("fulltext_index_ensured", index_name="turn_entity_fulltext")
            return True
        except Exception as e:
            log.error("fulltext_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_message_fulltext_index(self) -> bool:
        """Create the full-text index over the original messages of a turn (FRE-2001).

        The index covers ``Turn.user_message`` and ``Turn.assistant_response`` and nothing else.
        It folds accents (``standard-folding``), so that "Küche" and "kuche" find each other.
        Idempotent (``IF NOT EXISTS``). ``IF NOT EXISTS`` never changes the analyzer of an index
        that exists: another analyzer needs another index name.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    f"""
                    CREATE FULLTEXT INDEX {MESSAGE_FULLTEXT_INDEX} IF NOT EXISTS
                    FOR (n:Turn)
                    ON EACH [n.user_message, n.assistant_response]
                    OPTIONS {{indexConfig: {{`fulltext.analyzer`: 'standard-folding'}}}}
                    """
                )
            log.info("fulltext_index_ensured", index_name=MESSAGE_FULLTEXT_INDEX)
            return True
        except Exception as e:
            log.error("fulltext_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_fact_indexes(self) -> bool:
        """Create the unique id and the full-text index of the ``:Fact`` nodes (FRE-2002).

        The full-text index covers ``Fact.content`` and nothing else, and folds accents
        (``standard-folding``), like the index of the original messages. Idempotent
        (``IF NOT EXISTS``): another analyzer needs another index name.

        Returns:
            True if both exist or were created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE CONSTRAINT fact_id_unique IF NOT EXISTS "
                    "FOR (f:Fact) REQUIRE f.fact_id IS UNIQUE"
                )
                await session.run(
                    f"""
                    CREATE FULLTEXT INDEX {FACT_FULLTEXT_INDEX} IF NOT EXISTS
                    FOR (n:Fact)
                    ON EACH [n.content]
                    OPTIONS {{indexConfig: {{`fulltext.analyzer`: 'standard-folding'}}}}
                    """
                )
            log.info("fulltext_index_ensured", index_name=FACT_FULLTEXT_INDEX)
            return True
        except Exception as e:
            log.error("fact_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_entity_class_index(self) -> bool:
        """Create the Entity.class index (ADR-0115 D2 persistence seam).

        Idempotent (IF NOT EXISTS). Mirrors ensure_fulltext_index()'s pattern.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE INDEX entity_class_index IF NOT EXISTS FOR (e:Entity) ON (e.class)"
                )
            log.info("entity_class_index_ensured", index_name="entity_class_index")
            return True
        except Exception as e:
            log.error("entity_class_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_turn_user_id_index(self) -> bool:
        """Create the Turn.user_id index (FRE-1119 recall_personal_history reachability).

        Idempotent (IF NOT EXISTS). Mirrors ensure_entity_class_index()'s pattern.
        Without it, a property-authoritative MATCH (t:Turn {user_id: ...}) forces a
        full label scan — profiled live at 31,019 DB hits vs. 75 for the equivalent
        indexed Person-anchored edge traversal.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE RANGE INDEX turn_user_id_index IF NOT EXISTS FOR (t:Turn) ON (t.user_id)"
                )
            log.info("turn_user_id_index_ensured", index_name="turn_user_id_index")
            return True
        except Exception as e:
            log.error("turn_user_id_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_source_id_constraint(self) -> bool:
        """Create the Source.source_id uniqueness constraint (ADR-0098 A4b / FRE-1346).

        A constraint rather than an index, because ``MERGE`` alone does not guarantee
        uniqueness under concurrency — it guarantees existence. Two consolidation passes
        merging the same ``(referent, content_hash)`` at once could otherwise mint two
        identity nodes for one artifact, which would break A4b's provenance-version
        identity and silently inflate corroboration counts: the same page twice, wearing
        two ids, reading as two distinct sources. Idempotent (IF NOT EXISTS); mirrors
        ``person_user_id_unique``.

        Returns:
            True if the constraint exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE CONSTRAINT source_id_unique IF NOT EXISTS "
                    "FOR (s:Source) REQUIRE s.source_id IS UNIQUE"
                )
            log.info("source_id_constraint_ensured", constraint_name="source_id_unique")
            return True
        except Exception as e:
            log.error("source_id_constraint_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_session_id_index(self) -> bool:
        """Create the Session.session_id index (ADR-0124 Phase 1 read path).

        Idempotent (IF NOT EXISTS). Mirrors ensure_entity_class_index()'s pattern.
        Every session_id-keyed Cypher query (write_session_digest, create_session,
        and this phase's batched digest read) already relies on this lookup; it is
        made user-facing and unconditional by the session-browser read, which is
        why it is added now rather than left as a background label scan.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE INDEX session_id_index IF NOT EXISTS FOR (s:Session) ON (s.session_id)"
                )
            log.info("session_id_index_ensured", index_name="session_id_index")
            return True
        except Exception as e:
            log.error("session_id_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_turn_session_id_index(self) -> bool:
        """Create the Turn.session_id index (FRE-992).

        Idempotent (IF NOT EXISTS). The digest sweep counts a session's ``Turn`` nodes
        to decide whether its captures were read whole, and several existing queries
        (``link_session_turns``, the dominant-entity refresh) already match ``Turn`` by
        ``session_id``. Without this index each of those is a label scan over every
        turn in the graph.

        Returns:
            True if the index exists or was created successfully.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE INDEX turn_session_id_index IF NOT EXISTS "
                    "FOR (t:Turn) ON (t.session_id)"
                )
            log.info("turn_session_id_index_ensured", index_name="turn_session_id_index")
            return True
        except Exception as e:
            log.error("turn_session_id_index_creation_failed", error=str(e), exc_info=True)
            return False

    async def ensure_location_indexes(self) -> bool:
        """Create the two ``:Location`` indexes that FRE-1884 needs. Idempotent and additive.

        - ``location_point_index``: a point index on ``Location.point``. ADR-0035 P2 asks
          for it, and the proximity ranking of the next stage uses it.
        - ``location_lat_lon_index``: a range index on ``(latitude, longitude)``. The
          ``OCCURRED_AT`` write matches a node on these two properties on every turn that has
          a place. Without the index that match scans every ``:Location`` node.

        Both are ``IF NOT EXISTS`` and run on a label with a few hundred nodes (the positions
        of the owner), so the build is short and takes no lock on the rest of the graph.
        No existing node is changed.

        Returns:
            True if both indexes exist or were created.
        """
        if not self.connected or not self.driver:
            return False
        try:
            async with self.driver.session() as session:
                await session.run(
                    "CREATE POINT INDEX location_point_index IF NOT EXISTS "
                    "FOR (l:Location) ON (l.point)"
                )
                await session.run(
                    "CREATE INDEX location_lat_lon_index IF NOT EXISTS "
                    "FOR (l:Location) ON (l.latitude, l.longitude)"
                )
            log.info("location_indexes_ensured")
            return True
        except Exception as e:
            log.error("location_indexes_creation_failed", error=str(e), exc_info=True)
            return False

    async def bootstrap_owner_identity(
        self,
        agent_id: str,
        user_id: UUID,
        email: str,
        name: str,
    ) -> bool:
        """Create or update the owner :Person and :Agent nodes in Neo4j.

        Idempotent — safe to call on every startup. Anchors identity by
        ``user_id`` only (never by name) to prevent collision with
        same-named third-party entities extracted from conversations.

        Args:
            agent_id: Stable deployment identifier (e.g. "seshat-local").
            user_id: Owner's UUID from the Postgres users table.
            email: Owner's email (sourced from AGENT_OWNER_EMAIL).
            name: Owner's display name (sourced from AGENT_OWNER_NAME).

        Returns:
            True on success, False on failure.
        """
        if not self.connected or not self.driver:
            log.warning("owner_bootstrap_skipped", reason="neo4j_not_connected")
            return False
        if not name:
            log.info("owner_bootstrap_skipped", reason="owner_name_empty")
            return False

        user_id_str = str(user_id)
        try:
            async with self.driver.session() as session:
                # Ensure uniqueness constraint exists (idempotent).
                await session.run(
                    "CREATE CONSTRAINT person_user_id_unique IF NOT EXISTS "
                    "FOR (p:Person) REQUIRE p.user_id IS UNIQUE"
                )
                # Bootstrap :Agent and owner :Person, anchored on user_id.
                # FRE-632 (ADR-0052 amendment 2026-07-13): the owner node also carries the
                # :Entity label so it *occupies* the `MERGE (:Entity {name})` slot that
                # extraction writes to (service.py create_entity / DISCUSSES). This makes the
                # owner's named self-references resolve onto the owner node instead of forking a
                # separate name-keyed :Entity — structurally, on fresh graphs, re-asserted every
                # startup. The identity anchor stays user_id (never adopted by name); this is the
                # one, narrow, configured-owner-name exception to "anchor by user_id, never by
                # name" (dedup still excludes user_id nodes, so third-party entities can't collide
                # via similarity — only the owner's own exact name resolves here).
                await session.run(
                    """
                    MERGE (agent:Agent {id: $agent_id})
                    MERGE (person:Person {user_id: $user_id})
                      ON CREATE SET person:Entity,
                                    person.visibility = 'private:' + $user_id,
                                    person.is_owner   = true,
                                    person.name       = $name,
                                    person.email      = $email,
                                    person.created_at = datetime(),
                                    person.source     = "config_bootstrap"
                      ON MATCH  SET person:Entity,
                                    // FRE-674: the node is an :Entity, so it needs a mark.
                                    // It is the owner's own node: private to the owner.
                                    person.visibility = 'private:' + $user_id,
                                    person.is_owner   = true,
                                    person.email      = coalesce(person.email, $email),
                                    person.name       = coalesce(person.name,  $name)
                    MERGE (agent)-[:OPERATED_BY]->(person)
                    """,
                    agent_id=agent_id,
                    user_id=user_id_str,
                    name=name,
                    email=email,
                )
            log.info("owner_bootstrap_ran", agent_id=agent_id)
            return True
        except Exception as e:
            log.error("owner_bootstrap_failed", error=str(e), exc_info=True)
            return False

    @_blind_to_probe(dict)
    async def get_or_provision_user_person(
        self,
        user_id: UUID,
        email: str,
        display_name: str | None,
        trace_id: str | None = None,
    ) -> dict[str, str]:
        """Ensure a :Person node exists for an authenticated user and return its facts.

        Creates the node on first call (lazy provisioning); subsequent calls
        return existing properties without overwriting them — enrichment from
        entity extraction survives intact. Anchored by ``user_id`` (never by name).

        Args:
            user_id: Authenticated user's UUID from the Postgres users table.
            email: User's CF Access email.
            display_name: User's display_name from the users table (nullable);
                falls back to the local-part of their email.
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).

        Returns:
            Dict of known facts (name, location, pronouns, role, languages)
            for the whitelist fields. Missing fields are absent from the dict.
        """
        if not self.connected or not self.driver:
            return {}

        user_id_str = str(user_id)
        email_localpart = email.split("@")[0] if "@" in email else email
        resolved_name = display_name or email_localpart

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MERGE (p:Person {user_id: $user_id})
                      ON CREATE SET p.email      = $email,
                                    p.name       = $name,
                                    p.created_at = datetime(),
                                    p.source     = "auto_provision"
                      ON MATCH  SET p.email      = coalesce(p.email, $email)
                    RETURN p { .name, .location, .pronouns, .role, .languages } AS facts
                    """,
                    user_id=user_id_str,
                    email=email,
                    name=resolved_name,
                )
                record = await result.single()
                if record is None:
                    return {}
                raw: dict[str, Any] = record["facts"] or {}
                return {k: v for k, v in raw.items() if v is not None}
        except Exception as e:
            log.warning(
                "user_person_provision_failed",
                error=str(e),
                trace_id=trace_id,
                user_id=user_id_str,
            )
            return {}

    async def update_person_name_if_default(
        self,
        user_id: UUID,
        current_default: str,
        new_name: str,
        trace_id: str | None = None,
    ) -> bool:
        """Overwrite :Person.name only when it still equals the default email local-part.

        Coalesce rule mirrors the Postgres upsert: if entity extraction has already
        enriched the name (i.e. it differs from the local-part), leave it untouched.

        Args:
            user_id: User's UUID (anchors the :Person node).
            current_default: The email local-part that signals "never enriched".
            new_name: The configured display name to write.
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).

        Returns:
            True when the name was updated, False otherwise (node missing, already
            enriched, or Neo4j unavailable).
        """
        if not self.connected or not self.driver:
            return False

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MATCH (p:Person {user_id: $user_id})
                    WHERE p.name = $current_default OR p.name IS NULL
                    SET p.name = $new_name
                    RETURN count(p) AS updated
                    """,
                    user_id=str(user_id),
                    current_default=current_default,
                    new_name=new_name,
                )
                record = await result.single()
                return bool(record and record["updated"] > 0)
        except Exception as e:
            log.warning(
                "person_name_update_failed",
                user_id=str(user_id),
                error=str(e),
                trace_id=trace_id,
            )
            return False

    async def get_person_location_consent(self, user_id: str, trace_id: str) -> bool:
        """Return whether a person has opted into location features.

        Args:
            user_id: User UUID string anchored on the :Person node.
            trace_id: Request trace identifier for log correlation.

        Returns:
            True when location consent is enabled; False when disabled, absent,
            or Neo4j is unavailable.
        """
        if not self.connected or not self.driver:
            log.warning(
                "person_location_consent_unavailable",
                trace_id=trace_id,
                user_id=user_id,
                reason="neo4j_not_connected",
            )
            return False

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MATCH (p:Person {user_id: $user_id})
                    RETURN coalesce(p.location_consent_enabled, false) AS enabled
                    """,
                    user_id=user_id,
                )
                record = await result.single()
                enabled = bool(record and record["enabled"])
                log.info(
                    "person_location_consent_read",
                    trace_id=trace_id,
                    user_id=user_id,
                    enabled=enabled,
                )
                return enabled
        except Exception as e:
            log.warning(
                "person_location_consent_read_failed",
                trace_id=trace_id,
                user_id=user_id,
                error=str(e),
            )
            return False

    async def set_person_location_consent(
        self,
        user_id: str,
        enabled: bool,
        trace_id: str,
    ) -> None:
        """Set a person's location consent preference.

        Args:
            user_id: User UUID string anchored on the :Person node.
            enabled: Whether the user consents to location features.
            trace_id: Request trace identifier for log correlation.
        """
        if not self.connected or not self.driver:
            log.warning(
                "person_location_consent_set_unavailable",
                trace_id=trace_id,
                user_id=user_id,
                reason="neo4j_not_connected",
            )
            return

        try:
            async with self.driver.session() as session:
                # MERGE (not MATCH) on user_id: a user may toggle consent before
                # their first chat turn has bootstrapped the :Person. This mirrors
                # ensure_person_for_user's own `MERGE (p:Person {user_id})` anchor,
                # so any skeletal node created here is reconciled (name, is_owner)
                # on the next authenticated turn rather than left orphaned.
                await session.run(
                    """
                    MERGE (p:Person {user_id: $user_id})
                    SET p.location_consent_enabled = $enabled
                    """,
                    user_id=user_id,
                    enabled=enabled,
                )
            log.info(
                "person_location_consent_set",
                trace_id=trace_id,
                user_id=user_id,
                enabled=enabled,
            )
        except Exception as e:
            log.warning(
                "person_location_consent_set_failed",
                trace_id=trace_id,
                user_id=user_id,
                error=str(e),
            )

    async def update_person_location(
        self,
        user_id: str,
        latitude: float,
        longitude: float,
        timezone: str | None,
        source: str,
        trace_id: str,
        place: Place | None = None,
    ) -> None:
        """Update a person's current client-provided location.

        Args:
            user_id: User UUID string anchored on the :Person node.
            latitude: Latitude to store on the :Location node.
            longitude: Longitude to store on the :Location node.
            timezone: Browser-provided IANA timezone string.
            source: Location source label.
            trace_id: Request trace identifier for log correlation.
            place: The town for the position, resolved once by the caller (FRE-1813). It is
                saved on the node as ``city``, ``country``, ``place_source`` and
                ``place_distance_km``. ``None`` leaves any name on the node as it is.
        """
        if is_probe_turn():
            # FRE-1886: a probe turn writes no position and no VISITED edge.
            log.info("person_location_update_skipped_probe_turn", trace_id=trace_id)
            return
        if not self.connected or not self.driver:
            log.warning(
                "person_location_update_unavailable",
                trace_id=trace_id,
                user_id=user_id,
                source=source,
                reason="neo4j_not_connected",
            )
            return

        try:
            async with self.driver.session() as session:
                await session.run(
                    """
                    MATCH (p:Person {user_id: $user_id})
                    MERGE (l:Location {latitude: $latitude, longitude: $longitude})
                      ON CREATE SET l.point = point({latitude: $latitude, longitude: $longitude}),
                                    l.timezone = $timezone,
                                    l.source = $source,
                                    l.resolved_at = datetime()
                      ON MATCH SET l.timezone = $timezone,
                                   l.resolved_at = datetime()
                    SET l += $place_props
                    WITH p, l
                    OPTIONAL MATCH (p)-[old:CURRENTLY_AT]->(:Location)
                    DELETE old
                    MERGE (p)-[c:CURRENTLY_AT]->(l)
                    SET c.since = datetime(), c.trace_id = $trace_id
                    MERGE (p)-[v:VISITED]->(l)
                      ON CREATE SET v.at = datetime(), v.trace_id = $trace_id
                    """,
                    user_id=user_id,
                    latitude=latitude,
                    longitude=longitude,
                    timezone=timezone,
                    source=source,
                    trace_id=trace_id,
                    place_props=_place_props(place),
                )
            log.info(
                "person_location_updated",
                trace_id=trace_id,
                user_id=user_id,
                source=source,
                timezone_set=timezone is not None,
                place_source=place.source if place else None,
            )
        except Exception as e:
            log.warning(
                "person_location_update_failed",
                trace_id=trace_id,
                user_id=user_id,
                source=source,
                error=str(e),
            )

    async def _write_turn_place(
        self,
        session: Any,
        *,
        turn_id: str,
        timestamp: datetime,
        place: TurnPlaceRecord,
        trace_id: str | None,
    ) -> None:
        """Write the place of one Turn (FRE-1884, ADR-0035 P2).

        The Turn gets ``place_status`` and, when the turn carried a zone, ``timezone`` and
        ``local_time``. A known place with coordinates also gets ``OCCURRED_AT`` to the
        ``:Location`` node at those coordinates. An unknown place gets no edge. The place
        is the one that the capture stored. Nothing here reads the current position.

        The node is matched on its coordinates, as ``update_person_location`` does. The
        coordinates are the ones of the node that ingress wrote or reused, so a turn within
        one km of the stored position shares the stored node. A node that is missing (the
        position write failed) is created with its point and town.

        Args:
            session: Open Neo4j session.
            turn_id: The Turn to update. The Turn is written before this call.
            timestamp: The time of the turn, for the edge.
            place: The stored place of the turn.
            trace_id: Request trace identifier for log correlation.
        """
        await session.run(
            """
            MATCH (t:Turn {turn_id: $turn_id})
            SET t.place_status = $place_status,
                t.timezone = $timezone,
                t.local_time = $local_time
            """,
            turn_id=turn_id,
            place_status=place.place_status,
            timezone=place.timezone,
            local_time=place.local_time,
        )
        if place.place_status != "known" or place.latitude is None or place.longitude is None:
            log.info(
                "turn_place_written",
                trace_id=trace_id,
                turn_id=turn_id,
                edge=False,
                **place.log_fields(),
            )
            return
        await session.run(
            """
            MATCH (t:Turn {turn_id: $turn_id})
            MERGE (l:Location {latitude: $latitude, longitude: $longitude})
              ON CREATE SET l.point = point({latitude: $latitude, longitude: $longitude}),
                            l.source = 'turn',
                            l.resolved_at = datetime()
            SET l.city = coalesce(l.city, $town),
                l.country = coalesce(l.country, $country),
                l.point = coalesce(l.point, point({latitude: $latitude, longitude: $longitude}))
            MERGE (t)-[r:OCCURRED_AT]->(l)
              ON CREATE SET r.created_at = $timestamp
            """,
            turn_id=turn_id,
            latitude=place.latitude,
            longitude=place.longitude,
            town=place.town,
            country=place.country,
            timestamp=timestamp.isoformat(),
        )
        log.info(
            "turn_place_written",
            trace_id=trace_id,
            turn_id=turn_id,
            edge=True,
            **place.log_fields(),
        )

    async def get_person_location(self, user_id: str, trace_id: str) -> dict[str, object] | None:
        """Return a person's current client-provided location.

        Args:
            user_id: User UUID string anchored on the :Person node.
            trace_id: Request trace identifier for log correlation.

        Returns:
            Location properties of the node at the CURRENTLY_AT edge (position, timezone,
            source, the stored town and its source and distance, and ``resolved_at`` as ISO
            text), or None.
        """
        if not self.connected or not self.driver:
            log.warning(
                "person_location_read_unavailable",
                trace_id=trace_id,
                user_id=user_id,
                reason="neo4j_not_connected",
            )
            return None

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MATCH (:Person {user_id: $user_id})-[:CURRENTLY_AT]->(l:Location)
                    RETURN l.latitude AS latitude,
                           l.longitude AS longitude,
                           l.timezone AS timezone,
                           l.source AS source,
                           l.city AS city,
                           l.country AS country,
                           l.place_source AS place_source,
                           l.place_distance_km AS place_distance_km,
                           toString(l.resolved_at) AS resolved_at
                    """,
                    user_id=user_id,
                )
                record = await result.single()
                if record is None:
                    log.info("person_location_not_found", trace_id=trace_id, user_id=user_id)
                    return None
                source = record["source"]
                timezone_value = record["timezone"]
                log.info(
                    "person_location_read",
                    trace_id=trace_id,
                    user_id=user_id,
                    source=source,
                    timezone_set=timezone_value is not None,
                )
                return {
                    "latitude": record["latitude"],
                    "longitude": record["longitude"],
                    "timezone": timezone_value,
                    "source": source,
                    "city": record["city"],
                    "country": record["country"],
                    "place_source": record["place_source"],
                    "place_distance_km": record["place_distance_km"],
                    "resolved_at": record["resolved_at"],
                }
        except Exception as e:
            log.warning(
                "person_location_read_failed",
                trace_id=trace_id,
                user_id=user_id,
                error=str(e),
            )
            return None

    async def create_relationship(
        self,
        relationship: Relationship,
        visibility: str | None = None,
        trace_id: str | None = None,
        source_records: Sequence[SourceRecord] = (),
    ) -> str | None:
        """Create a relationship between nodes.

        Args:
            relationship: Relationship to create
            visibility: Visibility scope for the relationship (FRE-229). Stored as a
                property on the relationship edge. The mark of every conversation that
                states the relationship is added to ``marks`` (FRE-674), so a user reads a
                relationship that their own turn stated (``_build_relationship_read_filter``).
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).
            source_records: External artifacts whose retrieved content contains this
                edge's verbalization (ADR-0098 Amendment A · A4b). Carried as a
                de-duplicated ``source_ids`` **list property**, not an edge: a Neo4j
                relationship cannot be the endpoint of another relationship, which is why
                A4b specifies a different physical model here than for nodes. The
                ``:Source`` nodes are minted in this same statement so every stored id
                resolves to exactly one of them rather than dangling.

        Returns:
            Neo4j ``elementId(rel)`` on success, or ``None`` on failure.
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id)
            return None

        # Canonical-cased before it ever reaches Cypher (FRE-1216): this is the
        # only write path that creates a relationship with a dynamic type
        # label, so a casing variant introduced here (e.g. LLM extraction
        # drift) would create a distinct relationship type that every
        # canonical-cased traversal silently misses — the live `USEs` vs
        # `USES` defect.
        relationship_type = relationship.relationship_type.upper()

        try:
            async with self.driver.session() as session:
                # Use APOC to create a relationship with a dynamic type label.
                # Standard Cypher cannot parameterize relationship type labels;
                # apoc.merge.relationship handles this cleanly.
                # Access tracking properties (FRE-161: KG Freshness) are initialized on creation.
                result = await session.run(
                    # ADR-0098 A4b (FRE-1346): the `:Source` nodes are minted in this same
                    # statement, so the ids the edge carries always resolve. Minted AFTER
                    # the endpoint MATCHes deliberately — placed before them, an
                    # unresolvable endpoint still ran the subquery and left an orphan
                    # `:Source` behind that nothing referenced. No rows, no mint. The two
                    # SET clauses are likewise ordered: the second reads the value the
                    # first wrote, and because the list is append-only (`toSet` of the
                    # union) `provenance_state` can only ever move `none -> provenanced`.
                    """
                    MATCH (source)
                    WHERE source.entity_id = $source_id OR source.name = $source_id
                       OR (source:Turn AND source.turn_id = $source_id)
                    MATCH (target)
                    WHERE target.entity_id = $target_id OR target.name = $target_id
                    """
                    + self._source_merge_clause(None)
                    + """
                    CALL apoc.merge.relationship(
                        source, $relationship_type,
                        {},
                        {
                            weight: $weight,
                            visibility: $visibility,
                            created_at: datetime(),
                            first_accessed_at: datetime(),
                            last_accessed_at: datetime(),
                            access_count: 0,
                            last_access_context: 'created'
                        },
                        target
                    ) YIELD rel
                    SET rel.source_ids = apoc.coll.toSet(coalesce(rel.source_ids, []) + $source_ids)
                    SET rel.marks = apoc.coll.toSet(coalesce(rel.marks, []) + [$visibility])
                    SET rel.provenance_state = CASE WHEN size(rel.source_ids) > 0 THEN 'provenanced' ELSE 'none' END
                    RETURN elementId(rel) AS element_id
                    """,
                    source_id=relationship.source_id,
                    target_id=relationship.target_id,
                    relationship_type=relationship_type,
                    weight=relationship.weight,
                    visibility=visibility or UNOWNED_MARK,
                    source_records=[record.to_cypher_map() for record in source_records],
                    source_ids=[record.source_id for record in source_records],
                )
                rec = await result.single()
                element_id = rec.get("element_id") if rec else None
                eid_str = str(element_id) if element_id is not None else None
                log.info(
                    "relationship_created",
                    source=relationship.source_id,
                    target=relationship.target_id,
                    type=relationship_type,
                    element_id=eid_str,
                    trace_id=trace_id,
                )
                return eid_str
        except Exception as e:
            log.error(
                "relationship_creation_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return None

    async def check_relationship_type_casing_variants(self) -> list[str]:
        """Detect relationship types that differ only by case (FRE-1216 AC-2 guard).

        Independent of ``create_relationship``'s own normalization — queries
        live relationship types directly, so it catches a casing variant
        introduced by *any* write path (present or future), not only the one
        dynamic-type writer this module knows about.

        Returns:
            One string per collision group, formatted as
            ``"<lowercase>: <variant1>, <variant2>, ..."``. Empty when no
            two relationship types differ only by case.
        """
        if not self.connected or not self.driver:
            return []

        async with self.driver.session() as session:
            result = await session.run(
                """
                MATCH ()-[r]->()
                WITH DISTINCT type(r) AS relType
                WITH toLower(relType) AS lowerType, collect(DISTINCT relType) AS variants
                WHERE size(variants) > 1
                RETURN lowerType, variants
                """
            )
            records = [record async for record in result]

        return [f"{r['lowerType']}: {', '.join(sorted(r['variants']))}" for r in records]

    async def fetch_turn_discusses_relationship_element_ids(
        self, turn_id: str, trace_id: str | None = None
    ) -> list[str]:
        """Return ``elementId`` values for ``DISCUSSES`` edges from a turn.

        Args:
            turn_id: Turn node ``turn_id`` (typically trace id).
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3); defaults to ``turn_id`` when omitted because
                Turn IDs are themselves trace IDs in the consolidation path.

        Returns:
            Distinct relationship element ids, or empty list if unavailable.
        """
        if not self.connected or not self.driver or not turn_id:
            return []
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MATCH (t:Turn {turn_id: $turn_id})-[rel:DISCUSSES]->(:Entity)
                    RETURN collect(DISTINCT elementId(rel)) AS ids
                    """,
                    turn_id=turn_id,
                )
                rec = await result.single()
                raw = rec.get("ids") if rec else None
                if not raw:
                    return []
                return [str(x) for x in raw if x is not None]
        except Exception as e:
            log.warning(
                "fetch_turn_discusses_rel_ids_failed",
                turn_id=turn_id,
                error=str(e),
                trace_id=trace_id if trace_id is not None else turn_id,
            )
            return []

    async def _collect_discusses_relationship_element_ids_for_memory_query(
        self,
        session: Any,
        conversations: list[TurnNode],
        entity_names: list[str],
    ) -> list[str]:
        """Collect ``DISCUSSES`` relationship element ids touched by a memory query."""
        out: list[str] = []
        turn_ids = [c.turn_id for c in conversations if getattr(c, "turn_id", None)]
        if turn_ids:
            result = await session.run(
                """
                MATCH (c:Turn)-[rel:DISCUSSES]->(:Entity)
                WHERE c.turn_id IN $turn_ids
                RETURN collect(DISTINCT elementId(rel)) AS ids
                """,
                turn_ids=turn_ids,
            )
            rec = await result.single()
            raw = rec.get("ids") if rec else None
            if raw:
                out.extend(str(x) for x in raw if x is not None)
        if not out and entity_names:
            result = await session.run(
                """
                MATCH (c:Turn)-[rel:DISCUSSES]->(e:Entity)
                WHERE e.name IN $entity_names
                RETURN collect(DISTINCT elementId(rel)) AS ids
                """,
                entity_names=entity_names,
            )
            rec = await result.single()
            raw = rec.get("ids") if rec else None
            if raw:
                out.extend(str(x) for x in raw if x is not None)
        return list(dict.fromkeys(out))

    @_blind_to_probe(lambda: MemoryQueryResult(arms_failed=["probe_turn"]))
    async def query_memory(
        self,
        query: MemoryQuery,
        feedback_key: str | None = None,
        query_text: str | None = None,
        access_context: AccessContext = AccessContext.SEARCH,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> MemoryQueryResult:
        """Query memory graph for relevant conversations and entities.

        Args:
            query: Query parameters
            feedback_key: Optional session/user key for implicit feedback tracking.
            query_text: Optional original user query text. When provided,
                generates a vector embedding for hybrid similarity search
                and enables implicit rephrase detection for feedback tracking.
            access_context: Typed context where the query originated.
                Used for access tracking events (ADR-0042).
            trace_id: Optional request trace identifier for event correlation.
            session_id: Optional session identifier for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).

        Returns:
            MemoryQueryResult with conversations, entities, and relationships
        """
        # Prefer caller-supplied args; fall back to query fields for adapter callers.
        effective_user_id = user_id if user_id is not None else query.user_id
        effective_authenticated = authenticated or query.authenticated

        # FRE-1481, ADR-0148 D1: named steps that degrade without raising append their
        # own name here, so a partial or total failure survives to the returned result
        # instead of reading as an honest empty query.
        arms_failed: list[str] = []

        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id, session_id=session_id)
            return MemoryQueryResult(arms_failed=["not_connected"])

        # Multi-path recall (ADR-0104 / FRE-724): behind multipath_recall_enabled,
        # the entity-name path converges onto the shared fused+reranked core rather
        # than its single dense+entity-name candidate set. Flag off falls through to
        # the legacy path below, unchanged.
        if query_text and get_settings().multipath_recall_enabled:
            return await self._multipath_query_memory(
                query,
                query_text,
                access_context=access_context,
                trace_id=trace_id,
                session_id=session_id,
                user_id=effective_user_id,
                authenticated=effective_authenticated,
            )

        vis_frag, vis_params = _build_visibility_filter(
            "c", effective_user_id, effective_authenticated
        )

        try:
            async with self.driver.session() as session:
                current_settings = get_settings()
                relevance_bounded = current_settings.relevance_bounded_recall_enabled
                recall_start = time.perf_counter()

                # --- Hybrid: vector similarity search over entity_embedding ---
                # Runs before candidate generation so relevance-bounded recall can
                # union vector-matched entities into the candidate set (ADR-0100),
                # not merely re-score recency-selected survivors.
                vector_results: list[Any] = []
                if query_text:
                    try:
                        query_embedding = await generate_embedding(
                            query_text, mode="query", trace_id=trace_id, session_id=session_id
                        )
                        if any(x != 0.0 for x in query_embedding):
                            vec_top_k = (
                                current_settings.proactive_memory_vector_top_k
                                if relevance_bounded
                                else min(query.limit, 20)
                            )
                            # FRE-674: the plain mark filter, not the edge filter: the vector
                            # of an entity comes from the description of its own mark.
                            node_vis_frag, node_vis_params = _build_visibility_filter(
                                "node", effective_user_id, effective_authenticated
                            )
                            vector_result = await session.run(
                                f"""
                                CALL db.index.vector.queryNodes(
                                    'entity_embedding', $top_k, $embedding
                                )
                                YIELD node, score
                                WHERE {node_vis_frag}
                                RETURN node.name AS name,
                                       node.entity_type AS entity_type,
                                       score
                                ORDER BY score DESC
                                """,
                                top_k=vec_top_k,
                                embedding=query_embedding,
                                **node_vis_params,
                            )
                            vector_results = await vector_result.data()
                    except Exception as vec_exc:
                        log.warning(
                            "vector_search_failed",
                            error=str(vec_exc),
                            query_text_length=len(query_text),
                            trace_id=trace_id,
                        )
                        arms_failed.append("query_memory_vector_search")

                # Build vector_scores for relevance calculation; floor-filter to
                # the candidate entities for relevance-bounded candidate generation.
                vector_scores: dict[str, float] = {}
                for vr in vector_results:
                    if "name" in vr and "score" in vr:
                        vector_scores[vr["name"]] = float(vr["score"])
                relevant_entity_names, floored_vector_scores = _filter_entities_by_floor(
                    vector_results, current_settings.recall_similarity_floor
                )
                # Apply the similarity floor consistently to the scores used for
                # ranking (not just candidacy): under the flag, a below-floor entity
                # must not boost relevance ranking either, or the floor would not keep
                # junk out (AC-4). Flag off keeps legacy full-score behaviour.
                vector_scores_for_ranking = (
                    floored_vector_scores if relevance_bounded else vector_scores
                )

                # Build Cypher query dynamically based on query parameters
                cypher_parts = []
                entity_recall = bool(query.entity_names or query.entity_types)
                cutoff_date = ""

                if relevance_bounded and entity_recall:
                    # ADR-0100: relevance-keyed candidate generation. Union the
                    # entity-name/type match with vector-matched entities and bound
                    # turn expansion *per entity* (most-recent) so recent distractors
                    # under other entities cannot crowd out the relevant old turn.
                    #
                    # Contract (ADR-0100 §2/§3, AC-1a): recency_days is DEMOTED to a
                    # ranking weight on this path — it no longer gates candidacy, so
                    # the default cutoff is intentionally absent. recency_days is still
                    # honoured as a recency component inside _calculate_relevance_scores.
                    #
                    # FRE-658 resolution: an EXPLICIT caller-supplied hard window
                    # (query.hard_recency_days, set only by the memory_search tool) is
                    # re-applied as a hard candidacy bound below via {time_frag}. The
                    # automatic callers never set it, so they stay invariant (AC-1a).
                    #
                    # The candidate set is ordered by entity relevance (explicit name
                    # match = 1.0, else the floored vector score) then recency BEFORE
                    # the candidate_cap, so the cap keeps the most relevant turns
                    # rather than an arbitrary slice. Final per-turn relevance ranking
                    # and the result LIMIT are applied in Python after scoring.
                    if query.entity_names:
                        entity_predicate = "e.name IN $entity_names"
                        cypher_parts.append("entity_names: $entity_names")
                    else:
                        entity_predicate = "e.entity_type IN $entity_types"
                        cypher_parts.append("entity_types: $entity_types")
                    hard_cutoff = _hard_recency_cutoff_iso(query)
                    time_frag = "AND c.timestamp >= $cutoff_date" if hard_cutoff else ""
                    base_query = f"""
                    MATCH (c:Turn)-[:DISCUSSES]->(e:Entity)
                    WHERE {vis_frag}
                    AND ({entity_predicate} OR e.name IN $relevant_entity_names)
                    {time_frag}
                    WITH e, c,
                         CASE WHEN {entity_predicate} THEN 1.0
                              ELSE coalesce($entity_scores[e.name], 0.0) END AS escore
                    ORDER BY c.timestamp DESC
                    WITH e, escore, collect(DISTINCT c)[0..$per_entity_cap] AS turns
                    UNWIND turns AS c
                    WITH c, max(escore) AS turn_rel
                    ORDER BY turn_rel DESC, c.timestamp DESC
                    RETURN c
                    LIMIT $candidate_cap
                    """
                else:
                    # Legacy recency-keyed candidate generation (flag off, or no
                    # relevance signal: direct id lookups and the bare fallback).
                    if query.entity_names or query.entity_types:
                        base_query = f"""
                        MATCH (c:Turn)-[:DISCUSSES]->(e:Entity)
                        WHERE {vis_frag}
                        AND """
                        if query.entity_names:
                            base_query += "e.name IN $entity_names"
                            cypher_parts.append("entity_names: $entity_names")
                        elif query.entity_types:
                            base_query += "e.entity_type IN $entity_types"
                            cypher_parts.append("entity_types: $entity_types")
                    elif query.conversation_ids or query.trace_ids:
                        # Direct turn/trace lookup (conversation_ids maps to turn_id)
                        base_query = f"MATCH (c:Turn) WHERE {vis_frag} AND "
                        if query.conversation_ids:
                            base_query += "c.turn_id IN $conversation_ids"
                            cypher_parts.append("conversation_ids: $conversation_ids")
                        elif query.trace_ids:
                            base_query += "c.trace_id IN $trace_ids"
                            cypher_parts.append("trace_ids: $trace_ids")
                    else:
                        base_query = f"MATCH (c:Turn) WHERE {vis_frag}"

                    # Add WHERE clauses for recency
                    if query.recency_days:
                        cutoff_date = (
                            datetime.utcnow() - timedelta(days=query.recency_days)
                        ).isoformat()
                        base_query += " AND c.timestamp >= $cutoff_date"

                    # Add ordering and limiting
                    base_query += """
                    RETURN DISTINCT c
                    ORDER BY c.timestamp DESC
                    LIMIT $limit
                    """

                # Execute query
                params: dict[str, Any] = {
                    "limit": query.limit,
                    "max_depth": query.max_depth,
                    **vis_params,
                }

                if query.entity_names:
                    params["entity_names"] = query.entity_names
                if query.entity_types:
                    params["entity_types"] = query.entity_types
                if query.conversation_ids:
                    params["conversation_ids"] = query.conversation_ids
                if query.trace_ids:
                    params["trace_ids"] = query.trace_ids
                if relevance_bounded and entity_recall:
                    params["relevant_entity_names"] = relevant_entity_names
                    params["entity_scores"] = floored_vector_scores
                    params["per_entity_cap"] = current_settings.recall_per_entity_turn_cap
                    params["candidate_cap"] = current_settings.recall_candidate_cap
                    # FRE-658: bind the explicit hard-window cutoff when one applies.
                    if hard_cutoff:
                        params["cutoff_date"] = hard_cutoff
                elif query.recency_days:
                    params["cutoff_date"] = cutoff_date

                result = await session.run(base_query, parameters=params)
                records = await result.values()

                # Parse results
                conversations = []
                for record in records:
                    if record and record[0]:
                        node = record[0]
                        # Support both Turn nodes (turn_id) and legacy Conversation nodes
                        turn_id = node.get("turn_id") or node.get("conversation_id", "")
                        conversations.append(
                            TurnNode(
                                turn_id=turn_id,
                                trace_id=node.get("trace_id"),
                                session_id=node.get("session_id"),
                                sequence_number=node.get("sequence_number", 0),
                                timestamp=datetime.fromisoformat(
                                    node.get("timestamp", datetime.utcnow().isoformat())
                                ),
                                summary=node.get("summary"),
                                user_message=node.get("user_message", ""),
                                assistant_response=node.get("assistant_response"),
                                key_entities=node.get("key_entities", []),
                                properties=orjson.loads(node.get("properties", "{}"))
                                if isinstance(node.get("properties"), str)
                                else node.get("properties", {}),
                            )
                        )

                # --- Reranker: re-score top-N candidates via cross-attention (FRE-672) ---
                # The reranker cross-attends over every document it receives, so its
                # cost scales with candidate count, not with recall_candidate_cap. Bound
                # the input to the top-N by vector score; the rest pass through on their
                # vector+recency score (no reranker_scores entry → non-reranker path).
                reranker_scores: dict[str, float] = {}
                if current_settings.reranker_enabled and query_text and len(conversations) > 1:
                    try:
                        from personal_agent.memory.reranker import rerank  # noqa: PLC0415

                        rerank_indices = _select_rerank_candidates(
                            conversations,
                            vector_scores_for_ranking,
                            current_settings.reranker_input_cap,
                        )
                        docs = [
                            conversations[i].summary or conversations[i].user_message or ""
                            for i in rerank_indices
                        ]
                        rerank_results = await rerank(
                            query=query_text,
                            documents=docs,
                            top_k=current_settings.reranker_top_k,
                            trace_id=trace_id,
                            session_id=session_id,
                        )
                        # rr.index is into the bounded docs list; map back to conversations.
                        if rerank_results:
                            max_score = max(r.score for r in rerank_results)
                            for rr in rerank_results:
                                if rr.index < len(rerank_indices):
                                    conv_idx = rerank_indices[rr.index]
                                    norm = rr.score / max_score if max_score > 0 else 0.0
                                    reranker_scores[conversations[conv_idx].turn_id] = norm
                    except Exception as rerank_exc:
                        log.warning(
                            "reranker_integration_failed",
                            error=str(rerank_exc),
                            trace_id=trace_id,
                        )

                # Calculate plausibility/relevance scores
                relevance_scores = await self._calculate_relevance_scores(
                    conversations,
                    query,
                    vector_scores=vector_scores_for_ranking,
                    reranker_scores=reranker_scores,
                    trace_id=trace_id,
                )

                # FRE-1884: the legacy path takes the same bounded place gain as the multipath
                # path, on the score that orders the result. No place for this turn: no change.
                conversations = await self._with_turn_places(conversations)
                place_distances = self._distances_from_here(conversations)
                if place_distances:
                    relevance_scores = {
                        turn_id: min(score, 1.0)
                        for turn_id, score in adjust_scores(
                            [c.turn_id for c in conversations], relevance_scores, place_distances
                        ).items()
                    }

                candidate_set_size = len(conversations)
                if relevance_bounded and entity_recall:
                    # ADR-0100 defect 3: order returned turns by combined relevance
                    # and apply the result limit *after* ranking, not after the
                    # timestamp ordering of the candidate query. Gated on entity_recall
                    # so flag-on id-lookups / bare-fallback (legacy Cypher) are untouched.
                    conversations = _rank_conversations_by_relevance(
                        conversations, relevance_scores
                    )[: query.limit]
                    # Restrict the score map to the returned set so downstream
                    # consumers (quality metrics, MemoryQueryResult, the recall event)
                    # report the post-slice count, not the full candidate set.
                    relevance_scores = {
                        c.turn_id: relevance_scores.get(c.turn_id, 0.0) for c in conversations
                    }

                # Emit the live recall telemetry event in both flag states (pure
                # observability — never alters the recall result; wrapped so a
                # telemetry failure cannot break recall). Mirrors the FRE-435
                # harness metrics into prod so the "no prior discussions" false
                # negative becomes measurable (ADR-0100).
                try:
                    log.info(
                        "memory_recall",
                        **_build_memory_recall_event(
                            returned=conversations,
                            candidate_set_size=candidate_set_size,
                            vector_scores=vector_scores_for_ranking,
                            vector_entity_count=len(relevant_entity_names),
                            recall_latency_ms=(time.perf_counter() - recall_start) * 1000.0,
                            similarity_floor=current_settings.recall_similarity_floor,
                            relevance_bounded_enabled=relevance_bounded,
                        ),
                        trace_id=trace_id,
                        session_id=session_id,
                    )
                except Exception as recall_evt_exc:
                    log.warning(
                        "memory_recall_event_failed",
                        error=str(recall_evt_exc),
                        trace_id=trace_id,
                    )

                accessed_entity_ids = list(query.entity_names or [])
                for conversation in conversations:
                    accessed_entity_ids.extend(conversation.key_entities or [])
                accessed_entity_ids = list(dict.fromkeys(accessed_entity_ids))

                # ADR-0098 Amendment A6 / FRE-1347: resolve the actual :Entity nodes an
                # entity-targeted recall matched, with their provenance terminus. Before this,
                # the entity-match path returned only Turn.key_entities -- bare names copied
                # onto the Turn at write time, with no link at all to the :Entity node's own
                # SOURCED_FROM provenance. That disconnect is the exact FRE-1338 shape: a
                # citable-looking result carrying no checkable address. Separate query (not
                # folded into the base_query above) because entity-name/type matching there is
                # per-Turn (DISTINCT c), while this is per-Entity -- folding them would either
                # multiply Turn rows per matching entity or require restructuring the existing,
                # already-tested recall/ranking Cypher above.
                resolved_entities: list[EntityNode] = []
                if entity_recall:
                    entity_vis_frag, entity_vis_params = _build_entity_read_filter(
                        "e", effective_user_id, effective_authenticated
                    )
                    entity_predicate = (
                        "e.name IN $entity_names"
                        if query.entity_names
                        else "e.entity_type IN $entity_types"
                    )
                    entity_provenance_q = f"""
                        MATCH (e:Entity)
                        WHERE ({entity_predicate}) AND {entity_vis_frag}
                        OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                        WITH e, collect(DISTINCT src.referent) AS refs
                        RETURN {_entity_view("e")} AS e,
                               CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END AS refs
                        LIMIT $limit
                    """
                    entity_provenance_params: dict[str, Any] = {
                        "limit": query.limit,
                        **entity_vis_params,
                    }
                    if query.entity_names:
                        entity_provenance_params["entity_names"] = query.entity_names
                    if query.entity_types:
                        entity_provenance_params["entity_types"] = query.entity_types
                    try:
                        entity_result = await session.run(
                            entity_provenance_q, **entity_provenance_params
                        )
                        for row in await entity_result.values():
                            node, refs = row[0], row[1]
                            if node is not None:
                                resolved_entities.append(
                                    _entity_node_from_record(
                                        node, source_referents=[r for r in (refs or []) if r]
                                    )
                                )
                    except Exception as entity_prov_exc:
                        log.warning(
                            "entity_provenance_resolution_failed",
                            error=str(entity_prov_exc),
                            trace_id=trace_id,
                            session_id=session_id,
                        )

                relationship_element_ids = (
                    await self._collect_discusses_relationship_element_ids_for_memory_query(
                        session, conversations, accessed_entity_ids
                    )
                )

                log.info(
                    "memory_query_completed",
                    query_params=cypher_parts,
                    result_count=len(conversations),
                    trace_id=trace_id,
                    session_id=session_id,
                )

                self._log_query_quality_metrics(
                    query=query,
                    relevance_scores=relevance_scores,
                    feedback_key=feedback_key,
                    query_text=query_text,
                    trace_id=trace_id,
                )

                result = MemoryQueryResult(
                    conversations=conversations,
                    entities=resolved_entities,
                    relevance_scores=relevance_scores,
                    arms_failed=arms_failed,
                )

                # Publish memory access event (Phase 4)
                if (
                    settings.freshness_enabled
                    and accessed_entity_ids
                    and trace_id
                    and not is_probe_turn()  # FRE-1886: a probe recall leaves freshness alone
                ):
                    event = MemoryAccessedEvent(
                        entity_ids=accessed_entity_ids,
                        relationship_ids=relationship_element_ids,
                        access_context=access_context,
                        query_type="query_memory",
                        trace_id=trace_id,
                        session_id=session_id,
                        source_component="memory.service",
                    )
                    bus = get_event_bus()
                    try:
                        await bus.publish(STREAM_MEMORY_ACCESSED, event)
                        log.debug(
                            "memory_access_event_published",
                            trace_id=trace_id,
                            entity_count=len(accessed_entity_ids),
                            relationship_count=len(relationship_element_ids),
                            access_context=access_context.value,
                        )
                    except Exception as e:
                        log.warning(
                            "memory_access_event_publish_failed",
                            error=str(e),
                            event_id=event.event_id,
                            trace_id=trace_id,
                        )

                return result

        except Exception as e:
            log.error(
                "memory_query_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            return MemoryQueryResult(arms_failed=[*arms_failed, "query_memory"])

    async def _query_entity_vector_candidates(
        self,
        session: Any,
        query_embedding: list[float],
        top_k: int,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[dict[str, Any]]:
        """Run the entity_embedding vector index query, returning {name, score} rows.

        Only entities whose mark allows the reader count (FRE-674): the vector of an entity
        comes from the description of its own mark.

        Shared seam for relevance-keyed candidate generation on the recall paths
        (ADR-0100). Extracted so the broad-path flag-on branch is unit-testable
        without a live embedder.

        Args:
            session: An open Neo4j async session.
            query_embedding: The query embedding vector.
            top_k: Number of nearest entities to return.
            user_id: Authenticated user UUID for visibility scoping (FRE-674).
            authenticated: Whether the request carries a verified identity.

        Returns:
            List of {"name": str, "score": float} rows ordered by score desc.
        """
        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        result = await session.run(
            f"""
            CALL db.index.vector.queryNodes('entity_embedding', $top_k, $embedding)
            YIELD node, score
            WHERE {vis_frag}
            RETURN node.name AS name, score
            ORDER BY score DESC
            """,
            top_k=top_k,
            embedding=query_embedding,
            **vis_params,
        )
        rows: list[dict[str, Any]] = await result.data()
        return rows

    async def _run_structural_arm_query(
        self,
        *,
        entity_types: Sequence[str] | None,
        recency_days: int | None,
        anchor_names: Sequence[str] | None,
        entity_classes: Sequence[str] | None,
        limit: int | None,
        trace_id: str | None,
        session_id: str | None,
        user_id: UUID | None,
        authenticated: bool,
    ) -> list[dict[str, Any]] | None:
        """Shared execution core for the structural recall arm (ADR-0104 AC-4 / FRE-707, FRE-866).

        Fail-open wrapper around :meth:`_run_structural_arm_query_strict`; used by
        ``structural_recall_arm`` (EntityNode, FRE-707), which keeps its documented
        fail-open contract. ``structural_recall_arm_ranked`` uses the strict variant
        instead (FRE-1481, ADR-0148 D1) so a query failure reaches
        ``MultiPathRecallResult.arms_failed`` rather than reading as an honest miss.

        Returns:
            Raw Neo4j records (each carrying ``e`` and ``item_id``), or ``None``
            when the arm is gated off, the service is disconnected, or the query
            failed — distinct from an empty list, which means the arm ran and
            found nothing.
        """
        try:
            return await self._run_structural_arm_query_strict(
                entity_types=entity_types,
                recency_days=recency_days,
                anchor_names=anchor_names,
                entity_classes=entity_classes,
                limit=limit,
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception as exc:
            log.warning(
                "structural_recall_arm_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            return None

    async def _run_structural_arm_query_strict(
        self,
        *,
        entity_types: Sequence[str] | None,
        recency_days: int | None,
        anchor_names: Sequence[str] | None,
        entity_classes: Sequence[str] | None,
        limit: int | None,
        trace_id: str | None,
        session_id: str | None,
        user_id: UUID | None,
        authenticated: bool,
    ) -> list[dict[str, Any]] | None:
        """The structural arm's query, raising its cause instead of swallowing it (FRE-1481).

        The gating checks below (arm disabled, service disconnected) are not
        failures — they are legitimate no-op preconditions, unchanged from the
        arm's existing contract — so they return ``None`` here exactly as before.
        Only the query itself raises past this point, so a ``None`` returned by
        this method always means "gated off," never a swallowed exception; callers
        that need the distinction (``_structural_recall_arm_ranked_strict``) may
        keep treating ``None`` as "no records" without risking a masked failure.

        Args:
            entity_types: Closed-axis type filter; applied only when the type
                sub-predicate is enabled. Unenforced-type rows are never dropped.
            recency_days: Recency window for last_seen; None = no window.
            anchor_names: Seeds for 1-hop co-occurrence traversal; None = plain scan.
            entity_classes: Closed-axis class filter (World/Personal); applied
                only when the class sub-predicate is enabled (ADR-0115 D6 /
                FRE-866). Unclassified rows are never dropped.
            limit: Max entities; defaults to ``structural_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).

        Returns:
            Raw Neo4j records (each carrying ``e`` and ``item_id``), or ``None``
            when the arm is gated off or the service is disconnected.

        Raises:
            RecallArmFailedError: The query did not complete.
        """
        current_settings = get_settings()
        if not current_settings.structural_arm_enabled:
            return None
        if not self.connected or not self.driver:
            return None

        top_k = limit if limit is not None else current_settings.structural_arm_top_k
        vis_e, vis_params = _build_entity_read_filter("e", user_id, authenticated)
        vis_t, _ = _build_visibility_filter("t", user_id, authenticated)
        vis_a, _ = _build_entity_read_filter("a", user_id, authenticated)
        cypher, params = _build_structural_arm_query(
            entity_types=entity_types,
            type_predicate_enabled=current_settings.structural_type_predicate_enabled,
            recency_days=recency_days,
            anchor_names=anchor_names,
            entity_classes=entity_classes,
            class_predicate_enabled=current_settings.structural_class_predicate_enabled,
            top_k=top_k,
            vis_fragment_e=vis_e,
            vis_fragment_t=vis_t,
            vis_fragment_a=vis_a,
        )
        params.update(vis_params)

        try:
            async with self.driver.session() as db_session:
                result = await db_session.run(cypher, parameters=params)
                records: list[dict[str, Any]] = await result.data()
        except Exception as e:
            log.error(
                "structural_recall_arm_query_failed",
                error=str(e),
                trace_id=trace_id,
                session_id=session_id,
            )
            raise RecallArmFailedError(f"structural recall arm: {e}") from e

        log.info(
            "structural_recall_arm_completed",
            arm="structural",
            entity_count=len(records),
            type_predicate_enabled=current_settings.structural_type_predicate_enabled,
            class_predicate_enabled=current_settings.structural_class_predicate_enabled,
            has_recency=recency_days is not None,
            has_anchors=bool(anchor_names),
            trace_id=trace_id,
            session_id=session_id,
        )
        return records

    async def structural_recall_arm(
        self,
        *,
        entity_types: Sequence[str] | None = None,
        recency_days: int | None = None,
        anchor_names: Sequence[str] | None = None,
        entity_classes: Sequence[str] | None = None,
        limit: int | None = None,
        access_context: AccessContext = AccessContext.SEARCH,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[EntityNode]:
        """Closed-axis structural recall arm (ADR-0104 AC-4 / FRE-707).

        Returns a ranked list of entities narrowed by the closed axes — entity
        type (safe predicate, gated by ``structural_type_predicate_enabled``),
        entity class (safe predicate, gated by ``structural_class_predicate_enabled``
        — ADR-0115 D6 / FRE-866), recency, and 1-hop relationship co-occurrence.
        Feature-gated OFF (``structural_arm_enabled``); wired into the multi-path
        fusion core via ``structural_recall_arm_ranked`` (FRE-866), but this
        EntityNode-returning form stays off by default until the flag is
        explicitly enabled (FRE-433 rollout discipline). Never filters on the
        open axis (name/description) — that stays semantic (AC-4c).

        Args:
            entity_types: Closed-axis type filter; applied only when the type
                sub-predicate is enabled. Unenforced-type rows are never dropped.
            recency_days: Recency window for last_seen; None = no window.
            anchor_names: Seeds for 1-hop co-occurrence traversal; None = plain scan.
            entity_classes: Closed-axis class filter (World/Personal); applied
                only when the class sub-predicate is enabled. Unclassified rows
                are never dropped.
            limit: Max entities; defaults to ``structural_arm_top_k``.
            access_context: Typed access context (ADR-0042).
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).

        Returns:
            Ranked list of EntityNode (best-first). Empty when the arm is gated
            off, the service is disconnected, the query failed, or nothing matches.
        """
        records = await self._run_structural_arm_query(
            entity_types=entity_types,
            recency_days=recency_days,
            anchor_names=anchor_names,
            entity_classes=entity_classes,
            limit=limit,
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        if records is None:
            return []
        return [_entity_node_from_record(r["e"]) for r in records]

    async def structural_recall_arm_ranked(
        self,
        *,
        entity_types: Sequence[str] | None = None,
        recency_days: int | None = None,
        anchor_names: Sequence[str] | None = None,
        entity_classes: Sequence[str] | None = None,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """Closed-axis structural recall arm, RankedResult form (ADR-0104 / FRE-866).

        The multi-path fusion core's contract for the structural arm — same
        substrate query as ``structural_recall_arm``, mapped to ``RankedResult``
        with ``item_id = elementId(e)`` so downstream fused-set resolution
        (``_resolve_item_texts`` / ``_multipath_broad_entities`` /
        ``_resolve_fused_turns``) works without special-casing this arm.

        Args:
            entity_types: Closed-axis type filter; applied only when the type
                sub-predicate is enabled. Unenforced-type rows are never dropped.
            recency_days: Recency window for last_seen; None = no window.
            anchor_names: Seeds for 1-hop co-occurrence traversal; None = plain scan.
            entity_classes: Closed-axis class filter (World/Personal); applied
                only when the class sub-predicate is enabled. Unclassified rows
                are never dropped.
            limit: Max entities; defaults to ``structural_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).

        Returns:
            Ranked list of RankedResult (best-first, 1-based rank, entity kind).
            Empty when the arm is gated off, the service is disconnected, the
            query failed, or nothing matches.
        """
        try:
            return await self._structural_recall_arm_ranked_strict(
                entity_types=entity_types,
                recency_days=recency_days,
                anchor_names=anchor_names,
                entity_classes=entity_classes,
                limit=limit,
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception as exc:
            log.warning(
                "structural_recall_arm_ranked_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            return []

    async def _structural_recall_arm_ranked_strict(
        self,
        *,
        entity_types: Sequence[str] | None = None,
        recency_days: int | None = None,
        anchor_names: Sequence[str] | None = None,
        entity_classes: Sequence[str] | None = None,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """The structural arm, RankedResult form, raising instead of swallowing (FRE-1481).

        The multi-path core calls this one so a query failure lands in
        ``MultiPathRecallResult.arms_failed``; :meth:`structural_recall_arm_ranked`
        keeps the documented fail-open contract for every other caller. See
        :meth:`_dense_recall_arm_strict` for the split's rationale.

        A ``None`` from :meth:`_run_structural_arm_query_strict` here can only mean
        "gated off" — a query failure now raises past that point — so it is still
        safely treated as "no records," exactly as the fail-open wrapper does.

        Raises:
            RecallArmFailedError: The query did not complete.
        """
        records = await self._run_structural_arm_query_strict(
            entity_types=entity_types,
            recency_days=recency_days,
            anchor_names=anchor_names,
            entity_classes=entity_classes,
            limit=limit,
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        if records is None:
            return []
        return [
            RankedResult(item_id=r["item_id"], rank=i + 1, kind="entity")
            for i, r in enumerate(records)
        ]

    async def lexical_recall_arm(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """Lexical full-text recall arm (ADR-0104 / FRE-723).

        Ranked hits over Turn.user_message and Entity.name via the
        ``turn_entity_fulltext`` index. Feature-gated OFF
        (``lexical_arm_enabled``); flag-dark until the multi-path fusion core
        (FRE-724) wires it in. Recovers rare tokens/IDs/names the dense
        embedder blurs (ADR-0104 §2). Fails open to an empty list — never
        hard-fails recall.

        Args:
            query_text: Free-text query. Lucene special characters are escaped.
            limit: Max hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked list of RankedResult (best-first, 1-based rank). item_id is
            Turn.turn_id for turns, Entity elementId for entities. Empty when
            the arm is gated off, the service is disconnected, the query is
            empty, or the query failed.
        """
        try:
            return await self._lexical_recall_arm_strict(
                query_text,
                limit=limit,
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception as exc:
            log.warning(
                "lexical_recall_arm_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            return []

    async def _lexical_recall_arm_strict(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """The lexical arm, raising its cause instead of swallowing it (FRE-1481, ADR-0148 D1).

        The multi-path core calls this one so a failure lands in
        ``MultiPathRecallResult.arms_failed``; :meth:`lexical_recall_arm` keeps the
        documented fail-open contract for every other caller. See
        :meth:`_dense_recall_arm_strict` for the split's rationale.

        Args:
            query_text: Free-text query. Lucene special characters are escaped.
            limit: Max hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked list of RankedResult (best-first, 1-based rank). item_id is
            Turn.turn_id for turns, Entity elementId for entities. Empty when
            the arm is gated off, the service is disconnected, the query is
            empty, or nothing matches — each an outcome, never a failure.

        Raises:
            RecallArmFailedError: The full-text query did not complete.
        """
        current_settings = get_settings()
        if not current_settings.lexical_arm_enabled:
            return []
        if not self.connected or not self.driver or not query_text.strip():
            return []

        top_k = limit if limit is not None else current_settings.multipath_arm_top_k
        # FRE-674: the full-text index holds the message of a turn and the name of an entity,
        # never a description, so an entity that the user reads through their own turn may
        # match by its name.
        turn_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        entity_frag, _ = _build_entity_read_filter("node", user_id, authenticated)
        vis_frag = f"((node:Turn AND {turn_frag}) OR (node:Entity AND {entity_frag}))"
        params: dict[str, Any] = {
            "query_text": _escape_lucene_query(query_text),
            "top_k": top_k,
            **vis_params,
        }

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    CALL db.index.fulltext.queryNodes('turn_entity_fulltext', $query_text)
                    YIELD node, score
                    WITH node, score
                    WHERE {vis_frag}
                    RETURN
                        CASE WHEN node:Turn THEN node.turn_id ELSE elementId(node) END AS item_id,
                        CASE WHEN node:Turn THEN 'turn' ELSE 'entity' END AS kind,
                        score
                    ORDER BY score DESC
                    LIMIT $top_k
                    """,
                    parameters=params,
                )
                rows = await result.data()
        except Exception as e:
            log.error(
                "lexical_recall_arm_query_failed",
                error=str(e),
                trace_id=trace_id,
                session_id=session_id,
            )
            raise RecallArmFailedError(f"lexical recall arm: {e}") from e

        ranked = [
            RankedResult(item_id=r["item_id"], rank=i + 1, kind=r["kind"])
            for i, r in enumerate(rows)
        ]
        log.info(
            "lexical_recall_arm_completed",
            arm="lexical",
            hit_count=len(ranked),
            trace_id=trace_id,
            session_id=session_id,
        )
        return ranked

    async def write_facts(
        self,
        facts: Sequence[Mapping[str, Any]],
        *,
        turn_id: str,
        session_id: str | None,
        user_id: UUID,
        visibility: str,
        extractor_model: str | None,
        trace_id: str | None = None,
    ) -> int:
        """Store the facts of one turn as ``:Fact`` nodes, once (FRE-2002).

        A fact is a claim about the world in the sense of ADR-0098 D2 ("World facts = Claims over
        the entity spine"). It is stored under its own label ``:Fact``, not ``:Claim``: every reader
        of ``:Claim`` (owner claims, supersession by facet, the joinability probe, the embedding
        backfill) reads a claim about the person. A fact hangs on no Person. It points with an
        ``ABOUT`` edge to the entities that it is about, and it carries ``user_id`` (the owner of
        the turn), ``visibility``, who said it, the turn time as ``observed_at``, the turn and the
        session, and the model that wrote it. The names that it is about are also kept as a list
        property, so the search needs no traversal and a fact that names no known entity is kept.

        **Idempotent.** The id of a fact comes from the owner, the turn and the sentence, and the
        write does nothing at all when the turn already has a fact. A second consolidation of the
        same turn writes no second set, also when the model words the facts in another way.

        Nothing replaces an earlier fact in this step. The property ``replaced_by`` is the place of
        a later link: it is not written here and not read anywhere.

        Args:
            facts: Normalized facts (see ``_normalize_facts``): ``content``, ``about``,
                ``stated_by``, ``asserted_by``, ``provenance`` (with ``observed_at``). A fact may
                carry ``anchors``: the canonical names of the entities that it points to. Without
                ``anchors`` it points to the entities named in ``about``.
            turn_id: The turn that stated the facts (equals the capture trace id).
            session_id: The session of the turn.
            user_id: The owner of the turn. Only this user reads the facts.
            visibility: The visibility of the turn. A fact stores :func:`fact_visibility` of it.
            extractor_model: The model role that wrote the facts.
            trace_id: Trace id for log correlation.

        Returns:
            The number of facts that this call created. 0 when the turn had facts already, when
            there is nothing to store or when the service is disconnected.

        Raises:
            FactsWriteFailedError: The database refused the write. The caller must not write the
                Turn then: the Turn is the sign that the capture is consolidated, and the next
                run must try again (the write is idempotent).
        """
        if not facts or not self.connected or not self.driver:
            return 0
        user_id_str = str(user_id)
        now = datetime.now(timezone.utc).isoformat()
        rows: list[dict[str, Any]] = []
        for fact in list(facts)[:_FACT_WRITE_LIMIT]:
            content = str(fact.get("content") or "").strip()
            if not content:
                continue
            provenance = fact.get("provenance") or {}
            about = [str(n) for n in fact.get("about") or []]
            anchors = [str(n) for n in fact.get("anchors", about) or []]
            rows.append(
                {
                    "fact_id": fact_id_for(user_id_str, turn_id, content),
                    "content": content,
                    "about": about,
                    "anchors": anchors,
                    "stated_by": "user" if fact.get("stated_by") == "user" else "assistant",
                    "asserted_by": "user" if fact.get("asserted_by") == "user" else "agent",
                    "observed_at": provenance.get("observed_at") or now,
                    # FRE-2016: a fact that a correction of the person changed before this write keeps
                    # the old text and the item, so that restore_turn_facts can give the text back.
                    "before_correction": fact.get("content_before_correction"),
                    "corrected_by": fact.get("corrected_by"),
                }
            )
        if not rows:
            return 0
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    OPTIONAL MATCH (present:Fact {turn_id: $turn_id, user_id: $user_id})
                    WITH count(present) AS already
                    WHERE already = 0
                    UNWIND $rows AS r
                    MERGE (f:Fact {fact_id: r.fact_id})
                      ON CREATE SET f.content = r.content, f.about = r.about,
                                    f.stated_by = r.stated_by, f.asserted_by = r.asserted_by,
                                    f.observed_at = r.observed_at, f.turn_id = $turn_id,
                                    f.trace_id = $turn_id, f.session_id = $session_id,
                                    f.user_id = $user_id, f.visibility = $visibility,
                                    f.extractor_model = $extractor_model,
                                    f.source_type = 'conversation', f.extracted_at = $now,
                                    f.content_before_correction = r.before_correction,
                                    f.corrected_by = r.corrected_by,
                                    f.corrected_at = CASE WHEN r.corrected_by IS NULL THEN null ELSE $now END
                    WITH f, r
                    CALL (f, r) {
                        UNWIND r.anchors AS anchor_name
                        MATCH (e:Entity {name: anchor_name})
                        WHERE e.user_id IS NULL AND NOT e:Person
                        MERGE (f)-[:ABOUT]->(e)
                        RETURN count(e) AS anchored
                    }
                    RETURN count(DISTINCT f) AS stored
                    """,
                    turn_id=turn_id,
                    session_id=session_id,
                    user_id=user_id_str,
                    visibility=fact_visibility(visibility, user_id_str),
                    extractor_model=extractor_model,
                    now=now,
                    rows=rows,
                )
                record = await result.single()
        except Exception as e:
            log.error(
                "facts_write_failed",
                error_type=type(e).__name__,
                trace_id=trace_id,
                exc_info=True,
            )
            raise FactsWriteFailedError("the facts of the turn were not stored") from e
        stored = int(record["stored"]) if record else 0
        log.info(
            "facts_written",
            facts_stored=stored,
            facts_offered=len(rows),
            trace_id=trace_id,
        )
        return stored

    async def correct_turn_facts(
        self,
        *,
        user_id: UUID,
        turn_id: str,
        item_id: str,
        choose: Callable[[Sequence[str]], int | None],
        compose: Callable[[str], str],
    ) -> int:
        """Replace the text of ONE of the owner's facts of one turn with a correction (FRE-2011).

        The person marked an item of the facts check "corrected". ``choose`` gets the texts that the facts of
        the turn had before any correction (``coalesce(content_before_correction, content)``) and returns the
        index of the one fact to change, or ``None`` (no match, or a tie). ``compose`` turns the original text of
        that fact into its new text. The old text stays in ``content_before_correction`` and the fact keeps the
        id of the item in ``corrected_by``, so a second correction of the same item replaces the first and a
        decision that leaves "corrected" can restore the old text (:meth:`restore_turn_facts`). Only the
        owner's own facts are read and changed. Nothing else is touched (see
        ``personal_agent.fact_check.corrections`` for what this does not reach).

        Args:
            user_id: The owner of the turn.
            turn_id: The trace id of the turn.
            item_id: The item of the facts check.
            choose: Picks the index of the fact to change from the original texts.
            compose: Builds the new text from the original text.

        Returns:
            The number of facts changed (0 or 1). 0 when none matches or the service is disconnected.
        """
        if not self.connected or not self.driver:
            return 0
        user_id_str = str(user_id)
        try:
            async with self.driver.session() as session:
                read = await session.run(
                    "MATCH (f:Fact {turn_id: $turn_id, user_id: $user_id}) "
                    "RETURN f.fact_id AS fact_id, "
                    "coalesce(f.content_before_correction, f.content) AS original "
                    "ORDER BY f.fact_id",
                    turn_id=turn_id,
                    user_id=user_id_str,
                )
                rows = list(await read.data())
                index = choose([str(r.get("original") or "") for r in rows])
                if index is None:
                    return 0
                new_text = compose(str(rows[index].get("original") or "")).strip()
                if not new_text:
                    return 0
                write = await session.run(
                    """
                    MATCH (f:Fact {fact_id: $fact_id, turn_id: $turn_id, user_id: $user_id})
                    SET f.content_before_correction = coalesce(f.content_before_correction, f.content),
                        f.content = $correction, f.corrected_at = $now, f.corrected_by = $item_id
                    RETURN count(f) AS changed
                    """,
                    fact_id=str(rows[index]["fact_id"]),
                    turn_id=turn_id,
                    user_id=user_id_str,
                    correction=new_text,
                    item_id=item_id,
                    now=datetime.now(timezone.utc).isoformat(),
                )
                record = await write.single()
        except Exception as e:
            log.warning("fact_correction_failed", error_type=type(e).__name__, turn_id=turn_id)
            return 0
        return int(record["changed"]) if record else 0

    async def restore_turn_facts(self, *, user_id: UUID, turn_id: str, item_id: str) -> int:
        """Give back the old text of the owner's fact that an item corrected (FRE-2011).

        The decision of the person left "corrected". The fact that this item changed (``corrected_by``) takes
        ``content_before_correction`` as its text again, and the correction marks are removed. A fact that a
        later item corrected is not touched.

        Args:
            user_id: The owner of the turn.
            turn_id: The trace id of the turn.
            item_id: The item of the facts check.

        Returns:
            The number of facts restored.
        """
        if not self.connected or not self.driver:
            return 0
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    MATCH (f:Fact {turn_id: $turn_id, user_id: $user_id, corrected_by: $item_id})
                    WHERE f.content_before_correction IS NOT NULL
                    SET f.content = f.content_before_correction
                    REMOVE f.content_before_correction, f.corrected_at, f.corrected_by
                    RETURN count(f) AS changed
                    """,
                    turn_id=turn_id,
                    user_id=str(user_id),
                    item_id=item_id,
                )
                record = await result.single()
        except Exception as e:
            log.warning("fact_restore_failed", error_type=type(e).__name__, turn_id=turn_id)
            return 0
        return int(record["changed"]) if record else 0

    @_blind_to_probe(list)
    async def fact_candidates(
        self,
        query_text: str,
        *,
        exclude_session_id: str | None = None,
        hard_recency_days: int | None = None,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[FactHit]:
        """Ask the fact index for the best facts of a question (FRE-2002).

        The guards are those of the passage search (:meth:`message_candidate_turns`): the
        visibility filter, the owner rule of FRE-674 (a fact is read when it is marked ``group`` or
        when ``Fact.user_id`` is the caller, so a fact that is neither is read by nobody, and a
        caller with no ``user_id`` reads nothing), the
        blindness of a probe turn, the exclusion of the current conversation, and the hard time
        window. The sentence of a fact is redacted like a passage. Nothing is chosen here: the
        caller ranks and fits the facts into the space of the result (:func:`fill_result`).

        Args:
            query_text: The question. Lucene special characters are escaped.
            exclude_session_id: The session of the current conversation.
            hard_recency_days: An explicit time window in days, or ``None`` for all history.
            trace_id: Request trace id for log correlation.
            user_id: Authenticated user UUID for visibility and ownership (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            At most ``FACT_CANDIDATES`` facts, best index score first. Empty when the service is
            disconnected, the query holds no word, or the caller has no ``user_id``.

        Raises:
            RecallArmFailedError: The index query did not complete.
        """
        words = query_words(query_text)
        if not words or user_id is None or not self.connected or not self.driver:
            return []
        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        # The owner rule (FRE-674): own, or marked `group`. It is the same rule as the passage
        # search. The visibility of a fact comes from `fact_visibility` (memory/facts.py), nowhere
        # else.
        params: dict[str, Any] = {
            "query_text": _escape_lucene_query(words),
            "fetch": FACT_CANDIDATES * _MESSAGE_FETCH_FACTOR,
            "candidates": FACT_CANDIDATES,
            "exclude_session": exclude_session_id,
            "fact_user_id": str(user_id),
            **vis_params,
        }
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    CALL db.index.fulltext.queryNodes(
                        '{FACT_FULLTEXT_INDEX}', $query_text, {{limit: $fetch}})
                    YIELD node, score
                    WITH node, score
                    WHERE {vis_frag}
                      AND (node.visibility = 'group' OR node.user_id = $fact_user_id)
                      AND ($exclude_session IS NULL OR node.session_id IS NULL
                           OR node.session_id <> $exclude_session)
                    RETURN node.fact_id AS fact_id, node.content AS content,
                           node.about AS about, node.stated_by AS stated_by,
                           node.asserted_by AS asserted_by, node.observed_at AS observed_at,
                           node.turn_id AS turn_id, node.session_id AS session_id
                    ORDER BY score DESC
                    LIMIT $candidates
                    """,
                    parameters=params,
                )
                rows = list(await result.data())
        except Exception as e:
            log.warning("fact_search_query_failed", error_type=type(e).__name__, trace_id=trace_id)
            raise RecallArmFailedError(f"fact search: {type(e).__name__}") from e
        epoch = datetime.fromtimestamp(0, timezone.utc)
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=hard_recency_days)
            if hard_recency_days
            else None
        )
        hits: list[FactHit] = []
        redaction_failures = 0
        for row in rows:
            when = _parse_iso(row.get("observed_at"), fallback=epoch)
            if cutoff is not None and when < cutoff:
                continue
            try:
                text = _redact_message(str(row.get("content") or ""))
            except ValueError:
                redaction_failures += 1
                continue
            if not text.strip():
                continue
            # An unknown speaker is the lower tier, never the higher one.
            hits.append(
                FactHit(
                    fact_id=str(row["fact_id"]),
                    text=text,
                    about=tuple(str(n) for n in row.get("about") or [] if n),
                    stated_by="user" if row.get("stated_by") == "user" else "assistant",
                    asserted_by="user" if row.get("asserted_by") == "user" else "agent",
                    timestamp=when,
                    turn_id=str(row.get("turn_id") or ""),
                    session_id=str(row.get("session_id") or ""),
                )
            )
        log.info(
            "fact_search_completed",
            trace_id=trace_id,
            facts_candidates=len(hits),
            facts_redaction_failures=redaction_failures,
        )
        return hits

    @_blind_to_probe(list)
    async def message_candidate_turns(
        self,
        query_text: str,
        *,
        exclude_session_id: str | None = None,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[dict[str, Any]]:
        """Ask the message index for the best turns of a question (FRE-2001).

        The visibility filter is the one of every turn read (FRE-674): a user reads their own
        turns, and turns marked ``group`` or ``public``. In addition a turn that is not marked
        ``group`` or ``public`` must carry the caller's ``user_id`` (a ``private:<id>`` mark
        on a turn of another user is a fault and is not read). A turn with no mark is read by
        nobody. A probe turn reads nothing.

        Args:
            query_text: The question. Lucene special characters are escaped.
            exclude_session_id: The session of the current conversation: the model has it already.
            trace_id: Request trace id for log correlation.
            user_id: Authenticated user UUID for visibility and ownership (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            At most ``MESSAGE_CANDIDATE_TURNS`` rows, best first, with the turn id, session id,
            timestamp, both messages and the stored properties. Empty when the service is
            disconnected or the query holds no word.

        Raises:
            RecallArmFailedError: The index query did not complete (for example, the index is
                still building).
        """
        words = query_words(query_text)
        if not words or not self.connected or not self.driver:
            return []
        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        params: dict[str, Any] = {
            "query_text": _escape_lucene_query(words),
            "fetch": MESSAGE_CANDIDATE_TURNS * _MESSAGE_FETCH_FACTOR,
            "candidates": MESSAGE_CANDIDATE_TURNS,
            "exclude_session": exclude_session_id,
            "passage_user_id": str(user_id) if user_id else "",
            **vis_params,
        }
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    CALL db.index.fulltext.queryNodes(
                        '{MESSAGE_FULLTEXT_INDEX}', $query_text, {{limit: $fetch}})
                    YIELD node, score
                    WITH node, score
                    WHERE {vis_frag}
                      AND (node.visibility IN ['group', 'public']
                           OR ($passage_user_id <> '' AND node.user_id = $passage_user_id))
                      AND ($exclude_session IS NULL OR node.session_id IS NULL
                           OR node.session_id <> $exclude_session)
                    RETURN node.turn_id AS turn_id, node.session_id AS session_id,
                           node.timestamp AS timestamp, node.user_message AS user_message,
                           node.assistant_response AS assistant_response,
                           node.properties AS properties
                    ORDER BY score DESC
                    LIMIT $candidates
                    """,
                    parameters=params,
                )
                return list(await result.data())
        except Exception as e:
            log.warning(
                "message_passages_query_failed",
                error_type=type(e).__name__,
                trace_id=trace_id,
            )
            raise RecallArmFailedError(f"message passage search: {type(e).__name__}") from e

    async def _message_pieces(
        self,
        query_text: str,
        *,
        exclude_session_id: str | None,
        hard_recency_days: int | None,
        trace_id: str | None,
        user_id: UUID | None,
        authenticated: bool,
    ) -> tuple[list[Piece], int, int]:
        """Cut the messages of the best turns of a question into passages, redacted (FRE-2001).

        Args:
            query_text: The question.
            exclude_session_id: The session of the current conversation.
            hard_recency_days: An explicit time window in days, or ``None``.
            trace_id: Request trace id for log correlation.
            user_id: Authenticated user UUID for visibility and ownership.
            authenticated: Whether the request carries a verified identity.

        Returns:
            The passages of every candidate turn, the number of candidate turns, and the number of
            messages that the redaction filter refused.

        Raises:
            RecallArmFailedError: The index query did not complete.
        """
        rows = await self.message_candidate_turns(
            query_text,
            exclude_session_id=exclude_session_id,
            trace_id=trace_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        epoch = datetime.fromtimestamp(0, timezone.utc)
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=hard_recency_days)
            if hard_recency_days
            else None
        )
        pieces: list[Piece] = []
        redaction_failures = 0
        for row in rows:
            when = _parse_iso(row.get("timestamp"), fallback=epoch)
            if cutoff is not None and when < cutoff:
                continue
            web = _used_web_tool(row.get("properties"))
            for role, message in (
                ("user", row.get("user_message")),
                ("assistant", row.get("assistant_response")),
            ):
                if not message or not isinstance(message, str):
                    continue
                try:
                    # Redact the whole message first: a cut can split a secret and hide it.
                    redacted = _redact_message(message)
                except ValueError:
                    # The filter failed: the message gives no passage, the others still do.
                    redaction_failures += 1
                    continue
                for index, text in enumerate(cut_passages(redacted)):
                    pieces.append(
                        Piece(
                            turn_id=str(row["turn_id"]),
                            session_id=str(row.get("session_id") or ""),
                            timestamp=when,
                            role="user" if role == "user" else "assistant",
                            index=index,
                            text=text,
                            web_text_possible=web and role == "assistant",
                        )
                    )
        return pieces, len(rows), redaction_failures

    @_blind_to_probe(list)
    async def message_pieces(
        self,
        query_text: str,
        *,
        exclude_session_id: str | None = None,
        hard_recency_days: int | None = None,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[Piece]:
        """Return every passage of the best turns of a question, before the choice (FRE-2002).

        :meth:`search_message_passages` chooses among them alone. The caller that shares the space
        of the result with facts (:func:`~personal_agent.memory.facts.fill_result`) chooses itself.
        The guards are those of :meth:`search_message_passages`.

        Args:
            query_text: The question. Lucene special characters are escaped.
            exclude_session_id: The session of the current conversation.
            hard_recency_days: An explicit time window in days, or ``None`` for all history.
            trace_id: Request trace id for log correlation.
            user_id: Authenticated user UUID for visibility and ownership (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            The passages, not ranked. Empty when nothing matches.

        Raises:
            RecallArmFailedError: The index query did not complete.
        """
        pieces, _turns, _failures = await self._message_pieces(
            query_text,
            exclude_session_id=exclude_session_id,
            hard_recency_days=hard_recency_days,
            trace_id=trace_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        return pieces

    @_blind_to_probe(list)
    async def search_message_passages(
        self,
        query_text: str,
        *,
        exclude_session_id: str | None = None,
        hard_recency_days: int | None = None,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[Piece]:
        """Find the passages of the original messages that fit a question (FRE-2001).

        The full-text index ``turn_message_fulltext`` brings the best turns
        (:meth:`message_candidate_turns`). Each message of a turn is redacted, then cut into
        passages of about 1,100 characters, and the passages are ranked with the plain word
        ranking of the study of FRE-1986. The best fill about 11,000 characters.

        Args:
            query_text: The question. Lucene special characters are escaped.
            exclude_session_id: The session of the current conversation: the model has it already.
            hard_recency_days: An explicit time window in days, or ``None`` for all history.
            trace_id: Request trace id for log correlation.
            user_id: Authenticated user UUID for visibility and ownership (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            The chosen passages in time order. Empty when the service is disconnected, the query
            holds no word, the caller has no ``user_id``, or nothing matches.

        Raises:
            RecallArmFailedError: The index query did not complete.
        """
        started = time.perf_counter()
        pieces, turns, redaction_failures = await self._message_pieces(
            query_text,
            exclude_session_id=exclude_session_id,
            hard_recency_days=hard_recency_days,
            trace_id=trace_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        chosen = select_passages(pieces, query_text)
        log.info(
            "message_passages_search_completed",
            trace_id=trace_id,
            passage_turns=turns,
            passages_considered=len(pieces),
            passages_chosen=len(chosen),
            passages_chars=sum(len(p.text) for p in chosen),
            passages_redaction_failures=redaction_failures,
            passages_ms=round((time.perf_counter() - started) * 1000),
        )
        return chosen

    async def _dense_vector_search_ranked(
        self,
        session: Any,
        embedding: list[float],
        top_k: int,
        vis_frag: str,
        vis_params: dict[str, Any],
    ) -> list[RankedResult]:
        """Run the entity_embedding ANN search, ranked by descending similarity.

        The "dense arm" the multi-query wrapper fans paraphrases through.

        Args:
            session: Active Neo4j async session.
            embedding: Query embedding vector; a zero vector short-circuits to [].
            top_k: Max candidates to retrieve.
            vis_frag: Visibility WHERE fragment (see _build_visibility_filter).
            vis_params: Params for vis_frag.

        Returns:
            RankedResult list, 1-based rank, item_id = Entity elementId. Rows below
            the ``recall_similarity_floor`` noise guard are dropped before ranking
            (ADR-0103 §4 per-arm guard / FRE-724); with the floor at its 0.0 default
            this is a no-op.
        """
        if not any(x != 0.0 for x in embedding):
            return []
        result = await session.run(
            f"""
            CALL db.index.vector.queryNodes('entity_embedding', $top_k, $embedding)
            YIELD node, score
            WITH node, score
            WHERE {vis_frag}
            RETURN elementId(node) AS item_id, score
            ORDER BY score DESC
            """,
            parameters={"top_k": top_k, "embedding": embedding, **vis_params},
        )
        rows = await result.data()
        floor = get_settings().recall_similarity_floor
        kept = [r for r in rows if r.get("score") is not None and float(r["score"]) >= floor]
        return [RankedResult(item_id=r["item_id"], rank=i + 1) for i, r in enumerate(kept)]

    async def dense_recall_arm(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """Dense vector recall arm (ADR-0104 / FRE-724).

        The baseline arm: embed ``query_text`` and rank ``entity_embedding`` ANN
        hits, applying the ``recall_similarity_floor`` noise guard. Used by the
        multi-path core as the dense signal when the multi-query arm is off (the
        multi-query arm subsumes the original-query dense pass). Fails open to an
        empty list — never hard-fails recall.

        Args:
            query_text: Free-text query.
            limit: Max hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked list of RankedResult (best-first, 1-based rank, entity kind).
            Empty when disconnected, the query is empty, embedding fails, or
            nothing clears the floor.
        """
        try:
            return await self._dense_recall_arm_strict(
                query_text,
                limit=limit,
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception as exc:
            log.warning(
                "dense_recall_arm_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            return []

    async def _dense_recall_arm_strict(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """The dense arm, raising its cause instead of swallowing it (FRE-1476, ADR-0148 D1).

        The multi-path core calls this one so a failure lands in
        ``MultiPathRecallResult.arms_failed``; :meth:`dense_recall_arm` keeps the
        documented fail-open contract for every other caller. The split exists because a
        failure returned as ``[]`` is the same value as an honest empty result, and the
        turn cannot claim absence on an arm that did not complete.

        **A zero embedding is the ordinary failure shape, not an edge case.**
        ``generate_embedding`` catches every provider exception and returns a zero vector
        (``memory/embeddings.py``), which ``_dense_vector_search_ranked`` then
        short-circuits to ``[]``. So merely raising the exceptions this method used to
        catch would still report a clean empty result on a dead embedder. Blank query text
        is rejected above before any embedding, so a zero vector here has one cause.

        Args:
            query_text: Free-text query.
            limit: Max hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked list of RankedResult (best-first, 1-based rank, entity kind). Empty
            when disconnected, the query is empty, or nothing clears the floor — each an
            outcome, never a failure.

        Raises:
            RecallArmFailedError: The embedder returned no usable vector.
            Exception: Whatever the embedding call or the vector search raised.
        """
        if not self.connected or not self.driver or not query_text.strip():
            return []
        current_settings = get_settings()
        top_k = limit if limit is not None else current_settings.multipath_arm_top_k
        embedding = await generate_embedding(
            query_text, mode="query", trace_id=trace_id, session_id=session_id
        )
        if not any(x != 0.0 for x in embedding):
            log.warning(
                "dense_recall_arm_embed_failed",
                reason="zero_embedding",
                trace_id=trace_id,
                session_id=session_id,
            )
            raise RecallArmFailedError("dense recall arm: the embedder returned a zero vector")
        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        async with self.driver.session() as session:
            ranked = await self._dense_vector_search_ranked(
                session, embedding, top_k, vis_frag, vis_params
            )
        log.info(
            "dense_recall_arm_completed",
            arm="dense",
            hit_count=len(ranked),
            trace_id=trace_id,
            session_id=session_id,
        )
        return ranked

    async def _multipath_fused_recall(
        self,
        query_text: str,
        *,
        path: str,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> MultiPathRecallResult:
        """Shared multi-path recall core (ADR-0104 seam owner / FRE-724).

        Runs the v1 arms in parallel, fuses them by Reciprocal Rank Fusion, caps
        the fused set to the reranker input cap, reranks that capped set, and
        applies the soft operating point. Every recall path routes through this
        one core (behind ``multipath_recall_enabled``); each adapts the returned
        ``MultiPathRecallResult`` to its own shape.

        The v1 arm set is dense + lexical + multi-query (design spec §2), plus the
        optional structural arm (ADR-0104 AC-4 / FRE-707, wired in FRE-866) — a
        plain closed-axis (recency-ordered) scan with no caller-supplied predicate,
        since this core has no source for type/class/anchor filters from a raw
        ``query_text``. The multi-query arm subsumes the original-query dense pass,
        so the standalone dense arm runs only when multi-query is off — never
        double-counting the original query's agreement. The noise-guard floor
        lives inside the dense arm (ADR-0103 §4); this core never applies a score
        threshold to the fused or reranked set — the reranker orders, it does not
        gate (AC-5).

        Args:
            query_text: Free-text recall query.
            path: Which recall path the core serves ("broad"/"entity"/"proactive")
                — telemetry only.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            The fused + reranked candidates (ordered, deduped, ≤ the input cap)
            with the AC-1/AC-6 telemetry (arms executed/failed, per-arm counts,
            fused-set size, path).
        """
        current_settings = get_settings()

        arm_kwargs: dict[str, Any] = {
            "trace_id": trace_id,
            "session_id": session_id,
            "user_id": user_id,
            "authenticated": authenticated,
        }
        arm_names: list[str] = []
        arm_coros: list[Any] = []
        # Every arm below is gathered by its private "_strict" sibling (FRE-1476,
        # FRE-1481): the gather below turns a raise into an arms_failed entry, which is
        # the only way this core learns that an arm did not complete. The fail-open
        # public methods would report a failure as an empty result, indistinguishable
        # from finding nothing.
        if current_settings.multiquery_arm_enabled:
            arm_names.append("multi_query")
            arm_coros.append(self._multi_query_recall_arm_strict(query_text, **arm_kwargs))
        else:
            arm_names.append("dense")
            arm_coros.append(self._dense_recall_arm_strict(query_text, **arm_kwargs))
        if current_settings.lexical_arm_enabled:
            arm_names.append("lexical")
            arm_coros.append(self._lexical_recall_arm_strict(query_text, **arm_kwargs))
        if current_settings.structural_arm_enabled:
            arm_names.append("structural")
            arm_coros.append(self._structural_recall_arm_ranked_strict(**arm_kwargs))

        arm_results = await asyncio.gather(*arm_coros, return_exceptions=True)

        arm_rankings: list[list[RankedResult]] = []
        arms_failed: list[str] = []
        per_arm_counts: dict[str, int] = {}
        for name, res in zip(arm_names, arm_results, strict=True):
            if isinstance(res, BaseException):
                arms_failed.append(name)
                per_arm_counts[name] = 0
                log.warning(
                    "multipath_arm_failed",
                    arm=name,
                    error=str(res),
                    trace_id=trace_id,
                    session_id=session_id,
                )
                continue
            per_arm_counts[name] = len(res)
            if res:
                arm_rankings.append(res)

        fused = reciprocal_rank_fusion(arm_rankings, k=current_settings.multipath_rrf_k)
        capped = fused[: current_settings.reranker_input_cap]
        items = await self._rerank_fused_items(
            query_text,
            capped,
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
        )

        log.info(
            "multipath_recall",
            path=path,
            arms_executed=arm_names,
            arms_failed=arms_failed,
            per_arm_counts=per_arm_counts,
            fused_set_size=len(capped),
            reranked=bool(items) and current_settings.reranker_enabled,
            trace_id=trace_id,
            session_id=session_id,
        )

        return MultiPathRecallResult(
            items=items,
            arms_executed=arm_names,
            arms_failed=arms_failed,
            per_arm_counts=per_arm_counts,
            fused_set_size=len(capped),
            path=path,
        )

    async def _resolve_item_texts(
        self,
        items: Sequence[FusedResult],
        *,
        trace_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> dict[str, str]:
        """Fetch rerank doc text for a heterogeneous fused set, keyed by item_id.

        Entities (elementId) resolve to ``name + description``; turns (turn_id)
        resolve to ``summary`` (falling back to ``user_message``). Missing items
        simply have no entry — the caller substitutes an empty document so the
        reranker still scores (and never drops) them.

        Args:
            items: The capped fused set to resolve.
            trace_id: Request trace id for event correlation.
            user_id: Authenticated user UUID; an entity text holds only the description that
                this reader may see (FRE-674), so another user's private description never
                decides the rank.
            authenticated: Whether the request carries a verified identity.

        Returns:
            Map of item_id → document text (may omit ids with no matching node).
        """
        texts: dict[str, str] = {}
        if not self.driver or not items:
            return texts
        _, vis_params = _build_visibility_filter("e", user_id, authenticated)
        entity_ids = [it.item_id for it in items if it.kind == "entity"]
        turn_ids = [it.item_id for it in items if it.kind == "turn"]
        try:
            async with self.driver.session() as session:
                if entity_ids:
                    r = await session.run(
                        f"""
                        UNWIND $ids AS eid
                        MATCH (e:Entity) WHERE elementId(e) = eid
                        RETURN eid AS id,
                               coalesce(e.name, '') + ' '
                                   + coalesce({_entity_description_expr("e")}, '') AS text
                        """,
                        ids=entity_ids,
                        **vis_params,
                    )
                    for row in await r.data():
                        texts[row["id"]] = row["text"]
                if turn_ids:
                    r = await session.run(
                        """
                        UNWIND $ids AS tid
                        MATCH (t:Turn {turn_id: tid})
                        RETURN tid AS id, coalesce(t.summary, t.user_message, '') AS text
                        """,
                        ids=turn_ids,
                    )
                    for row in await r.data():
                        texts[row["id"]] = row["text"]
        except Exception as exc:
            log.warning(
                "multipath_resolve_texts_failed",
                error=str(exc),
                trace_id=trace_id,
            )
        return texts

    async def _rerank_fused_items(
        self,
        query_text: str,
        fused_items: Sequence[FusedResult],
        *,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[FusedResult]:
        """Rerank the capped fused set as a soft ordering signal (AC-5).

        Every item is scored (``top_k = len(docs)``) and the set is reordered by
        rerank score; items the reranker omits keep fused order after the scored
        ones. The reranker never drops an item — a disabled/failed/empty reranker
        returns the fused order unchanged. It orders; it does not gate.

        FRE-1479 (ADR-0148 D4): a scored item now also *carries* the score and the
        model that produced it, on ``rerank_score``/``rerank_model``. Before this the
        scores went into a local map, were used to sort, and were discarded — so the
        admission boundary one layer up had nothing to gate on and admitted on rank
        order. Nothing about the ordering contract changes: this method still applies
        no threshold and still returns every item it was given (ADR-0103 §4,
        ADR-0104 AC-5). It stops discarding the number it ordered by, and that is all.

        An item keeps ``rerank_score=None`` whenever no model scored it — the reranker
        disabled, a blank query, one item or fewer, the call raising, an empty response,
        or an index the response simply omitted. ``rerank()`` itself never raises and
        never returns empty: it degrades to a passthrough whose scores are rank order
        and whose ``model_id`` is None, and those are filtered out here rather than
        recorded as measurements.

        Args:
            query_text: The recall query the reranker scores against.
            fused_items: The capped fused set (already RRF-ordered).
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID; the entity text holds only the description that
                this reader may see (FRE-674).
            authenticated: Whether the request carries a verified identity.

        Returns:
            The fused items, reordered by rerank score; a permutation of the input
            (never a subset). Scored items carry their score and its provenance.
        """
        current_settings = get_settings()
        items = list(fused_items)
        if not current_settings.reranker_enabled or not query_text or len(items) <= 1:
            return items

        texts = await self._resolve_item_texts(
            items, trace_id=trace_id, user_id=user_id, authenticated=authenticated
        )
        docs = [texts.get(it.item_id, "") for it in items]
        try:
            from personal_agent.memory.reranker import rerank  # noqa: PLC0415

            rerank_results = await rerank(
                query=query_text,
                documents=docs,
                top_k=len(docs),
                trace_id=trace_id,
                session_id=session_id,
            )
        except Exception as exc:
            log.warning(
                "multipath_rerank_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            return items
        if not rerank_results:
            return items

        # A passthrough result carries model_id=None and a score that is a function of
        # rank position alone (reranker.py::_passthrough). Admitting it here would let a
        # silently degraded reranker supply "relevance" that is really rank order — the
        # FRE-1170 pathology — so an unattributed result orders but never scores.
        from personal_agent.memory.reranker import measured_scores  # noqa: PLC0415

        scored = measured_scores(rerank_results, len(items))
        ordering: dict[int, float] = {
            rr.index: rr.score for rr in rerank_results if 0 <= rr.index < len(items)
        }
        scored_order = sorted(ordering, key=lambda i: (-ordering[i], i))
        unscored_order = [i for i in range(len(items)) if i not in ordering]
        return [
            (
                replace(items[i], rerank_score=scored[i].score, rerank_model=scored[i].model)
                if i in scored
                else items[i]
            )
            for i in [*scored_order, *unscored_order]
        ]

    async def _multipath_broad_entities(
        self,
        query_text: str,
        *,
        limit: int,
        entity_types: list[str] | None,
        user_id: UUID | None,
        authenticated: bool,
        trace_id: str | None,
        session_id: str | None,
    ) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
        """Resolve the multi-path fused set into the broad path's entity payload.

        Runs the shared core (path="broad"), then maps its ordered fused items back
        to ``{name, type, description, mentions}`` entity dicts in fused-rank order:
        entity items resolve to themselves; turn items (surfaced by the lexical arm)
        expand to the entities they discuss. Deduped by name (first — highest fused
        rank — wins), optionally filtered to ``entity_types``, and capped to ``limit``.

        Args:
            query_text: The recall query.
            limit: Max entities to return.
            entity_types: Optional type filter (applied in Python; None = all types).
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.

        Returns:
            Entity dicts ordered by fused rank in the broad payload shape, paired with
            the arms and resolution steps that did not run to completion (FRE-1476).
            The second element is empty only when the whole path completed — an empty
            entity list alone cannot say that, which is what ADR-0148 D1 exists to fix.
        """
        recall = await self._multipath_fused_recall(
            query_text,
            path="broad",
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        arms_failed = tuple(recall.arms_failed)
        if not recall.items or not self.driver:
            return [], arms_failed

        entity_ids = [it.item_id for it in recall.items if it.kind == "entity"]
        turn_ids = [it.item_id for it in recall.items if it.kind == "turn"]
        vis_e, vis_params = _build_entity_read_filter("e", user_id, authenticated)
        # The mentions of an entity are the turns that the reader may read, not those of all users.
        vis_mt, _ = _build_visibility_filter("mt", user_id, authenticated)

        by_entity_id: dict[str, dict[str, Any]] = {}
        by_turn_id: dict[str, list[dict[str, Any]]] = {}
        try:
            async with self.driver.session() as session:
                if entity_ids:
                    r = await session.run(
                        f"""
                        UNWIND $ids AS eid
                        MATCH (e:Entity) WHERE elementId(e) = eid AND {vis_e}
                        OPTIONAL MATCH (e)<-[:DISCUSSES]-(mt:Turn)
                        WHERE {vis_mt}
                        OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                        WITH eid, e, count(DISTINCT mt) AS mentions,
                             collect(DISTINCT src.referent) AS refs
                        RETURN eid AS id, e.name AS name, e.entity_type AS type,
                               {_entity_description_expr("e")} AS description,
                               mentions,
                               e.provenance_state AS provenance_state,
                               e.extractor_model AS extractor_model,
                               CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                               CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                               CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END
                                   AS source_referents
                        """,
                        ids=entity_ids,
                        **vis_params,
                    )
                    for row in await r.data():
                        by_entity_id[row["id"]] = {
                            "name": row["name"],
                            "type": row["type"],
                            "description": row["description"],
                            "mentions": row["mentions"],
                            "first_seen": row.get("first_seen"),
                            "last_seen": row.get("last_seen"),
                            "provenance_state": row["provenance_state"],
                            "extractor_model": row["extractor_model"],
                            "source_referents": [ref for ref in row["source_referents"] if ref],
                        }
                if turn_ids:
                    r = await session.run(
                        f"""
                        UNWIND $ids AS tid
                        MATCH (t:Turn {{turn_id: tid}})-[:DISCUSSES]->(e:Entity)
                        WHERE {vis_e}
                        OPTIONAL MATCH (e)<-[:DISCUSSES]-(mt:Turn)
                        WHERE {vis_mt}
                        OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                        WITH tid, e, count(DISTINCT mt) AS mentions,
                             collect(DISTINCT src.referent) AS refs
                        RETURN tid AS id, e.name AS name, e.entity_type AS type,
                               {_entity_description_expr("e")} AS description,
                               mentions,
                               e.provenance_state AS provenance_state,
                               e.extractor_model AS extractor_model,
                               CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                               CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                               CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END
                                   AS source_referents
                        """,
                        ids=turn_ids,
                        **vis_params,
                    )
                    for row in await r.data():
                        by_turn_id.setdefault(row["id"], []).append(
                            {
                                "name": row["name"],
                                "type": row["type"],
                                "description": row["description"],
                                "mentions": row["mentions"],
                                "first_seen": row.get("first_seen"),
                                "last_seen": row.get("last_seen"),
                                "provenance_state": row["provenance_state"],
                                "extractor_model": row["extractor_model"],
                                "source_referents": [ref for ref in row["source_referents"] if ref],
                            }
                        )
        except Exception as exc:
            log.warning(
                "multipath_broad_resolve_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            # FRE-1476: the resolution step is a producing step like any arm. Returning a
            # bare [] here discarded both this failure and the fused set the core had
            # already established, so the turn read as "recall found nothing".
            return [], (*arms_failed, "broad_resolve")

        ordered: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in recall.items:
            resolved = (
                [by_entity_id[item.item_id]]
                if item.kind == "entity" and item.item_id in by_entity_id
                else by_turn_id.get(item.item_id, [])
            )
            for ent in resolved:
                name = ent.get("name")
                if not name or name in seen_names:
                    continue
                if entity_types and ent.get("type") not in entity_types:
                    continue
                seen_names.add(name)
                # FRE-1479 (ADR-0148 D4): carry the fused item's reranker score to the
                # admission boundary, which had no relevance value to gate on and
                # therefore admitted on fused rank order. A turn item expanding to
                # several entities gives each the *turn's* score, because the turn's
                # document is what the reranker read. Name-dedup keeps the first
                # occurrence, which is the highest-ranked, so the retained score is the
                # highest. A new dict rather than a mutation: `by_entity_id` values are
                # shared, and stamping one in place would be an aliasing bug waiting for
                # the first caller that resolves an id twice.
                ordered.append(
                    {
                        **ent,
                        "relevance_score": item.rerank_score,
                        "relevance_model": item.rerank_model,
                    }
                )
                if len(ordered) >= limit:
                    return ordered, arms_failed
        return ordered, arms_failed

    async def get_turn_places(self, turn_ids: Sequence[str]) -> dict[str, RecalledPlace]:
        """Return where and when each of the given turns took place (FRE-1884).

        Read through the ``OCCURRED_AT`` edge of each turn. A turn with no stored place, no
        town and no local time is absent from the result. A failure gives an empty result:
        the place is an addition to a recall and never a reason to lose the recall.

        Args:
            turn_ids: The turns that a recall returned.

        Returns:
            Turn id to its stored place.
        """
        if not turn_ids or not self.connected or not self.driver:
            return {}
        places: dict[str, RecalledPlace] = {}
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    """
                    UNWIND $ids AS tid
                    MATCH (t:Turn {turn_id: tid})
                    OPTIONAL MATCH (t)-[:OCCURRED_AT]->(l:Location)
                    RETURN t.turn_id AS id, l.city AS town, l.country AS country,
                           t.local_time AS local_time, t.timezone AS timezone,
                           l.latitude AS latitude, l.longitude AS longitude
                    """,
                    ids=list(turn_ids),
                )
                rows = await result.data()
            for row in rows:
                if not (
                    row.get("town") or row.get("local_time") or row.get("latitude") is not None
                ):
                    continue
                places[row["id"]] = RecalledPlace(
                    town=row.get("town"),
                    country=row.get("country"),
                    local_time=row.get("local_time"),
                    timezone=row.get("timezone"),
                    latitude=row.get("latitude"),
                    longitude=row.get("longitude"),
                )
        except Exception as exc:
            log.warning("turn_places_read_failed", error_type=type(exc).__name__)
            return {}
        return places

    async def _with_turn_places(self, conversations: list[TurnNode]) -> list[TurnNode]:
        """Return the conversations with the stored place of each (FRE-1884).

        The order and the set are unchanged.

        Args:
            conversations: The turns that a recall returned.

        Returns:
            Copies that carry ``place`` where the graph holds one.
        """
        places = await self.get_turn_places([c.turn_id for c in conversations])
        if not places:
            return conversations
        return [
            c.model_copy(update={"place": places[c.turn_id]}) if c.turn_id in places else c
            for c in conversations
        ]

    @staticmethod
    def _distances_from_here(conversations: Sequence[TurnNode]) -> dict[str, float]:
        """Return the distance in km from the place of this turn to each recalled turn.

        Empty when this turn has no place. That is the case where the order must stay as it
        is today. A recalled turn with no stored coordinates is absent.

        Args:
            conversations: Turns that carry ``place`` (see ``_with_turn_places``).

        Returns:
            Turn id to distance in km.
        """
        here = current_turn_place.get()
        if here is None or here.latitude is None or here.longitude is None:
            return {}
        return {
            c.turn_id: haversine_km(
                here.latitude, here.longitude, c.place.latitude, c.place.longitude
            )
            for c in conversations
            if c.place is not None
            and c.place.latitude is not None
            and c.place.longitude is not None
        }

    def _order_turns_by_place(
        self,
        conversations: list[TurnNode],
        relevance_scores: Mapping[str, float],
        relevance_values: Mapping[str, RelevanceValue],
        *,
        trace_id: str | None,
    ) -> list[TurnNode]:
        """Reorder the recalled turns by relevance plus a bounded place gain (FRE-1884).

        Runs after the rerank and after the choice of the result set, so it changes neither
        the set nor any relevance value that a gate reads. It only reorders turns whose
        relevance is close (see ``place_proximity``). A turn without a place returns the
        order unchanged.

        Args:
            conversations: The result set, with ``place``, in recall order.
            relevance_scores: Fused-rank score of each turn.
            relevance_values: The reranker value of each item, keyed by kind and id.
            trace_id: Request trace identifier for log correlation.

        Returns:
            The same turns in the new order.
        """
        distances = self._distances_from_here(conversations)
        if len(conversations) < 2 or not distances:
            return conversations
        ids = [c.turn_id for c in conversations]
        reranked = {
            i: relevance_values[relevance_value_key("turn", i)].score
            for i in ids
            if relevance_value_key("turn", i) in relevance_values
        }
        # One score space for the whole set: reranker scores when every turn has one, else rank.
        scores = reranked if len(reranked) == len(ids) else dict(relevance_scores)
        order = reorder_by_proximity(ids, scores, distances)
        by_id = {c.turn_id: c for c in conversations}
        if order != ids:
            log.info(
                "place_proximity_reordered",
                trace_id=trace_id,
                candidates=len(ids),
                with_place=len(distances),
                moved=sum(1 for a, b in zip(ids, order, strict=True) if a != b),
            )
        return [by_id[i] for i in order]

    @staticmethod
    def _turn_node_from_node(node: Any) -> TurnNode:
        """Build a TurnNode from a raw Neo4j Turn node (shared resolver helper)."""
        turn_id = node.get("turn_id") or node.get("conversation_id", "")
        return TurnNode(
            turn_id=turn_id,
            trace_id=node.get("trace_id"),
            session_id=node.get("session_id"),
            sequence_number=node.get("sequence_number", 0),
            timestamp=datetime.fromisoformat(node.get("timestamp", datetime.utcnow().isoformat())),
            summary=node.get("summary"),
            user_message=node.get("user_message", ""),
            assistant_response=node.get("assistant_response"),
            key_entities=node.get("key_entities", []),
            properties=orjson.loads(node.get("properties", "{}"))
            if isinstance(node.get("properties"), str)
            else node.get("properties", {}),
        )

    async def _multipath_query_memory(
        self,
        query: "MemoryQuery",
        query_text: str,
        *,
        access_context: AccessContext,
        trace_id: str | None,
        session_id: str | None,
        user_id: UUID | None,
        authenticated: bool,
    ) -> "MemoryQueryResult":
        """Entity-name path convergence onto the multi-path core (FRE-724).

        Runs the shared fused+reranked core (path="entity") and resolves its
        ordered items into the ``MemoryQueryResult`` turn/entity sets: turn items
        resolve to their TurnNode, entity items resolve to their own EntityNode
        (FRE-1021 -- entity items previously expanded into their most-recent turns
        instead, so ``entities`` was always empty regardless of fusion rank).
        Both kinds share one rank-ordered ``query.limit`` budget, walked in fused
        order, so which kind fills a given slot follows the fused rank rather than
        being pre-allocated to turns. Relevance scores are the fused rank
        normalised to (0, 1], keyed by turn_id only (unchanged contract). A
        duplicate or unresolved item (visibility-filtered, or a stale fused id)
        does not consume a budget slot -- resolution keeps scanning to backfill.

        Args:
            query: The original memory query (for the result limit + access event).
            query_text: The recall query text.
            access_context: Typed access context (ADR-0042).
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            MemoryQueryResult with fused+reranked conversations, entities, and
            rank-derived relevance scores.
        """
        recall = await self._multipath_fused_recall(
            query_text,
            path="entity",
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        conversations: list[TurnNode] = []
        entities: list[EntityNode] = []
        relevance_scores: dict[str, float] = {}
        # FRE-1480 (ADR-0148 D4): the reranker's own score, kept separate from the fused-rank
        # map above because the two are different facts. Keyed `entity:<name>` /
        # `turn:<turn_id>` -- `EntityNode.entity_id` is the entity's name, so the two
        # identifier spaces are not disjoint and one kind could otherwise take the other's
        # provenance.
        relevance_values: dict[str, RelevanceValue] = {}
        # FRE-1476: the arms the core could not run, plus any resolution step below.
        arms_failed: list[str] = list(recall.arms_failed)
        if recall.items and self.driver:
            turns_by_id, entities_by_id, resolve_failed = await self._resolve_fused_turns(
                recall.items,
                user_id=user_id,
                authenticated=authenticated,
                trace_id=trace_id,
            )
            if resolve_failed:
                arms_failed.append("entity_resolve")
            seen_turns: set[str] = set()
            seen_entities: set[str] = set()
            total = len(recall.items)
            for position, item in enumerate(recall.items):
                if item.kind == "turn":
                    turn = turns_by_id.get(item.item_id)
                    # FRE-658: the fused arms take no recency predicate, so an
                    # explicit caller-supplied hard window is enforced here as a
                    # post-recall filter. No-op when hard_recency_days is None
                    # (AC-1a).
                    if turn and not _filter_turns_by_hard_recency([turn], query.hard_recency_days):
                        continue
                    if not turn or turn.turn_id in seen_turns:
                        continue
                    seen_turns.add(turn.turn_id)
                    conversations.append(turn)
                    relevance_scores[turn.turn_id] = (total - position) / total
                    _record_relevance_value(relevance_values, "turn", turn.turn_id, item)
                elif item.kind == "entity":
                    entity = entities_by_id.get(item.item_id)
                    if entity and not _filter_entities_by_hard_recency(
                        [entity], query.hard_recency_days
                    ):
                        continue
                    if not entity or entity.entity_id in seen_entities:
                        continue
                    seen_entities.add(entity.entity_id)
                    entities.append(entity)
                    _record_relevance_value(relevance_values, "entity", entity.entity_id, item)
                if len(conversations) + len(entities) >= query.limit:
                    break

        # FRE-1884: where and when each turn took place, then a bounded reorder by the place of
        # this turn. After the rerank and the result limit: the set and every gate value stay.
        conversations = await self._with_turn_places(conversations)
        conversations = self._order_turns_by_place(
            conversations, relevance_scores, relevance_values, trace_id=trace_id
        )

        accessed_entity_ids = list(query.entity_names or [])
        for conversation in conversations:
            accessed_entity_ids.extend(conversation.key_entities or [])
        accessed_entity_ids.extend(entity.entity_id for entity in entities)
        accessed_entity_ids = list(dict.fromkeys(accessed_entity_ids))

        log.info(
            "memory_query_completed",
            query_params=["multipath"],
            result_count=len(conversations) + len(entities),
            trace_id=trace_id,
            session_id=session_id,
        )
        if (
            settings.freshness_enabled
            and accessed_entity_ids
            and trace_id
            and not is_probe_turn()  # FRE-1886: a probe recall leaves freshness alone
        ):
            event = MemoryAccessedEvent(
                entity_ids=accessed_entity_ids,
                relationship_ids=[],
                access_context=access_context,
                query_type="query_memory_multipath",
                trace_id=trace_id,
                session_id=session_id,
                source_component="memory.service",
            )
            bus = get_event_bus()
            try:
                await bus.publish(STREAM_MEMORY_ACCESSED, event)
            except Exception as pub_exc:
                log.warning(
                    "memory_access_event_publish_failed",
                    error=str(pub_exc),
                    event_id=event.event_id,
                    trace_id=trace_id,
                )
        return MemoryQueryResult(
            conversations=conversations,
            entities=entities,
            relevance_scores=relevance_scores,
            relevance_values=relevance_values,
            # FRE-1480: this branch is the reranking one, so the boundary's bound describes
            # the set it is about to gate. The legacy branch below leaves this False.
            relevance_scored=True,
            arms_failed=arms_failed,
        )

    async def _resolve_fused_turns(
        self,
        items: Sequence[FusedResult],
        *,
        user_id: UUID | None,
        authenticated: bool,
        trace_id: str | None,
    ) -> tuple[dict[str, TurnNode], dict[str, EntityNode], bool]:
        """Resolve a fused set into TurnNodes and EntityNodes for the entity-name path.

        FRE-1021: an entity-kind fused item resolves to the Entity node itself
        (name/entity_type/description/mention_count), not to its own recent turns
        -- the prior behaviour silently discarded the entity's identity and made
        ``MemoryQueryResult.entities`` structurally unreachable via this path.

        Args:
            items: The capped fused set.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.
            trace_id: Request trace id for event correlation.

        Returns:
            Tuple of (turn_id -> TurnNode, entity elementId -> EntityNode, resolution
            failed). The third element is True when the read did not complete
            (ADR-0148 D1, FRE-1476) — the maps may still hold whatever resolved before
            the failure, and an empty pair alone cannot say which case it is.
        """
        by_turn: dict[str, TurnNode] = {}
        by_entity: dict[str, EntityNode] = {}
        if not self.driver or not items:
            return by_turn, by_entity, False
        entity_ids = [it.item_id for it in items if it.kind == "entity"]
        turn_ids = [it.item_id for it in items if it.kind == "turn"]
        vis_t, vis_params_t = _build_visibility_filter("t", user_id, authenticated)
        vis_e, vis_params_e = _build_entity_read_filter("e", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                if turn_ids:
                    r = await session.run(
                        f"""
                        UNWIND $ids AS tid
                        MATCH (t:Turn {{turn_id: tid}}) WHERE {vis_t}
                        RETURN t
                        """,
                        ids=turn_ids,
                        **vis_params_t,
                    )
                    for row in await r.values():
                        if row and row[0]:
                            node = self._turn_node_from_node(row[0])
                            by_turn[node.turn_id] = node
                if entity_ids:
                    r = await session.run(
                        f"""
                        UNWIND $ids AS eid
                        MATCH (e:Entity) WHERE elementId(e) = eid AND {vis_e}
                        OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                        WITH eid, e, collect(DISTINCT src.referent) AS refs
                        RETURN eid AS eid, {_entity_view("e")} AS e,
                               CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END
                                   AS source_referents
                        """,
                        ids=entity_ids,
                        **vis_params_e,
                    )
                    for row in await r.values():
                        eid, node_raw, referents = row[0], row[1], row[2]
                        if node_raw:
                            by_entity[eid] = _entity_node_from_record(
                                node_raw,
                                source_referents=[ref for ref in (referents or []) if ref],
                            )
        except Exception as exc:
            log.warning(
                "multipath_resolve_turns_failed",
                error=str(exc),
                trace_id=trace_id,
            )
            # FRE-1476: the partial maps are kept, as before — but the caller is told the
            # step did not complete, so an empty result stops reading as honest absence.
            return by_turn, by_entity, True
        return by_turn, by_entity, False

    async def multi_query_recall_arm(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """Multi-query paraphrase recall arm (ADR-0104 / FRE-723).

        Fans the original query plus up to (multipath_paraphrase_count - 1)
        local-model paraphrases through the dense vector arm, and RRF-fuses
        the per-variant ranked lists into one. Direct mitigation for the
        open-vocabulary miss (e.g. "vision" vs. "perception") without
        write-side canonicalization. Feature-gated OFF
        (``multiquery_arm_enabled``); flag-dark until FRE-724. Degrades to
        the dense arm on the original query alone if paraphrase generation
        fails or returns nothing — never hard-fails recall.

        Args:
            query_text: Free-text query.
            limit: Max fused hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked, RRF-fused list of RankedResult (best-first). item_id is
            Entity elementId. Empty when the arm is gated off, disconnected,
            or the query is empty.
        """
        current_settings = get_settings()
        if not current_settings.multiquery_arm_enabled:
            return []
        if not self.connected or not self.driver or not query_text.strip():
            return []

        top_k = limit if limit is not None else current_settings.multipath_arm_top_k
        paraphrase_count = max(current_settings.multipath_paraphrase_count - 1, 0)
        try:
            paraphrases = await generate_query_paraphrases(
                query_text, paraphrase_count, trace_id=trace_id, session_id=session_id
            )
        except Exception as exc:
            # Defense in depth: generate_query_paraphrases already fails open
            # internally, but this arm's own contract ("must never hard-fail
            # recall") does not get to depend on a collaborator never
            # regressing that guarantee.
            log.warning(
                "multiquery_paraphrase_call_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            paraphrases = []
        variants = [query_text, *paraphrases]

        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        try:
            arm_rankings = await self._multi_query_search_variants(
                variants,
                top_k,
                vis_frag,
                vis_params,
                trace_id=trace_id,
                session_id=session_id,
                strict=False,
            )
        except Exception as exc:
            # Session acquisition/release failure (transient
            # ServiceUnavailable, pool exhaustion, etc.) must not hard-fail
            # recall — matches lexical_recall_arm / structural_recall_arm,
            # which both wrap their whole session block (master gate finding,
            # 2026-07-02). Falls through to fusion with an empty arm_rankings.
            log.error(
                "multiquery_session_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            arm_rankings = []

        return self._fuse_multi_query_variants(
            arm_rankings,
            variants,
            paraphrases,
            top_k,
            trace_id=trace_id,
            session_id=session_id,
        )

    async def _multi_query_recall_arm_strict(
        self,
        query_text: str,
        *,
        limit: int | None = None,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> list[RankedResult]:
        """The multi-query arm, raising its cause instead of swallowing it (FRE-1481, ADR-0148 D1).

        The multi-path core calls this one so a failure lands in
        ``MultiPathRecallResult.arms_failed``; :meth:`multi_query_recall_arm` keeps the
        documented fail-open contract for every other caller — including its own
        paraphrase-failure degrade-to-original-query behavior, which this strict
        sibling does not share. See :meth:`_dense_recall_arm_strict` for the split's
        general rationale.

        **Granularity: any variant failing raises, not only every variant failing.**
        ADR-0148 D2 ranks a partially degraded recall as ``UNAVAILABLE``, never
        ``NOTHING_RELEVANT`` — the precedence applies below arm granularity, not
        only across arms. This also matches every other arm's existing
        all-or-nothing shape: a single dense/lexical/structural query exception
        already drops that whole arm's contribution, never a partial one. The
        public method's per-variant isolation (log, ``continue``) is unchanged and
        keeps its documented behavior; only this strict sibling, used by the
        gather, fails fast on the first bad variant — including on the paraphrase
        step itself, which the public method's own contract must keep swallowing.
        A zero-vector embedding is detected the same way
        :meth:`_dense_recall_arm_strict` detects it — ``generate_embedding`` never
        raises on a provider failure, it degrades to a zero vector, so a bare
        "stop swallowing exceptions" would not catch it.

        Args:
            query_text: Free-text query.
            limit: Max fused hits; defaults to ``multipath_arm_top_k``.
            trace_id: Request trace id for event correlation.
            session_id: Session id for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity.

        Returns:
            Ranked, RRF-fused list of RankedResult (best-first). Empty when the
            arm is gated off, disconnected, or the query is empty — each an
            outcome, never a failure.

        Raises:
            RecallArmFailedError: Paraphrase generation, a variant's embedding or
                search, or session acquisition did not complete.
        """
        current_settings = get_settings()
        if not current_settings.multiquery_arm_enabled:
            return []
        if not self.connected or not self.driver or not query_text.strip():
            return []

        top_k = limit if limit is not None else current_settings.multipath_arm_top_k
        paraphrase_count = max(current_settings.multipath_paraphrase_count - 1, 0)
        try:
            paraphrases = await generate_query_paraphrases(
                query_text, paraphrase_count, trace_id=trace_id, session_id=session_id
            )
        except Exception as exc:
            log.warning(
                "multiquery_paraphrase_call_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            raise RecallArmFailedError(
                f"multi-query arm: paraphrase generation failed: {exc}"
            ) from exc
        variants = [query_text, *paraphrases]

        vis_frag, vis_params = _build_visibility_filter("node", user_id, authenticated)
        try:
            arm_rankings = await self._multi_query_search_variants(
                variants,
                top_k,
                vis_frag,
                vis_params,
                trace_id=trace_id,
                session_id=session_id,
                strict=True,
            )
        except RecallArmFailedError:
            raise
        except Exception as exc:
            log.error(
                "multiquery_session_failed",
                error=str(exc),
                trace_id=trace_id,
                session_id=session_id,
            )
            raise RecallArmFailedError(f"multi-query arm: {exc}") from exc

        return self._fuse_multi_query_variants(
            arm_rankings,
            variants,
            paraphrases,
            top_k,
            trace_id=trace_id,
            session_id=session_id,
        )

    async def _multi_query_search_variants(
        self,
        variants: Sequence[str],
        top_k: int,
        vis_frag: str,
        vis_params: dict[str, Any],
        *,
        trace_id: str | None,
        session_id: str | None,
        strict: bool,
    ) -> list[list[RankedResult]]:
        """Search every query variant, isolating or raising per-variant failures.

        Shared by :meth:`multi_query_recall_arm` and :meth:`_multi_query_recall_arm_strict`
        (FRE-1481) so the query logic is not duplicated — the two callers differ only in
        whether a per-variant failure is swallowed (``strict=False``: log, ``continue``,
        matching ``query_memory``'s existing per-call isolation) or raised immediately
        (``strict=True``: the first bad variant fails the whole arm, per
        :meth:`_multi_query_recall_arm_strict`'s granularity rationale).

        Raises:
            RecallArmFailedError: ``strict=True`` and a variant's embedding was a zero
                vector or its search raised.
        """
        # Both callers already guard `self.driver` before calling this helper; the
        # narrowing does not cross the method boundary, so mypy needs it restated.
        assert self.driver is not None
        arm_rankings: list[list[RankedResult]] = []
        async with self.driver.session() as session:
            for variant in variants:
                try:
                    embedding = await generate_embedding(
                        variant, mode="query", trace_id=trace_id, session_id=session_id
                    )
                    if strict and not any(x != 0.0 for x in embedding):
                        log.warning(
                            "multiquery_variant_embed_failed",
                            reason="zero_embedding",
                            trace_id=trace_id,
                            session_id=session_id,
                        )
                        raise RecallArmFailedError(
                            f"multi-query arm: the embedder returned a zero vector for variant {variant!r}"
                        )
                    ranked = await self._dense_vector_search_ranked(
                        session, embedding, top_k, vis_frag, vis_params
                    )
                except RecallArmFailedError:
                    raise
                except Exception as exc:
                    if strict:
                        raise RecallArmFailedError(
                            f"multi-query arm: variant {variant!r} failed: {exc}"
                        ) from exc
                    # Per-variant isolation: one variant's embedding/ANN
                    # failure must not zero out the other variants' results,
                    # matching query_memory's existing per-call isolation.
                    log.warning(
                        "multiquery_variant_search_failed",
                        error=str(exc),
                        trace_id=trace_id,
                        session_id=session_id,
                    )
                    continue
                if ranked:
                    arm_rankings.append(ranked)
        return arm_rankings

    def _fuse_multi_query_variants(
        self,
        arm_rankings: list[list[RankedResult]],
        variants: Sequence[str],
        paraphrases: Sequence[str],
        top_k: int,
        *,
        trace_id: str | None,
        session_id: str | None,
    ) -> list[RankedResult]:
        """RRF-fuse the per-variant rankings into the arm's RankedResult contract."""
        current_settings = get_settings()
        fused = reciprocal_rank_fusion(arm_rankings, k=current_settings.multipath_rrf_k)
        # reciprocal_rank_fusion returns list[FusedResult]; this arm's contract
        # is list[RankedResult] (matching lexical_recall_arm and the arm
        # interface FRE-724 consumes) — re-rank the fused order into
        # RankedResult.
        ranked_fused = [
            RankedResult(item_id=f.item_id, rank=i + 1) for i, f in enumerate(fused[:top_k])
        ]
        log.info(
            "multi_query_recall_arm_completed",
            arm="multi_query",
            variant_count=len(variants),
            paraphrase_count=len(paraphrases),
            hit_count=len(ranked_fused),
            trace_id=trace_id,
            session_id=session_id,
        )
        return ranked_fused

    @_blind_to_probe(
        lambda: {
            "entities": [],
            "sessions": [],
            "turns_summary": [],
            "arms_failed": ("probe_turn",),
        }
    )
    async def query_memory_broad(
        self,
        entity_types: list[str] | None = None,
        recency_days: int = 90,
        limit: int = 20,
        access_context: AccessContext = AccessContext.SEARCH,
        trace_id: str | None = None,
        session_id: str | None = None,
        user_id: UUID | None = None,
        authenticated: bool = False,
        query_text: str | None = None,
    ) -> dict[str, Any]:
        """Broad memory recall: return entities and session summaries (ADR-0025).

        Used for recall-intent queries ("what have I asked about?") where
        there are no specific entity names to search for.

        Args:
            entity_types: Optional filter e.g. ["Location", "Person"]. None = all types.
            recency_days: How far back to look.
            limit: Maximum entities to return.
            access_context: Typed context where the query originated (ADR-0042).
            trace_id: Optional request trace identifier for event correlation.
            session_id: Optional session identifier for event correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            query_text: Optional original user query text (ADR-0100 FRE-654). When
                provided and relevance_bounded_recall_enabled is on, the entity
                candidate set is the union of the recency window and the
                vector-relevant entities across all time (the 90-day cutoff is
                demoted to a ranking signal, not a hard gate). Default off / None
                reproduces legacy recency-only behaviour exactly.

        Returns:
            Dict with keys:
              - entities: list of {name, type, mentions, description}. Note: under
                the relevance-bounded path, ``mentions`` for a vector-surfaced
                out-of-window entity counts all-time turns (an ordering hint, not a
                gate), whereas non-vector entities count within the recency window.
              - sessions: list of {session_id, dominant_entities, turn_count, started_at}
              - turns_summary: list of recent turn summaries
              - arms_failed: tuple of arms or steps that did not run to completion
                (ADR-0148 D1, FRE-1476). Empty means the path completed; an empty
                ``entities`` alone never establishes that.
              - relevance_scored: whether the multi-path (reranking) branch produced this
                entity set (ADR-0148 D4, FRE-1479). False on the legacy single-path
                branch, which never reranks, so the broad-recall relevance bound --
                measured on reranker scores -- does not describe its output. Absent from
                the early-return payloads below, where it defaults to False for the same
                reason: nothing was scored.
        """
        if not self.connected or not self.driver:
            return {
                "entities": [],
                "sessions": [],
                "turns_summary": [],
                "arms_failed": ("not_connected",),
            }

        cutoff = (datetime.now(timezone.utc) - timedelta(days=recency_days)).isoformat()
        turn_vis_frag, vis_params = _build_visibility_filter("t", user_id, authenticated)
        sess_vis_frag, _ = _build_visibility_filter("s", user_id, authenticated)

        # FRE-1476: empty on the legacy path means the path completed and found nothing.
        # Every producing step below that can fail without raising appends its own name.
        arms_failed: tuple[str, ...] = ()
        current_settings = get_settings()
        relevance_bounded = current_settings.relevance_bounded_recall_enabled and bool(query_text)

        try:
            async with self.driver.session() as db_session:
                # Multi-path recall (ADR-0104 / FRE-724): behind
                # multipath_recall_enabled, the entity set is produced by the shared
                # fused+reranked core and resolved back to the broad payload shape.
                # Flag off reproduces the ADR-0100 / legacy entity path below,
                # byte-for-byte.
                # FRE-1479: which branch ran decides whether the broad-recall relevance
                # bound describes this result at all. The bound is measured on reranker
                # scores; the legacy branch below never reranks, so it produces no value
                # the bound can speak to. Recorded here, where the branch is known, rather
                # than inferred downstream from an absent key.
                relevance_scored = False
                if current_settings.multipath_recall_enabled and query_text:
                    relevance_scored = True
                    entities, arms_failed = await self._multipath_broad_entities(
                        query_text,
                        limit=limit,
                        entity_types=entity_types,
                        user_id=user_id,
                        authenticated=authenticated,
                        trace_id=trace_id,
                        session_id=session_id,
                    )
                else:
                    # Relevance-keyed candidate entities (ADR-0100): vector top-k over
                    # entity_embedding, floor-filtered. Empty when the flag is off, no
                    # query_text, or the embedding is unavailable — in which case the
                    # entity query below collapses to the legacy recency-only path.
                    relevant_entity_names: list[str] = []
                    entity_scores: dict[str, float] = {}
                    if relevance_bounded and query_text:
                        try:
                            query_embedding = await generate_embedding(
                                query_text, mode="query", trace_id=trace_id, session_id=session_id
                            )
                            if any(x != 0.0 for x in query_embedding):
                                rows = await self._query_entity_vector_candidates(
                                    db_session,
                                    query_embedding,
                                    current_settings.proactive_memory_vector_top_k,
                                    user_id,
                                    authenticated,
                                )
                                relevant_entity_names, entity_scores = _filter_entities_by_floor(
                                    rows, current_settings.recall_similarity_floor
                                )
                        except Exception as vec_exc:
                            log.warning(
                                "broad_vector_search_failed",
                                error=str(vec_exc),
                                trace_id=trace_id,
                            )

                    # Entities: legacy recency-only, or (flag on) recency-window UNION
                    # vector-relevant entities across all time, ranked by relevance.
                    if relevance_bounded:
                        entity_type_clause = (
                            "AND e.entity_type IN $entity_types\n" if entity_types else ""
                        )
                        entity_q = f"""
                            MATCH (e:Entity)<-[:DISCUSSES]-(t:Turn)
                            WHERE {turn_vis_frag}
                              {entity_type_clause}
                              AND (t.timestamp >= $cutoff OR e.name IN $relevant_entity_names)
                            OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                            WITH e, count(DISTINCT t) AS mentions,
                                 collect(DISTINCT src.referent) AS source_referents,
                                 coalesce($entity_scores[e.name], 0.0) AS escore
                            RETURN e.name AS name, e.entity_type AS type,
                                   {_entity_description_expr("e")} AS description, mentions,
                                   e.provenance_state AS provenance_state,
                                   e.extractor_model AS extractor_model,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN source_referents ELSE []
                                   END AS source_referents
                            ORDER BY escore DESC, mentions DESC LIMIT $limit
                        """
                        params: dict[str, Any] = {
                            "cutoff": cutoff,
                            "limit": limit,
                            "relevant_entity_names": relevant_entity_names,
                            "entity_scores": entity_scores,
                            **vis_params,
                        }
                        if entity_types:
                            params["entity_types"] = entity_types
                        r = await db_session.run(entity_q, **params)
                    elif entity_types:
                        entity_q = f"""
                            MATCH (e:Entity)<-[:DISCUSSES]-(t:Turn)
                            WHERE {turn_vis_frag}
                              AND e.entity_type IN $entity_types
                              AND t.timestamp >= $cutoff
                            OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                            WITH e, count(DISTINCT t) AS mentions,
                                 collect(DISTINCT src.referent) AS refs
                            RETURN e.name as name, e.entity_type as type,
                                   {_entity_description_expr("e")} AS description,
                                   mentions,
                                   e.provenance_state AS provenance_state,
                                   e.extractor_model AS extractor_model,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END
                                       AS source_referents
                            ORDER BY mentions DESC LIMIT $limit
                        """
                        r = await db_session.run(
                            entity_q,
                            entity_types=entity_types,
                            cutoff=cutoff,
                            limit=limit,
                            **vis_params,
                        )
                    else:
                        entity_q = f"""
                            MATCH (e:Entity)<-[:DISCUSSES]-(t:Turn)
                            WHERE {turn_vis_frag}
                              AND t.timestamp >= $cutoff
                            OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source)
                            WITH e, count(DISTINCT t) AS mentions,
                                 collect(DISTINCT src.referent) AS refs
                            RETURN e.name as name, e.entity_type as type,
                                   {_entity_description_expr("e")} AS description,
                                   mentions,
                                   e.provenance_state AS provenance_state,
                                   e.extractor_model AS extractor_model,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.first_seen) END AS first_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN toString(e.last_seen) END AS last_seen,
                                   CASE WHEN {_mark_fragment("e")} THEN refs ELSE [] END
                                       AS source_referents
                            ORDER BY mentions DESC LIMIT $limit
                        """
                        r = await db_session.run(entity_q, cutoff=cutoff, limit=limit, **vis_params)
                    entities = await r.data()

                # Recent sessions with dominant topics
                session_q = f"""
                    MATCH (s:Session)
                    WHERE {sess_vis_frag}
                      AND s.started_at >= $cutoff
                    RETURN s.session_id as session_id,
                           s.dominant_entities as dominant_entities,
                           s.turn_count as turn_count,
                           s.started_at as started_at
                    ORDER BY s.started_at DESC LIMIT 10
                """
                r = await db_session.run(session_q, cutoff=cutoff, **vis_params)
                sessions = await r.data()

                # Recent turn summaries
                turn_q = f"""
                    MATCH (t:Turn)
                    WHERE {turn_vis_frag}
                      AND t.timestamp >= $cutoff
                    RETURN t.summary as summary, t.key_entities as entities,
                           t.timestamp as ts
                    ORDER BY t.timestamp DESC LIMIT 10
                """
                r = await db_session.run(turn_q, cutoff=cutoff, **vis_params)
                turns = await r.data()

                payload = {
                    "entities": entities,
                    "sessions": sessions,
                    "turns_summary": turns,
                    "arms_failed": arms_failed,
                    # FRE-1479: see the branch above.
                    "relevance_scored": relevance_scored,
                }

                # Publish memory access event (Phase 4 / ADR-0042)
                if settings.freshness_enabled and trace_id and entities:
                    accessed_entity_ids = [
                        e["name"] for e in entities if isinstance(e, dict) and e.get("name")
                    ]
                    relationship_element_ids: list[str] = []
                    if accessed_entity_ids:
                        rel_result = await db_session.run(
                            """
                            MATCH (e:Entity)<-[rel:DISCUSSES]-(t:Turn)
                            WHERE e.name IN $names AND t.timestamp >= $cutoff
                            RETURN collect(DISTINCT elementId(rel)) AS ids
                            """,
                            names=accessed_entity_ids,
                            cutoff=cutoff,
                        )
                        rel_rec = await rel_result.single()
                        raw_ids = rel_rec.get("ids") if rel_rec else None
                        if raw_ids:
                            relationship_element_ids = [str(x) for x in raw_ids if x is not None]
                    if accessed_entity_ids and not is_probe_turn():  # FRE-1886
                        event = MemoryAccessedEvent(
                            entity_ids=accessed_entity_ids,
                            relationship_ids=relationship_element_ids,
                            access_context=access_context,
                            query_type="query_memory_broad",
                            trace_id=trace_id,
                            session_id=session_id,
                            source_component="memory.service",
                        )
                        bus = get_event_bus()
                        try:
                            await bus.publish(STREAM_MEMORY_ACCESSED, event)
                            log.debug(
                                "memory_access_event_published",
                                trace_id=trace_id,
                                entity_count=len(accessed_entity_ids),
                                access_context=access_context.value,
                            )
                        except Exception as pub_exc:
                            log.warning(
                                "memory_access_event_publish_failed",
                                error=str(pub_exc),
                                event_id=event.event_id,
                                trace_id=trace_id,
                            )

                return payload

        except Exception as e:
            log.error(
                "query_memory_broad_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
                session_id=session_id,
            )
            # FRE-1476: the caller could not previously tell this from a completed query
            # that matched nothing, so a dead database read as honest absence.
            return {
                "entities": [],
                "sessions": [],
                "turns_summary": [],
                "arms_failed": ("query_memory_broad",),
            }

    def _log_query_quality_metrics(
        self,
        query: MemoryQuery,
        relevance_scores: dict[str, float],
        feedback_key: str | None,
        query_text: str | None,
        trace_id: str | None = None,
    ) -> None:
        """Emit memory query quality metrics and implicit feedback signal."""
        result_count = len(relevance_scores)
        avg_relevance = sum(relevance_scores.values()) / result_count if result_count > 0 else 0.0
        max_relevance = max(relevance_scores.values(), default=0.0)
        min_relevance = min(relevance_scores.values(), default=0.0)
        query_signature = self._build_query_signature(query, query_text)
        state_key = feedback_key or "global"
        previous_state = self._query_feedback_by_key.get(state_key)
        implicit_rephrase = self._detect_implicit_rephrase(previous_state, query_signature)

        log.info(
            "memory_query_quality_metrics",
            query_type=self._classify_query_type(query),
            result_count=result_count,
            avg_relevance_score=round(avg_relevance, 4),
            max_relevance_score=round(max_relevance, 4),
            min_relevance_score=round(min_relevance, 4),
            entity_filter_count=len(query.entity_names),
            entity_type_filter_count=len(query.entity_types),
            trace_filter_count=len(query.trace_ids),
            conversation_filter_count=len(query.conversation_ids),
            recency_days=query.recency_days,
            implicit_rephrase_detected=implicit_rephrase,
            previous_result_count=(previous_state or {}).get("result_count"),
            trace_id=trace_id,
        )
        self._query_feedback_by_key[state_key] = {
            "signature": query_signature,
            "result_count": result_count,
            "timestamp": datetime.now(timezone.utc),
        }

    def _classify_query_type(self, query: MemoryQuery) -> str:
        """Classify query shape for analytics aggregation."""
        if query.entity_names:
            return "entity_name_lookup"
        if query.entity_types:
            return "entity_type_lookup"
        if query.conversation_ids:
            return "conversation_lookup"
        if query.trace_ids:
            return "trace_lookup"
        return "recent_conversations"

    def _build_query_signature(self, query: MemoryQuery, query_text: str | None) -> str:
        """Create normalized signature for implicit feedback tracking."""
        normalized_text = (query_text or "").strip().lower()
        entity_names = ",".join(sorted(name.lower() for name in query.entity_names))
        entity_types = ",".join(sorted(entity_type.lower() for entity_type in query.entity_types))
        conversation_ids = ",".join(sorted(query.conversation_ids))
        trace_ids = ",".join(sorted(query.trace_ids))
        return (
            f"text={normalized_text}|entities={entity_names}|types={entity_types}|"
            f"conversations={conversation_ids}|traces={trace_ids}|recency={query.recency_days}"
        )

    def _detect_implicit_rephrase(
        self,
        previous_state: dict[str, Any] | None,
        current_signature: str,
    ) -> bool:
        """Detect likely rephrase from sequential query behavior."""
        if not previous_state:
            return False

        previous_signature = str(previous_state.get("signature", ""))
        previous_result_count = int(previous_state.get("result_count", 0) or 0)
        previous_timestamp = previous_state.get("timestamp")
        if not isinstance(previous_timestamp, datetime):
            return False

        recency_seconds = (datetime.now(timezone.utc) - previous_timestamp).total_seconds()
        if recency_seconds > 600:  # 10 minutes
            return False
        if previous_signature == current_signature:
            return False
        return previous_result_count <= 1

    async def _calculate_relevance_scores(
        self,
        conversations: list[TurnNode],
        query: MemoryQuery,
        vector_scores: dict[str, float] | None = None,
        reranker_scores: dict[str, float] | None = None,
        trace_id: str | None = None,
    ) -> dict[str, float]:
        """Calculate relevance/plausibility scores for conversations.

        Scoring factors depend on which signals are available:

        Base weights (no vector, no reranker):
        1. Recency: 0-0.4
        2. Entity match: 0-0.4
        3. Entity importance: 0-0.2

        Hybrid (vector only):
        1. Recency: 0-0.3
        2. Entity match: 0-0.3
        3. Entity importance: 0-0.15
        4. Vector similarity: 0-0.25

        Full pipeline (vector + reranker):
        1. Recency: 0-0.20
        2. Entity match: 0-0.20
        3. Entity importance: 0-0.10
        4. Vector similarity: 0-0.15
        5. Reranker score: 0-0.35

        Full pipeline + freshness (all signals including access data):
        1. Recency: 0-0.15
        2. Entity match: 0-0.20
        3. Entity importance: 0-0.05
        4. Vector similarity: 0-0.15
        5. Reranker score: 0-0.30
        6. Freshness: 0-0.15

        Args:
            conversations: List of conversations to score.
            query: Original query with entity filters.
            vector_scores: Optional dict mapping entity name to cosine similarity
                score (0-1) from vector index search.
            reranker_scores: Optional dict mapping turn_id to normalized reranker
                relevance score (0-1) from cross-attention reranking.
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3) on intermediate fetch-failure warnings.

        Returns:
            Dict mapping conversation_id to relevance score (0.0-1.0).
        """
        if not conversations:
            return {}

        scores: dict[str, float] = {}

        # Normalize optional score dicts to concrete dicts (simplifies type narrowing)
        _vector_scores: dict[str, float] = vector_scores if vector_scores is not None else {}
        _reranker_scores: dict[str, float] = reranker_scores if reranker_scores is not None else {}

        # Normalize all timestamps to naive UTC to avoid mixed tz comparisons
        now = datetime.utcnow()

        def _to_naive_utc(dt: datetime) -> datetime:
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt

        # Find oldest conversation for recency normalization
        oldest_timestamp = min(_to_naive_utc(c.timestamp) for c in conversations)
        time_range = (now - oldest_timestamp).total_seconds()

        # Get entity importance scores if querying by entities
        entity_importance: dict[str, float] = {}
        if query.entity_names and self.driver:
            ent_vis_frag, ent_vis_params = _build_entity_read_filter(
                "e", query.user_id, query.authenticated
            )
            try:
                async with self.driver.session() as session:
                    result = await session.run(
                        f"""
                        MATCH (e:Entity)
                        WHERE e.name IN $entity_names
                          AND {ent_vis_frag}
                        RETURN e.name as name, e.mention_count as mentions
                        """,
                        entity_names=query.entity_names,
                        **ent_vis_params,
                    )
                    async for record in result:
                        name = record["name"]
                        mentions = record.get("mentions", 0)
                        # Normalize to 0-1 (cap at 100 mentions)
                        entity_importance[name] = min(mentions / 100.0, 1.0)
            except Exception as e:
                log.warning("entity_importance_fetch_failed", error=str(e), trace_id=trace_id)

        # Fetch freshness data when access tracking is enabled (ADR-0042 Step 5)
        # entity_name -> freshness score in [0.0, 1.0]
        freshness_scores: dict[str, float] = {}
        current_settings = get_settings()
        if current_settings.freshness_enabled and query.entity_names and self.driver:
            from personal_agent.memory.freshness import compute_freshness  # noqa: PLC0415

            fresh_vis_frag, fresh_vis_params = _build_visibility_filter(
                "e", query.user_id, query.authenticated
            )
            try:
                async with self.driver.session() as session:
                    result = await session.run(
                        f"""
                        MATCH (e:Entity)
                        WHERE e.name IN $entity_names
                          AND e.access_count IS NOT NULL
                          AND e.access_count > 0
                          AND {fresh_vis_frag}
                        RETURN e.name AS name,
                               e.last_accessed_at AS last_accessed_at,
                               e.access_count AS access_count
                        """,
                        entity_names=query.entity_names,
                        **fresh_vis_params,
                    )
                    async for record in result:
                        raw_ts = record.get("last_accessed_at")
                        last_accessed_at: datetime | None = None
                        if raw_ts is not None:
                            try:
                                last_accessed_at = datetime.fromisoformat(str(raw_ts))
                            except ValueError, TypeError:
                                last_accessed_at = None
                        fs = compute_freshness(
                            last_accessed_at=last_accessed_at,
                            access_count=int(record.get("access_count") or 0),
                            half_life_days=current_settings.freshness_half_life_days,
                            alpha=current_settings.freshness_frequency_boost_alpha,
                            max_boost=current_settings.freshness_frequency_boost_max,
                        )
                        freshness_scores[record["name"]] = fs
            except Exception as e:
                log.warning("freshness_scores_fetch_failed", error=str(e), trace_id=trace_id)

        # Determine weight scheme based on available signals
        use_vector = bool(_vector_scores)
        use_reranker = bool(_reranker_scores)
        use_freshness = current_settings.freshness_enabled and bool(freshness_scores)
        # freshness_weight from config; only active when access data is available.
        # When active, all other weights are scaled by (1 - w_freshness) so they
        # sum to 1.0 regardless of which signals are present (graceful degradation).
        w_freshness_cfg = current_settings.freshness_relevance_weight if use_freshness else 0.0
        w_scale = 1.0 - w_freshness_cfg  # redistribution factor for non-freshness signals
        if use_vector and use_reranker:
            w_recency = 0.20 * w_scale
            w_entity_match = 0.20 * w_scale
            w_importance = 0.10 * w_scale
            w_vector = 0.15 * w_scale
            w_reranker = 0.35 * w_scale
        elif use_vector:
            w_recency = 0.30 * w_scale
            w_entity_match = 0.30 * w_scale
            w_importance = 0.15 * w_scale
            w_vector = 0.25 * w_scale
            w_reranker = 0.0
        else:
            w_recency = 0.40 * w_scale
            w_entity_match = 0.40 * w_scale
            w_importance = 0.20 * w_scale
            w_vector = 0.0
            w_reranker = 0.0

        # Calculate scores for each conversation
        for conv in conversations:
            # Per-conversation vector overlap check: if this conversation has
            # no entities matching the vector results, fall back to non-hybrid
            # weights to avoid score deflation (the 0.25 vector slot would be 0).
            conv_has_vector_hit = False
            best_vector_score = 0.0
            if use_vector and conv.key_entities:
                entity_vector_scores = [
                    _vector_scores[entity]
                    for entity in conv.key_entities
                    if entity in _vector_scores
                ]
                if entity_vector_scores:
                    conv_has_vector_hit = True
                    best_vector_score = max(entity_vector_scores)

            # Check if this conversation has a reranker score
            conv_reranker_score = _reranker_scores.get(conv.turn_id, 0.0)
            conv_has_reranker = use_reranker and conv.turn_id in _reranker_scores

            if conv_has_vector_hit:
                cw_recency, cw_entity, cw_importance, cw_vector = (
                    w_recency,
                    w_entity_match,
                    w_importance,
                    w_vector,
                )
                cw_reranker = w_reranker if conv_has_reranker else 0.0
            else:
                # Non-hybrid weights for this conversation (redistribute reranker weight)
                if conv_has_reranker:
                    cw_recency, cw_entity, cw_importance, cw_vector = (
                        0.25 * w_scale,
                        0.25 * w_scale,
                        0.15 * w_scale,
                        0.0,
                    )
                    cw_reranker = 0.35 * w_scale
                else:
                    cw_recency, cw_entity, cw_importance, cw_vector = (
                        0.40 * w_scale,
                        0.40 * w_scale,
                        0.20 * w_scale,
                        0.0,
                    )
                    cw_reranker = 0.0

            score = 0.0

            # 1. Recency score
            if time_range > 0:
                age_seconds = (now - _to_naive_utc(conv.timestamp)).total_seconds()
                recency_ratio = 1.0 - (age_seconds / time_range)
                score += recency_ratio * cw_recency
            else:
                score += cw_recency  # All same timestamp

            # 2. Entity match score
            if query.entity_names:
                matched_entities = set(query.entity_names) & set(conv.key_entities)
                match_ratio = len(matched_entities) / len(query.entity_names)
                score += match_ratio * cw_entity
            else:
                score += cw_entity * 0.5  # No entity filter, give neutral score

            # 3. Entity importance score
            if entity_importance:
                matched_importances = [
                    entity_importance.get(entity, 0.0)
                    for entity in conv.key_entities
                    if entity in entity_importance
                ]
                if matched_importances:
                    avg_importance = sum(matched_importances) / len(matched_importances)
                    score += avg_importance * cw_importance

            # 4. Vector similarity score (hybrid mode only)
            if conv_has_vector_hit:
                score += best_vector_score * cw_vector

            # 5. Reranker score (cross-attention relevance)
            if conv_has_reranker:
                score += conv_reranker_score * cw_reranker

            # 6. Freshness score (access recency × frequency, ADR-0042)
            #    + StalenessTier multiplier (ADR-0060 §D5)
            # Uses max freshness score across matched query entities for this conversation.
            # When no freshness data is available for any of this conversation's entities,
            # the factor is skipped and the redistributed weight stays with the other signals.
            if use_freshness and conv.key_entities:
                conv_freshness_scores = [
                    freshness_scores[e]
                    for e in conv.key_entities
                    if e in freshness_scores and freshness_scores[e] > 0.0
                ]
                if conv_freshness_scores:
                    best_freshness = max(conv_freshness_scores)
                    if current_settings.freshness_tier_reranking_enabled:
                        from personal_agent.memory.freshness import (  # noqa: PLC0415
                            staleness_tier_from_freshness_score,
                        )

                        tier = staleness_tier_from_freshness_score(best_freshness)
                        tier_factor = current_settings.freshness_tier_factors.get(tier.value, 1.0)
                        best_freshness *= tier_factor
                    score += best_freshness * w_freshness_cfg

            scores[conv.turn_id] = min(score, 1.0)  # Cap at 1.0

        return scores

    @_blind_to_probe(list)
    async def get_related_conversations(
        self, entity_names: list[str], limit: int = 10
    ) -> list[TurnNode]:
        """Get conversations related to given entities.

        Args:
            entity_names: List of entity names to search for
            limit: Maximum number of conversations to return

        Returns:
            List of related conversations
        """
        query = MemoryQuery(entity_names=entity_names, limit=limit)
        result = await self.query_memory(query)
        return result.conversations

    @_blind_to_probe(list)
    async def get_user_interests(
        self,
        limit: int = 20,
        user_id: UUID | None = None,
        authenticated: bool = False,
        trace_id: str | None = None,
    ) -> list[EntityNode]:
        """Get entities the user frequently mentions (interest profile).

        Args:
            limit: Maximum number of entities to return
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            trace_id: Optional request trace identifier for log correlation
                (ADR-0074 §I3).

        Returns:
            List of entities sorted by mention frequency
        """
        if not self.connected or not self.driver:
            log.warning("neo4j_not_connected", trace_id=trace_id)
            return []

        vis_frag, vis_params = _build_entity_read_filter("e", user_id, authenticated)
        try:
            async with self.driver.session() as session:
                result = await session.run(
                    f"""
                    MATCH (e:Entity)
                    WHERE e.mention_count > 0
                      AND {vis_frag}
                    RETURN {_entity_view("e")} AS e
                    ORDER BY e.mention_count DESC, e.last_seen DESC
                    LIMIT $limit
                    """,
                    limit=limit,
                    **vis_params,
                )

                entities = []
                async for record in result:
                    entities.append(_entity_node_from_record(record["e"]))

                log.info("user_interests_retrieved", count=len(entities), trace_id=trace_id)
                return entities
        except Exception as e:
            log.error(
                "user_interests_query_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return []

    async def promote_entity(
        self,
        entity_name: str,
        confidence: float,
        source_turn_ids: list[str],
        trace_id: str = "",
    ) -> bool:
        """Promote an entity to semantic memory.

        Sets memory_type='semantic', confidence, promoted_at on the Entity node.

        Args:
            entity_name: The entity to promote.
            confidence: Confidence score for the semantic fact.
            source_turn_ids: Turn IDs supporting this promotion.
            trace_id: Request trace identifier.

        Returns:
            True if the entity was found and promoted.
        """
        if not self.driver:
            log.warning(
                "promote_entity_no_driver",
                entity_name=entity_name,
                trace_id=trace_id,
            )
            return False

        query = """
        MATCH (e:Entity {name: $name})
        SET e.memory_type = 'semantic',
            e.confidence = $confidence,
            e.promoted_at = datetime(),
            e.source_turn_ids = $source_turn_ids
        RETURN e.name AS name, e.entity_type AS entity_type,
               e.mention_count AS mention_count
        """

        try:
            async with self.driver.session() as session:
                result = await session.run(
                    query,
                    name=entity_name,
                    confidence=confidence,
                    source_turn_ids=source_turn_ids,
                )
                record = await result.single()
                if record is None:
                    log.debug(
                        "promote_entity_not_found",
                        entity_name=entity_name,
                        trace_id=trace_id,
                    )
                    return False

                log.info(
                    "promote_entity_success",
                    entity_name=entity_name,
                    entity_type=record["entity_type"],
                    confidence=confidence,
                    trace_id=trace_id,
                )
                return True
        except Exception:
            log.warning(
                "promote_entity_neo4j_error",
                entity_name=entity_name,
                trace_id=trace_id,
                exc_info=True,
            )
            return False

    async def get_promotion_candidates(
        self,
        min_mentions: int = 1,
        exclude_already_promoted: bool = True,
    ) -> Sequence[PromotionCandidate]:
        """Query Neo4j for entities eligible for episodic→semantic promotion.

        Args:
            min_mentions: Minimum mention count to include an entity.
            exclude_already_promoted: If True, skip entities already promoted
                to semantic memory.

        Returns:
            Sequence of PromotionCandidate ordered by mention count descending.
        """
        if not self.driver:
            log.warning("get_promotion_candidates_no_driver")
            return []

        where_clause = "WHERE e.mention_count >= $min_mentions"
        if exclude_already_promoted:
            where_clause += " AND (e.memory_type IS NULL OR e.memory_type <> 'semantic')"

        query = f"""
        MATCH (e:Entity)
        {where_clause}
        OPTIONAL MATCH (e)<-[:DISCUSSES]-(t:Turn)
        WITH e, collect(t.turn_id) AS turn_ids
        RETURN e.name AS name,
               e.entity_type AS entity_type,
               coalesce(e.mention_count, 1) AS mention_count,
               e.first_seen AS first_seen,
               e.last_seen AS last_seen,
               e.description AS description,
               turn_ids
        ORDER BY e.mention_count DESC
        """

        try:
            async with self.driver.session() as session:
                result = await session.run(query, min_mentions=min_mentions)
                records = await result.data()

            now = datetime.now(timezone.utc)
            candidates: list[PromotionCandidate] = []
            for row in records:
                first_seen = row.get("first_seen")
                last_seen = row.get("last_seen")
                # Neo4j returns its own DateTime type — convert to timezone-aware Python datetime
                if hasattr(first_seen, "to_native"):
                    first_seen = first_seen.to_native()
                elif isinstance(first_seen, str):
                    first_seen = datetime.fromisoformat(first_seen)
                if isinstance(first_seen, datetime) and first_seen.tzinfo is None:
                    first_seen = first_seen.replace(tzinfo=timezone.utc)
                if hasattr(last_seen, "to_native"):
                    last_seen = last_seen.to_native()
                elif isinstance(last_seen, str):
                    last_seen = datetime.fromisoformat(last_seen)
                if isinstance(last_seen, datetime) and last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
                candidates.append(
                    PromotionCandidate(
                        entity_name=row["name"],
                        entity_type=row.get("entity_type") or "unknown",
                        mention_count=row["mention_count"],
                        first_seen=first_seen or now,
                        last_seen=last_seen or now,
                        source_turn_ids=[t for t in (row.get("turn_ids") or []) if t],
                        description=row.get("description"),
                    )
                )

            log.info(
                "promotion_candidates_queried",
                total=len(candidates),
                min_mentions=min_mentions,
                exclude_promoted=exclude_already_promoted,
            )
            return candidates

        except Exception:
            log.warning("get_promotion_candidates_failed", exc_info=True)
            return []

    async def aggregate_graph_staleness(self) -> GraphStalenessSummary | None:
        """Compute staleness tier counts and related metrics over the full graph.

        Returns:
            Aggregated summary, or ``None`` when Neo4j is not connected.
        """
        if not self.connected or not self.driver:
            log.warning("aggregate_graph_staleness_no_driver")
            return None
        return await aggregate_graph_staleness(self.driver, get_settings())
