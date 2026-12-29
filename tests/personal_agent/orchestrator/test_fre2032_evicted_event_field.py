# ruff: noqa: D103
"""FRE-2032 -- ``replayed_tool_results_evicted`` must reach Elasticsearch.

``agent-logs`` maps ``results`` as an object (another event writes an object there). The event wrote
``results=<int>``, so Elasticsearch rejected each such event whole. The count has its own name now.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from personal_agent.observability.schema_reference.reference import load_reference
from personal_agent.orchestrator import executor

_TEMPLATES = Path(__file__).resolve().parents[3] / "docker" / "elasticsearch"
_INTEGER_TYPES = {"long", "integer", "short"}


def _emit() -> dict[str, object]:
    ctx = SimpleNamespace(
        prompt_overhead_tokens=0,
        messages=[],
        turn_request_index=1,
        evicted_results=[],
        trace_id="t",
        session_id="s",
    )
    marks = [("t1", "call-a"), ("t1", "call-b")]
    with (
        patch("personal_agent.orchestrator.executor.log", MagicMock()) as log,
        patch(
            "personal_agent.orchestrator.session_history.evict_replayed_results",
            return_value=marks,
        ),
    ):
        executor._evict_replayed_results(ctx, 10, 20)  # type: ignore[arg-type]
    (call,) = [c for c in log.info.call_args_list if c.args[0] == "replayed_tool_results_evicted"]
    return dict(call.kwargs)


def _template_types(node: object, found: dict[str, set[str]]) -> None:
    """Collect ``field name -> {types}`` from every ``properties`` block of a template."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            for name, spec in props.items():
                if isinstance(spec, dict):
                    found.setdefault(name, set()).add(str(spec.get("type", "object")))
        for value in node.values():
            _template_types(value, found)
    elif isinstance(node, list):
        for value in node:
            _template_types(value, found)


def test_the_event_does_not_send_a_number_under_results() -> None:
    fields = _emit()
    assert "results" not in fields
    assert fields["evicted_result_count"] == 2


def test_the_new_field_name_is_mapped_as_another_type_nowhere() -> None:
    name = "evicted_result_count"
    live = load_reference().sources["elasticsearch/agent-logs"].fields
    assert name not in live or live[name].type in _INTEGER_TYPES
    types: dict[str, set[str]] = {}
    for path in _TEMPLATES.glob("*index-template.json"):
        _template_types(json.loads(path.read_text()), types)
    assert types.get(name, _INTEGER_TYPES) <= _INTEGER_TYPES
    # The old name does clash: the reference shows it as an object. This is why it was renamed.
    assert live["results"].type == "object"
