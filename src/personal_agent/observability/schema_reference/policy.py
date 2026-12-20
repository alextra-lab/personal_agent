"""The rule of the schema reference: which values may be listed, and the personal-data screen.

**Rule.** The reference lists a value only when all four conditions hold:

1. The field is on the allow-list of its source (``CLOSED_SET_FIELDS``). A person adds a field
   after reading what it holds. Low cardinality alone never admits a field: in a one-owner system
   the personal fields (a city, a country, a time zone, a display name) have the fewest values,
   and a free-text field can have a handful of values too.
2. The field has at most ``MAX_CLOSED_SET`` distinct values in the window (``VALUE_CAPS`` raises
   this for ``event_type``, whose values are code identifiers). Over the cap, the reference keeps
   the name and the type, and the field is marked ``values_omitted``.
3. The value has the shape of an identifier (``VALUE_SHAPE``): at most ``MAX_VALUE_CHARS``
   characters, no white space.
4. The value does not look like personal data (``personal_data_reason``): an e-mail address, a path
   under a home directory or an absolute path, a coordinate pair, an IP address, a host name, a
   URL or an identifier (UUID). A value that fails is left out, and the field counts it in
   ``values_dropped``.

Field names, table names and labels go through the same personal-data screen.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType

#: Days of data that the closed-set values and the "value no longer exists" check cover.
WINDOW_DAYS: int = 30

#: Days of spans that the Tempo tag search covers. Tempo keeps 14 days; a longer window is refused.
TEMPO_WINDOW_DAYS: int = 7

#: Most distinct values a field may list. Above this, the field keeps its name and type only.
MAX_CLOSED_SET: int = 60

#: Per-field exceptions to ``MAX_CLOSED_SET``. ``event_type`` holds the event names of the code
#: (467 in 30 days on 2026-12-20): the names are the point of the reference.
VALUE_CAPS: Mapping[str, int] = MappingProxyType({"event_type": 1000})

#: Longest value that the reference lists.
MAX_VALUE_CHARS: int = 80

#: The shape of a listed value: an identifier, a model key, a status word. No white space.
VALUE_SHAPE: re.Pattern[str] = re.compile(r"[A-Za-z0-9_.:/<>+@\-]{1,80}")

#: Index families whose documents carry ``@timestamp``: the window applies to them. The other
#: families (monitors, captures, insights) are small and ILM bounds them, so all documents count.
WINDOWED_FAMILIES: frozenset[str] = frozenset({"agent-logs", "agent-topology"})

# The check writes its own result docs to this family. Reading it back would make the second run
# report a new source, so the family is never part of the reference. It is the default of the
# ``schema_reference_check_index_prefix`` setting (a test holds the two equal).
SELF_FAMILY = "agent-monitors-schema-reference"
EXCLUDED_FAMILIES: frozenset[str] = frozenset({SELF_FAMILY})


def _fields(*names: str) -> frozenset[str]:
    return frozenset(names)


#: source id -> the fields that may list values. ``elasticsearch/<family>``, ``postgres/<table>``,
#: ``neo4j/node/<Label>``, ``neo4j/relationship/<Type>``, ``tempo/span``.
#:
#: Left out on purpose, with the reason: ``reason`` and ``error`` (free text; one value of
#: ``reason`` held a home-directory path), ``component`` and ``logger`` (over the cap),
#: ``Location`` properties (``city``, ``country``, ``timezone`` are personal; ``place_source``
#: holds a host name), ``users`` columns (``email``, ``display_name``), every ``*_id`` field, and the
#: captures fields that hold messages, errors or threshold texts.
CLOSED_SET_FIELDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "elasticsearch/agent-logs": _fields(
            "event_type",
            "level",
            "decision",
            "provider",
            "role",
            "task_type",
            "mode",
            "tool_name",
            "tool",
            "model",
            "model_id",
            "backend",
            "action",
            "status",
            "outcome",
            "kind",
            "error_type",
        ),
        "elasticsearch/agent-topology": _fields(
            "topology",
            "task_type",
            "role",
            "model_role",
            "complexity",
            "decomposition_strategy",
            "planner_decision",
            "planner_mode",
            "planner_deployment",
            "primary_mode",
            "result_type",
            "seshat_effort",
        ),
        "elasticsearch/agent-captains-captures": _fields(
            "outcome",
            "grounding.mode",
            "grounding.spans.outcome",
            "steps.metadata.error_category",
            "recall_admission.state",
            "recall_admission.memory_state",
            "assembled_context.prompt_component_ids",
        ),
        "elasticsearch/agent-captains-captures-subagents": _fields(
            "stop_reason",
            "mode",
            "finish_reason",
            "rounds.tool",
            "rounds.finish_reason",
            "report_kind",
            "report_schema",
            "thoroughness",
            "skills_loaded",
            "model_role",
        ),
        "elasticsearch/agent-captains-funnel-events": _fields("event_type"),
        "elasticsearch/agent-captains-reflections": _fields(
            "type",
            "status",
            "proposed_change.category",
            "proposed_change.scope",
            "proposed_change.source",
        ),
        "elasticsearch/agent-insights": _fields("insight_type", "record_type"),
        "elasticsearch/agent-monitors-cache-erosion": _fields("kind"),
        "elasticsearch/agent-monitors-delivery-ratio": _fields("kind", "status"),
        "elasticsearch/agent-monitors-joinability": _fields("kind", "source", "outcome"),
        "elasticsearch/agent-monitors-joinability-substrate": _fields("status", "expected"),
        "elasticsearch/agent-monitors-projector-health": _fields("topology"),
        "elasticsearch/agent-monitors-slm-health": _fields("kind", "status", "writer"),
        "postgres/api_costs": _fields("provider", "purpose", "model"),
        "postgres/budget_counters": _fields("time_window", "provider", "role"),
        "postgres/budget_policies": _fields("time_window", "provider", "role"),
        "postgres/budget_reservations": _fields("status", "role"),
        "postgres/consolidation_attempts": _fields("outcome", "denial_reason", "role"),
        "postgres/dev_job_actions": _fields("action", "outcome"),
        "postgres/dev_job_calls": _fields("status"),
        "postgres/dev_job_extensions": _fields("decision"),
        "postgres/dev_job_tokens": _fields("status", "stop_reason"),
        "postgres/dev_jobs": _fields("mode", "state"),
        "postgres/grounding_enforcement_state": _fields("level"),
        "postgres/route_traces": _fields(
            "task_type", "complexity", "decomposition_strategy", "mode", "channel"
        ),
        "postgres/session_events": _fields("event_type"),
        "postgres/session_model_selections": _fields("role"),
        "postgres/sessions": _fields("mode", "channel", "execution_profile", "seshat_effort"),
        "postgres/settings_edit_audit": _fields("action"),
        "postgres/tool_approval_decisions": _fields("decision", "tool"),
        "postgres/user_constraint_preferences": _fields("constraint_name", "preferred_action"),
        "neo4j/node/Entity": _fields(
            "entity_type", "memory_type", "class", "visibility", "provenance_state", "source"
        ),
        "neo4j/node/Turn": _fields("visibility"),
        "tempo/span": _fields(
            "resource.service.name",
            "span.personal_agent.kind",
            "span.personal_agent.tool.name",
            "span.gen_ai.system",
            "span.gen_ai.operation.name",
            "span.gen_ai.request.model",
            "span.db.system",
            "span.http.method",
            "span.slm.emit_path",
        ),
    }
)

_PERSONAL_DATA: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[^@\s/]+@[^@\s/]+\.[A-Za-z]{2,}")),
    ("url", re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")),
    ("path", re.compile(r"(^|[\s=:\"'(])(/|~/|[A-Za-z]:[\\/])")),
    ("home_path", re.compile(r"/(home|Users|root)(/|$)|[A-Za-z]:\\Users", re.IGNORECASE)),
    (
        "coordinates",
        re.compile(r"-?\d{1,3}\.\d{3,}\s*[,;/ ]\s*-?\d{1,3}\.\d{3,}"),
    ),
    ("ip_address", re.compile(r"(?<![\d.])\d{1,3}(\.\d{1,3}){3}(?![\d.])")),
    (
        "ip_address",
        re.compile(r"(?i)(?<![0-9a-f:])([0-9a-f]{1,4}:){3,7}[0-9a-f]{0,4}(?![0-9a-f:])"),
    ),
    ("ip_address", re.compile(r"(?i)(?<![\w:])[0-9a-f]{0,4}::[0-9a-f]{0,4}(?![\w:])")),
    (
        "uuid",
        re.compile(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    ),
    # A dotted name that ends in letters: ``host.example.fr``. A version such as ``gpt-4.1`` ends in
    # a digit and passes. A false hit costs one value, which the field counts as dropped.
    ("host_name", re.compile(r"(?i)\b[a-z0-9][a-z0-9\-]*(\.[a-z0-9\-]+)*\.[a-z]{2,}\b")),
)


def personal_data_reason(text: str) -> str | None:
    """Say why a value or a name looks like personal data.

    Args:
        text: A closed-set value, a field name, a table name or a label.

    Returns:
        The kind of match (``email``, ``path``, ``home_path``, ``coordinates``, ``ip_address``,
        ``url``, ``uuid``, ``host_name``), or ``None`` when the text passes.
    """
    for reason, pattern in _PERSONAL_DATA:
        if pattern.search(text):
            return reason
    return None


def name_rejection(name: str) -> str | None:
    """Say why a field, table or label name may not be listed.

    A name is dotted by design (``grounding.spans.outcome``), so the host-name pattern does not
    apply to it.

    Args:
        name: A field, table or label name.

    Returns:
        The kind of personal data the name looks like, or ``None`` when the name may be listed.
    """
    reason = personal_data_reason(name)
    return None if reason == "host_name" else reason


def value_rejection(value: str) -> str | None:
    """Say why a closed-set value may not be listed.

    Args:
        value: A candidate value, as text.

    Returns:
        ``shape`` when the value is not an identifier, the kind of personal data it looks like, or
        ``None`` when the value may be listed.
    """
    reason = personal_data_reason(value)
    if reason is not None:
        return reason
    return None if VALUE_SHAPE.fullmatch(value) else "shape"


def screen_values(values: Iterable[str]) -> tuple[tuple[str, ...], int]:
    """Keep the values that may be listed.

    Args:
        values: The candidate values of one field.

    Returns:
        The kept values, sorted and without duplicates, and the number of values left out.
    """
    kept: set[str] = set()
    dropped = 0
    for value in set(values):
        if value_rejection(value) is None:
            kept.add(value)
        else:
            dropped += 1
    return tuple(sorted(kept)), dropped


def value_cap(field: str) -> int:
    """Return the most distinct values that a field may list.

    Args:
        field: The field name.

    Returns:
        ``VALUE_CAPS`` for the field, else ``MAX_CLOSED_SET``.
    """
    return VALUE_CAPS.get(field, MAX_CLOSED_SET)
