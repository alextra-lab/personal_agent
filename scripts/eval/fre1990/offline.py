"""The offline harness: the real orchestrator with a scripted model and fake tools (FRE-1990).

A turn runs through the real ``Orchestrator.handle_user_request``. The model is a function that
returns the next scripted step. The tools are the real tool definitions with executors that
return a text that the caller supplies. So the requests that this module captures are the ones
that the gateway would send: the real start prompt, the real tool list, the real history code
and the real in-turn messages.

Nothing leaves the process. A probe turn writes no capture and no reflection (FRE-1886), and
:func:`isolate_environment` points every substrate to the test stack.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

#: Names of the environment variables that :func:`isolate_environment` sets. Names only.
_FORCED_ENVIRONMENT: dict[str, str] = {
    "APP_ENV": "test",
    "AGENT_NEO4J_URI": "bolt://localhost:7688",
    "AGENT_ELASTICSEARCH_URL": "http://localhost:9201",
    "AGENT_SUBSTRATE_PROFILE": "test",
    "AGENT_DATABASE_URL": (
        "postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5433/personal_agent"
    ),
    "AGENT_DATABASE_ADMIN_URL": (
        "postgresql+asyncpg://agent:agent_dev_password@localhost:5433/personal_agent"
    ),
    "AGENT_SYSGRAPH_DATABASE_URL": (
        "postgresql+asyncpg://sysgraph_role:sysgraph_dev_password@localhost:5433/personal_agent"
    ),
    "AGENT_ELASTICSEARCH_INDEX_PREFIX": "agent-logs-test",
    "AGENT_CAPTAINS_LOG_INDEX_PREFIX": "agent-captains-test",
    "AGENT_SLM_BASE_URL": "http://localhost:9099",
    "AGENT_PROMPT_DEBUG_CAPTURE_ENABLED": "false",
    "AGENT_PREFIX_WARMUP_ENABLED": "false",
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "LITELLM_MODE": "PRODUCTION",
}


def isolate_environment(*, primitive_tools: bool = True) -> None:
    """Point every substrate to the test stack, before the first ``personal_agent`` import.

    The command-line tools call this first. The values are forced, so an exported variable can
    never aim a tool at a production substrate. The model address is a dead local port: the
    tools send the model requests with their own client, never with the one of the service.

    Args:
        primitive_tools: Register the primitive tools (``read``, ``bash``, ...), as the gateway
            does. The offline build reads this flag once, when it builds the tool list.
    """
    os.environ.update(_FORCED_ENVIRONMENT)
    os.environ["AGENT_PRIMITIVE_TOOLS_ENABLED"] = "true" if primitive_tools else "false"


@dataclass(frozen=True)
class ScriptedStep:
    """One scripted model call.

    Attributes:
        calls: The tool calls, as ``(name, arguments)``. Empty means: the model answers.
        reasoning: The reasoning text that the call carries, or ``None``.
        text: The text before the calls (a note of the model), empty for none.
    """

    calls: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    reasoning: str | None = None
    text: str = ""


@dataclass(frozen=True)
class CapturedRequest:
    """One model request of a turn, as the orchestrator hands it to the client.

    Attributes:
        messages: The messages of the request (system prompt not included).
        system_prompt: The static system prompt.
        tools: The tool definitions of the request.
    """

    messages: list[dict[str, Any]]
    system_prompt: str | None
    tools: list[dict[str, Any]] | None


@dataclass
class TurnRecord:
    """The record of one offline turn.

    Attributes:
        result: The orchestrator result.
        requests: Every model request of the turn, in order.
    """

    result: dict[str, Any]
    requests: list[CapturedRequest] = field(default_factory=list)


def gateway_output(
    user_message: str,
    trace_id: str,
    session_id: str,
    memory: Sequence[dict[str, Any]] = (),
) -> Any:
    """Build the minimal gateway output of a conversational turn.

    Args:
        user_message: The user message.
        trace_id: The trace id of the turn.
        session_id: The session id.
        memory: Recalled memory items. With one item the turn carries a recalled-memory exchange
            (the ``memory_recall`` tool result), as a turn with memory does in production.

    Returns:
        A ``GatewayOutput``.
    """
    from personal_agent.captains_log.turn_evidence import build_recall_candidates
    from personal_agent.governance.models import Mode
    from personal_agent.request_gateway.types import (
        AssembledContext,
        Complexity,
        DecompositionResult,
        DecompositionStrategy,
        GatewayOutput,
        GovernanceContext,
        IntentResult,
        TaskType,
    )

    return GatewayOutput(
        intent=IntentResult(
            task_type=TaskType.CONVERSATIONAL,
            complexity=Complexity.SIMPLE,
            confidence=0.9,
            signals=[],
        ),
        governance=GovernanceContext(mode=Mode.NORMAL, expansion_permitted=False),
        decomposition=DecompositionResult(strategy=DecompositionStrategy.SINGLE, reason="offline"),
        context=AssembledContext(
            messages=[{"role": "user", "content": user_message}],
            memory_context=list(memory),
            tool_definitions=None,
            recall_candidates=build_recall_candidates(list(memory), {}),
        ),
        session_id=session_id,
        trace_id=trace_id,
    )


def history_row(
    role: str, content: str, trace_id: str, timestamp: datetime | None = None
) -> dict[str, Any]:
    """Build one stored session row, in the form of the ``sessions.messages`` column.

    Args:
        role: ``user`` or ``assistant``.
        content: The text.
        trace_id: The trace of the turn that wrote the row.
        timestamp: The stored time, or ``None`` for a fixed one.

    Returns:
        The row.
    """
    return {
        "role": role,
        "content": content,
        "trace_id": trace_id,
        "timestamp": (timestamp or datetime(2026, 12, 1, 10, 0, tzinfo=UTC)).isoformat(),
        "metadata": {"source": "service.app"},
    }


def _primitive_definition(name: str) -> Any:
    """Return the definition of a primitive tool that the default registry does not hold.

    The registry holds the primitive tools only when ``primitive_tools_enabled`` is set at its
    first build. The definition is the same either way.

    Args:
        name: ``read``, ``write``, ``edit``, ``bash`` or ``run_python``.

    Returns:
        The ``ToolDefinition``.

    Raises:
        KeyError: Any other name.
    """
    import importlib

    modules = {
        "read": ("read", "read_tool"),
        "write": ("write", "write_tool"),
        "edit": ("edit", "edit_tool"),
        "bash": ("bash", "bash_tool"),
        "run_python": ("run_python", "run_python_tool"),
    }
    if name not in modules:
        raise KeyError(f"no tool definition for {name!r}")
    module, attribute = modules[name]
    return getattr(importlib.import_module(f"personal_agent.tools.primitives.{module}"), attribute)


def build_registry(
    results: Mapping[str, Callable[[Mapping[str, Any]], str]],
    *,
    retention: str | None = None,
) -> Any:
    """Build a tool registry with the REAL definitions and fake executors.

    Args:
        results: For each tool name, a function from the arguments of the call to the stored
            text of the result.
        retention: A ``result_retention`` value to set on every definition, or ``None`` to keep
            the real one.

    Returns:
        A ``ToolRegistry``.

    Raises:
        KeyError: A name that the default registry does not hold.
    """
    from personal_agent.tools import get_default_registry
    from personal_agent.tools.registry import ToolRegistry

    real = get_default_registry()
    registry = ToolRegistry()
    for name, make_text in results.items():
        found = real.get_tool(name)
        base = found[0] if found is not None else _primitive_definition(name)

        async def _async_executor(
            _make: Callable[[Mapping[str, Any]], str] = make_text, **arguments: Any
        ) -> dict[str, str]:
            return {"text": _make(arguments)}

        # A skill-provided tool stays hidden until a skill loads it. The replay plays the call
        # that the stored conversation made, so the definition is shown at once.
        update: dict[str, Any] = {"skill_provided": False}
        if retention is not None:
            update["result_retention"] = retention
        definition = base.model_copy(update=update)
        registry.register(definition, _async_executor)
    return registry


def _virtual_workspace_path(raw_path: str, *_args: Any, **_kwargs: Any) -> Path:
    """Map a ``/workspace`` path to a path in the workspace volume, with no folder made."""
    from personal_agent.tools.primitives.session_workspace import VIRTUAL_ROOT, WORKSPACE_BASE

    return Path(WORKSPACE_BASE) / "offline" / str(raw_path)[len(VIRTUAL_ROOT) :].lstrip("/")


async def run_turn(
    orchestrator: Any,
    session_id: str,
    user_message: str,
    trace_id: str,
    steps: Sequence[ScriptedStep],
    final_text: str,
    registry: Any,
    *,
    on_request: Callable[[CapturedRequest], Awaitable[None]] | None = None,
    memory: Sequence[dict[str, Any]] = (),
    retrieved_pieces: str | None = None,
) -> TurnRecord:
    """Run one real orchestrator turn. Model call ``i`` plays ``steps[i]``, then it answers.

    Args:
        orchestrator: An ``Orchestrator`` whose session holds the history of the turn.
        session_id: The session id.
        user_message: The user message.
        trace_id: The trace id.
        steps: The scripted tool-call steps.
        final_text: The answer of the last model call.
        registry: The registry from :func:`build_registry`.
        on_request: An optional coroutine that sees each request before the scripted reply.
        memory: Recalled memory items for the gateway output.
        retrieved_pieces: The pieces of removed results for the turn (the search block).

    Returns:
        The orchestrator result and every request.
    """
    from personal_agent.governance.models import Mode
    from personal_agent.governance.permissions import PermissionRules, parse_rule
    from personal_agent.orchestrator import Channel
    from personal_agent.tools.executor import ToolExecutionLayer

    record = TurnRecord(result={})

    async def _respond(**kwargs: Any) -> dict[str, Any]:
        request = CapturedRequest(
            messages=[dict(m) for m in kwargs["messages"]],
            system_prompt=kwargs.get("system_prompt"),
            tools=kwargs.get("tools"),
        )
        record.requests.append(request)
        if on_request is not None:
            await on_request(request)
        index = len(record.requests) - 1
        step = steps[index] if index < len(steps) else ScriptedStep()
        calls = [
            {"id": f"raw_{index}_{n}", "name": name, "arguments": json.dumps(dict(arguments))}
            for n, (name, arguments) in enumerate(step.calls)
        ]
        return {
            "role": "assistant",
            "content": step.text if calls else final_text,
            "tool_calls": calls,
            "reasoning_trace": step.reasoning if calls else None,
            "usage": {"total_tokens": 10},
            "raw": {},
        }

    client = AsyncMock()
    client.respond = AsyncMock(side_effect=_respond)
    model_definition = MagicMock()
    from personal_agent.llm_client.models import ToolCallingStrategy

    model_definition.effective_tool_strategy = ToolCallingStrategy.NATIVE
    client.model_configs = {"primary": model_definition, "sub_agent": model_definition}
    allow = tuple(parse_rule(name) for name in registry.list_tool_names())
    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor._get_tool_execution_layer",
            return_value=ToolExecutionLayer(registry),
        ),
        patch(
            "personal_agent.governance.permissions.load_permission_rules",
            return_value=PermissionRules(allow=allow),
        ),
        # A probe turn gets a short tool list (FRE-1886). The harness wants the real list.
        patch("personal_agent.orchestrator.executor._probe_allow_list", return_value=None),
        # The tool layer would refuse every tool outside ``probe_tools`` (FRE-1886). The turn
        # itself stays a probe turn, so it writes nothing.
        patch("personal_agent.tools.executor.is_probe_turn", return_value=False),
        # The harness plays the calls of a stored conversation. It loads no skill first.
        patch("personal_agent.orchestrator.executor._skill_provided_refusal", return_value=None),
        # ``/workspace`` exists only in a chat session. The harness has none, so the path rule
        # maps it to a path under the workspace volume, and creates no folder.
        patch(
            "personal_agent.tools.primitives.session_workspace.resolve_path",
            side_effect=_virtual_workspace_path,
        ),
    ):
        result = await orchestrator.handle_user_request(
            session_id=session_id,
            user_message=user_message,
            mode=Mode.NORMAL,
            channel=Channel.CHAT,
            trace_id=trace_id,
            gateway_output=gateway_output(user_message, trace_id, session_id, memory),
            # A probe turn writes no capture, no reflection and no event (FRE-1886).
            probe_turn=True,
            retrieved_pieces=retrieved_pieces,
        )
    record.result = dict(result)
    return record


def seed_session(orchestrator: Any, session_id: str, messages: Sequence[dict[str, Any]]) -> None:
    """Set the history that the next turn of the session starts from.

    Args:
        orchestrator: The orchestrator.
        session_id: The session id.
        messages: The history messages.
    """
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator import Channel

    manager = orchestrator.session_manager
    if manager.get_session(session_id) is None:
        manager.create_session(Mode.NORMAL, Channel.CHAT, session_id=session_id)
    manager.update_session(session_id, messages=list(messages))
