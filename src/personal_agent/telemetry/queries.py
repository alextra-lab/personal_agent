"""Elasticsearch analytics queries for adaptive threshold tuning.

This module provides reusable, typed query helpers for telemetry data used by
the threshold optimizer (FRE-11).
"""

import hashlib
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch

    from personal_agent.telemetry.field_validator import FieldValidator
else:
    AsyncElasticsearch = Any

from personal_agent.config.settings import get_settings
from personal_agent.events.models import ErrorPatternCluster
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

MODE_TRANSITION_EVENT = "mode_transition"
CONSOLIDATION_EVENT = "consolidation_triggered"
REQUEST_METRICS_EVENT = "request_metrics_summary"

METRIC_FIELD_MAP: dict[str, str] = {
    "cpu": "cpu_avg",
    "cpu_avg": "cpu_avg",
    "memory": "memory_avg",
    "memory_avg": "memory_avg",
    "duration_ms": "duration_ms",
}


@dataclass(frozen=True)
class ModeTransition:
    """Mode transition record from telemetry."""

    timestamp: datetime
    from_mode: str
    to_mode: str
    reason: str
    trace_id: str | None = None


@dataclass(frozen=True)
class ConsolidationEvent:
    """Consolidation trigger record from telemetry."""

    timestamp: datetime
    trace_id: str | None = None
    cpu_percent: float | None = None
    memory_percent: float | None = None
    idle_seconds: float | None = None


@dataclass(frozen=True)
class TaskPatternReport:
    """Aggregated task execution patterns from Captain's Log captures."""

    total_tasks: int
    completed_tasks: int
    success_rate: float
    avg_duration_ms: float
    most_used_tools: list[str]
    hourly_distribution: dict[int, int]
    avg_cpu_percent: float
    avg_memory_percent: float


@dataclass(frozen=True)
class MissingSkillRequest:
    """One ``missing_skill_requested`` event joined to the turn that produced it (FRE-1322).

    Attributes:
        requested_name: Skill name the model asked for.
        session_id: Session of the request; taken from a tool event of the same
            trace when the event itself carries none.
        trace_id: Trace of the turn, or ``None`` when the event carries none.
        host: Host that the turn reached most often with bash, or ``None``.
    """

    requested_name: str
    session_id: str | None
    trace_id: str | None
    host: str | None


#: FRE-1886: a probe turn tags every log event with ``probe_turn=true``. The queries that feed
#: the error monitor and the insights engine leave those events out, so an automated test turn
#: cannot raise a Captain's Log proposal. On an index where the field is not mapped yet, the
#: clause matches nothing and the query is unchanged.
_NOT_PROBE_TURN: dict[str, Any] = {"term": {"probe_turn": True}}

# The optional userinfo group keeps ``https://<token>@host`` from reading the token
# as the host (a credential must never reach an insight title). ``?`` and ``#`` end
# the authority, so an ``@`` in a query string is not userinfo.
_URL_HOST_RE = re.compile(
    r"https?://(?:[^/@\s'\"?#]*@)?([A-Za-z0-9._-]+)(?::(\d+))?", re.IGNORECASE
)

# FRE-1322: bounds for the missing-skill context join. A 7-day window holds
# fewer than 200 requests, so the cap is a guard and a truncation is logged.
# Only bash_started is fetched: it carries session_id, and tool_call_started is
# the highest-volume event per trace and would crowd it out of the cap.
_MISSING_SKILL_REQUEST_CAP = 2000
_MISSING_SKILL_TRACE_CHUNK = 20
_MISSING_SKILL_TOOL_EVENT_CAP = 5000


def extract_hosts(command: str) -> frozenset[str]:
    """Read the ``host[:port]`` of every ``http(s)`` URL in a shell command.

    Args:
        command: Shell command text, for example from a ``bash_started`` event.

    Returns:
        The distinct ``host`` or ``host:port`` values; empty when no URL is present.
    """
    hosts: set[str] = set()
    for host, port in _URL_HOST_RE.findall(command or ""):
        host = host.lower()
        if not any(ch.isalnum() for ch in host):
            continue  # "http://..." in prose is not a host
        hosts.add(f"{host}:{port}" if port else host)
    return frozenset(hosts)


def dominant_host(commands: Sequence[str]) -> str | None:
    """Pick the host that the most commands reach.

    A host counts once per command. Ties break alphabetically so the result is
    deterministic.

    Args:
        commands: Shell commands of one trace.

    Returns:
        The dominant ``host[:port]``, or ``None`` when no command reaches a host.
    """
    counts: Counter[str] = Counter()
    for command in commands:
        counts.update(extract_hosts(command))
    if not counts:
        return None
    return min(counts, key=lambda host: (-counts[host], host))


def _window_bounds(days: int, until: datetime | None) -> tuple[datetime, datetime]:
    """Return ``(start, end)`` of a trailing window; ``until`` never exceeds now."""
    now = datetime.now(timezone.utc)
    end = min(until, now) if until is not None else now
    return end - timedelta(days=days), end


class TelemetryQueries:
    """Common analytics queries for Elasticsearch telemetry data."""

    def __init__(
        self,
        es_client: AsyncElasticsearch | None = None,
        field_validator: "FieldValidator | None" = None,
    ) -> None:
        """Initialize query service.

        Args:
            es_client: Optional preconfigured Elasticsearch client.
            field_validator: Optional field validator; uses default if not provided.
        """
        from personal_agent.telemetry.field_validator import (
            FieldValidator,
            default_field_validator,
        )

        settings = get_settings()
        self._es_client = es_client
        self._client_owned = es_client is None
        self._logs_index_prefix = settings.elasticsearch_index_prefix
        self._captures_index_prefix = f"{settings.captains_log_index_prefix}-captures"
        self._reflections_index_prefix = f"{settings.captains_log_index_prefix}-reflections"
        # If a field_validator is provided, use it; otherwise create one with the provided es_client.
        # This ensures tests with mock clients can validate fields using those mocks.
        if field_validator is not None:
            self._field_validator = field_validator
        elif es_client is not None:
            self._field_validator = FieldValidator(es_client=es_client)
        else:
            self._field_validator = default_field_validator

    async def _get_client(self) -> AsyncElasticsearch:
        """Get active Elasticsearch client, creating one if needed."""
        if self._es_client is None:
            settings = get_settings()
            try:
                from personal_agent.telemetry.es_client import build_es_client

                self._es_client = build_es_client(settings.elasticsearch_url, request_timeout=30)
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    "elasticsearch package is required to create a telemetry query client"
                ) from exc
        return self._es_client

    async def disconnect(self) -> None:
        """Close owned Elasticsearch client."""
        if self._client_owned and self._es_client is not None:
            await self._es_client.close()
            self._es_client = None

    async def get_event_count(self, event_type: str, days: int) -> int:
        """Count telemetry events of a given type in a time window.

        Args:
            event_type: Event type (structlog event name).
            days: Number of days to analyze.

        Returns:
            Matching event count.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {"term": {"event_type": event_type}},
                        {
                            "range": {
                                "@timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                            }
                        },
                    ]
                }
            },
            size=0,
        )
        return int(response.get("hits", {}).get("total", {}).get("value", 0) or 0)

    async def get_daily_event_counts(self, event_type: str, days: int) -> dict[str, int]:
        """Get daily buckets for a telemetry event type.

        Args:
            event_type: Event type (structlog event name).
            days: Number of days to analyze.

        Returns:
            Dict keyed by `YYYY-MM-DD` to event count.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {"term": {"event_type": event_type}},
                        {
                            "range": {
                                "@timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                            }
                        },
                    ]
                }
            },
            size=0,
            aggs={
                "daily": {
                    "date_histogram": {
                        "field": "@timestamp",
                        "calendar_interval": "day",
                        "min_doc_count": 0,
                    }
                }
            },
        )
        daily_counts: dict[str, int] = {}
        for bucket in response.get("aggregations", {}).get("daily", {}).get("buckets", []):
            key_as_string = bucket.get("key_as_string")
            if not key_as_string:
                continue
            day = str(key_as_string).split("T")[0]
            daily_counts[day] = int(bucket.get("doc_count", 0) or 0)
        return daily_counts

    async def get_resource_percentiles(self, metric: str, days: int) -> dict[str, float]:
        """Get p50, p75, p90, p95, and p99 for a resource metric.

        Args:
            metric: Metric alias or field name.
            days: Number of days to analyze.

        Returns:
            Percentiles keyed by p50/p75/p90/p95/p99.
        """
        field_name = METRIC_FIELD_MAP.get(metric, metric)
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)

        query = {
            "bool": {
                "filter": [
                    {"term": {"event_type": REQUEST_METRICS_EVENT}},
                    {"range": {"@timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}}},
                    {"exists": {"field": field_name}},
                ]
            }
        }

        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query=query,
            size=0,
            aggs={
                "percentiles": {
                    "percentiles": {
                        "field": field_name,
                        "percents": [50, 75, 90, 95, 99],
                    }
                }
            },
        )

        values = response.get("aggregations", {}).get("percentiles", {}).get("values", {})
        return {
            "p50": float(values.get("50.0", 0.0) or 0.0),
            "p75": float(values.get("75.0", 0.0) or 0.0),
            "p90": float(values.get("90.0", 0.0) or 0.0),
            "p95": float(values.get("95.0", 0.0) or 0.0),
            "p99": float(values.get("99.0", 0.0) or 0.0),
        }

    async def get_mode_transitions(self, days: int) -> list[ModeTransition]:
        """Get mode transitions with transition context.

        Args:
            days: Number of days to analyze.

        Returns:
            Mode transition records ordered by newest first.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {"term": {"event_type": MODE_TRANSITION_EVENT}},
                        {
                            "range": {
                                "@timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                            }
                        },
                    ]
                }
            },
            size=1000,
            sort=[{"@timestamp": "desc"}],
        )

        transitions: list[ModeTransition] = []
        for hit in response.get("hits", {}).get("hits", []):
            source = hit.get("_source", {})
            timestamp = _parse_timestamp(source.get("@timestamp"))
            if timestamp is None:
                continue
            transitions.append(
                ModeTransition(
                    timestamp=timestamp,
                    from_mode=str(source.get("from_mode", "unknown")),
                    to_mode=str(source.get("to_mode", "unknown")),
                    reason=str(source.get("reason", "unspecified")),
                    trace_id=_coerce_optional_string(source.get("trace_id")),
                )
            )
        return transitions

    async def get_consolidation_triggers(self, days: int) -> list[ConsolidationEvent]:
        """Get consolidation trigger events.

        Args:
            days: Number of days to analyze.

        Returns:
            Consolidation trigger events ordered by newest first.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)

        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {"term": {"event_type": CONSOLIDATION_EVENT}},
                        {
                            "range": {
                                "@timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                            }
                        },
                    ]
                }
            },
            size=1000,
            sort=[{"@timestamp": "desc"}],
        )

        events: list[ConsolidationEvent] = []
        for hit in response.get("hits", {}).get("hits", []):
            source = hit.get("_source", {})
            timestamp = _parse_timestamp(source.get("@timestamp"))
            if timestamp is None:
                continue
            events.append(
                ConsolidationEvent(
                    timestamp=timestamp,
                    trace_id=_coerce_optional_string(source.get("trace_id")),
                    cpu_percent=_coerce_optional_float(source.get("cpu_load"))
                    or _coerce_optional_float(source.get("cpu_avg")),
                    memory_percent=_coerce_optional_float(source.get("memory_used"))
                    or _coerce_optional_float(source.get("memory_avg")),
                    idle_seconds=_coerce_optional_float(source.get("idle_time")),
                )
            )
        return events

    async def get_task_patterns(self, days: int) -> TaskPatternReport:
        """Analyze task execution patterns from capture indices.

        Args:
            days: Number of days to analyze.

        Returns:
            Aggregated task pattern report.
        """
        # Verify fields exist before querying (FRE-1108)
        await self._field_validator.require_validated(
            ["trace_id", "outcome", "tools_used"],
            self._captures_index_prefix + "-*",
            "get_task_patterns",
        )

        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)

        response = await client.search(
            index=f"{self._captures_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                            }
                        },
                    ]
                }
            },
            size=0,
            aggs={
                "total": {"value_count": {"field": "trace_id"}},
                "completed": {"filter": {"term": {"outcome": "completed"}}},
                "avg_duration_ms": {"avg": {"field": "duration_ms"}},
                "avg_cpu": {"avg": {"field": "metrics_summary.cpu_avg"}},
                "avg_memory": {"avg": {"field": "metrics_summary.memory_avg"}},
                "top_tools": {"terms": {"field": "tools_used", "size": 5}},
                "hours": {
                    "terms": {
                        "script": {
                            "lang": "painless",
                            "source": "doc['timestamp'].value.getHour()",
                        },
                        "size": 24,
                    }
                },
            },
        )

        aggs = response.get("aggregations", {})
        total_tasks = int(aggs.get("total", {}).get("value", 0) or 0)
        completed_tasks = int(aggs.get("completed", {}).get("doc_count", 0) or 0)
        success_rate = float(completed_tasks / total_tasks) if total_tasks > 0 else 0.0
        top_tools = [
            str(bucket.get("key"))
            for bucket in aggs.get("top_tools", {}).get("buckets", [])
            if bucket.get("key")
        ]
        hourly_distribution: dict[int, int] = {}
        for bucket in aggs.get("hours", {}).get("buckets", []):
            key = bucket.get("key")
            count = bucket.get("doc_count", 0)
            if key is None:
                continue
            hourly_distribution[int(key)] = int(count or 0)

        return TaskPatternReport(
            total_tasks=total_tasks,
            completed_tasks=completed_tasks,
            success_rate=success_rate,
            avg_duration_ms=float(aggs.get("avg_duration_ms", {}).get("value", 0.0) or 0.0),
            most_used_tools=top_tools,
            hourly_distribution=hourly_distribution,
            avg_cpu_percent=float(aggs.get("avg_cpu", {}).get("value", 0.0) or 0.0),
            avg_memory_percent=float(aggs.get("avg_memory", {}).get("value", 0.0) or 0.0),
        )

    async def get_delegation_pattern_buckets(self, days: int) -> dict[str, Any]:
        """Aggregate delegation_outcome_recorded events over trailing ``days``.

        Queries agent-logs-* for events with event == "delegation_outcome_recorded"
        and returns aggregate stats: total count, success count, and distribution of
        rounds_needed.

        Args:
            days: Rolling look-back window size in days.

        Returns:
            Dict with keys:
              - ``total`` (int): total delegation records found
              - ``successes`` (int): sum of success=True records
              - ``rounds_needed_values`` (list[int]): full distribution (one value per record)
        """
        # Verify fields exist before querying (FRE-1108)
        await self._field_validator.require_validated(
            ["event", "task_id"],
            f"{self._logs_index_prefix}-*",
            "get_delegation_pattern_buckets",
        )

        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)

        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "must_not": [_NOT_PROBE_TURN],
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": now.isoformat(),
                                }
                            }
                        },
                        {"term": {"event": "delegation_outcome_recorded"}},
                    ],
                }
            },
            size=0,
            aggs={
                "total": {"value_count": {"field": "task_id"}},
                "successes": {"sum": {"field": "success"}},
                "rounds_histogram": {
                    "histogram": {"field": "rounds_needed", "interval": 1, "min_doc_count": 1}
                },
            },
        )
        aggs = response.get("aggregations", {})
        total = int(aggs.get("total", {}).get("value", 0) or 0)
        successes = int(aggs.get("successes", {}).get("value", 0) or 0)
        rounds_values: list[int] = []
        for bucket in aggs.get("rounds_histogram", {}).get("buckets", []):
            count = int(bucket.get("doc_count", 0) or 0)
            rounds = int(bucket.get("key", 0) or 0)
            rounds_values.extend([rounds] * count)
        return {
            "total": total,
            "successes": successes,
            "rounds_needed_values": rounds_values,
        }

    async def get_missing_skill_buckets(
        self, days: int, until: datetime | None = None
    ) -> list[tuple[str, int, int]]:
        """Aggregate ``missing_skill_requested`` events over trailing ``days`` (FRE-328).

        Queries agent-logs-* for events where ``event_type == "missing_skill_requested"``
        and groups by ``requested_name``.  Each bucket carries the total request
        count and a cardinality sub-aggregation counting distinct sessions.

        Note on field naming: ``ElasticsearchHandler.emit()`` stores the structlog
        ``event`` key under the ES field ``event_type``.  ``requested_name`` and
        ``session_id`` are mapped directly as ``keyword`` — there is no
        ``.keyword`` sub-field to query through.

        Args:
            days: Rolling look-back window size in days.
            until: End of the window; defaults to now and never exceeds it.

        Returns:
            List of ``(requested_name, request_count, distinct_sessions)`` tuples,
            sorted descending by request count, capped at 50 buckets.
        """
        client = await self._get_client()
        start, now = _window_bounds(days, until)

        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "must_not": [_NOT_PROBE_TURN],
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": now.isoformat(),
                                }
                            }
                        },
                        {"term": {"event_type": "missing_skill_requested"}},
                    ],
                }
            },
            size=0,
            aggs={
                "by_skill": {
                    "terms": {
                        "field": "requested_name",
                        "size": 50,
                        "min_doc_count": 1,
                    },
                    "aggs": {"distinct_sessions": {"cardinality": {"field": "session_id"}}},
                }
            },
        )
        buckets = (response.get("aggregations") or {}).get("by_skill", {}).get("buckets", [])
        results: list[tuple[str, int, int]] = []
        for bucket in buckets:
            name = str(bucket.get("key", "") or "").strip()
            if not name:
                continue
            count = int(bucket.get("doc_count", 0) or 0)
            sessions = int((bucket.get("distinct_sessions") or {}).get("value", 0) or 0)
            results.append((name, count, sessions))
        return results

    async def get_missing_skill_requests(
        self, days: int, until: datetime | None = None
    ) -> list[MissingSkillRequest]:
        """Join each ``missing_skill_requested`` event to the turn that produced it (FRE-1322).

        Names are model guesses, so two requests for one gap often differ. The
        host that the turn reached with bash is the stable signal: it is read
        from the ``bash_started`` events of the same ``trace_id``. Those events
        also supply the session when the request event has none.

        Args:
            days: Look-back window size in days.
            until: End of the window; defaults to now and never exceeds it.

        Returns:
            One entry per request, newest first. ``host`` is ``None`` when the
            request has no trace or its turn ran no bash command with a URL.
        """
        client = await self._get_client()
        start, end = _window_bounds(days, until)
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "must_not": [_NOT_PROBE_TURN],
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": end.isoformat(),
                                }
                            }
                        },
                        {"term": {"event_type": "missing_skill_requested"}},
                    ],
                }
            },
            size=_MISSING_SKILL_REQUEST_CAP,
            sort=[{"@timestamp": "desc"}],
            source_includes=["requested_name", "session_id", "trace_id"],
            track_total_hits=True,
        )
        hits = response["hits"]["hits"]
        total = int(response["hits"]["total"]["value"])
        if total > len(hits):
            log.warning("missing_skill_requests_truncated", total=total, cap=len(hits))

        raw: list[tuple[str, str | None, str | None]] = []
        for hit in hits:
            source = hit.get("_source") or {}
            name = str(source.get("requested_name") or "").strip()
            if not name:
                continue
            raw.append((name, source.get("session_id") or None, source.get("trace_id") or None))

        trace_ids = sorted({trace for _, _, trace in raw if trace})
        commands: dict[str, list[str]] = {}
        sessions: dict[str, str] = {}
        for i in range(0, len(trace_ids), _MISSING_SKILL_TRACE_CHUNK):
            chunk = trace_ids[i : i + _MISSING_SKILL_TRACE_CHUNK]
            tool_response = await client.search(
                index=f"{self._logs_index_prefix}-*",
                query={
                    "bool": {
                        "must_not": [_NOT_PROBE_TURN],
                        "filter": [
                            {"terms": {"trace_id": chunk}},
                            {"terms": {"event_type": ["bash_started"]}},
                        ],
                    }
                },
                size=_MISSING_SKILL_TOOL_EVENT_CAP,
                source_includes=["trace_id", "command", "session_id"],
                track_total_hits=True,
            )
            tool_hits = tool_response["hits"]["hits"]
            tool_total = int(tool_response["hits"]["total"]["value"])
            if tool_total > len(tool_hits):
                log.warning(
                    "missing_skill_tool_events_truncated", total=tool_total, cap=len(tool_hits)
                )
            for tool_hit in tool_hits:
                source = tool_hit.get("_source") or {}
                trace = source.get("trace_id")
                if not trace:
                    continue
                if source.get("session_id"):
                    sessions.setdefault(trace, source["session_id"])
                if source.get("command"):
                    commands.setdefault(trace, []).append(str(source["command"]))

        return [
            MissingSkillRequest(
                requested_name=name,
                session_id=session or (sessions.get(trace) if trace else None),
                trace_id=trace,
                host=dominant_host(commands.get(trace, [])) if trace else None,
            )
            for name, session, trace in raw
        ]

    async def get_error_events(
        self,
        days: int,
        level_filter: Sequence[str] = ("ERROR",),
    ) -> list[dict[str, Any]]:
        """Fetch raw ERROR/WARNING log events from Elasticsearch.

        Args:
            days: Number of days to look back.
            level_filter: Log levels to include (default: ERROR only).

        Returns:
            List of ``_source`` dicts from matching ES hits.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "must_not": [_NOT_PROBE_TURN],
                    "filter": [
                        {"terms": {"level": list(level_filter)}},
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": now.isoformat(),
                                }
                            }
                        },
                    ],
                }
            },
            size=1000,
            sort=[{"@timestamp": "desc"}],
        )
        return [hit["_source"] for hit in response.get("hits", {}).get("hits", [])]

    async def get_low_rating_buckets(self, days: int) -> list[dict[str, Any]]:
        """Aggregate explicit ratings + total turn counts per prompt_callsite (FRE-407).

        Two parallel ES queries are executed:

        1. ``user-turn-ratings-*`` — per-callsite sum and count of explicit user
           ratings in the window (the existing aggregation).
        2. ``agent-logs-*`` — cardinality of distinct ``trace_id`` per
           ``prompt_callsite`` among ``model_call_completed`` events in the window.
           This is the *population* of rateable turns for each callsite.

        The read-time join (ADR-0081 decision §6): ratings whose denormed
        ``prompt_callsite`` is null are joined to ``agent-logs-*`` at query time
        to recover identity.  Ratings still null after the join are bucketed as
        ``callsite="unknown"`` and excluded from per-callsite flags downstream
        (never raise an error for genuinely identity-less turns).

        Args:
            days: Rolling look-back window in days.

        Returns:
            List of dicts with keys:
              - ``callsite`` (str): prompt callsite identifier.
              - ``rated_sum`` (float): sum of explicit rating values.
              - ``rated_count`` (int): number of explicit ratings received.
              - ``total_turns`` (int): cardinality of distinct trace_ids with
                ``model_call_completed`` for this callsite in the window.
                Used by the consumer to compute the imputed mean.

            One entry per distinct callsite appearing in either index.
            Excludes the ``"unknown"`` bucket.
        """
        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)

        # --- Query 1: explicit ratings from user-turn-ratings-* ---
        ratings_response = await client.search(
            index="user-turn-ratings-*",
            query={
                "range": {
                    "rated_at": {
                        "gte": start.isoformat(),
                        "lte": now.isoformat(),
                    }
                }
            },
            size=0,
            aggs={
                "by_callsite": {
                    "terms": {
                        "field": "prompt_callsite",
                        "size": 50,
                        "missing": "unknown",
                    },
                    "aggs": {
                        "sum_rating": {"sum": {"field": "rating"}},
                    },
                }
            },
        )

        # --- Query 2: total completed turns per callsite from agent-logs-* ---
        turns_response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "filter": [
                        {"term": {"event_type": "model_call_completed"}},
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": now.isoformat(),
                                }
                            }
                        },
                    ]
                }
            },
            size=0,
            aggs={
                "by_callsite": {
                    "terms": {
                        "field": "prompt_callsite",
                        "size": 50,
                        "missing": "unknown",
                    },
                    "aggs": {
                        "distinct_traces": {"cardinality": {"field": "trace_id"}},
                    },
                }
            },
        )

        # Build total_turns lookup: callsite → cardinality of distinct trace_ids
        total_turns_by_callsite: dict[str, int] = {}
        for bucket in (
            turns_response.get("aggregations", {}).get("by_callsite", {}).get("buckets", [])
        ):
            callsite = str(bucket.get("key", "") or "unknown")
            total_turns_by_callsite[callsite] = int(
                (bucket.get("distinct_traces") or {}).get("value", 0) or 0
            )

        # Merge explicit ratings with total_turns; build per-callsite result dicts
        results: list[dict[str, Any]] = []
        seen_callsites: set[str] = set()

        for bucket in (
            ratings_response.get("aggregations", {}).get("by_callsite", {}).get("buckets", [])
        ):
            callsite = str(bucket.get("key", "") or "unknown")
            rated_count = int(bucket.get("doc_count", 0) or 0)
            sum_val = (bucket.get("sum_rating") or {}).get("value")
            rated_sum = float(sum_val) if sum_val is not None else 0.0
            total_turns = total_turns_by_callsite.get(callsite, 0)
            seen_callsites.add(callsite)
            results.append(
                {
                    "callsite": callsite,
                    "rated_sum": rated_sum,
                    "rated_count": rated_count,
                    "total_turns": total_turns,
                }
            )

        # Include callsites that appear only in agent-logs-* (zero ratings)
        for callsite, total_turns in total_turns_by_callsite.items():
            if callsite in seen_callsites:
                continue
            results.append(
                {
                    "callsite": callsite,
                    "rated_sum": 0.0,
                    "rated_count": 0,
                    "total_turns": total_turns,
                }
            )

        return results

    async def get_mean_rating_by_callsite(self, days: int = 7) -> dict[str, tuple[float, int]]:
        """Mean explicit user rating per prompt_callsite over the trailing window.

        Aggregates ``user-turn-ratings-*`` by ``prompt_callsite`` (avg value +
        doc count). Best-effort: returns an empty dict on any ES error.

        Args:
            days: Lookback window in days.

        Returns:
            Map of ``prompt_callsite`` → ``(mean_rating, sample_count)``.
            Excludes the ``"unknown"`` (identity-less) bucket.
        """
        try:
            client = await self._get_client()
            now = datetime.now(timezone.utc)
            start = now - timedelta(days=days)

            response = await client.search(
                index="user-turn-ratings-*",
                query={
                    "range": {
                        "rated_at": {
                            "gte": start.isoformat(),
                            "lte": now.isoformat(),
                        }
                    }
                },
                size=0,
                aggs={
                    "by_callsite": {
                        "terms": {
                            "field": "prompt_callsite",
                            "size": 50,
                            "missing": "unknown",
                        },
                        "aggs": {
                            "avg_rating": {"avg": {"field": "rating"}},
                        },
                    }
                },
            )

            results: dict[str, tuple[float, int]] = {}
            for bucket in (
                response.get("aggregations", {}).get("by_callsite", {}).get("buckets", [])
            ):
                callsite = str(bucket.get("key", "") or "unknown")
                if callsite == "unknown":
                    continue
                doc_count = int(bucket.get("doc_count", 0) or 0)
                avg_val = (bucket.get("avg_rating") or {}).get("value")
                mean_rating = float(avg_val) if avg_val is not None else 0.0
                results[callsite] = (mean_rating, doc_count)

            return results
        except Exception:
            log.warning(
                "mean_rating_by_callsite_query_failed",
                days=days,
                exc_info=True,
            )
            return {}

    async def get_prompt_composition_proposal_buckets(self, days: int = 7) -> list[dict[str, Any]]:
        """Fetch recent Captain's Log reflection entries proposing prompt-component changes.

        Scans ``{captains_log_index_prefix}-reflections-*`` for reflection entries whose
        ``proposed_change.what`` is non-empty and ``proposed_change.scope`` is
        ``llm_client`` or ``orchestrator``, then groups the matching docs in Python
        by which ``PROMPT_COMPONENT_TAXONOMY`` token appears in the ``what`` text
        (case-insensitive substring).

        Best-effort: returns an empty list on any ES error.

        Args:
            days: Lookback window in days.

        Returns:
            List of dicts, one per qualifying component_id cluster::

                {"component_id": str, "occurrences": int, "scope": str}

            The ``scope`` field carries the most-recently seen scope hint for the
            component cluster.  Returns an empty list when ES is unavailable or no
            qualifying entries exist.
        """
        from personal_agent.llm_client.prompt_identity import PROMPT_COMPONENT_TAXONOMY

        try:
            client = await self._get_client()
            now = datetime.now(timezone.utc)
            start = now - timedelta(days=days)

            response = await client.search(
                index=f"{self._reflections_index_prefix}-*",
                query={
                    "bool": {
                        "filter": [
                            {
                                "range": {
                                    "timestamp": {"gte": start.isoformat(), "lte": now.isoformat()}
                                }
                            },
                            {"exists": {"field": "proposed_change.what"}},
                            {"terms": {"proposed_change.scope": ["llm_client", "orchestrator"]}},
                        ]
                    }
                },
                size=200,
            )

            # Group docs by which taxonomy component_id appears in proposed_change.what.
            # A doc may match multiple components; count each match independently.
            counts: dict[str, int] = {}
            scope_hints: dict[str, str] = {}
            for hit in (response.get("hits") or {}).get("hits", []):
                source = hit.get("_source") or {}
                pc = source.get("proposed_change") or {}
                what_text = str(pc.get("what") or "").lower()
                scope_text = str(pc.get("scope") or "")
                if not what_text:
                    continue
                for component_id in PROMPT_COMPONENT_TAXONOMY:
                    if component_id in what_text:
                        counts[component_id] = counts.get(component_id, 0) + 1
                        scope_hints[component_id] = scope_text

            return [
                {
                    "component_id": component_id,
                    "occurrences": occ,
                    "scope": scope_hints.get(component_id, ""),
                }
                for component_id, occ in counts.items()
            ]

        except Exception:
            log.warning(
                "prompt_composition_proposal_buckets_query_failed",
                days=days,
                exc_info=True,
            )
            return []

    async def get_error_patterns(
        self,
        window_hours: int,
        min_occurrences: int,
        warning_allowlist: frozenset[str] = frozenset(),
    ) -> list[ErrorPatternCluster]:
        """Aggregate error events into clusters via ES composite aggregation.

        Queries ``agent-logs-*`` for ERROR events (and allowlisted WARNINGs)
        within the trailing ``window_hours``, groups by
        ``(source_component, event, error_type_normalised, level)``, applies
        the D1 out-of-scope filter, and returns clusters with
        ``occurrences >= min_occurrences``.

        Args:
            window_hours: Rolling look-back window size in hours.
            min_occurrences: Minimum event count for a cluster to qualify.
            warning_allowlist: Warning event names to include alongside errors.
                Only events in this set with ``level=WARNING`` are aggregated.
                Defaults to empty (errors only).

        Returns:
            List of ``ErrorPatternCluster`` records, one per qualifying group.
        """
        # Verify fields exist before querying (FRE-1108)
        await self._field_validator.require_validated(
            ["component", "event", "error_type", "level", "trace_id", "error.keyword"],
            f"{self._logs_index_prefix}-*",
            "get_error_patterns",
        )

        client = await self._get_client()
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=window_hours)

        should_clauses: list[dict[str, Any]] = [{"term": {"level": "ERROR"}}]
        if warning_allowlist:
            should_clauses.append(
                {
                    "bool": {
                        "must": [
                            {"term": {"level": "WARNING"}},
                            {"terms": {"event": sorted(warning_allowlist)}},
                        ]
                    }
                }
            )

        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={
                "bool": {
                    "must_not": [_NOT_PROBE_TURN],
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.isoformat(),
                                    "lte": now.isoformat(),
                                }
                            }
                        },
                    ],
                    "should": should_clauses,
                    "minimum_should_match": 1,
                }
            },
            size=0,
            aggs={
                "error_patterns": {
                    "composite": {
                        "size": 200,
                        "sources": [
                            {"component": {"terms": {"field": "component"}}},
                            {"event": {"terms": {"field": "event"}}},
                            {
                                "error_type_normalised": {
                                    "terms": {
                                        "field": "error_type",
                                        "missing_bucket": True,
                                    }
                                }
                            },
                            {"level": {"terms": {"field": "level"}}},
                        ],
                    },
                    "aggs": {
                        "first_seen": {"min": {"field": "@timestamp"}},
                        "last_seen": {"max": {"field": "@timestamp"}},
                        "sample_trace_ids": {"terms": {"field": "trace_id", "size": 5}},
                        "sample_messages": {"terms": {"field": "error.keyword", "size": 3}},
                    },
                }
            },
        )

        buckets = response.get("aggregations", {}).get("error_patterns", {}).get("buckets", [])
        clusters: list[ErrorPatternCluster] = []
        for bucket in buckets:
            key = bucket.get("key", {})
            component = str(key.get("component", ""))
            event_name = str(key.get("event", ""))
            error_type = str(key.get("error_type_normalised", "<no_exc>") or "<no_exc>")
            level = str(key.get("level", "ERROR"))
            doc_count = int(bucket.get("doc_count", 0) or 0)

            if doc_count < min_occurrences:
                continue
            if _is_out_of_scope(component, event_name):
                continue

            first_seen = (
                _parse_timestamp(bucket.get("first_seen", {}).get("value_as_string")) or now
            )
            last_seen = _parse_timestamp(bucket.get("last_seen", {}).get("value_as_string")) or now

            sample_trace_ids = tuple(
                str(b["key"]) for b in bucket.get("sample_trace_ids", {}).get("buckets", [])
            )[:5]
            sample_messages = tuple(
                str(b["key"]) for b in bucket.get("sample_messages", {}).get("buckets", [])
            )[:3]

            fingerprint = _compute_error_fingerprint(component, event_name, error_type)
            clusters.append(
                ErrorPatternCluster(
                    fingerprint=fingerprint,
                    component=component,
                    event_name=event_name,
                    error_type=error_type,
                    level=level,
                    occurrences=doc_count,
                    first_seen=first_seen,
                    last_seen=last_seen,
                    sample_trace_ids=sample_trace_ids,
                    sample_messages=sample_messages,
                    window_hours=window_hours,
                )
            )
        return clusters

    async def get_trace_events(self, trace_id: str, size: int = 2000) -> list[dict[str, Any]]:
        """Fetch all log events for a trace_id via an exact ES term query (FRE-1034).

        ``trace_id`` is mapped ``keyword`` on ``agent-logs-*`` (no analysis, no
        ``.keyword`` suffix needed), so this is a cheap, exact-match query —
        measured at ~20-30ms steady state for a real trace. Unlike the file-based
        ``telemetry.metrics.get_trace_events`` (kept unchanged for its CLI/offline
        callers), this is genuine async I/O: it releases control during the network
        wait, so concurrent calls parallelize instead of serializing under the GIL.

        Args:
            trace_id: Trace identifier to reconstruct.
            size: Max documents to return (2000 comfortably covers realistic
                per-turn event counts; a real trace was measured at 351 docs).

        Returns:
            Log entries (dicts) for the trace, translated to the same field
            names the file-based path uses (``event``, ``timestamp`` — ES stores
            these as ``event_type``/``@timestamp``) and sorted by timestamp
            ascending.

        Raises:
            Exception: Any Elasticsearch client/connection error propagates to
                the caller. This method makes no fallback decision itself —
                callers on the hot path (FRE-1034) catch and fall back to the
                file-based path; this stays a raw, honest query.
        """
        client = await self._get_client()
        response = await client.search(
            index=f"{self._logs_index_prefix}-*",
            query={"term": {"trace_id": trace_id}},
            size=size,
            sort=[{"@timestamp": "asc"}],
        )
        hits = response.get("hits", {}).get("hits", [])
        return [_translate_es_source_to_log_entry(hit["_source"]) for hit in hits]


# ---------------------------------------------------------------------------
# Trace-event helpers (FRE-1034)
# ---------------------------------------------------------------------------


def _translate_es_source_to_log_entry(source: dict[str, Any]) -> dict[str, Any]:
    """Translate an ES ``_source`` doc into the file-based log-entry field shape.

    ``ElasticsearchHandler``/``ESLogger`` store the structlog ``event`` key under
    the ES field ``event_type`` (with the true event name duplicated into
    ``message``) and stamp ``@timestamp`` instead of forwarding the original
    ``timestamp`` field. Every other custom field (``duration_ms``, ``tool``,
    ``status``, ``arguments``, etc.) is spread through unchanged, since both the
    file JSONL renderer and this ES path originate from the same structlog
    event dict. Renaming just these two keys makes the returned entries
    interchangeable with ``telemetry.metrics.get_trace_events``'s output for every
    downstream consumer (``_summarize_telemetry``, ``_extract_failure_excerpt``,
    ``build_prompt_manifest``).

    Args:
        source: Raw ``_source`` dict from an Elasticsearch hit.

    Returns:
        A shallow-copied dict with ``event_type`` renamed to ``event`` and
        ``@timestamp`` renamed to ``timestamp``.
    """
    entry = dict(source)
    if "event_type" in entry:
        entry["event"] = entry.pop("event_type")
    if "@timestamp" in entry:
        entry["timestamp"] = entry.pop("@timestamp")
    return entry


# ---------------------------------------------------------------------------
# Error-pattern helpers (ADR-0056)
# ---------------------------------------------------------------------------

_OUT_OF_SCOPE_PREFIXES: frozenset[str] = frozenset(
    {"elastic_transport", "elasticsearch", "neo4j", "httpx", "httpcore"}
)
_OUT_OF_SCOPE_EVENT_NAMES: frozenset[str] = frozenset(
    {"elasticsearch_log_failed", "elasticsearch_bulk_failed"}
)


def _is_out_of_scope(component: str, event_name: str) -> bool:
    """Return True when a component/event should be excluded per ADR-0056 D1."""
    root = component.split(".")[0]
    if root in _OUT_OF_SCOPE_PREFIXES:
        return True
    if event_name in _OUT_OF_SCOPE_EVENT_NAMES:
        return True
    if component == "telemetry.error_monitor":
        return True
    return False


def _compute_error_fingerprint(component: str, event_name: str, error_type: str) -> str:
    """Compute a 16-char hex fingerprint from the cluster key tuple."""
    raw = f"{component}:{event_name}:{error_type}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _coerce_optional_float(value: Any) -> float | None:
    """Convert an arbitrary value into float when possible."""
    if value is None:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _coerce_optional_string(value: Any) -> str | None:
    """Convert value to string if present."""
    if value is None:
        return None
    value_str = str(value).strip()
    return value_str if value_str else None


def _parse_timestamp(timestamp_value: Any) -> datetime | None:
    """Parse an ISO timestamp string into an aware UTC datetime."""
    if not timestamp_value:
        return None
    try:
        dt = datetime.fromisoformat(str(timestamp_value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        log.warning("invalid_telemetry_timestamp", value=str(timestamp_value))
        return None
