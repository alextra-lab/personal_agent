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
decides where a delta goes. Today only ``reasoning`` goes anywhere.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from personal_agent.llm_client.types import StreamDeltaKind
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.ws_endpoint import get_active_connection, get_event_queue
from personal_agent.transport.events import InternalEvent, ThinkingDeltaEvent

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


class LiveDeltaForwarder:
    """Coalescing sink for the streamed deltas of one user-facing model call.

    Pass the instance as ``delta_sink`` of ``respond()``. Call :meth:`flush` when the call
    ends, whatever its outcome, to send the text still held.

    One instance per call. It is not safe to share between concurrent calls.
    """

    def __init__(
        self,
        session_id: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        flush_max_chars: int = FLUSH_MAX_CHARS,
    ) -> None:
        """Create a forwarder for one call.

        Args:
            session_id: The session whose client gets the events.
            clock: Monotonic clock in seconds. A test replaces it.
            flush_interval: Seconds between two flushes.
            flush_max_chars: Buffer size that forces a flush.
        """
        self._session_id = session_id
        self._clock = clock
        self._flush_interval = flush_interval
        self._flush_max_chars = flush_max_chars
        self._thinking: list[str] = []
        self._thinking_chars = 0
        self._last_flush: float | None = None

    def __call__(self, kind: StreamDeltaKind, text: str) -> None:
        """Take one streamed delta. Never raises for a delta that the client cannot take.

        Args:
            kind: ``reasoning`` goes to the thinking line. ``content`` goes nowhere yet.
            text: The delta text.
        """
        if kind != "reasoning" or not text:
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

    async def __aenter__(self) -> LiveDeltaForwarder:
        """Enter the scope of one call."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Flush on the way out, also when the call failed or a Stop cancelled it."""
        self.flush()

    def flush(self) -> None:
        """Send the text still held. Safe to call with nothing held."""
        if self._thinking:
            self._flush_thinking(self._clock())

    def _flush_thinking(self, now: float) -> None:
        text = "".join(self._thinking)
        self._thinking.clear()
        self._thinking_chars = 0
        self._last_flush = now
        emit_live_only(ThinkingDeltaEvent(text=text, session_id=self._session_id), self._session_id)
