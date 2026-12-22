"""FRE-1886 criterion 4: a probe turn cannot use bash, notes_write or artifact_write.

Three layers hold the line, and each has a test:

- the model is never offered a tool outside ``probe_tools`` (primary and sub-agent);
- a call to such a tool is refused in ``ToolExecutionLayer`` even when the permission rules
  would allow it, so the refusal does not rest on a prompt that nobody answers;
- web search still runs;
- ``read_skill`` runs too (FRE-1890), and a tool that a skill reveals stays refused.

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
from personal_agent.orchestrator.executor import _primary_tool_definitions, _reveal_skill_tools
from personal_agent.orchestrator.prompt_prefix import primary_tool_definitions
from personal_agent.orchestrator.sub_agent import _build_tool_defs
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.telemetry import TraceContext
from personal_agent.tools import get_default_registry
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter
from tests._helpers.permissions import use_rules

_DENIED = ("bash", "notes_write", "artifact_write")
_ALLOW = ["bash(echo *)", "notes_write", "artifact_write"]
#: The real ``bash`` declares ``command``. The permission rules see declared parameters only
#: (FRE-1747), so a stub without it would be asked about an empty command.
_PARAMETERS = {
    "bash": [
        ToolParameter(
            name="command",
            type="string",
            description="command",
            required=True,
            default=None,
            json_schema=None,
        )
    ]
}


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
                parameters=_PARAMETERS.get(name, []),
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


async def _call(
    layer: ToolExecutionLayer,
    name: str,
    worker: str | None,
    revealed: frozenset[str] = frozenset(),
) -> dict[str, Any]:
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
        revealed_tools=revealed,
    )


# -- the allow-list file ---------------------------------------------------------------------


def test_the_shipped_allow_list_holds_web_search_and_none_of_the_denied_tools() -> None:
    """The list that ships: web search in, bash, notes_write and artifact_write out."""
    probe_tools = load_governance_config().probe_tools
    assert "web_search" in probe_tools
    assert "read_skill" in probe_tools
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


# -- FRE-1890: read_skill is on the list, and a reveal opens nothing ----------------------------

_REVEALING_SKILL = "log-search"
_REVEALED_TOOL = "search_logs"


def _layer_with_real_read_skill() -> tuple[ToolExecutionLayer, _Recorder]:
    """A layer with the real ``read_skill`` and a recording stub for the tool it reveals."""
    from personal_agent.tools.read_skill import read_skill_executor, read_skill_tool

    layer = _layer({})
    layer.registry.register(read_skill_tool, read_skill_executor)
    stub = _Recorder()
    layer.registry.register(
        ToolDefinition(
            name=_REVEALED_TOOL,
            description=_REVEALED_TOOL,
            category="read_only",
            parameters=[],
            risk_level="low",
            allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
            skill_provided=True,
        ),
        stub.run,
    )
    return layer, stub


def _probe_ctx(*, probe: bool) -> ExecutionContext:
    return ExecutionContext(
        session_id="s",
        trace_id="t",
        user_message="hi",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        probe_turn=probe,
    )


@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.parametrize("worker", [None, "general"])
@pytest.mark.asyncio
async def test_a_probe_call_to_read_skill_runs_and_returns_the_skill_body(
    worker: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FRE-1890 criterion 1, first half: a probe turn may call ``read_skill``."""
    use_rules(monkeypatch, allow=["read_skill", _REVEALED_TOOL])
    layer, _ = _layer_with_real_read_skill()

    result = await dispatch_tool_call(
        tool_call_id="c1",
        tool_name="read_skill",
        arguments={"name": _REVEALING_SKILL},
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id=None,
        loaded_skills=set(),
        principal="sub_agent" if worker else "primary",
        worker=worker,
    )

    assert result["success"] is True
    assert "not_available_to_probe" not in str(result["content"])
    assert result["tool_layer_output"]["skill_name"] == _REVEALING_SKILL
    assert result["tool_layer_output"]["body"]


@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.parametrize("worker", [None, "general"])
@pytest.mark.asyncio
async def test_a_probe_turn_still_gets_a_refusal_for_the_tool_that_a_skill_reveals(
    worker: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FRE-1890 criterion 1, second half: load the skill, then call the tool it reveals.

    The load succeeds and the reveal is recorded, as in a normal turn. The call to the revealed
    tool is refused before it runs, even when a permission rule allows it.
    """
    use_rules(monkeypatch, allow=["read_skill", _REVEALED_TOOL])
    layer, stub = _layer_with_real_read_skill()
    ctx = _probe_ctx(probe=True)

    loaded = await dispatch_tool_call(
        tool_call_id="c1",
        tool_name="read_skill",
        arguments={"name": _REVEALING_SKILL},
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id=None,
        loaded_skills=set(),
        principal="sub_agent" if worker else "primary",
        worker=worker,
    )
    assert loaded["success"] is True
    with patch(
        "personal_agent.orchestrator.executor._persist_revealed_tools", new=AsyncMock()
    ) as persist:
        await _reveal_skill_tools(ctx, loaded["tool_layer_output"])
    assert _REVEALED_TOOL in ctx.revealed_tools  # the reveal happened ...
    persist.assert_awaited_once()

    # The dispatch gate of the primary passes a revealed tool, so the probe filter is the wall.
    refused = await _call(layer, _REVEALED_TOOL, worker, frozenset(ctx.revealed_tools))

    assert refused["success"] is False
    assert "not_available_to_probe" in str(refused["content"])
    assert stub.calls == 0


def test_a_probe_turn_is_offered_read_skill_and_never_a_revealed_tool() -> None:
    """The model is offered ``read_skill``; a revealed tool stays out of its tool array."""
    layer, _ = _layer_with_real_read_skill()
    ctx = _probe_ctx(probe=True)
    ctx.revealed_tools = {_REVEALED_TOOL}
    with patch("personal_agent.orchestrator.executor._tool_registry", layer.registry):
        offered = _names(_primary_tool_definitions(ctx))

    assert offered == {"read_skill"}


def test_a_normal_turn_is_offered_the_revealed_tool() -> None:
    """Seeded negative: the same reveal puts the tool in the array of a normal turn."""
    layer, _ = _layer_with_real_read_skill()
    ctx = _probe_ctx(probe=False)
    ctx.revealed_tools = {_REVEALED_TOOL}
    with patch("personal_agent.orchestrator.executor._tool_registry", layer.registry):
        offered = _names(_primary_tool_definitions(ctx))

    assert {"read_skill", _REVEALED_TOOL} <= offered


@pytest.mark.asyncio
async def test_a_normal_call_to_the_revealed_tool_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seeded negative: outside a probe turn the same call reaches the executor."""
    use_rules(monkeypatch, allow=["read_skill", _REVEALED_TOOL])
    layer, stub = _layer_with_real_read_skill()

    result = await _call(layer, _REVEALED_TOOL, None, frozenset({_REVEALED_TOOL}))

    assert result["success"] is True
    assert stub.calls == 1


@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.asyncio
async def test_a_probe_read_skill_cannot_read_outside_the_skill_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``path`` argument stays inside the skill folder in a probe turn too."""
    use_rules(monkeypatch, allow=["read_skill"])
    layer, _ = _layer_with_real_read_skill()

    for path in ("../bash/SKILL.md", "../../pyproject.toml", "/etc/passwd"):
        result = await dispatch_tool_call(
            tool_call_id="c1",
            tool_name="read_skill",
            arguments={"name": _REVEALING_SKILL, "path": path},
            tool_layer=layer,
            trace_ctx=TraceContext.new_trace(),
            trace_id="t",
            session_id=None,
            loaded_skills=set(),
            principal="primary",
            worker=None,
        )
        assert result["success"] is False, path
        assert "invalid_path" in str(result["content"]), path
