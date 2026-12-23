"""Live-only streaming of a model call to the connected client (FRE-675).

A reply is written token by token, but the transport persists one Postgres row per event
(``_persist_and_enqueue``). Streaming every token through that path would write thousands of
rows for one turn. The thinking line of the PWA also has no value after the turn: it is
a live view, not a record.

This module holds the other path. :func:`emit_live_only` puts an event on the session's
outbound queue and nothing else: no row in ``session_events``, no entry in the call
history of the turn (``record_turn_event``), no replay. :class:`LiveDeltaForwarder` is the
sink that the user-facing primary call passes to ``respond(delta_sink=...)``. It coalesces
the streamed deltas, so the client gets a few events per second, not one per token.

The forwarder takes the delta kind (``content`` or ``reasoning``) from the start. The kind
decides where a delta goes. ``reasoning`` goes to the thinking line. ``content`` goes to the
turn's :class:`AnswerStream`, which streams the answer text. Unlike the thinking, the answer
text is persisted like any ``TEXT_DELTA``, so a reconnect replay ends in the right text.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Literal

import structlog

from personal_agent.llm_client.types import StreamDeltaKind
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.ws_endpoint import get_active_connection, get_event_queue
from personal_agent.transport.events import (
    InternalEvent,
    TextDeltaEvent,
    TextNoteEvent,
    TextSnapshotEvent,
    ThinkingDeltaEvent,
)
from personal_agent.transport.turn_summary import TurnNote

log = structlog.get_logger(__name__)

#: A flush happens when this long has passed since the last one. The first delta of a
#: call flushes at once, so the thinking line starts with the model.
FLUSH_INTERVAL_SECONDS = 0.075

#: A flush also happens when the buffer reaches this size, whatever the clock says.
FLUSH_MAX_CHARS = 256

#: The outbound queue is shared with the persisted events, and a full queue leaves a
#: persisted event to the replay only. A live-only event goes in only while the queue is
#: below this fraction of its size, so a long thinking phase never crowds out the answer.
QUEUE_HEADROOM_FRACTION = 0.5


def emit_live_only(event: InternalEvent, session_id: str) -> bool:
    """Send one event to the connected client, and persist and record nothing.

    The event goes out with ``seq`` set to ``None``. The sender passes such an envelope on
    without touching its sequence watermark, and the client dispatches it at once.

    Args:
        event: The event to send.
        session_id: The session whose client gets it.

    Returns:
        ``True`` when the event was queued. ``False`` when no client is connected, when the
        queue is past its headroom, or when it is full. A dropped live-only event is not
        an error and is not logged: it is dropped by design.
    """
    if get_active_connection(session_id) is None:
        return False
    queue = get_event_queue(session_id)
    if queue.qsize() >= queue.maxsize * QUEUE_HEADROOM_FRACTION:
        return False
    try:
        queue.put_nowait(to_agui_event(event))
    except asyncio.QueueFull:
        return False
    return True


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def _held_prefix_len(buffer: str, tag: str) -> int:
    """Return the length of the longest tail of ``buffer`` that starts ``tag`` (but is not all of it)."""
    for size in range(min(len(buffer), len(tag) - 1), 0, -1):
        if buffer.endswith(tag[:size]):
            return size
    return 0


class StreamTextFilter:
    """Turns the raw ``content`` deltas of one generation into answer text and reasoning.

    A model can write its reasoning inside ``content`` as ``<think>...</think>``. The
    adapter strips those blocks from the final reply, so the stream must never show them as
    answer text. This filter does the same on the fly: text inside a block comes out as
    ``reasoning`` (the thinking line), and the tags never come out. A tag that arrives in
    two pieces is held back until it is whole. An unclosed block holds the rest as reasoning.

    It also shapes the answer text like the adapter does with the final reply: no leading
    whitespace, and trailing whitespace held back until more text follows (the adapter
    strips both ends). So the streamed text equals the final reply in the ordinary case, and
    no correction is needed.
    """

    def __init__(self) -> None:
        """Create the filter for one generation."""
        self._held = ""
        self._in_think = False
        self._trailing_space = ""
        self._seen_answer = False

    def feed(self, text: str) -> list[tuple[Literal["content", "reasoning"], str]]:
        """Take one raw ``content`` delta.

        Args:
            text: The delta text.

        Returns:
            The pieces that are safe to show, in order, each tagged with where it goes.
        """
        pieces: list[tuple[Literal["content", "reasoning"], str]] = []
        buffer = self._held + text
        self._held = ""
        while buffer:
            if self._in_think:
                close = buffer.find(_THINK_CLOSE)
                if close >= 0:
                    if close:
                        pieces.append(("reasoning", buffer[:close]))
                    buffer = buffer[close + len(_THINK_CLOSE) :]
                    self._in_think = False
                    continue
                hold = _held_prefix_len(buffer, _THINK_CLOSE)
                if len(buffer) > hold:
                    pieces.append(("reasoning", buffer[: len(buffer) - hold]))
                self._held = buffer[len(buffer) - hold :]
                break
            opening = buffer.find(_THINK_OPEN)
            if opening >= 0:
                self._answer(buffer[:opening], pieces)
                buffer = buffer[opening + len(_THINK_OPEN) :]
                self._in_think = True
                continue
            hold = _held_prefix_len(buffer, _THINK_OPEN)
            self._answer(buffer[: len(buffer) - hold], pieces)
            self._held = buffer[len(buffer) - hold :]
            break
        return pieces

    def finish(self) -> list[tuple[Literal["content", "reasoning"], str]]:
        """End the generation and release what is held, but never trailing whitespace.

        Returns:
            The last pieces: a held partial tag is plain text, and an unclosed block's tail
            is reasoning.
        """
        pieces: list[tuple[Literal["content", "reasoning"], str]] = []
        held, self._held = self._held, ""
        if held:
            if self._in_think:
                pieces.append(("reasoning", held))
            else:
                self._answer(held, pieces)
        self._trailing_space = ""
        return pieces

    def _answer(self, text: str, pieces: list[tuple[Literal["content", "reasoning"], str]]) -> None:
        """Add answer text: drop leading whitespace, hold trailing whitespace."""
        if not text:
            return
        text = self._trailing_space + text
        self._trailing_space = ""
        if not self._seen_answer:
            text = text.lstrip()
            if not text:
                return
        body = text.rstrip()
        self._trailing_space = text[len(body) :]
        if body:
            self._seen_answer = True
            pieces.append(("content", body))


@dataclass(frozen=True)
class _AnswerOp:
    """One queued send of the answer stream."""

    kind: Literal["delta", "snapshot", "note"]
    text: str
    tools_before: int = 0


async def _push_persisted(event: InternalEvent, session_id: str) -> bool:
    """Send an event through the persisted transport path (imported late: a cycle otherwise)."""
    from personal_agent.transport.agui.transport import _push_event  # noqa: PLC0415

    return await _push_event(event, session_id)


class AnswerStream:
    """The answer text of one turn, streamed to the client as it is written (FRE-675).

    One instance per turn, bound with :func:`bind_answer_stream`. The user-facing primary
    call feeds it ``content`` deltas through :class:`LiveDeltaForwarder`. It coalesces them,
    and sends them as persisted ``TEXT_DELTA`` events through one worker task, so the events
    keep their order and a reconnect replay rebuilds the same text.

    The text the client shows can need a correction, because some steps change the reply
    after the model wrote it. :meth:`end_generation` and :meth:`abort_generation` send a
    ``TEXT_SNAPSHOT`` that takes the answer back to its text before a generation whose text
    must not stay (a tool call follows the preface, or the call failed). :meth:`finish`
    compares the canonical reply with what the client shows, and sends the remainder, or a
    snapshot when the text differs. The saved message is always the canonical reply.

    A preface that the turn keeps as a note (FRE-1953) goes out as a persisted ``TEXT_NOTE``
    before that snapshot, so the client changes the role of the text it already shows, in
    place. The snapshot stays, for a client that does not know ``TEXT_NOTE``.

    The first delivered delta is the turn's first user-visible token (ADR-0154 D6). Its
    time is kept in :attr:`first_token_at`, and the service records it once the route-trace
    row exists.
    """

    def __init__(
        self,
        session_id: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        flush_max_chars: int = FLUSH_MAX_CHARS,
        push: Callable[[InternalEvent, str], Awaitable[bool]] = _push_persisted,
    ) -> None:
        """Create the stream of one turn.

        Args:
            session_id: The session whose client gets the events.
            clock: Monotonic clock in seconds. A test replaces it.
            flush_interval: Seconds between two sends of streamed text.
            flush_max_chars: Pending size that forces a send.
            push: Persisted send of one event; ``True`` when it was persisted.
        """
        self.session_id = session_id
        self.first_token_at: float | None = None
        self._clock = clock
        self._flush_interval = flush_interval
        self._flush_max_chars = flush_max_chars
        self._push = push
        self._queued_text = ""  # what the client shows once every queued op is sent
        self._pending = ""  # fed, not yet queued
        self._ops: deque[_AnswerOp] = deque()
        self._worker: asyncio.Task[None] | None = None
        self._last_flush: float | None = None
        self._generation_base: str | None = None
        self._push_failed = False

    @property
    def text(self) -> str:
        """The answer text as the client shows it once everything fed has been sent."""
        return self._queued_text + self._pending

    def begin_generation(self) -> None:
        """Start a generation. An earlier one that never ended is taken back first."""
        if self._generation_base is not None:
            self._rewind_to(self._generation_base)
        self._flush_pending()
        self._generation_base = self._queued_text

    def feed(self, piece: str) -> None:
        """Add answer text of the current generation, and send it when due.

        Args:
            piece: Answer text that the filter let through.
        """
        if not piece:
            return
        self._pending += piece
        now = self._clock()
        if (
            self._last_flush is None
            or now - self._last_flush >= self._flush_interval
            or len(self._pending) >= self._flush_max_chars
        ):
            self._flush_pending()

    def restart_generation(self) -> None:
        """Drop the text of the current generation: its attempt was discarded and starts again."""
        if self._generation_base is not None:
            self._rewind_to(self._generation_base)

    def end_generation(self, *, ends_in_tool_call: bool, note: TurnNote | None = None) -> bool:
        """End the current generation.

        Args:
            ends_in_tool_call: The reply carries tool calls. Its text was a preface, so the
                answer goes back to its text before the generation.
            note: The preface as the turn keeps it (FRE-1953), when it stays as a note. The
                note goes out first, after the text that already streamed, and the answer goes
                back after it. The client changes the role of the text in place. Ignored when
                the generation is not a preface.

        Returns:
            ``True`` when the note was queued. ``False`` when there was none, or when no
            generation was open (grounding in ``enforce`` mode streams no text), so the caller
            sends the note itself.
        """
        base, self._generation_base = self._generation_base, None
        if base is None:
            return False
        if ends_in_tool_call:
            queued = note is not None
            if note is not None:
                self._flush_pending()
                self._ops.append(_AnswerOp("note", note.text, note.tools_before))
                self._kick()
            self._rewind_to(base)
            return queued
        self._flush_pending()
        return False

    def abort_generation(self) -> None:
        """End the current generation without a reply (it raised): take its text back."""
        base, self._generation_base = self._generation_base, None
        if base is not None:
            self._rewind_to(base)

    async def finish(self, canonical: str) -> bool:
        """Bring the client's answer to the canonical reply, and wait until it is sent.

        Nothing streamed: the whole reply goes as one ``TEXT_DELTA``, as before streaming.
        The reply extends the streamed text (an append-only trailer): only the remainder
        goes. Anything else: a ``TEXT_SNAPSHOT`` with the whole reply. A send that failed
        earlier also gets a snapshot, because the client may miss text.

        Args:
            canonical: The reply that the turn saves.

        Returns:
            ``True`` when the last send reached the user's stream, or when no send was needed.
        """
        await self.settle()
        shown = self._queued_text
        event: InternalEvent | None
        if self._push_failed:
            event = TextSnapshotEvent(text=canonical, session_id=self.session_id)
        elif not shown:
            event = TextDeltaEvent(text=canonical, session_id=self.session_id)
        elif canonical == shown:
            event = None
        elif canonical.startswith(shown):
            event = TextDeltaEvent(text=canonical[len(shown) :], session_id=self.session_id)
        else:
            event = TextSnapshotEvent(text=canonical, session_id=self.session_id)
        if event is None:
            return True
        delivered = bool(await self._push(event, self.session_id))
        if delivered:
            self._queued_text = canonical
            if isinstance(event, TextDeltaEvent) and self.first_token_at is None:
                self.first_token_at = self._clock()
        return delivered

    async def settle(self) -> None:
        """Send the pending text, and wait until every queued send has gone.

        A caller that pushes its own ``TEXT_DELTA`` calls this first, so its event cannot
        pass the streamed text.
        """
        self._generation_base = None
        self._flush_pending()
        await self.drain()

    async def drain(self) -> None:
        """Wait until every queued send has gone. Safe to call more than once."""
        while self._worker is not None and not self._worker.done():
            await asyncio.shield(self._worker)

    def _flush_pending(self) -> None:
        if not self._pending:
            return
        self._ops.append(_AnswerOp("delta", self._pending))
        self._queued_text += self._pending
        self._pending = ""
        self._last_flush = self._clock()
        self._kick()

    def _rewind_to(self, base: str) -> None:
        """Take the answer back to ``base``: drop unsent text, and correct what was queued."""
        self._pending = ""
        if self._queued_text != base:
            self._ops.append(_AnswerOp("snapshot", base))
            self._queued_text = base
            self._kick()

    def _kick(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        while self._ops:
            op = self._ops.popleft()
            event: InternalEvent
            if op.kind == "delta":
                event = TextDeltaEvent(text=op.text, session_id=self.session_id)
            elif op.kind == "note":
                event = TextNoteEvent(
                    text=op.text, tools_before=op.tools_before, session_id=self.session_id
                )
            else:
                event = TextSnapshotEvent(text=op.text, session_id=self.session_id)
            try:
                delivered = bool(await self._push(event, self.session_id))
            except Exception as exc:
                log.warning(
                    "answer_stream_push_failed",
                    session_id=self.session_id,
                    failure=type(exc).__name__,
                )
                delivered = False
            if not delivered:
                self._push_failed = True
            elif op.kind == "delta" and self.first_token_at is None:
                self.first_token_at = self._clock()


_current_answer_stream: ContextVar[AnswerStream | None] = ContextVar("answer_stream", default=None)


def bind_answer_stream(stream: AnswerStream) -> Token[AnswerStream | None]:
    """Bind the turn's answer stream to the running task (the service does this per turn).

    Args:
        stream: The stream of the turn that this task runs.

    Returns:
        The token for :func:`reset_answer_stream`.
    """
    return _current_answer_stream.set(stream)


def reset_answer_stream(token: Token[AnswerStream | None]) -> None:
    """Undo :func:`bind_answer_stream`."""
    _current_answer_stream.reset(token)


def current_answer_stream() -> AnswerStream | None:
    """Return the answer stream of the turn this task runs, or ``None`` (CLI, ``/chat``)."""
    return _current_answer_stream.get()


class LiveDeltaForwarder:
    """Sink for the streamed deltas of one user-facing model call.

    Pass the instance as ``delta_sink`` of ``respond()``, and use it as an async context
    manager around the call. ``reasoning`` deltas are coalesced and sent live-only to the
    thinking line. ``content`` deltas go through :class:`StreamTextFilter` to the turn's
    :class:`AnswerStream`, when the caller gave one: text inside ``<think>`` tags goes to
    the thinking line, and the rest is answer text.

    One instance per call. It is not safe to share between concurrent calls.
    """

    def __init__(
        self,
        session_id: str,
        *,
        answer: AnswerStream | None = None,
        clock: Callable[[], float] = time.monotonic,
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        flush_max_chars: int = FLUSH_MAX_CHARS,
    ) -> None:
        """Create a forwarder for one call.

        Args:
            session_id: The session whose client gets the events.
            answer: The turn's answer stream. ``None`` streams no answer text (a turn
                without a client, or grounding in ``enforce`` mode).
            clock: Monotonic clock in seconds. A test replaces it.
            flush_interval: Seconds between two flushes of the thinking line.
            flush_max_chars: Buffer size that forces a flush of the thinking line.
        """
        self._session_id = session_id
        self._answer = answer
        self._clock = clock
        self._flush_interval = flush_interval
        self._flush_max_chars = flush_max_chars
        self._thinking: list[str] = []
        self._thinking_chars = 0
        self._last_flush: float | None = None
        self._filter = StreamTextFilter()

    def __call__(self, kind: StreamDeltaKind, text: str) -> None:
        """Take one streamed delta. Never raises for a delta that the client cannot take.

        Args:
            kind: ``reasoning`` goes to the thinking line. ``content`` goes to the answer
                stream. ``restart`` drops what this call streamed so far.
            text: The delta text.
        """
        if kind == "restart":
            self._filter = StreamTextFilter()
            if self._answer is not None:
                self._answer.restart_generation()
        elif kind == "reasoning":
            self._add_reasoning(text)
        elif self._answer is not None:
            self._route(self._filter.feed(text))

    async def __aenter__(self) -> LiveDeltaForwarder:
        """Enter the scope of one call."""
        if self._answer is not None:
            self._answer.begin_generation()
        return self

    async def __aexit__(self, exc_type: object, *_exc: object) -> None:
        """Leave the scope: send what is held, and take the text back if the call failed.

        A call that raised (a timeout, an error) has no reply, so the text it streamed
        must not stay. A Stop does not raise here, and its text goes with the final
        correction at the end of the turn.
        """
        if exc_type is not None:
            if self._answer is not None:
                self._answer.abort_generation()
        elif self._answer is not None:
            self._route(self._filter.finish())
        self.flush()

    def flush(self) -> None:
        """Send the thinking text still held. Safe to call with nothing held."""
        if self._thinking:
            self._flush_thinking(self._clock())

    def _route(self, pieces: list[tuple[Literal["content", "reasoning"], str]]) -> None:
        for kind, piece in pieces:
            if kind == "content" and self._answer is not None:
                self._answer.feed(piece)
            elif kind == "reasoning":
                self._add_reasoning(piece)

    def _add_reasoning(self, text: str) -> None:
        if not text:
            return
        self._thinking.append(text)
        self._thinking_chars += len(text)
        now = self._clock()
        if (
            self._last_flush is None
            or now - self._last_flush >= self._flush_interval
            or self._thinking_chars >= self._flush_max_chars
        ):
            self._flush_thinking(now)

    def _flush_thinking(self, now: float) -> None:
        text = "".join(self._thinking)
        self._thinking.clear()
        self._thinking_chars = 0
        self._last_flush = now
        emit_live_only(ThinkingDeltaEvent(text=text, session_id=self._session_id), self._session_id)
