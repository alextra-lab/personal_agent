"""The prompt start is the same in every session (FRE-1815, option a).

llama.cpp reuses its prompt cache only up to the first byte that differs. The primary's request
starts with the tool definitions and the system prompt. Nothing that belongs to one session may
sit inside that part. These tests build the first request of two different sessions at the same
effort and compare the bytes.

The static prefix hash in telemetry covers the system prompt only. It cannot see the tool
definitions, so a drift in the tool list passed it. These tests compare the tool bytes as well.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.governance.models import Mode
from personal_agent.orchestrator import Channel
from personal_agent.orchestrator.executor import execute_task_safe
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.telemetry.trace import TraceContext
from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

# A skill-provided tool. The registry lists it in the middle of the tool array.
_REVEALED = "search_logs"


@pytest.fixture(autouse=True)
def _owner_turn_by_default() -> Iterator[None]:
    """Run each test as an owner turn (FRE-2007): the tools that it uses are the owner's."""
    from personal_agent.owner_context import bind_owner_turn, reset_owner_turn

    token = bind_owner_turn(True)
    try:
        yield
    finally:
        reset_owner_turn(token)


def _mock_client() -> AsyncMock:
    mock = AsyncMock()
    configure_mock_llm_client_model_configs(mock)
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


async def _first_request(
    client_factory: MagicMock,
    *,
    user_message: str,
    memory_context: list[dict[str, Any]] | None,
    revealed: set[str],
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one turn of a new session and return the kwargs of its first model call."""
    client = _mock_client()
    client_factory.return_value = client
    manager = SessionManager()
    session_id = manager.create_session(Mode.NORMAL, Channel.CHAT)
    if history:
        manager.update_session(session_id, messages=list(history))
    ctx = ExecutionContext(
        session_id=session_id,
        trace_id=TraceContext.new_trace().trace_id,
        user_message=user_message,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        memory_context=memory_context,
    )
    with patch(
        "personal_agent.orchestrator.executor._load_revealed_tools",
        new=AsyncMock(return_value=revealed),
    ):
        await execute_task_safe(ctx, manager)
    first: dict[str, Any] = client.respond.call_args_list[0].kwargs
    return first


@patch("personal_agent.llm_client.factory.get_llm_client")
@pytest.mark.asyncio
async def test_two_sessions_share_the_system_prompt_bytes(factory: MagicMock) -> None:
    """Different session id, message, history and memory: the system prompt is byte-equal."""
    first = await _first_request(
        factory,
        user_message="What is today's date?",
        memory_context=None,
        revealed=set(),
    )
    second = await _first_request(
        factory,
        user_message="Tell me about my Python projects.",
        memory_context=[
            {
                "type": "entity",
                "name": "Python",
                "entity_type": "Technology",
                "description": "A language the user works with",
                "mentions": 5,
            }
        ],
        revealed=set(),
        history=[
            {"role": "user", "content": "an earlier question"},
            {"role": "assistant", "content": "an earlier answer"},
        ],
    )
    assert first["system_prompt"] == second["system_prompt"]
    assert json.dumps(first["tools"]) == json.dumps(second["tools"])


@patch("personal_agent.llm_client.factory.get_llm_client")
@pytest.mark.asyncio
async def test_a_revealed_tool_does_not_move_the_base_tools(factory: MagicMock) -> None:
    """A session that revealed a skill tool shares the whole base tool array with a new one.

    The new session's tool array, as bytes, is a prefix of the other session's array.
    """
    fresh = await _first_request(
        factory,
        user_message="What is today's date?",
        memory_context=None,
        revealed=set(),
    )
    revealed = await _first_request(
        factory,
        user_message="Show me the logs.",
        memory_context=None,
        revealed={_REVEALED},
    )
    fresh_names = [t["function"]["name"] for t in fresh["tools"]]
    revealed_names = [t["function"]["name"] for t in revealed["tools"]]
    assert _REVEALED not in fresh_names
    assert _REVEALED in revealed_names
    assert revealed_names[: len(fresh_names)] == fresh_names
    assert revealed_names[len(fresh_names) :] == [_REVEALED]
    fresh_bytes = json.dumps(fresh["tools"])
    revealed_bytes = json.dumps(revealed["tools"])
    # Drop the closing bracket of the fresh array: what is left is the shared start.
    assert revealed_bytes.startswith(fresh_bytes[:-1])
    assert fresh["system_prompt"] == revealed["system_prompt"]
