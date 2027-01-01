"""The event log of a lab run (FRE-2040).

One writer process appends JSON lines to ``events.jsonl``. Every event is a frozen Pydantic
model in a discriminated union, with the run id, a sequence number and a UTC time. A large
text goes into ``blobs/<sha256>.txt`` and the event holds the hash. A reader accepts a cut
last line. A writer that opens a log with a cut last line first cuts the file back to the last
newline, so that the next event does not join onto the broken line.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, TypeVar

import structlog
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

from scripts.lab.core.locks import FileLock

log = structlog.get_logger(__name__)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_HASH = re.compile(r"[0-9a-f]{64}")
PREVIEW_CHARS = 240


class EventLogCorrupt(RuntimeError):
    """A line in the middle of the log does not parse."""


class _Event(BaseModel):
    """Fields that every event carries. The log sets the first three."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = ""
    seq: int = 0
    ts: datetime = _EPOCH


class RunStarted(_Event):
    """A process started or resumed the run."""

    kind: Literal["run_started"] = "run_started"
    scenario: str
    scenario_hash: str
    commit: str
    dry: bool
    resumed: bool


class RunEnded(_Event):
    """The run ended: the owner stopped it, the models gave their proposal, or time ran out."""

    kind: Literal["run_ended"] = "run_ended"
    reason: Literal["stop", "final_proposal", "time_limit", "call_failed"]


class Waited(_Event):
    """The run waited for a person. The time does not count against the time limit."""

    kind: Literal["waited"] = "waited"
    why: Literal["pause", "hold", "phase_end", "cooling"]
    seconds: float


class Rested(_Event):
    """The lab rested so that the Mac does not stay at full load. The rest is not active time."""

    kind: Literal["rested"] = "rested"
    why: Literal["regular", "slow_call"]
    model: str
    seconds: float
    factor: int = 1
    speed: float | None = None
    usual: float | None = None


class CoolingNotice(_Event):
    """Several extra rests came in a row. The watch page tells the owner. The run goes on."""

    kind: Literal["cooling_notice"] = "cooling_notice"
    extra_rests_in_a_row: int
    model: str


class SearchIntent(_Event):
    """A paid search is about to start. The spend file holds its reservation (written first)."""

    kind: Literal["search_intent"] = "search_intent"
    call_id: str
    model: str
    phase: str
    providers: tuple[str, ...]
    query: str
    reserved_usd: float
    total_usd: float
    hard_limit_usd: float


class SearchPaid(_Event):
    """One provider billed one call of a search. The watch page shows each of these at once."""

    kind: Literal["search_paid"] = "search_paid"
    call_id: str
    model: str
    phase: str
    provider: str
    query: str
    cost_usd: float
    total_usd: float
    hits: int
    billing_unknown: bool = False


class SearchRefused(_Event):
    """A search was not run and nothing was paid. ``query`` is empty when the query was refused."""

    kind: Literal["search_refused"] = "search_refused"
    model: str
    phase: str
    reason: Literal[
        "not_offered",
        "empty",
        "too_long",
        "too_many",
        "query",
        "stale_copy",
        "cap",
        "budget",
        "ledger",
    ]
    query: str
    query_hash: str


class SearchFailed(_Event):
    """A search that has an intent ended with no result that the watch page can show as a cost.

    ``billing_unknown``: a provider with a key ended with no HTTP status, so it may have billed.
    It is settled at its reserved share. ``not_billed``: no provider billed. ``exception`` and
    ``settle_failed``: the intent stays open at its reserved price.
    """

    kind: Literal["search_failed"] = "search_failed"
    call_id: str
    model: str
    phase: str
    reason: Literal["exception", "settle_failed", "billing_unknown", "not_billed"]
    provider: str = ""
    detail: str = ""


class SearchNoKey(_Event):
    """A provider has no API key, so it made no call and cost nothing. Once for each run."""

    kind: Literal["search_no_key"] = "search_no_key"
    provider: str


class SearchLimits(_Event):
    """The limits and prices in use at a start. ``changed`` says that a limit moved since the last start."""

    kind: Literal["search_limits"] = "search_limits"
    notice_usd: float
    hard_limit_usd: float
    spend_file: str
    exa_price_usd: float
    brave_price_usd: float
    reserve_margin: float
    reserve_usd: float
    changed: bool
    previous_notice_usd: float | None = None
    previous_hard_limit_usd: float | None = None


class SpendNotice(_Event):
    """The spend passed the notice level. The watch page shows it. The run goes on."""

    kind: Literal["spend_notice"] = "spend_notice"
    total_usd: float
    notice_usd: float
    hard_limit_usd: float


class PhaseStarted(_Event):
    """A phase began."""

    kind: Literal["phase_started"] = "phase_started"
    phase: str


class PhaseEnded(_Event):
    """A phase ended, after its handoff notes and the wait for the owner."""

    kind: Literal["phase_ended"] = "phase_ended"
    phase: str


class RoundStarted(_Event):
    """A round began."""

    kind: Literal["round_started"] = "round_started"
    phase: str
    round: int


class RoundEnded(_Event):
    """A round ended."""

    kind: Literal["round_ended"] = "round_ended"
    phase: str
    round: int


class PartRecord(BaseModel):
    """The usage of one request of a call. ``usage`` is the raw object, or its hash when large."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens_in: int
    cached: int
    seconds: float
    ttft: float = 0.0
    usage: dict[str, JsonValue] | None = None
    usage_hash: str | None = None


class ModelCallDone(_Event):
    """One request to a model finished. The texts are in blobs."""

    kind: Literal["model_call"] = "model_call"
    call_id: str
    purpose: str
    prompt_name: str
    model: str
    setting: str
    prompt_hash: str
    response_hash: str
    tokens_in: int
    tokens_out: int
    cached: int
    seconds: float
    ttfb: float
    tok_per_s: float
    finish: str
    nonce: str
    parts: int
    retried: int = 0
    temperature: float | None = None
    usage: dict[str, JsonValue] | None = None
    usage_hash: str | None = None
    mode: str | None = None  # the catalog mode that the call named, None when it chose an effort
    ttft: float = 0.0  # the time to the first token of the last request
    tokens_read: int = 0  # the sum over the parts of in less cached
    parts_usage: tuple[PartRecord, ...] = ()
    reasoning_chars: int = 0
    reasoning: str | None = None
    reasoning_hash: str | None = None
    tool_call_names: tuple[str, ...] = ()
    tool_calls_hash: str | None = None
    tools_hash: str | None = None


class ModelCallFailed(_Event):
    """A request to a model failed."""

    kind: Literal["model_call_failed"] = "model_call_failed"
    call_id: str
    purpose: str
    model: str
    error: str


class Message(_Event):
    """A text that one party wrote to another. The chat of the models is made of these."""

    kind: Literal["message"] = "message"
    phase: str
    round: int
    author: str
    to: str
    text_hash: str
    preview: str


class Probe(_Event):
    """One probe of phase 0 with its measured cost and its check."""

    kind: Literal["probe"] = "probe"
    probe_id: str
    asker: str
    target: str
    area: str
    setting: str
    expected_hash: str | None
    verified: bool
    passed: bool | None
    tokens_in: int
    tokens_out: int
    seconds: float
    tok_per_s: float


class PlanChecked(_Event):
    """A plan passed or failed the validator."""

    kind: Literal["plan_checked"] = "plan_checked"
    plan_hash: str
    by: str
    ok: bool
    reasons: tuple[str, ...] = ()


class TaskRunDone(_Event):
    """A plan ran on one task."""

    kind: Literal["task_run"] = "task_run"
    plan_hash: str
    task_id: str
    task_set: str
    calls: int
    tokens_read: int
    tokens_out: int
    calc_seconds: float
    seconds: float
    stopped: str | None
    facts_right: float


class FileOp(_Event):
    """A model asked for a file operation in its own folder."""

    kind: Literal["file_op"] = "file_op"
    model: str
    op: Literal["write", "read"]
    path: str
    ok: bool
    reason: str


class ControlSignal(_Event):
    """The run saw a control file, or saw it go."""

    kind: Literal["control"] = "control"
    signal: Literal["PAUSE", "STOP", "HOLD"]
    state: Literal["seen", "released"]
    where: str


class Note(_Event):
    """A note file that the owner or someone else wrote, with its author and its fate."""

    kind: Literal["note"] = "note"
    note_id: str
    author: str
    note_kind: str
    text_hash: str
    delivered: bool
    reason: str
    phase: str
    round: int
    time_limit_s: int | None = None


class Compaction(_Event):
    """A compaction changed a list, and the next main call read it (driver 2).

    ``tokens_in`` and ``cached`` are those of the first part of that call, the only part whose
    cache state is the one before the read. ``read_again`` is in less cached, summed over the
    parts. ``predicted_cached`` comes from the first changed token. ``gap`` is ``cached`` less
    ``predicted_cached``. ``estimate`` says that the first changed token is an estimate.
    """

    kind: Literal["compaction"] = "compaction"
    call_id: str
    case: str
    arm: str
    n: int
    tokens_in: int
    cached: int
    first_changed_token: int | None
    predicted_cached: int | None
    gap: int | None
    read_again: int
    estimate: bool = False
    list_hash: str | None = None


class Contaminated(_Event):
    """A call whose cache reading cannot be trusted as a measure.

    ``cached_above_prediction``: the server cached more than the offline prediction allows.
    ``after_retry``: the call followed a failed attempt. ``after_restart``: the call came from a
    process that took a run over.
    """

    kind: Literal["contaminated"] = "contaminated"
    call_id: str
    reason: Literal["cached_above_prediction", "after_retry", "after_restart"]
    cached: int
    predicted_cached: int | None


class ItemDone(_Event):
    """An item of the run finished. A second start skips it and reads its payload."""

    kind: Literal["item_done"] = "item_done"
    item_id: str
    payload_hash: str


class MacState(_Event):
    """The last measured speeds, written at the end of a round."""

    kind: Literal["mac_state"] = "mac_state"
    glimmer_tok_per_s: float | None
    qwen4_tok_per_s: float | None
    paused: bool


class RoundScored(_Event):
    """The score of one plan in one round, for the table of rounds."""

    kind: Literal["round_scored"] = "round_scored"
    round: int
    plan_hash: str
    task_set: str
    facts_right: float
    changed_quotes: int
    invented_values: int
    calc_seconds: float
    new_best: bool


class ReportWritten(_Event):
    """The report of the run is on disk."""

    kind: Literal["report_written"] = "report_written"
    path: str


Event = Annotated[
    RunStarted
    | RunEnded
    | Waited
    | Rested
    | CoolingNotice
    | SearchIntent
    | SearchPaid
    | SearchRefused
    | SearchFailed
    | SearchNoKey
    | SearchLimits
    | SpendNotice
    | PhaseStarted
    | PhaseEnded
    | RoundStarted
    | RoundEnded
    | ModelCallDone
    | ModelCallFailed
    | Message
    | Probe
    | PlanChecked
    | TaskRunDone
    | FileOp
    | ControlSignal
    | Note
    | Compaction
    | Contaminated
    | ItemDone
    | MacState
    | RoundScored
    | ReportWritten,
    Field(discriminator="kind"),
]
_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)
E = TypeVar("E", bound=_Event)


def sha256_text(text: str) -> str:
    """Return the SHA-256 of a text as 64 hex digits."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def preview(text: str) -> str:
    """Return the first characters of a text, on one line."""
    return " ".join(text.split())[:PREVIEW_CHARS]


def _lines(path: Path) -> Iterator[tuple[bytes, bool]]:
    """Yield each line of the file and whether it ends with a newline."""
    with path.open("rb") as handle:
        for raw in handle:
            yield raw, raw.endswith(b"\n")


def read_events(run_dir: Path) -> list[Event]:
    """Read the whole log, and accept a cut last line.

    Args:
        run_dir: The run folder.

    Returns:
        The events in file order.

    Raises:
        EventLogCorrupt: A line that is not the last one does not parse.
    """
    path = run_dir / "events.jsonl"
    if not path.exists():
        return []
    rows = list(_lines(path))
    events: list[Event] = []
    for index, (raw, _complete) in enumerate(rows):
        if not raw.strip():
            continue
        try:
            events.append(_ADAPTER.validate_json(raw))
        except ValidationError as exc:
            if index == len(rows) - 1:
                log.warning("lab_event_log_cut_last_line", line=index + 1)
                continue
            raise EventLogCorrupt(f"line {index + 1} of events.jsonl does not parse") from exc
    return events


def read_blob(run_dir: Path, digest: str) -> str:
    """Read a blob by its hash.

    Raises:
        ValueError: The hash is not 64 hex digits.
    """
    if not _HASH.fullmatch(digest):
        raise ValueError("a blob hash has 64 hex digits")
    return (run_dir / "blobs" / f"{digest}.txt").read_text(encoding="utf-8")


class EventLog:
    """The one writer of ``events.jsonl`` for a run.

    Use :meth:`open`. The writer holds ``writer.lock`` until :meth:`close`.
    """

    def __init__(
        self,
        run_dir: Path,
        run_id: str,
        next_seq: int,
        lock: FileLock,
        clock: Callable[[], datetime],
    ) -> None:
        """Hold an opened log. Call :meth:`open` instead."""
        self.run_dir = run_dir
        self.run_id = run_id
        self._seq = next_seq
        self._lock = lock
        self._clock = clock
        self._path = run_dir / "events.jsonl"
        (run_dir / "blobs").mkdir(exist_ok=True)

    @classmethod
    def open(cls, run_dir: Path, clock: Callable[[], datetime]) -> EventLog:
        """Lock the run folder, cut back a broken last line and continue the sequence.

        Args:
            run_dir: The run folder. It is created when it is missing.
            clock: Returns the current UTC time.

        Returns:
            A writer that continues the run id and the sequence numbers of the log.

        Raises:
            LockBusy: Another process writes to this run.
        """
        run_dir.mkdir(parents=True, exist_ok=True)
        lock = FileLock(run_dir / "writer.lock", "event log")
        path = run_dir / "events.jsonl"
        if path.exists():
            data = path.read_bytes()
            if data and not data.endswith(b"\n"):
                os.truncate(path, data.rfind(b"\n") + 1)
        existing = read_events(run_dir)
        run_id = existing[0].run_id if existing else uuid.uuid4().hex[:12]
        next_seq = existing[-1].seq + 1 if existing else 1
        return cls(run_dir, run_id, next_seq, lock, clock)

    def blob(self, text: str) -> str:
        """Store a text under its hash and return the hash."""
        digest = sha256_text(text)
        target = self.run_dir / "blobs" / f"{digest}.txt"
        if not target.exists():
            temp = target.with_suffix(".tmp")
            temp.write_text(text, encoding="utf-8")
            temp.replace(target)
        return digest

    def emit(self, event: E, *, durable: bool = False) -> E:
        """Stamp an event with the run id, the next sequence number and the time, and append it.

        Args:
            event: An event without a stamp.
            durable: Force the line to disk before the call returns.

        Returns:
            The stamped event.
        """
        stamped = event.model_copy(
            update={"run_id": self.run_id, "seq": self._seq, "ts": self._clock()}
        )
        line = json.dumps(json.loads(stamped.model_dump_json()), ensure_ascii=False) + "\n"
        fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line.encode("utf-8"))
            if durable:
                os.fsync(fd)
        finally:
            os.close(fd)
        self._seq += 1
        return stamped

    def close(self) -> None:
        """Give the writer lock back."""
        self._lock.release()
