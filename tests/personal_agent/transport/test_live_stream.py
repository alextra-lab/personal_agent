"""FRE-675 — the live-only thinking stream: wire shape, coalescing, and what it never touches.

The thinking line is a live view. It is not persisted, not recorded in the turn's call
history, not replayed, and it never reaches the answer text.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import personal_agent.transport.agui.live_stream as live_stream
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.live_stream import LiveDeltaForwarder, emit_live_only
from personal_agent.transport.events import TextDeltaEvent, ThinkingDeltaEvent

SID = "sess-live-675"


@pytest.fixture
def connected() -> Any:
    """A session with a live connection and a fresh outbound queue."""
    ws_endpoint._session_queues.pop(SID, None)
    queue = ws_endpoint.get_event_queue(SID)
    ws_endpoint._active_connections[SID] = ws_endpoint._ConnectionState(
        websocket=MagicMock(), user=MagicMock(), session_id=SID, outbound_queue=queue
    )
    yield queue
    ws_endpoint._active_connections.pop(SID, None)
    ws_endpoint._session_queues.pop(SID, None)


def _drain(queue: asyncio.Queue[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_thinking_event_maps_to_its_own_wire_type_without_a_seq() -> None:
    envelope = to_agui_event(ThinkingDeltaEvent(text="hmm", session_id=SID))

    assert envelope == {
        "type": "THINKING_DELTA",
        "data": {"text": "hmm"},
        "session_id": SID,
        "seq": None,
    }
    assert envelope["type"] != to_agui_event(TextDeltaEvent(text="hmm", session_id=SID))["type"]


@pytest.mark.asyncio
async def test_emit_live_only_queues_the_event_and_writes_nothing(connected: Any) -> None:
    with (
        patch.object(live_stream, "get_event_queue", return_value=connected),
        patch("personal_agent.transport.agui.transport.AsyncSessionLocal") as db,
        patch("personal_agent.transport.agui.transport.record_turn_event") as record,
    ):
        sent = emit_live_only(ThinkingDeltaEvent(text="idea", session_id=SID), SID)

    assert sent is True
    items = _drain(connected)
    assert [i["type"] for i in items] == ["THINKING_DELTA"]
    assert items[0]["seq"] is None
    db.assert_not_called()
    record.assert_not_called()


def test_emit_live_only_drops_the_event_when_no_client_is_connected() -> None:
    ws_endpoint._session_queues.pop(SID, None)

    assert emit_live_only(ThinkingDeltaEvent(text="idea", session_id=SID), SID) is False
    assert ws_endpoint.get_event_queue(SID).empty()
    ws_endpoint._session_queues.pop(SID, None)


def test_emit_live_only_leaves_the_headroom_to_persisted_events(connected: Any) -> None:
    """A long thinking phase must never crowd the answer out of the shared queue."""
    size = connected.maxsize
    sent = 0
    for _ in range(size * 2):
        if emit_live_only(ThinkingDeltaEvent(text="x", session_id=SID), SID):
            sent += 1

    assert sent == size // 2
    assert connected.qsize() == size // 2
    # The persisted path (put_nowait of an answer event) still fits.
    connected.put_nowait({"type": "TEXT_DELTA", "seq": 1})


def test_forwarder_coalesces_reasoning_and_flushes_the_first_piece_at_once(
    connected: Any,
) -> None:
    clock = _Clock()
    forwarder = LiveDeltaForwarder(SID, clock=clock, flush_interval=0.1, flush_max_chars=1000)

    forwarder("reasoning", "a")  # first piece: out at once
    clock.now = 0.03
    forwarder("reasoning", "b")
    clock.now = 0.06
    forwarder("reasoning", "c")  # still inside the interval
    assert [i["data"]["text"] for i in _drain(connected)] == ["a"]

    clock.now = 0.12
    forwarder("reasoning", "d")  # interval passed
    assert [i["data"]["text"] for i in _drain(connected)] == ["bcd"]


def test_forwarder_flushes_on_size_and_on_flush(connected: Any) -> None:
    clock = _Clock()
    forwarder = LiveDeltaForwarder(SID, clock=clock, flush_interval=10.0, flush_max_chars=5)

    forwarder("reasoning", "first")  # first piece, also past the size
    forwarder("reasoning", "ab")
    forwarder("reasoning", "cdef")  # 6 chars held: past the size
    forwarder("reasoning", "tail")
    forwarder.flush()
    forwarder.flush()  # nothing held: nothing sent

    assert [i["data"]["text"] for i in _drain(connected)] == ["first", "abcdef", "tail"]


def test_forwarder_never_sends_answer_text_as_thinking(connected: Any) -> None:
    forwarder = LiveDeltaForwarder(SID)

    forwarder("content", "the answer")
    forwarder.flush()

    assert _drain(connected) == []


@pytest.mark.asyncio
async def test_forwarder_flushes_when_its_scope_ends_by_cancellation(connected: Any) -> None:
    clock = _Clock()
    forwarder = LiveDeltaForwarder(SID, clock=clock, flush_interval=10.0)

    async def call() -> None:
        async with forwarder:
            forwarder("reasoning", "one")
            forwarder("reasoning", "two")
            await asyncio.sleep(5)

    task = asyncio.ensure_future(call())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [i["data"]["text"] for i in _drain(connected)] == ["one", "two"]
