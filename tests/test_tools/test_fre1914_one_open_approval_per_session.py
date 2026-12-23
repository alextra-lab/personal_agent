"""FRE-1914: a session has at most one approval request open at a time.

The page holds one approval card (``pendingApproval``). A replay with two open requests would
show only the last one. The permission layer takes a lock per session around each request, so
two parallel tool calls ask one after the other. This test pins that rule for the tool cards and
for ``ask_owner`` (the same function sends both).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import _request_approval
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision


@asynccontextmanager
async def _noop(**_kwargs: Any) -> Any:
    yield


@pytest.mark.asyncio
async def test_two_parallel_requests_of_one_session_are_never_open_together() -> None:
    open_now = 0
    most_open = 0
    order: list[str] = []

    async def _ask(**kwargs: Any) -> ApprovalDecision:
        nonlocal open_now, most_open
        open_now += 1
        most_open = max(most_open, open_now)
        order.append(f"open:{kwargs['request_id']}")
        await asyncio.sleep(0.05)  # the owner thinks
        open_now -= 1
        order.append(f"closed:{kwargs['request_id']}")
        return ApprovalDecision(decision="approve")  # type: ignore[arg-type]

    transport = MagicMock()
    transport.request_tool_approval = _ask

    async def _one(request_id: str, tool: str) -> None:
        await _request_approval(
            transport=transport,
            request_id=request_id,
            tool_name=tool,
            args={},
            reason="test",
            session_id="session-1914-lock",
            trace_ctx=TraceContext.new_trace(),
        )

    with patch("personal_agent.transport.agui.transport.phase_span", _noop):
        await asyncio.gather(_one("r1", "bash"), _one("r2", "ask_owner"), _one("r3", "bash"))

    assert most_open == 1
    # Each request closes before the next one opens.
    assert [e.split(":")[0] for e in order] == ["open", "closed"] * 3
