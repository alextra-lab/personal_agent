"""FRE-1930 AC-1 — every failed tool call reaches the user once, with tool, code and message.

The text that reports a failure never reaches the user (``end_generation`` drops the reply
text of a round that carries tool calls), so the failure travels with the call's own end
event: the live socket gets it, and the turn's stored call history keeps it for a reload.

The tests drive the real ``step_tool_execution`` through the real transport (persistence
faked), as ``test_fre1547_tool_lifecycle_events`` does, and read both the live queue and the
stored ``turn_summary``. They cover parallel calls, a failed call that a retry fixed, a
permission refusal that comes back through the real dispatch boundary, a refusal before
dispatch, a dispatch that raises, and a worker's failed call.

Seeded negative (AC-2): with the change reverted, ``test_each_failure_...`` and the others
fail, because no end event carries an ``error`` and no stored row has a code.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

import personal_agent.orchestrator.executor as ex
import personal_agent.transport.agui.transport as transport_mod
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.sub_agent_types import SubAgentSpec
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.orchestrator.worker_types import WorkerType
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.contract import dispatch_error, failure_payload
from personal_agent.tools.types import ToolResult
from personal_agent.transport.agui.ws_endpoint import get_event_queue
from personal_agent.transport.turn_summary import (
    TurnSummaryRecord,
    build_turn_summary,
    start_turn_recording,
    stop_turn_recording,
)
from tests._helpers.worker_run import run_worker, shared_layer, worker_layer

_SECRET_ARGUMENT = "ARGUMENT-VALUE-THAT-MUST-NOT-LEAK"


class _SeqBuffer:
    """``SessionEventBuffer`` stand-in: assigns an ascending seq, stores nothing."""

    counter = 0

    def __init__(self, db: Any) -> None:
        """Accept and ignore the db session."""

    async def append(self, session_id: Any, event_type: str, payload: dict[str, Any]) -> int:
        """Return the next seq."""
        type(self).counter += 1
        return type(self).counter


@asynccontextmanager
async def _fake_session() -> Any:
    yield None


@pytest.fixture
def session_id(monkeypatch: pytest.MonkeyPatch) -> str:
    """A session with faked persistence and the executor's other seams stubbed."""
    _SeqBuffer.counter = 0
    monkeypatch.setattr(transport_mod, "SessionEventBuffer", _SeqBuffer)
    monkeypatch.setattr(transport_mod, "AsyncSessionLocal", lambda: _fake_session())
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)

    async def _noop_progress(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(ex, "_report_turn_progress", _noop_progress)
    return str(uuid4())


def _ctx(session_id: str) -> ExecutionContext:
    return ExecutionContext(  # type: ignore[arg-type]
        session_id=session_id,
        trace_id="trace-fre1930",
        user_message="look it up",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )


def _calls(*calls: tuple[str, str], arguments: str | None = None) -> dict[str, Any]:
    """An assistant message that calls ``(id, tool name)`` pairs."""
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "function": {
                    "name": name,
                    "arguments": arguments
                    if arguments is not None
                    else json.dumps({"query": _SECRET_ARGUMENT}),
                },
            }
            for call_id, name in calls
        ],
    }


def _result(
    tool_call_id: str, tool_name: str, *, code: str | None, message: str = "", **rest: Any
) -> dict[str, Any]:
    """What ``dispatch_tool_call`` returns for a success (``code`` None) or a failure."""
    if code is None:
        content = json.dumps({"ok": True})
    else:
        content = json.dumps(
            failure_payload(
                dispatch_error(
                    code,  # type: ignore[arg-type]
                    message,
                    retryable=False,
                    next_action="n/a",
                )
            )
        )
    return {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "content": content,
        "success": code is None,
        "latency_ms": 1.0,
        "output_hash": None,
        "gate_result": rest.get("gate_result"),
        "args_hash": rest.get("args_hash", ""),
        "loop_policy": rest.get("loop_policy"),
        "tool_layer_output": None,
        "tool_layer_error": None,
        "terminal": False,
        "terminal_reason": None,
        "terminal_next_step": None,
    }


def _drain(queue: asyncio.Queue[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def _summary(recorder: Any) -> TurnSummaryRecord:
    summary = build_turn_summary(recorder.events, now=datetime.now(UTC))
    assert summary is not None
    return summary


def _failed(summary: TurnSummaryRecord) -> list[tuple[str, str | None, str | None]]:
    return [(t.name, t.error_code, t.error_message) for t in summary.tools if t.status == "failed"]


async def _step(ctx: ExecutionContext) -> None:
    await ex.step_tool_execution(ctx, MagicMock(), TraceContext(trace_id="t"))


@pytest.mark.asyncio
async def test_each_failure_of_parallel_calls_and_of_a_retried_call_appears_once(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: two parallel failures and a failure that a retry fixed: three rows, once each."""
    outcomes = {
        "tc-1": ("search_unavailable", "No search provider returned results."),
        "tc-2": ("upstream_timeout", "The page did not answer in 20 seconds."),
        "tc-3": (None, ""),
        "tc-4": (None, ""),  # the retry of tc-1 in round 2
    }

    async def _dispatch(*, tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
        code, message = outcomes[tool_call_id]
        return _result(tool_call_id, tool_name, code=code, message=message, **rest)

    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch)
    recorder = start_turn_recording()
    try:
        ctx = _ctx(session_id)
        ctx.messages = [_calls(("tc-1", "web_search"), ("tc-2", "fetch_url"), ("tc-3", "read"))]
        await _step(ctx)
        ctx.messages.append(_calls(("tc-4", "web_search")))
        await _step(ctx)
    finally:
        stop_turn_recording()

    live = _drain(get_event_queue(session_id))
    live_errors = [
        (e["data"]["tool_call_id"], e["data"]["error"])
        for e in live
        if e["type"] == "TOOL_CALL_END" and "error" in e["data"]
    ]
    assert live_errors == [
        (
            "tc-1",
            {"code": "search_unavailable", "message": "No search provider returned results."},
        ),
        (
            "tc-2",
            {"code": "upstream_timeout", "message": "The page did not answer in 20 seconds."},
        ),
    ]
    # The stored history is what a reload shows: the same two failures, once each, and the
    # retry that worked is a normal row.
    summary = _summary(recorder)
    assert _failed(summary) == [
        ("web_search", "search_unavailable", "No search provider returned results."),
        ("fetch_url", "upstream_timeout", "The page did not answer in 20 seconds."),
    ]
    assert [(t.name, t.status) for t in summary.tools] == [
        ("web_search", "failed"),
        ("fetch_url", "failed"),
        ("read", "completed"),
        ("web_search", "completed"),
    ]


@pytest.mark.asyncio
async def test_a_failure_shows_no_call_arguments(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the wire and the stored record hold tool, code and message, never the arguments."""

    async def _dispatch(*, tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
        return _result(
            tool_call_id, tool_name, code="upstream_timeout", message="It timed out.", **rest
        )

    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch)
    recorder = start_turn_recording()
    try:
        ctx = _ctx(session_id)
        ctx.messages = [_calls(("tc-1", "fetch_url"))]
        await _step(ctx)
    finally:
        stop_turn_recording()

    assert _SECRET_ARGUMENT not in json.dumps(_drain(get_event_queue(session_id)))
    assert _SECRET_ARGUMENT not in _summary(recorder).model_dump_json()


@pytest.mark.asyncio
async def test_a_permission_refusal_from_the_real_dispatch_boundary_is_shown(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: ``permission_denied`` and ``denied_by_user`` come back as failures of their call."""
    refusals = {
        "tc-1": dispatch_error(
            "permission_denied",
            "A permission rule denies write.",
            retryable=False,
            next_action="Do not call write.",
        ),
        "tc-2": dispatch_error(
            "denied_by_user",
            "The user denied this call.",
            retryable=False,
            next_action="Do not repeat it.",
        ),
    }

    class _Layer:
        registry = MagicMock()

        def __init__(self) -> None:
            self.registry.get_tool.return_value = None

        async def execute_tool(self, tool_name: str, arguments: Any, trace_ctx: Any, **kw: Any):
            detail = refusals[kw["tool_call_id"]]
            return ToolResult(
                tool_name=tool_name,
                success=False,
                output="",
                error=detail.code,
                error_detail=detail,
                latency_ms=0,
            )

    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: _Layer())
    recorder = start_turn_recording()
    try:
        ctx = _ctx(session_id)
        ctx.messages = [_calls(("tc-1", "write"), ("tc-2", "bash"))]
        await _step(ctx)
    finally:
        stop_turn_recording()

    assert _failed(_summary(recorder)) == [
        ("write", "permission_denied", "A permission rule denies write."),
        ("bash", "denied_by_user", "The user denied this call."),
    ]


@pytest.mark.asyncio
async def test_a_refusal_before_dispatch_is_shown_once(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: malformed arguments are refused before dispatch, and the call still shows."""

    async def _dispatch(*, tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
        return _result(tool_call_id, tool_name, code=None, **rest)

    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch)
    recorder = start_turn_recording()
    try:
        ctx = _ctx(session_id)
        ctx.messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "tc-1", "function": {"name": "web_search", "arguments": "{not json"}},
                    {"id": "tc-2", "function": {"name": "read", "arguments": "{}"}},
                ],
            }
        ]
        await _step(ctx)
    finally:
        stop_turn_recording()

    summary = _summary(recorder)
    assert _failed(summary) == [
        ("web_search", "invalid_json_arguments", "Arguments for web_search were malformed JSON.")
    ]
    assert sorted(t.name for t in summary.tools) == ["read", "web_search"]


@pytest.mark.asyncio
async def test_a_dispatch_that_raises_is_shown_with_its_code(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a dispatch that raises shows ``tool_exception`` and the exception text, once."""

    async def _explode(*, tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(ex, "dispatch_tool_call", _explode)
    recorder = start_turn_recording()
    try:
        ctx = _ctx(session_id)
        ctx.messages = [_calls(("tc-1", "fetch_url"))]
        await _step(ctx)
    finally:
        stop_turn_recording()

    assert _failed(_summary(recorder)) == [
        ("fetch_url", "tool_exception", "fetch_url failed to execute: RuntimeError: boom")
    ]


@pytest.mark.asyncio
async def test_a_workers_failed_call_is_shown_once(session_id: str) -> None:
    """AC-1: a worker call that the layer refuses reaches the turn's call history."""
    spec = SubAgentSpec(
        task="write it",
        context=[],
        timeout_seconds=30.0,
        tools=["read", "read_skill"],
        worker_type=WorkerType.GENERAL,
        read_paths=(),
    )
    recorder = start_turn_recording()
    try:
        with shared_layer(worker_layer()):
            await run_worker(
                spec,
                [("write", {"path": "/x", "content": _SECRET_ARGUMENT})],
                session_id=session_id,
            )
    finally:
        stop_turn_recording()

    summary = _summary(recorder)
    [(name, code, message)] = _failed(summary)
    assert (name, code) == ("write", "not_available_to_worker")
    assert message and "write" in message
    assert len(summary.tools) == 1
    assert _SECRET_ARGUMENT not in summary.model_dump_json()
