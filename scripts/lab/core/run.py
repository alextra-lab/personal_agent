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
from scripts.lab.core.events import EventLog, ItemDone, read_blob, read_events
from scripts.lab.core.files import FileBox
from scripts.lab.core.wire import MODEL_NAMES, ModelName

P = TypeVar("P", bound=BaseModel)


@dataclass
class Run:
    """The parts that a driver needs for one run.

    Attributes:
        dir: The run folder.
        events: The event log.
        control: The control files.
        caller: The model caller.
        clock: Returns the current UTC time.
        started_at: The time of the first start of this run.
    """

    dir: Path
    events: EventLog
    control: Control
    caller: Caller
    clock: Callable[[], datetime]
    started_at: datetime
    done: dict[str, str]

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
        started = existing[0].ts if existing else clock()
        return cls(run_dir, events, control, caller, clock, started, done)

    def box(self, model: ModelName) -> FileBox:
        """Return the file folder of a model, beside the run files and never inside them."""
        return FileBox(self.dir / "models" / model)

    def boxes(self) -> dict[ModelName, FileBox]:
        """Return the folder of each model."""
        return {name: self.box(name) for name in MODEL_NAMES}

    def elapsed_s(self) -> float:
        """Return the seconds since the first start of the run."""
        return (self.clock() - self.started_at).total_seconds()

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
