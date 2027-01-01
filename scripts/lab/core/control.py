"""The owner's control of a lab run: PAUSE, STOP, HOLD and notes (FRE-2040).

Control files stand in the run folder, and the models never reach that folder.

* ``PAUSE`` and ``STOP`` are read before EACH model call, not only at the end of a round.
* ``HOLD`` and the notes are read at the end of each round and of each phase.
* A phase end waits for the owner (ten minutes by default), then goes on unless ``HOLD`` exists.
* Nothing in the code ends the run except ``STOP``, the final proposal of the models and the
  time limit of the scenario. Only the owner stops the experiment.

Waits use an injected ``sleep`` and ``clock``, so that a test takes no real time.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import structlog

from scripts.lab.core.events import ControlSignal, EventLog, Note, Waited, read_blob, read_events

log = structlog.get_logger(__name__)

SleepFn = Callable[[float], Awaitable[None]]
NOTE_KINDS = frozenset({"note", "focus", "limit", "time", "explain"})
MAX_NOTE_CHARS = 20_000


class StopRun(Exception):  # noqa: N818 - a control signal, not an error
    """The owner's ``STOP`` file stands. The run ends before the next call."""


@dataclass(frozen=True)
class DeliveredNote:
    """A note that goes into the next prompt of both models."""

    note_id: str
    author: str
    kind: str
    text: str
    phase: str
    round: int


class Control:
    """Reads the control files of one run folder.

    Args:
        run_dir: The run folder.
        events: The event log of the run.
        sleep: Async sleep. Tests pass a fake that advances a fake clock.
        clock: Returns the current UTC time.
        poll_s: Seconds between two reads of a control file while waiting.
        phase_wait_s: How long a phase end waits for the owner.
        authors: Authors whose notes reach the models. A note from another author is recorded
            and not delivered, so a proposal of master cannot pass as a note of the owner.
    """

    def __init__(
        self,
        run_dir: Path,
        events: EventLog,
        *,
        sleep: SleepFn,
        clock: Callable[[], datetime],
        poll_s: float = 5.0,
        phase_wait_s: float = 600.0,
        authors: frozenset[str] = frozenset({"owner"}),
    ) -> None:
        """Read the notes of earlier starts from the log."""
        self._dir = run_dir
        self._events = events
        self._sleep = sleep
        self._clock = clock
        self._poll = poll_s
        self._phase_wait = phase_wait_s
        self._authors = authors
        self.paused = False
        self.waited_s = 0.0
        self._delivered: list[DeliveredNote] = []
        self._seen: set[str] = set()
        self._time_limit_s: int | None = None
        for event in read_events(run_dir):
            if isinstance(event, Note):
                self._seen.add(event.note_id)
                if event.delivered:
                    text = read_blob(run_dir, event.text_hash)
                    self._delivered.append(
                        DeliveredNote(
                            event.note_id,
                            event.author,
                            event.note_kind,
                            text,
                            event.phase,
                            event.round,
                        )
                    )
                    self._time_limit_s = event.time_limit_s or self._time_limit_s

    @property
    def delivered(self) -> tuple[DeliveredNote, ...]:
        """Every note that was delivered so far, oldest first."""
        return tuple(self._delivered)

    @property
    def time_limit_s(self) -> int | None:
        """A time limit that the owner set in a note of kind ``time``, or ``None``."""
        return self._time_limit_s

    def record_wait(
        self, why: Literal["pause", "hold", "phase_end", "cooling"], seconds: float
    ) -> None:
        """Record time spent waiting for a person. It does not count against the time limit."""
        if seconds <= 0:
            return
        self.waited_s += seconds
        self._events.emit(Waited(why=why, seconds=round(seconds, 3)))

    def _exists(self, name: str) -> bool:
        return (self._dir / name).exists()

    def _signal(
        self,
        signal: Literal["PAUSE", "STOP", "HOLD"],
        state: Literal["seen", "released"],
        where: str,
        *,
        durable: bool = False,
    ) -> None:
        self._events.emit(ControlSignal(signal=signal, state=state, where=where), durable=durable)

    async def before_call(self, where: str) -> None:
        """Gate one model call. Waits while ``PAUSE`` stands.

        Args:
            where: A short name of the call, for the event.

        Raises:
            StopRun: ``STOP`` stands now or appears during a pause.
        """
        if self._exists("STOP"):
            self._signal("STOP", "seen", where, durable=True)
            raise StopRun
        if not self._exists("PAUSE"):
            return
        self.paused = True
        self._signal("PAUSE", "seen", where, durable=True)
        began = self._clock()
        try:
            while self._exists("PAUSE"):
                if self._exists("STOP"):
                    self._signal("STOP", "seen", where, durable=True)
                    raise StopRun
                await self._sleep(self._poll)
        finally:
            self.record_wait("pause", (self._clock() - began).total_seconds())
        self.paused = False
        self._signal("PAUSE", "released", where)

    async def rest(self, seconds: float, where: str) -> None:
        """Rest for a time. It does not count against the time limit.

        ``STOP`` ends the rest. ``PAUSE`` holds the next call after the rest, at its gate.

        Args:
            seconds: The length of the rest.
            where: A short name, for the event of a stop.

        Raises:
            StopRun: ``STOP`` stands now or appears during the rest.
        """
        began = self._clock()
        left = seconds
        try:
            while left > 0:
                if self._exists("STOP"):
                    self._signal("STOP", "seen", where, durable=True)
                    raise StopRun
                step = min(self._poll, left)
                await self._sleep(step)
                left -= step
        finally:
            self.record_wait("cooling", (self._clock() - began).total_seconds())

    async def _hold(self, where: str) -> None:
        if not self._exists("HOLD"):
            return
        self._signal("HOLD", "seen", where, durable=True)
        began = self._clock()
        try:
            while self._exists("HOLD"):
                if self._exists("STOP"):
                    self._signal("STOP", "seen", where, durable=True)
                    raise StopRun
                await self._sleep(self._poll)
        finally:
            self.record_wait("hold", (self._clock() - began).total_seconds())
        self._signal("HOLD", "released", where)

    async def hold(self, where: str) -> None:
        """Wait while the ``HOLD`` file stands. A driver calls this at a point that it names.

        Use it between arms or between cases, for example ``hold("arm-B/end")``. It returns at
        once when no ``HOLD`` file stands. The wait is not active time. ``STOP`` ends it.

        Args:
            where: The name of the point, written in the control events.

        Raises:
            StopRun: ``STOP`` stands during the hold.
        """
        await self._hold(where)

    async def round_end(self, phase: str, round_no: int) -> tuple[DeliveredNote, ...]:
        """Read ``HOLD`` and the new notes at the end of a round.

        Returns:
            The notes that this call delivered.

        Raises:
            StopRun: ``STOP`` stands during a hold.
        """
        await self._hold(f"{phase}/round-{round_no}")
        return self._read_notes(phase, round_no)

    async def phase_end(self, phase: str) -> tuple[DeliveredNote, ...]:
        """Wait for the owner at the end of a phase, then read ``HOLD`` and the new notes.

        The wait is ``phase_wait_s`` long. It ends early only for ``STOP``.

        Returns:
            The notes that this call delivered.

        Raises:
            StopRun: ``STOP`` stands during the wait or a hold.
        """
        waited = 0.0
        began = self._clock()
        try:
            while waited < self._phase_wait:
                if self._exists("STOP"):
                    self._signal("STOP", "seen", f"{phase}/end", durable=True)
                    raise StopRun
                await self._sleep(self._poll)
                waited += self._poll
        finally:
            self.record_wait("phase_end", (self._clock() - began).total_seconds())
        await self._hold(f"{phase}/end")
        return self._read_notes(phase, 0)

    def _read_notes(self, phase: str, round_no: int) -> tuple[DeliveredNote, ...]:
        notes_dir = self._dir / "notes"
        if not notes_dir.is_dir():
            return ()
        fresh: list[DeliveredNote] = []
        for path in sorted(notes_dir.glob("*.json")):
            if path.name in self._seen or path.is_symlink():
                continue
            self._seen.add(path.name)
            note = self._record(path, phase, round_no)
            if note is not None:
                fresh.append(note)
        return tuple(fresh)

    def _record(self, path: Path, phase: str, round_no: int) -> DeliveredNote | None:
        author, kind, text, reason = "", "note", "", ""
        time_limit: int | None = None
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw) if len(raw) <= MAX_NOTE_CHARS * 2 else {}
            author = str(data.get("author") or "")
            kind = str(data.get("kind") or "note")
            text = str(data.get("text") or "")
            limit = data.get("time_limit_s")
            time_limit = limit if isinstance(limit, int) and limit > 0 else None
        except OSError, ValueError, AttributeError:
            reason = "unreadable"
        if not reason and not author:
            reason = "no author"
        if not reason and author not in self._authors:
            reason = "author is not on the list"
        if not reason and (not text.strip() or len(text) > MAX_NOTE_CHARS):
            reason = "empty or too long"
        if not reason and kind not in NOTE_KINDS:
            reason = "unknown kind"
        delivered = not reason
        self._events.emit(
            Note(
                note_id=path.name,
                author=author,
                note_kind=kind,
                text_hash=self._events.blob(text),
                delivered=delivered,
                time_limit_s=time_limit,
                reason=reason,
                phase=phase,
                round=round_no,
            ),
            durable=True,
        )
        if not delivered:
            log.warning("lab_note_not_delivered", note_id=path.name, reason=reason)
            return None
        note = DeliveredNote(path.name, author, kind, text, phase, round_no)
        self._delivered.append(note)
        self._time_limit_s = time_limit or self._time_limit_s
        return note
