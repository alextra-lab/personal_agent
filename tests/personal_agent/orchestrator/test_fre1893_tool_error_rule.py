"""FRE-1893: one base-prompt rule for a tool error or an empty tool result.

Criterion 1: the rule is in the base prompt of every mode. It is one text for every mode, every
tool set and every probe turn, so the cached prompt start stays stable per tool set (FRE-1815,
FRE-1892). Criterion 2: with a fake tool error, the tool result that the model receives names the
tool and the reason (the envelope of ADR-0156 D6).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.brainstem.mode_manager import ModeManager
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.executor import execute_task_safe
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prepend_tool_prompts,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import TOOL_FAILURE_PROMPT
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition
from tests._helpers.permissions import use_rules

_STANZA = "## Operator\nYou are assisting Test User."

# The rule as the owner approved it, in the words that matter (FRE-1929, the final text: the user
# sees every failed call, a failed result is never filled, and `next_action` says what follows).
# The text itself is the constant; these are the parts that the model needs to act on.
_REQUIRED_PARTS = (
    "## Tool errors",
    "The user sees every failed call and its exact error",
    "A failed result is never filled with memory or a guess.",
    "Follow `next_action`.",
    "the user decides whether to continue",
)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry as production builds it, also the default one that the awareness block reads."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _probe_tools() -> list[str]:
    return list(load_governance_config().probe_tools)


# -- criterion 1: the rule is in the base prompt of every mode ---------------------------------


def test_the_rule_follows_next_action_and_does_not_say_retry_by_default() -> None:
    """The rule points at ``next_action``; it does not tell the model to retry."""
    for part in _REQUIRED_PARTS:
        assert part in TOOL_FAILURE_PROMPT, part
    assert "always retry" not in TOOL_FAILURE_PROMPT.lower()
    assert "retry" not in TOOL_FAILURE_PROMPT.lower()


@pytest.mark.parametrize("environment", [Environment.TEST, Environment.PRODUCTION])
@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("probe", [False, True])
def test_the_rule_is_in_the_base_prompt_of_every_mode(
    registry: ToolRegistry, mode: Mode, probe: bool, environment: Environment
) -> None:
    """Criterion 1: owner turn or probe turn, in every mode and environment, the rule is there."""
    probe_tools = _probe_tools() if probe else None
    names = prompt_tool_names(registry, mode, probe_tools)
    with patch.object(settings, "environment", environment):
        base = assemble_base_system_prompt(_STANZA, names)
    assert TOOL_FAILURE_PROMPT in base.text
    full, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    assert TOOL_FAILURE_PROMPT in full


def test_the_rule_is_in_the_base_prompt_of_a_turn_with_no_tool_at_all() -> None:
    """The rule does not depend on the tool list: an empty list gets the same text."""
    assert TOOL_FAILURE_PROMPT in assemble_base_system_prompt("", ()).text


def test_the_rule_text_is_the_same_for_every_tool_set(registry: ToolRegistry) -> None:
    """The rule is cut out of each base prompt; every cut is equal, so the start stays stable."""
    cuts = set()
    for mode in Mode:
        for probe_tools in (None, _probe_tools(), []):
            names = prompt_tool_names(registry, mode, probe_tools)
            text = assemble_base_system_prompt(_STANZA, names).text
            start = text.index("## Tool errors")
            end = text.find("\n## ", start + 1)
            cuts.add(text[start : end if end != -1 else len(text)].strip())
    assert len(cuts) == 1


def test_the_rule_names_no_tool(registry: ToolRegistry) -> None:
    """A rule that names a tool would depend on the tool list (FRE-1892)."""
    for name in registry.list_tool_names():
        assert f"`{name}`" not in TOOL_FAILURE_PROMPT
        assert f" {name} " not in TOOL_FAILURE_PROMPT


def test_the_rule_sits_in_the_static_start_before_the_operator_stanza(
    registry: ToolRegistry,
) -> None:
    """The rule follows the reasoning discipline and comes before the operator stanza."""
    names = prompt_tool_names(registry, Mode.NORMAL)
    text = assemble_base_system_prompt(_STANZA, names).text
    assert text.index("## Reasoning") < text.index("## Tool errors") < text.index("## Operator")


def _mock_client() -> AsyncMock:
    mock = AsyncMock()
    mock.model_configs = {}
    mock.respond.return_value = {
        "role": "assistant",
        "content": "Done.",
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2},
        "raw": {},
        "cost_usd": 0.0,
    }
    return mock


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_turn", [False, True])
async def test_the_executor_sends_the_rule_on_an_owner_turn_and_a_probe_turn(
    probe_turn: bool,
) -> None:
    """The real pipeline: the system prompt of the first model call holds the rule."""
    saved = ex._tool_registry
    ex._tool_registry = None
    try:
        client = _mock_client()
        session_manager = SessionManager()
        session_id = session_manager.create_session(Mode.NORMAL, Channel.CHAT)
        ctx = ExecutionContext(
            session_id=session_id,
            trace_id="fre1893trace0000000000000000000",
            user_message="What is the weather in Lisbon?",
            mode=Mode.NORMAL,
            channel=Channel.CHAT,
            probe_turn=probe_turn,
        )
        ctx.turn_started_at = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)
        with patch("personal_agent.llm_client.factory.get_llm_client", return_value=client):
            await execute_task_safe(ctx, session_manager)
        first_call: dict[str, Any] = client.respond.call_args_list[0].kwargs
    finally:
        ex._tool_registry = saved
    assert TOOL_FAILURE_PROMPT in first_call["system_prompt"]


# -- criterion 2: the tool result that the model receives names the tool and the reason -------

_FAKE_TOOL = "lookup_place"
_FAKE_REASON = "No place named 'Atlantis' was found."
FakeCode = Literal["unknown_place"]


class _FakeError(ToolError[FakeCode]):
    """The fake tool's typed failure."""


async def _unknown_place(place: str = "") -> dict[str, object]:
    raise _FakeError(
        "unknown_place",
        _FAKE_REASON,
        retryable=False,
        next_action="Ask the user for a place that exists. Do not guess coordinates.",
    )


class _Modes:
    def get_current_mode(self) -> Mode:
        return Mode.NORMAL


@pytest.fixture
def failing_layer(monkeypatch: pytest.MonkeyPatch) -> ToolExecutionLayer:
    """The real execution layer over one fake tool that fails with a typed error."""
    use_rules(monkeypatch, allow=[_FAKE_TOOL])
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name=_FAKE_TOOL,
            description="Looks up a place.",
            category="read_only",
            parameters=[],
            risk_level="low",
            allowed_modes=["NORMAL"],
            error_codes=error_codes(_FakeError),
        ),
        _unknown_place,
    )
    governance = load_governance_config()
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=governance,
        mode_manager=ModeManager(governance_config=governance),
    )
    monkeypatch.setattr(ex, "_tool_registry", registry)
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: layer)
    monkeypatch.setattr(ex, "get_default_registry", lambda: registry)
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)
    monkeypatch.setattr(ex, "_report_turn_progress", AsyncMock())
    monkeypatch.setattr(ex, "get_mode_manager", lambda: _Modes())
    return layer


@pytest.mark.asyncio
async def test_a_tool_error_reaches_the_model_with_the_tool_and_the_reason(
    failing_layer: ToolExecutionLayer,
) -> None:
    """Criterion 2: the tool message that the model reads names the tool and holds the envelope."""
    ctx = ExecutionContext(
        session_id="session-fre1893",
        trace_id="trace-fre1893",
        user_message="Where is Atlantis?",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )
    ctx.messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": _FAKE_TOOL,
                        "arguments": json.dumps({"place": "Atlantis"}),
                    },
                }
            ],
        }
    )

    state = await ex.step_tool_execution(ctx, MagicMock(), TraceContext(trace_id=ctx.trace_id))

    assert state == TaskState.LLM_CALL
    tool_messages = [m for m in ctx.messages if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    message = tool_messages[0]
    assert message["name"] == _FAKE_TOOL  # the tool
    assert message["tool_call_id"] == "c1"
    envelope = json.loads(message["content"])  # the reason, in the fields that the rule names
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "unknown_place"
    assert envelope["error"]["message"] == _FAKE_REASON
    assert envelope["error"]["retryable"] is False
    assert "Do not guess coordinates" in envelope["error"]["next_action"]
    # The field that the rule tells the model to follow is a field of this envelope.
    assert "`next_action`" in TOOL_FAILURE_PROMPT
    assert "next_action" in envelope["error"]
