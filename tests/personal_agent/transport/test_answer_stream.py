"""FRE-675 — answer streaming: the text filter, the per-turn stream and its corrections.

The saved message is always the canonical reply. The stream sends text as it is written,
and a ``TEXT_SNAPSHOT`` only when the client's text must change other than by appending.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.live_stream import (
    AnswerStream,
    LiveDeltaForwarder,
    StreamTextFilter,
)
from personal_agent.transport.events import InternalEvent, TextDeltaEvent, TextSnapshotEvent

SID = "sess-answer-675"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Wire:
    """Stand-in for the persisted push: records the events in the order they went out."""

    def __init__(self, *, fail_first: int = 0) -> None:
        self.events: list[InternalEvent] = []
        self._fail = fail_first

    async def __call__(self, event: InternalEvent, session_id: str) -> bool:
        if self._fail > 0:
            self._fail -= 1
            return False
        self.events.append(event)
        return True

    def shown(self) -> str:
        """The text a client would show after applying the events in order."""
        text = ""
        for event in self.events:
            if isinstance(event, TextDeltaEvent):
                text += event.text
            elif isinstance(event, TextSnapshotEvent):
                text = event.text
        return text

    def kinds(self) -> list[str]:
        return [type(e).__name__ for e in self.events]


def _stream(wire: _Wire, clock: _Clock | None = None) -> AnswerStream:
    return AnswerStream(
        SID, clock=clock or _Clock(), flush_interval=0.1, flush_max_chars=1000, push=wire
    )


# ── StreamTextFilter ──────────────────────────────────────────────────────


def _run(filter_: StreamTextFilter, *pieces: str) -> tuple[str, str]:
    content: list[str] = []
    reasoning: list[str] = []
    for piece in pieces:
        for kind, text in filter_.feed(piece):
            (content if kind == "content" else reasoning).append(text)
    for kind, text in filter_.finish():
        (content if kind == "content" else reasoning).append(text)
    return "".join(content), "".join(reasoning)


def test_filter_passes_plain_text_through() -> None:
    assert _run(StreamTextFilter(), "Hello ", "world") == ("Hello world", "")


def test_filter_never_streams_think_tags_as_answer_text() -> None:
    content, reasoning = _run(StreamTextFilter(), "<think>weighing it</think>The answer.")

    assert content == "The answer."
    assert reasoning == "weighing it"


def test_filter_handles_tags_split_across_deltas() -> None:
    content, reasoning = _run(
        StreamTextFilter(), "<th", "ink>step one", " two</thi", "nk>\n\nThe ans", "wer"
    )

    assert content == "The answer"
    assert reasoning == "step one two"


def test_filter_handles_two_blocks_and_text_between() -> None:
    content, reasoning = _run(StreamTextFilter(), "<think>a</think>One. <think>b</think>Two.")

    assert content == "One. Two."
    assert reasoning == "ab"


def test_filter_treats_an_unclosed_block_as_reasoning() -> None:
    content, reasoning = _run(StreamTextFilter(), "Answer<think>and then I trail off")

    assert content == "Answer"
    assert reasoning == "and then I trail off"


def test_filter_releases_a_partial_tag_that_never_completes() -> None:
    content, _ = _run(StreamTextFilter(), "a < b and 2 <th")

    assert content == "a < b and 2 <th"


def test_filter_shapes_the_text_like_the_adapter_strips_the_reply() -> None:
    """No leading whitespace, no trailing whitespace: the streamed text equals the reply."""
    content, _ = _run(StreamTextFilter(), "\n\n  Hello", " there", "\n\n")

    assert content == "Hello there"


def test_filter_keeps_inner_whitespace_that_a_later_piece_follows() -> None:
    content, _ = _run(StreamTextFilter(), "one\n", "\ntwo")

    assert content == "one\n\ntwo"


# ── AnswerStream ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_reply_written_in_pieces_goes_out_as_several_text_deltas() -> None:
    wire, clock = _Wire(), _Clock()
    stream = _stream(wire, clock)
    stream.begin_generation()

    stream.feed("Hel")  # first piece: out at once
    clock.now = 0.05
    stream.feed("lo ")
    clock.now = 0.2
    stream.feed("world")  # interval passed
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("Hello world")

    assert wire.kinds() == ["TextDeltaEvent", "TextDeltaEvent"]
    assert [e.text for e in wire.events if isinstance(e, TextDeltaEvent)] == ["Hel", "lo world"]
    assert wire.shown() == "Hello world"


@pytest.mark.asyncio
async def test_a_generation_that_ends_in_a_tool_call_takes_its_preface_back() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("Let me search for that.")
    stream.end_generation(ends_in_tool_call=True)

    stream.begin_generation()
    stream.feed("Found it.")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("Found it.")

    snapshots = [e for e in wire.events if isinstance(e, TextSnapshotEvent)]
    assert [s.text for s in snapshots] == [""]  # the answer text as it was before the generation
    assert wire.shown() == "Found it."


@pytest.mark.asyncio
async def test_a_preface_that_was_never_sent_needs_no_snapshot() -> None:
    wire, clock = _Wire(), _Clock()
    stream = _stream(wire, clock)
    stream.begin_generation()
    stream.feed("Kept. ")
    stream.end_generation(ends_in_tool_call=False)

    stream.begin_generation()
    clock.now = 0.01  # inside the interval: this text is still pending, not sent
    stream.feed("a preface")
    stream.end_generation(ends_in_tool_call=True)
    await stream.settle()

    assert wire.kinds() == ["TextDeltaEvent"]
    assert stream.text == "Kept. "


@pytest.mark.asyncio
async def test_a_generation_that_raised_takes_its_text_back() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("half a reply")

    stream.abort_generation()
    await stream.finish("An error notice.")

    assert wire.shown() == "An error notice."
    assert stream.text == "An error notice."


@pytest.mark.asyncio
async def test_a_restarted_attempt_drops_the_text_of_the_discarded_one() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("The ans")  # attempt one, cut by a transport reset

    stream.restart_generation()
    stream.feed("The answer")  # attempt two, from the start
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("The answer")

    assert wire.shown() == "The answer"


@pytest.mark.asyncio
async def test_a_generation_that_never_ended_is_taken_back_when_the_next_one_begins() -> None:
    """A Stop returns no reply, so the generation is left open."""
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("cut by Stop")

    stream.begin_generation()
    stream.feed("next")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("next")

    assert wire.shown() == "next"


@pytest.mark.asyncio
async def test_a_snapshot_goes_out_when_the_final_text_differs_from_the_streamed_text() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("The sky is blue [1].")
    stream.end_generation(ends_in_tool_call=False)

    await stream.finish("The sky is blue.")  # the citation marker is stripped from the reply

    assert wire.kinds() == ["TextDeltaEvent", "TextSnapshotEvent"]
    assert wire.shown() == "The sky is blue."


@pytest.mark.asyncio
async def test_no_snapshot_and_no_extra_push_when_the_final_text_equals_the_streamed_text() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("All of it.")
    stream.end_generation(ends_in_tool_call=False)

    delivered = await stream.finish("All of it.")

    assert delivered is True
    assert wire.kinds() == ["TextDeltaEvent"]


@pytest.mark.asyncio
async def test_an_append_only_trailer_goes_out_as_the_remainder() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("The answer.")
    stream.end_generation(ends_in_tool_call=False)

    await stream.finish("The answer.\n\nNote: three sources were not checked.")

    assert wire.kinds() == ["TextDeltaEvent", "TextDeltaEvent"]
    last = wire.events[-1]
    assert isinstance(last, TextDeltaEvent)
    assert last.text == "\n\nNote: three sources were not checked."
    assert wire.shown() == "The answer.\n\nNote: three sources were not checked."


@pytest.mark.asyncio
async def test_a_reply_that_never_streamed_goes_out_whole_as_before() -> None:
    wire = _Wire()
    stream = _stream(wire)

    delivered = await stream.finish("A reply from a cloud model or a fallback.")

    assert delivered is True
    assert wire.kinds() == ["TextDeltaEvent"]
    assert wire.shown() == "A reply from a cloud model or a fallback."


@pytest.mark.asyncio
async def test_first_token_is_the_first_delivered_delta_and_is_set_once() -> None:
    wire, clock = _Wire(), _Clock()
    stream = _stream(wire, clock)
    clock.now = 1.5
    stream.begin_generation()
    stream.feed("first")
    await stream.settle()
    assert stream.first_token_at == 1.5

    clock.now = 9.0
    stream.feed(" and more")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("first and more, and a trailer")

    assert stream.first_token_at == 1.5


@pytest.mark.asyncio
async def test_first_token_of_a_reply_that_never_streamed_is_the_final_push() -> None:
    wire, clock = _Wire(), _Clock()
    stream = _stream(wire, clock)
    clock.now = 4.0

    await stream.finish("whole reply")

    assert stream.first_token_at == 4.0


@pytest.mark.asyncio
async def test_a_failed_send_makes_the_end_a_snapshot_so_the_client_cannot_miss_text() -> None:
    wire = _Wire(fail_first=1)
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("lost piece")
    stream.end_generation(ends_in_tool_call=False)

    await stream.finish("lost piece and the rest")

    assert wire.kinds() == ["TextSnapshotEvent"]
    assert wire.shown() == "lost piece and the rest"
    assert stream.first_token_at is None  # no delta reached the user


# ── LiveDeltaForwarder with an answer stream ──────────────────────────────


@pytest.fixture
def live_queue() -> Any:
    ws_endpoint._session_queues.pop(SID, None)
    queue = ws_endpoint.get_event_queue(SID)
    ws_endpoint._active_connections[SID] = ws_endpoint._ConnectionState(
        websocket=MagicMock(), user=MagicMock(), session_id=SID, outbound_queue=queue
    )
    yield queue
    ws_endpoint._active_connections.pop(SID, None)
    ws_endpoint._session_queues.pop(SID, None)


def _thinking_text(queue: Any) -> str:
    texts = []
    while not queue.empty():
        item = queue.get_nowait()
        if item["type"] == "THINKING_DELTA":
            texts.append(item["data"]["text"])
    return "".join(texts)


@pytest.mark.asyncio
async def test_forwarder_streams_content_to_the_answer_and_reasoning_to_the_thinking_line(
    live_queue: Any,
) -> None:
    wire = _Wire()
    stream = _stream(wire)
    forwarder = LiveDeltaForwarder(SID, answer=stream)

    async with forwarder:
        forwarder("reasoning", "weighing it")
        forwarder("content", "The ")
        forwarder("content", "answer.")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("The answer.")

    assert wire.shown() == "The answer."
    assert _thinking_text(live_queue) == "weighing it"


@pytest.mark.asyncio
async def test_forwarder_keeps_think_tags_in_content_out_of_the_answer(live_queue: Any) -> None:
    wire = _Wire()
    stream = _stream(wire)
    forwarder = LiveDeltaForwarder(SID, answer=stream)

    async with forwarder:
        forwarder("content", "<think>inner ")
        forwarder("content", "thoughts</think>\n\nThe answer.")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("The answer.")

    assert "<think>" not in wire.shown()
    assert "inner" not in wire.shown()
    assert wire.kinds() == ["TextDeltaEvent"]
    assert _thinking_text(live_queue) == "inner thoughts"


@pytest.mark.asyncio
async def test_forwarder_with_no_answer_streams_no_answer_text(live_queue: Any) -> None:
    forwarder = LiveDeltaForwarder(SID)

    async with forwarder:
        forwarder("content", "The answer.")

    assert live_queue.empty()


@pytest.mark.asyncio
async def test_forwarder_restart_drops_the_discarded_attempt() -> None:
    wire = _Wire()
    stream = _stream(wire)
    forwarder = LiveDeltaForwarder(SID, answer=stream)

    async with forwarder:
        forwarder("content", "The ans")
        forwarder("restart", "")
        forwarder("content", "The answer.")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("The answer.")

    assert wire.shown() == "The answer."


@pytest.mark.asyncio
async def test_forwarder_takes_the_text_back_when_the_call_raises() -> None:
    wire = _Wire()
    stream = _stream(wire)
    forwarder = LiveDeltaForwarder(SID, answer=stream)

    with pytest.raises(TimeoutError):
        async with forwarder:
            forwarder("content", "half")
            await stream.drain()  # the text reached the client
            raise TimeoutError

    await stream.settle()
    assert wire.shown() == ""
