"""The spend guard of the lab: one shared ledger, a reservation before each paid call (FRE-2040).

One spend file serves one experiment, and every run of that experiment uses it (a path in the
scenario file). It is an append-only JSONL file with two kinds of line:

* ``intent``: written with fsync BEFORE the paid HTTP call. It holds the worst price that the
  call may cost (the reservation).
* ``settled``: written after the call, with the real cost.

The total is the sum of the settled costs plus the reservation of every intent that has no
settled line. So a crash after the call leaves an intent that counts at its reserved price.

The first line of the file is an ``init`` line. Only an explicit step writes it
(:meth:`SpendLedger.init`: the ``spend-init`` command, or the first start of a run that holds
no search intent). A missing file, or a file without the ``init`` line, is never started at
zero by a search: the guard refuses. A search also refuses when an intent that its own run
wrote is missing from the file.
Each step runs under an exclusive ``flock`` on the ledger file, so two runs cannot both pass
the limit. The guard fails closed: a ledger that cannot be read refuses the call.

The lab never writes a row in ``api_costs``. This file is the whole record of the lab spend.
"""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

RefusalReason = Literal["budget", "cap", "ledger"]
_ROUND = 6


class SpendRefused(Exception):  # noqa: N818 - a refusal of the guard, not an error
    """The guard refuses a paid call. No intent was written.

    Attributes:
        reason: ``budget`` (the limit), ``cap`` (the searches of this model and phase), or
            ``ledger`` (the spend file cannot be read or written).
    """

    def __init__(self, reason: RefusalReason, detail: str = "") -> None:
        """Hold the reason."""
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason: RefusalReason = reason


class _Line(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    run_id: str
    ts: datetime


class Init(_Line):
    """The ledger was started on purpose. It is always the first line."""

    t: Literal["init"] = "init"


class Refused(_Line):
    """A query was refused by the query check. It counts in the cap, like a search."""

    t: Literal["refused"] = "refused"
    model: str
    phase: str


class Intent(_Line):
    """A paid call is about to start. ``reserved_usd`` is its worst price."""

    t: Literal["intent"] = "intent"
    model: str
    phase: str
    query: str
    reserved_usd: float


class Settled(_Line):
    """A paid call ended. ``costs`` holds the cost of each provider that billed."""

    t: Literal["settled"] = "settled"
    cost_usd: float
    costs: dict[str, float]
    unknown: tuple[str, ...] = ()


Line = Init | Refused | Intent | Settled
_LINE: TypeAdapter[Annotated[Line, Field(discriminator="t")]] = TypeAdapter(
    Annotated[Line, Field(discriminator="t")]
)


class LedgerCorrupt(RuntimeError):
    """A line in the middle of the spend file does not parse."""


@dataclass(frozen=True)
class Reservation:
    """A reservation that the guard wrote.

    Attributes:
        call_id: The id of the paid call.
        reserved_usd: The worst price that was reserved.
        total_usd: The total after this reservation (settled costs plus open reservations).
    """

    call_id: str
    reserved_usd: float
    total_usd: float


def _used(lines: Sequence[Line], run_id: str, model: str, phase: str) -> int:
    """Count the intents and the refused queries of one run, model and phase."""
    return sum(
        isinstance(x, Intent | Refused) and (x.run_id, x.model, x.phase) == (run_id, model, phase)
        for x in lines
    )


def total_of(lines: Sequence[Line]) -> float:
    """Return the spend: settled costs, plus the reservation of each intent with no settled line."""
    settled = {line.id: line.cost_usd for line in lines if isinstance(line, Settled)}
    open_reserved = sum(
        line.reserved_usd for line in lines if isinstance(line, Intent) and line.id not in settled
    )
    return round(sum(settled.values()) + open_reserved, _ROUND)


class SpendLedger:
    """The shared spend file of one experiment.

    Args:
        path: The spend file. It is created when it is missing.
        clock: Returns the current UTC time.
    """

    def __init__(self, path: Path, clock: Callable[[], datetime]) -> None:
        """Hold the path."""
        self._path = path
        self._clock = clock

    @property
    def path(self) -> Path:
        """The spend file."""
        return self._path

    @contextmanager
    def _locked(self, *, create: bool = False) -> Iterator[int]:
        """Hold the exclusive lock on the spend file and yield its file descriptor.

        Only ``create`` (the explicit start of a ledger) may create the file.
        """
        flags = os.O_RDWR | os.O_APPEND | (os.O_CREAT if create else 0)
        try:
            if create:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._path, flags, 0o644)
        except FileNotFoundError as exc:
            raise SpendRefused("ledger", "the spend file is missing") from exc
        except OSError as exc:
            raise SpendRefused("ledger", "the spend file cannot be opened") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)  # closing the descriptor gives the lock back

    @staticmethod
    def _read(fd: int) -> list[Line]:
        """Read every line. A cut last line is cut off the file: its call never started."""
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
        data = b"".join(chunks)
        if data and not data.endswith(b"\n"):
            # The intent is fsynced before its call, so a cut line means that no call happened.
            data = data[: data.rfind(b"\n") + 1]
            os.ftruncate(fd, len(data))
        lines: list[Line] = []
        for number, raw in enumerate(data.splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                lines.append(_LINE.validate_json(raw))
            except ValidationError as exc:
                raise LedgerCorrupt(f"line {number} of the spend file does not parse") from exc
        return lines

    def _read_started(self, fd: int) -> list[Line]:
        """Read the lines of a ledger that was started on purpose, else refuse."""
        lines = self._read(fd)
        if not lines or not isinstance(lines[0], Init):
            raise LedgerCorrupt("the spend file has no init line")
        return lines

    def _append(self, fd: int, line: Line) -> None:
        text = json.dumps(json.loads(line.model_dump_json()), ensure_ascii=False) + "\n"
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)

    def total(self) -> float:
        """Return the spend so far.

        Raises:
            SpendRefused: The spend file cannot be read (``ledger``).
        """
        with self._locked() as fd:
            try:
                return total_of(self._read_started(fd))
            except (LedgerCorrupt, OSError) as exc:
                raise SpendRefused("ledger", str(exc)) from exc

    def init(self, run_id: str = "") -> bool:
        """Start the ledger on purpose: write the ``init`` line into a new or empty file.

        Args:
            run_id: The run that starts it, or empty for the ``spend-init`` command.

        Returns:
            ``True`` when this call wrote the line. ``False`` when the ledger was started before.

        Raises:
            SpendRefused: The file holds something that is not a ledger (``ledger``).
        """
        with self._locked(create=True) as fd:
            try:
                lines = self._read(fd)
                if not lines:
                    self._append(fd, Init(id="init", run_id=run_id, ts=self._now()))
                    self._sync_directory()
                    return True
                if not isinstance(lines[0], Init):
                    raise LedgerCorrupt("the spend file has no init line")
                return False
            except (LedgerCorrupt, OSError) as exc:
                raise SpendRefused("ledger", str(exc)) from exc

    def _sync_directory(self) -> None:
        fd = os.open(self._path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def charge_refusal(
        self, *, run_id: str, model: str, phase: str, max_per_model_phase: int
    ) -> None:
        """Count a refused query in the cap of its model and phase, with fsync.

        Raises:
            SpendRefused: ``cap`` when the cap was already used, or ``ledger``.
        """
        with self._locked() as fd:
            try:
                lines = self._read_started(fd)
                if _used(lines, run_id, model, phase) >= max_per_model_phase:
                    raise SpendRefused("cap")
                self._append(
                    fd,
                    Refused(
                        id=uuid.uuid4().hex[:12],
                        run_id=run_id,
                        ts=self._now(),
                        model=model,
                        phase=phase,
                    ),
                )
            except (LedgerCorrupt, OSError) as exc:
                raise SpendRefused("ledger", str(exc)) from exc

    def reserve(
        self,
        *,
        run_id: str,
        model: str,
        phase: str,
        query: str,
        price_usd: float,
        hard_limit_usd: float,
        max_per_model_phase: int,
        known_ids: Collection[str] = (),
    ) -> Reservation:
        """Reserve the worst price of one paid call, and write its intent with fsync.

        Args:
            run_id: The run that asks.
            model: The model that asked.
            phase: The phase of the asking.
            query: The query text.
            price_usd: The worst price of the call (list prices with a margin).
            hard_limit_usd: The hard limit of the experiment.
            max_per_model_phase: The most searches of one model in one phase in this run. A
                refused query counts as a search.
            known_ids: The ids of the intents that this run wrote before. The guard refuses when
                one is missing from the file (a ledger that was reset).

        Returns:
            The reservation. The caller may make the paid call now.

        Raises:
            SpendRefused: ``cap``, ``budget`` or ``ledger``. Nothing was written.
        """
        with self._locked() as fd:
            try:
                lines = self._read_started(fd)
                present = {x.id for x in lines if isinstance(x, Intent)}
                if not set(known_ids) <= present:
                    raise LedgerCorrupt("an intent of this run is missing from the spend file")
                used = _used(lines, run_id, model, phase)
                if used >= max_per_model_phase:
                    raise SpendRefused("cap", f"{used} searches")
                total = total_of(lines)
                if round(total + price_usd, _ROUND) > hard_limit_usd:
                    raise SpendRefused("budget", f"total {total}")
                intent = Intent(
                    id=uuid.uuid4().hex[:12],
                    run_id=run_id,
                    ts=self._now(),
                    model=model,
                    phase=phase,
                    query=query,
                    reserved_usd=price_usd,
                )
                self._append(fd, intent)
            except (LedgerCorrupt, OSError) as exc:
                raise SpendRefused("ledger", str(exc)) from exc
        return Reservation(intent.id, price_usd, round(total + price_usd, _ROUND))

    def settle(
        self,
        call_id: str,
        run_id: str,
        costs: Mapping[str, float],
        unknown: Sequence[str] = (),
    ) -> float:
        """Write the real cost of a paid call, with fsync, and return the total after it.

        Args:
            call_id: The id from the reservation.
            run_id: The run that made the call.
            costs: The cost of each provider that billed, or that is settled at its reserved
                share because its billing is unknown. Empty when none did.
            unknown: The providers in ``costs`` whose billing is unknown.

        Returns:
            The total spend after this line.

        Raises:
            SpendRefused: The spend file cannot be read or written (``ledger``). The intent
                stays, and it counts at its reserved price.
        """
        line = Settled(
            id=call_id,
            run_id=run_id,
            ts=self._now(),
            cost_usd=round(sum(costs.values()), _ROUND),
            costs=dict(costs),
            unknown=tuple(unknown),
        )
        with self._locked() as fd:
            try:
                self._read_started(fd)  # cuts a broken last line of another process first
                self._append(fd, line)
                return total_of(self._read(fd))
            except (LedgerCorrupt, OSError) as exc:
                raise SpendRefused("ledger", str(exc)) from exc


CopyProblem = Literal["missing", "unreadable", "stale"]


class CopyGate:
    """Refuses a paid call when master's copy step to the watch page is not alive.

    The copy step writes the last sequence number that it copied into a file, and it writes
    the file again at each pass. A paid call goes ahead only when that file is younger than
    ``max_age_s``. So no spend happens that the owner cannot see on the page.

    Args:
        path: The copy file.
        max_age_s: The oldest age that is accepted (15 minutes in the scenario default).
        clock: Returns the current UTC time.
    """

    def __init__(self, path: Path, max_age_s: float, clock: Callable[[], datetime]) -> None:
        """Hold the parts."""
        self._path = path
        self._max_age_s = max_age_s
        self._clock = clock

    def problem(self) -> CopyProblem | None:
        """Return why a paid call must not go ahead, or ``None`` when the copy is fresh."""
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unreadable"
        try:
            if int(self._path.read_text(encoding="utf-8").strip()) < 0:
                return "unreadable"
        except OSError, ValueError:
            return "unreadable"
        age = (self._clock() - datetime.fromtimestamp(stat.st_mtime, UTC)).total_seconds()
        # A file from the future is as suspect as an old one.
        return "stale" if abs(age) > self._max_age_s else None
