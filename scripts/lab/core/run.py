"""One run of the lab: the log, the control files, the caller and the done set (FRE-2040)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from scripts.lab.core.caller import Caller
from scripts.lab.core.control import Control
from scripts.lab.core.events import (
    Event,
    EventLog,
    ItemDone,
    RunStarted,
    Waited,
    read_blob,
    read_events,
)
from scripts.lab.core.files import FileBox
from scripts.lab.core.wire import MODEL_NAMES, ModelName

P = TypeVar("P", bound=BaseModel)


def _prior_active_s(events: list[Event]) -> float:
    """Sum the active seconds of every start except the last one (the one that is running)."""
    starts = [i for i, e in enumerate(events) if isinstance(e, RunStarted)]
    total = 0.0
    for at, begin in enumerate(starts[:-1]):
        session = events[begin : starts[at + 1]]
        waited = sum(e.seconds for e in session if isinstance(e, Waited))
        total += max(0.0, (session[-1].ts - session[0].ts).total_seconds() - waited)
    return total


@dataclass
class Run:
    """The parts that a driver needs for one run.

    Attributes:
        dir: The run folder.
        events: The event log.
        control: The control files.
        caller: The model caller.
        clock: Returns the current UTC time.
        started_at: The time when this process took the run over.
        prior_active_s: The active seconds of the earlier starts. A pause, a hold, a wait for the
            owner and the gap between two starts do not count.
        restarted: True when this process took over a run that an earlier start had begun. A
            driver passes it to ``mark_contamination``: the cache state of the server is then
            not the one that the log shows.
    """

    dir: Path
    events: EventLog
    control: Control
    caller: Caller
    clock: Callable[[], datetime]
    started_at: datetime
    done: dict[str, str]
    prior_active_s: float = 0.0
    restarted: bool = False

    @classmethod
    def assemble(
        cls,
        run_dir: Path,
        events: EventLog,
        control: Control,
        caller: Caller,
        clock: Callable[[], datetime],
    ) -> Run:
        """Read the done set and the first start time from the log."""
        existing = read_events(run_dir)
        done = {e.item_id: e.payload_hash for e in existing if isinstance(e, ItemDone)}
        return cls(
            run_dir,
            events,
            control,
            caller,
            clock,
            clock(),
            done,
            prior_active_s=_prior_active_s(existing),
            restarted=any(isinstance(e, RunStarted) and e.resumed for e in existing),
        )

    def box(self, model: ModelName) -> FileBox:
        """Return the file folder of a model, beside the run files and never inside them."""
        return FileBox(self.dir / "models" / model)

    def boxes(self) -> dict[ModelName, FileBox]:
        """Return the folder of each model."""
        return {name: self.box(name) for name in MODEL_NAMES}

    def elapsed_s(self) -> float:
        """Return the active seconds of the run, over all its starts.

        A pause, a hold, a wait at a phase end and the gap between two starts do not count.
        """
        here = (self.clock() - self.started_at).total_seconds() - self.control.waited_s
        return self.prior_active_s + max(0.0, here)

    async def item(self, item_id: str, cls_: type[P], make: Callable[[], Awaitable[P]]) -> P:
        """Run an item once. A second start returns the stored payload and skips the work.

        Args:
            item_id: A stable name of the item.
            cls_: The payload model.
            make: Makes the payload. It runs only when the item is not done.

        Returns:
            The payload.
        """
        stored = self.done.get(item_id)
        if stored is not None:
            return cls_.model_validate_json(read_blob(self.dir, stored))
        payload = await make()
        digest = self.events.blob(payload.model_dump_json())
        self.events.emit(ItemDone(item_id=item_id, payload_hash=digest), durable=True)
        self.done[item_id] = digest
        return payload
