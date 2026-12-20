"""FRE-1886 criterion 4: a probe turn cannot use bash, notes_write or artifact_write.

Three layers hold the line, and each has a test:

- the model is never offered a tool outside ``probe_tools`` (primary and sub-agent);
- a call to such a tool is refused in ``ToolExecutionLayer`` even when the permission rules
  would allow it, so the refusal does not rest on a prompt that nobody answers;
- web search still runs.

Each refusal test has a seeded negative: the same call outside a probe context runs.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.orchestrator import Channel
from personal_agent.orchestrator.executor import _primary_tool_definitions
from personal_agent.orchestrator.prompt_prefix import primary_tool_definitions
from personal_agent.orchestrator.sub_agent import _build_tool_defs
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.telemetry import TraceContext
from personal_agent.tools import get_default_registry
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition
from tests._helpers.permissions import use_rules

_DENIED = ("bash", "notes_write", "artifact_write")
_ALLOW = ["bash(echo *)", "notes_write", "artifact_write"]


@pytest.fixture
def in_probe_context() -> Iterator[None]:
    """Run the test inside a probe turn."""
    token = bind_probe_turn(True)
    try:
        yield
    finally:
        reset_probe_turn(token)


def _names(definitions: list[dict[str, Any]]) -> set[str]:
    return {d["function"]["name"] for d in definitions}


class _Recorder:
    """Tool executor that records the calls that reach it."""

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {"ran": True}


def _layer(recorders: dict[str, _Recorder]) -> ToolExecutionLayer:
    """A layer with the real governance config and one recording stub per tool name."""
    registry = ToolRegistry()
    for name, recorder in recorders.items():
        registry.register(
            ToolDefinition(
                name=name,
                description=name,
                category="read_only",
                parameters=[],
                risk_level="low",
                allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
            ),
            recorder.run,
        )
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
    )


async def _call(layer: ToolExecutionLayer, name: str, worker: str | None) -> dict[str, Any]:
    return await dispatch_tool_call(
        tool_call_id="c1",
        tool_name=name,
        arguments={"command": "echo hi"} if name == "bash" else {},
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id=None,
        loaded_skills=set(),
        principal="sub_agent" if worker else "primary",
        worker=worker,
    )


# -- the allow-list file ---------------------------------------------------------------------


def test_the_shipped_allow_list_holds_web_search_and_none_of_the_denied_tools() -> None:
    """The list that ships: web search in, bash, notes_write and artifact_write out."""
    probe_tools = load_governance_config().probe_tools
    assert "web_search" in probe_tools
    assert not set(_DENIED) & set(probe_tools)
    config = load_governance_config()
    known = set(config.tools) | set(config.sub_agent_tools)
    assert set(probe_tools) <= known, "a name in probe_tools that no policy knows is a typo"


# -- what the model is offered ---------------------------------------------------------------


def test_the_primary_is_offered_only_the_allow_list_in_a_probe_turn() -> None:
    """Criterion 4: the primary's definitions hold web search and none of the denied tools."""
    ctx = ExecutionContext(
        session_id="s",
        trace_id="t",
        user_message="hi",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        probe_turn=True,
    )
    registry = _layer({name: _Recorder() for name in (*_DENIED, "web_search")}).registry
    with patch("personal_agent.orchestrator.executor._tool_registry", registry):
        offered = _names(_primary_tool_definitions(ctx))

    assert "web_search" in offered
    assert not set(_DENIED) & offered
    assert offered <= set(load_governance_config().probe_tools)


def test_a_normal_turn_is_offered_the_denied_tools() -> None:
    """Seeded negative: the same registry offers them to a normal turn."""
    ctx = ExecutionContext(
        session_id="s", trace_id="t", user_message="hi", mode=Mode.NORMAL, channel=Channel.CHAT
    )
    registry = _layer({name: _Recorder() for name in (*_DENIED, "web_search")}).registry
    with patch("personal_agent.orchestrator.executor._tool_registry", registry):
        assert set(_DENIED) <= _names(_primary_tool_definitions(ctx))


def test_an_empty_allow_list_offers_no_tool() -> None:
    """Default deny: a probe list with no entry offers nothing, it does not fall back to all."""
    assert primary_tool_definitions(get_default_registry(), Mode.NORMAL, (), probe_tools=[]) == []


@pytest.mark.usefixtures("in_probe_context")
def test_a_sub_agent_of_a_probe_turn_holds_its_grants_cut_to_the_allow_list() -> None:
    """A worker granted bash and web search holds web search only, inside a probe turn."""
    layer = _layer({"web_search": _Recorder(), "bash": _Recorder(), "run_python": _Recorder()})
    with patch(
        "personal_agent.orchestrator.sub_agent.get_shared_tool_execution_layer", lambda: layer
    ):
        defs = _build_tool_defs(["web_search", "bash", "run_python"])

    assert defs is not None
    assert _names(defs) == {"web_search"}


def test_a_sub_agent_of_a_normal_turn_holds_all_its_grants() -> None:
    """Seeded negative: outside a probe turn the same worker holds every grant."""
    layer = _layer({"web_search": _Recorder(), "bash": _Recorder(), "run_python": _Recorder()})
    with patch(
        "personal_agent.orchestrator.sub_agent.get_shared_tool_execution_layer", lambda: layer
    ):
        defs = _build_tool_defs(["web_search", "bash", "run_python"])

    assert defs is not None
    assert _names(defs) == {"web_search", "bash", "run_python"}


# -- what a call can do ----------------------------------------------------------------------


@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.parametrize("worker", [None, "general"])
@pytest.mark.parametrize("tool", _DENIED)
@pytest.mark.asyncio
async def test_a_probe_call_to_a_denied_tool_is_refused_before_it_runs(
    tool: str, worker: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 4: refused for the primary and for a worker, even if a rule allows the call."""
    use_rules(monkeypatch, allow=_ALLOW)
    recorders = {name: _Recorder() for name in (*_DENIED, "web_search")}
    layer = _layer(recorders)

    result = await _call(layer, tool, worker)

    assert result["success"] is False
    assert "not_available_to_probe" in str(result["content"])
    assert recorders[tool].calls == 0


@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.parametrize("worker", [None, "general"])
@pytest.mark.asyncio
async def test_a_probe_call_to_web_search_runs(
    worker: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 4: web search is on the list, so the call reaches its executor."""
    use_rules(monkeypatch, allow=["web_search"])
    recorders = {name: _Recorder() for name in (*_DENIED, "web_search")}
    layer = _layer(recorders)

    result = await _call(layer, "web_search", worker)

    assert result["success"] is True
    assert recorders["web_search"].calls == 1


@pytest.mark.parametrize("worker", [None, "general"])
@pytest.mark.parametrize("tool", _DENIED)
@pytest.mark.asyncio
async def test_a_normal_call_to_a_denied_tool_runs(
    tool: str, worker: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeded negative: with the same rules and no probe context, the call runs."""
    use_rules(monkeypatch, allow=_ALLOW)
    recorders = {name: _Recorder() for name in (*_DENIED, "web_search")}
    layer = _layer(recorders)

    result = await _call(layer, tool, worker)

    assert result["success"] is True
    assert recorders[tool].calls == 1


@pytest.mark.parametrize(("probe", "asked"), [(True, 0), (False, 1)])
@pytest.mark.asyncio
async def test_a_probe_call_to_a_denied_tool_raises_no_approval_card(
    probe: bool, asked: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FRE-1887: the refusal runs before the permission ask, so a probe never gets a card.

    A probe holds a socket and could answer a card. The card for ``bash`` would let it add a
    session rule for the tool. Seeded negative: a normal turn raises the card.
    """
    use_rules(monkeypatch, ask=["bash"])
    monkeypatch.setattr(settings, "approval_ui_enabled", True)
    request = AsyncMock(return_value=SimpleNamespace(decision="deny", model=None, answers=None))
    monkeypatch.setattr("personal_agent.tools.executor._request_approval", request)
    recorders = {name: _Recorder() for name in (*_DENIED, "web_search")}
    layer = _layer(recorders)
    layer.transport = AsyncMock()
    token = bind_probe_turn(probe)
    try:
        await dispatch_tool_call(
            tool_call_id="c1",
            tool_name="bash",
            arguments={"command": "echo hi"},
            tool_layer=layer,
            trace_ctx=TraceContext.new_trace(),
            trace_id="t",
            session_id="s1",
            loaded_skills=set(),
            principal="primary",
            worker=None,
        )
    finally:
        reset_probe_turn(token)
    assert request.await_count == asked
    assert recorders["bash"].calls == 0
