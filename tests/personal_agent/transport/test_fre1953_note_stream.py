"""FRE-1953 — the answer stream sends a note before it takes the streamed text back.

The note goes first, then the snapshot that empties the answer. A client that knows the note
changes the role of the text in place. A client that does not know it gets the stream it got
before.
"""

from __future__ import annotations

import pytest

from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.live_stream import AnswerStream
from personal_agent.transport.events import (
    InternalEvent,
    TextDeltaEvent,
    TextNoteEvent,
    TextSnapshotEvent,
)
from personal_agent.transport.turn_summary import TurnNote

SID = "sess-note-1953"


class _Wire:
    def __init__(self) -> None:
        self.events: list[InternalEvent] = []

    async def __call__(self, event: InternalEvent, session_id: str) -> bool:
        self.events.append(event)
        return True

    def kinds(self) -> list[str]:
        return [type(e).__name__ for e in self.events]


def _stream(wire: _Wire) -> AnswerStream:
    return AnswerStream(SID, flush_interval=0.0, flush_max_chars=1000, push=wire)


def test_the_note_event_has_its_own_wire_type() -> None:
    envelope = to_agui_event(TextNoteEvent(text="Checking.", tools_before=2, session_id=SID), seq=7)

    assert envelope == {
        "type": "TEXT_NOTE",
        "data": {"text": "Checking.", "tools_before": 2},
        "session_id": SID,
        "seq": 7,
    }


@pytest.mark.asyncio
async def test_the_note_goes_out_after_its_deltas_and_before_the_snapshot() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("Let me look that up.")
    stream.end_generation(
        ends_in_tool_call=True, note=TurnNote(text="Let me look that up.", tools_before=0)
    )
    await stream.drain()

    assert wire.kinds() == ["TextDeltaEvent", "TextNoteEvent", "TextSnapshotEvent"]
    note = wire.events[1]
    assert isinstance(note, TextNoteEvent)
    assert (note.text, note.tools_before) == ("Let me look that up.", 0)
    assert isinstance(wire.events[2], TextSnapshotEvent)
    assert wire.events[2].text == ""
    assert stream.text == ""


@pytest.mark.asyncio
async def test_a_note_is_sent_when_the_text_never_streamed() -> None:
    """A model that does not stream (or a text still pending) has no delta to follow."""
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.end_generation(ends_in_tool_call=True, note=TurnNote(text="Checking.", tools_before=3))
    await stream.drain()

    assert wire.kinds() == ["TextNoteEvent"]


@pytest.mark.asyncio
async def test_a_generation_without_a_note_is_taken_back_as_before() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("a discarded attempt")
    stream.end_generation(ends_in_tool_call=True)
    await stream.drain()

    assert wire.kinds() == ["TextDeltaEvent", "TextSnapshotEvent"]


@pytest.mark.asyncio
async def test_a_note_never_goes_out_for_a_generation_that_is_the_answer() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("The answer.")
    stream.end_generation(ends_in_tool_call=False, note=TurnNote(text="x", tools_before=0))
    await stream.finish("The answer.")

    assert "TextNoteEvent" not in wire.kinds()


@pytest.mark.asyncio
async def test_the_note_text_stays_out_of_the_final_answer() -> None:
    wire = _Wire()
    stream = _stream(wire)
    stream.begin_generation()
    stream.feed("Let me look that up.")
    stream.end_generation(
        ends_in_tool_call=True, note=TurnNote(text="Let me look that up.", tools_before=0)
    )
    stream.begin_generation()
    stream.feed("Found it.")
    stream.end_generation(ends_in_tool_call=False)
    await stream.finish("Found it.")

    shown = ""
    for event in wire.events:
        if isinstance(event, TextDeltaEvent):
            shown += event.text
        elif isinstance(event, TextSnapshotEvent):
            shown = event.text
    assert shown == "Found it."
