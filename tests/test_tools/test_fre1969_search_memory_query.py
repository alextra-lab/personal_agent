"""FRE-1969: the model writes ``query`` for ``search_memory``; ``query_text`` still works.

``web_search``, ``notes_search`` and ``find_linear_issues`` name their search text ``query``. Only
``search_memory`` named it ``query_text``, and a model that wrote ``query`` lost a call. The model
sees ``query`` now. A call with the old name (a stored history, a skill, a test) is mapped to
``query`` in one place, before the permission check, the loop gate, the logs and the schema check.
"""

from __future__ import annotations

import copy
import json
from collections.abc import MutableMapping
from typing import Any
from unittest.mock import MagicMock

import pytest

from personal_agent.config import load_governance_config
from personal_agent.governance.models import Mode, ToolPolicy
from personal_agent.orchestrator.loop_gate import stable_hash
from personal_agent.telemetry import TraceContext
from personal_agent.tools import get_default_registry
from personal_agent.tools.argument_aliases import canonical_arguments
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.memory_search import search_memory_tool
from personal_agent.tools.registry import ToolRegistry
from tests._helpers.log_capture import capture_log_records
from tests._helpers.permissions import use_rules

SECRET = "ZQXJ-recall-1969"


# ---------------------------------------------------------------------------
# AC-2: the definition shows only ``query``
# ---------------------------------------------------------------------------


def test_the_definition_names_the_search_text_query() -> None:
    """AC-2: the parameter is `query`, it is required, and `query_text` is gone."""
    names = [p.name for p in search_memory_tool.parameters]
    assert "query" in names
    assert "query_text" not in names
    query = next(p for p in search_memory_tool.parameters if p.name == "query")
    assert query.required is True


def test_no_text_the_model_reads_names_the_old_parameter() -> None:
    """The prompt does not mention the old name: the model reads one name only."""
    registry = get_default_registry()
    llm_tool = next(
        t
        for t in registry.get_tool_definitions_for_llm()
        if t["function"]["name"] == "search_memory"
    )
    text = json.dumps(llm_tool)
    assert "query_text" not in text
    assert "query" in llm_tool["function"]["parameters"]["properties"]
    assert llm_tool["function"]["parameters"]["required"] == ["query"]


def test_the_definition_is_not_longer_than_before() -> None:
    """The definition was 2,205 characters as JSON (FRE-1944 measure); it must not grow.

    FRE-2001 added two sentences about `passages` (125 characters), so the limit is 2,330.
    """
    registry = get_default_registry()
    llm_tool = next(
        t
        for t in registry.get_tool_definitions_for_llm()
        if t["function"]["name"] == "search_memory"
    )
    assert len(json.dumps(llm_tool, ensure_ascii=False)) <= 2330


# ---------------------------------------------------------------------------
# The one place that maps the old name
# ---------------------------------------------------------------------------


def test_the_old_name_is_mapped_to_the_new_one() -> None:
    """The old name becomes `query`; other arguments stay."""
    assert canonical_arguments("search_memory", {"query_text": "Athens", "limit": 3}) == {
        "query": "Athens",
        "limit": 3,
    }


def test_a_call_with_the_new_name_is_unchanged() -> None:
    """A call that says `query` needs no mapping."""
    arguments = {"query": "Athens"}
    assert canonical_arguments("search_memory", arguments) == {"query": "Athens"}


def test_when_both_names_are_present_the_new_one_wins() -> None:
    """A call with both names keeps the value of `query`."""
    result = canonical_arguments("search_memory", {"query": "new", "query_text": "old"})
    assert result == {"query": "new"}


def test_the_mapping_does_not_change_the_input_and_leaves_other_tools_alone() -> None:
    """The input stays as it was, and another tool keeps its own arguments."""
    arguments = {"query_text": "Athens"}
    canonical_arguments("search_memory", arguments)
    assert arguments == {"query_text": "Athens"}
    other = {"query_text": "Athens"}
    assert canonical_arguments("web_search", other) == {"query_text": "Athens"}


def test_a_value_that_is_not_an_object_passes_through() -> None:
    """A JSON list is not an argument object: the schema check refuses it as before."""
    assert canonical_arguments("search_memory", ["query_text"]) == ["query_text"]  # type: ignore[arg-type]


def test_both_forms_have_one_loop_gate_hash() -> None:
    """The loop gate hashes the mapped arguments: a repeat in the other form is a repeat."""
    old = stable_hash(canonical_arguments("search_memory", {"query_text": "Athens"}))
    new = stable_hash(canonical_arguments("search_memory", {"query": "Athens"}))
    assert old == new


# ---------------------------------------------------------------------------
# AC-1: both names work, through the tool execution layer
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []

    async def run(self, query: str = "", limit: int = 10) -> dict[str, Any]:
        self.received.append({"query": query, "limit": limit})
        return {"matched_turns": []}


def _layer(tool: _Recorder, definition: Any = search_memory_tool) -> ToolExecutionLayer:
    registry = ToolRegistry()
    registry.register(definition, tool.run)
    config = copy.deepcopy(load_governance_config())
    config.tools["search_memory"] = ToolPolicy(allowed_in_modes=["NORMAL"])
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=registry, governance_config=config, mode_manager=mode_manager
    )


async def _call(
    layer: ToolExecutionLayer, arguments: dict[str, Any]
) -> tuple[Any, list[MutableMapping[str, Any]]]:
    with capture_log_records() as logs:
        result = await layer.execute_tool(
            "search_memory", arguments, TraceContext.new_trace(), session_id="sess-1969"
        )
    return result, logs


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["query", "query_text"])
async def test_a_call_with_either_name_reaches_the_tool_as_query(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the tool gets `query`, nothing is dropped as unknown, and the log says `query`."""
    use_rules(monkeypatch, allow=["search_memory"])
    tool = _Recorder()
    result, logs = await _call(_layer(tool), {name: "Athens", "limit": 3})

    assert result.success is True, result.error
    assert tool.received == [{"query": "Athens", "limit": 3}]
    events = {str(e.get("event")) for e in logs}
    # The old name is not dropped as an unknown parameter, and no schema check fails.
    assert "tool_call_invalid_parameters_filtered" not in events
    assert "tool_schema_validation_failed" not in events
    started = [e for e in logs if e.get("event") == "tool_call_started"]
    assert started[0]["arguments"] == {"query": "Athens", "limit": 3}


@pytest.mark.asyncio
async def test_a_call_without_the_search_text_still_fails_the_schema_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mapping does not make `query` optional."""
    use_rules(monkeypatch, allow=["search_memory"])
    tool = _Recorder()
    result, _ = await _call(_layer(tool), {"limit": 3})
    assert result.success is False
    assert tool.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["query", "query_text"])
async def test_the_redaction_covers_both_names(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A private ``query`` (FRE-1941 masks by definition) is masked when the call says ``query_text``."""
    use_rules(monkeypatch, allow=["search_memory"])
    private = search_memory_tool.model_copy(
        update={
            "parameters": [
                p.model_copy(update={"private": True}) if p.name == "query" else p
                for p in search_memory_tool.parameters
            ]
        }
    )
    tool = _Recorder()
    result, logs = await _call(_layer(tool, private), {name: SECRET})

    assert result.success is True, result.error
    assert tool.received == [{"query": SECRET, "limit": 10}]  # the tool gets the real value
    assert [e.get("event") for e in logs if SECRET in json.dumps(e, default=str)] == []
    started = [e for e in logs if e.get("event") == "tool_call_started"]
    assert started[0]["arguments"] == {"query": f"[private:str:{len(SECRET)}]"}


# ---------------------------------------------------------------------------
# The two loops map the call before the loop gate and before the dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["query", "query_text"])
async def test_the_primary_loop_hands_the_dispatch_one_form_and_one_hash(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the primary loop dispatches `query` and hashes `query`, whatever the model wrote."""
    import personal_agent.orchestrator.executor as ex
    from personal_agent.orchestrator.channels import Channel
    from personal_agent.orchestrator.types import ExecutionContext

    seen: list[dict[str, Any]] = []

    async def dispatch(tool_call_id: str, tool_name: str, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": json.dumps({"ok": True}),
            "success": True,
            "latency_ms": 1.0,
            "output_hash": "h",
            "gate_result": kwargs["gate_result"],
            "args_hash": kwargs["args_hash"],
            "loop_policy": kwargs["loop_policy"],
            "tool_layer_output": None,
            "tool_layer_error": None,
            "terminal": False,
            "terminal_reason": None,
            "terminal_next_step": None,
        }

    async def no_status(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)
    monkeypatch.setattr(ex, "_report_turn_progress", no_status)
    monkeypatch.setattr(ex, "dispatch_tool_call", dispatch)
    ctx = ExecutionContext(
        session_id="00000000-0000-4000-8000-000000001969",
        trace_id="trace-1969",
        user_message="What do we know about Athens?",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )
    ctx.messages = [
        {"role": "user", "content": "What do we know about Athens?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc-1",
                    "function": {
                        "name": "search_memory",
                        "arguments": json.dumps({name: "Athens"}),
                    },
                }
            ],
        },
    ]
    await ex.step_tool_execution(ctx, MagicMock(), TraceContext(trace_id="trace-1969"))

    assert len(seen) == 1
    assert seen[0]["arguments"] == {"query": "Athens"}
    assert seen[0]["args_hash"] == stable_hash({"query": "Athens"})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["query", "query_text"])
async def test_a_worker_call_with_either_name_passes_the_schema_check(name: str) -> None:
    """AC-1: a worker call with either name reaches the real tool."""
    from personal_agent.orchestrator.sub_agent_types import SubAgentSpec
    from personal_agent.orchestrator.worker_types import WorkerType
    from tests._helpers.worker_run import run_worker, shared_layer, worker_layer

    spec = SubAgentSpec(
        task="look up Athens",
        context=[],
        timeout_seconds=30.0,
        tools=["search_memory"],
        worker_type=WorkerType.GENERAL,
    )
    with shared_layer(worker_layer()):
        run = await run_worker(spec, [("search_memory", {name: "Athens"})])
    payload = run.payload("c0")
    # No memory service runs in a unit test: the call reaches the tool and fails there.
    assert payload["error"]["code"] == "memory_unavailable", payload
