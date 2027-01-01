"""Tests for the shared core of the model lab (FRE-2040): events, control, files, score."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.events import (
    EventLog,
    EventLogCorrupt,
    ItemDone,
    PhaseStarted,
    read_blob,
    read_events,
    sha256_text,
)
from scripts.lab.core.files import MAX_FILE_CHARS, FileBox, FileRefused
from scripts.lab.core.jsonio import extract_json
from scripts.lab.core.locks import FileLock, LockBusy
from scripts.lab.core.score import Pattern, self_check, share_of_facts
from scripts.lab.core.wire import Message, est_tokens, split_in_parts


def _clock() -> datetime:
    return datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- events
def test_events_get_run_id_sequence_and_utc_time(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    first = log.emit(PhaseStarted(phase="phase0"))
    second = log.emit(PhaseStarted(phase="phase1"))
    log.close()
    assert (first.seq, second.seq) == (1, 2)
    assert first.run_id == second.run_id != ""
    assert first.ts.tzinfo is not None
    assert [e.seq for e in read_events(tmp_path)] == [1, 2]


def test_large_text_goes_to_a_blob_named_by_its_hash(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    digest = log.blob("x" * 5000)
    log.close()
    assert digest == sha256_text("x" * 5000)
    assert (tmp_path / "blobs" / f"{digest}.txt").read_text() == "x" * 5000
    assert read_blob(tmp_path, digest) == "x" * 5000
    with pytest.raises(ValueError):
        read_blob(tmp_path, "../../etc/passwd")


def test_reader_accepts_a_cut_last_line_but_not_a_cut_middle_line(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    log.emit(PhaseStarted(phase="phase0"))
    log.close()
    path = tmp_path / "events.jsonl"
    with path.open("a") as handle:
        handle.write('{"kind": "phase_started", "phase": "ph')
    assert len(read_events(tmp_path)) == 1
    path.write_text('{"kind": "oops"\n' + path.read_text())
    with pytest.raises(EventLogCorrupt):
        read_events(tmp_path)


def test_writer_cuts_a_broken_last_line_and_continues_the_sequence(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    run_id = log.run_id
    log.emit(PhaseStarted(phase="phase0"))
    log.close()
    path = tmp_path / "events.jsonl"
    with path.open("a") as handle:
        handle.write('{"kind": "phase_started", "phase": "ph')
    again = EventLog.open(tmp_path, _clock)
    event = again.emit(PhaseStarted(phase="phase1"))
    again.close()
    assert event.seq == 2
    assert again.run_id == run_id
    assert [e.seq for e in read_events(tmp_path)] == [1, 2]
    assert path.read_text().endswith("\n")


def test_only_one_writer_process_at_a_time(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    with pytest.raises(LockBusy):
        EventLog.open(tmp_path, _clock)
    log.close()
    EventLog.open(tmp_path, _clock).close()


def test_lock_is_released_on_exit(tmp_path: Path) -> None:
    with FileLock(tmp_path / "mac.lock", "the Mac"):
        with pytest.raises(LockBusy):
            FileLock(tmp_path / "mac.lock", "the Mac")
    FileLock(tmp_path / "mac.lock", "the Mac").release()


# --------------------------------------------------------------------------- control
class _Sleeper:
    """A fake sleep that runs scripted actions."""

    def __init__(self, actions: dict[int, object] | None = None) -> None:
        self.calls = 0
        self.total = 0.0
        self.actions = actions or {}

    async def __call__(self, seconds: float) -> None:
        self.calls += 1
        self.total += seconds
        action = self.actions.get(self.calls)
        if callable(action):
            action()


def _control(tmp_path: Path, sleeper: _Sleeper, **kw: object) -> tuple[Control, EventLog]:
    log = EventLog.open(tmp_path, _clock)
    return Control(tmp_path, log, sleep=sleeper, clock=_clock, **kw), log  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_stop_is_read_before_each_call(tmp_path: Path) -> None:
    control, log = _control(tmp_path, _Sleeper())
    await control.before_call("one")
    (tmp_path / "STOP").write_text("")
    with pytest.raises(StopRun):
        await control.before_call("two")
    log.close()
    signals = [(e.signal, e.state, e.where) for e in read_events(tmp_path) if e.kind == "control"]
    assert signals == [("STOP", "seen", "two")]


@pytest.mark.asyncio
async def test_pause_waits_until_the_file_goes(tmp_path: Path) -> None:
    sleeper = _Sleeper({3: lambda: (tmp_path / "PAUSE").unlink()})
    control, log = _control(tmp_path, sleeper, poll_s=5.0)
    (tmp_path / "PAUSE").write_text("")
    await control.before_call("call")
    log.close()
    assert sleeper.calls == 3
    states = [(e.signal, e.state) for e in read_events(tmp_path) if e.kind == "control"]
    assert states == [("PAUSE", "seen"), ("PAUSE", "released")]


@pytest.mark.asyncio
async def test_stop_during_a_pause_ends_the_wait(tmp_path: Path) -> None:
    sleeper = _Sleeper({1: lambda: (tmp_path / "STOP").write_text("")})
    control, log = _control(tmp_path, sleeper)
    (tmp_path / "PAUSE").write_text("")
    with pytest.raises(StopRun):
        await control.before_call("call")
    log.close()


@pytest.mark.asyncio
async def test_phase_end_waits_then_goes_on_unless_hold_stands(tmp_path: Path) -> None:
    sleeper = _Sleeper()
    control, log = _control(tmp_path, sleeper, poll_s=100.0, phase_wait_s=600.0)
    await control.phase_end("phase0")
    assert sleeper.total == 600.0
    sleeper2 = _Sleeper({8: lambda: (tmp_path / "HOLD").unlink()})
    control2 = Control(
        tmp_path, log, sleep=sleeper2, clock=_clock, poll_s=100.0, phase_wait_s=600.0
    )
    (tmp_path / "HOLD").write_text("")
    await control2.phase_end("phase1")
    assert sleeper2.calls == 8  # 6 polls of the wait, then 2 polls of the hold
    log.close()


@pytest.mark.asyncio
async def test_hold_is_read_at_the_round_end_and_stop_ends_it(tmp_path: Path) -> None:
    control, log = _control(tmp_path, _Sleeper({1: lambda: (tmp_path / "STOP").write_text("")}))
    (tmp_path / "HOLD").write_text("")
    with pytest.raises(StopRun):
        await control.round_end("phase2", 3)
    log.close()


@pytest.mark.asyncio
async def test_notes_are_delivered_once_with_their_author(tmp_path: Path) -> None:
    control, log = _control(tmp_path, _Sleeper())
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.json").write_text(json.dumps({"author": "owner", "text": "Look at speed."}))
    (notes / "b.json").write_text(json.dumps({"author": "master", "text": "A proposal."}))
    (notes / "c.json").write_text(json.dumps({"text": "no author"}))
    (notes / "d.json").write_text("not json")
    (notes / "e.json").write_text(
        json.dumps({"author": "owner", "kind": "time", "text": "more time", "time_limit_s": 900})
    )
    delivered = await control.round_end("phase2", 1)
    assert [n.note_id for n in delivered] == ["a.json", "e.json"]
    assert await control.round_end("phase2", 2) == ()  # nothing is delivered twice
    assert control.time_limit_s == 900
    log.close()
    by_id = {e.note_id: e for e in read_events(tmp_path) if e.kind == "note"}
    assert by_id["a.json"].author == "owner" and by_id["a.json"].delivered
    assert by_id["b.json"].author == "master" and not by_id["b.json"].delivered
    assert by_id["c.json"].reason == "no author"
    assert by_id["d.json"].reason == "unreadable"
    # a new process reads the delivered notes back from the log and does not deliver them again
    again = EventLog.open(tmp_path, _clock)
    second = Control(tmp_path, again, sleep=_Sleeper(), clock=_clock)
    assert [n.note_id for n in second.delivered] == ["a.json", "e.json"]
    assert await second.round_end("phase2", 3) == ()
    assert second.time_limit_s == 900
    again.close()


# --------------------------------------------------------------------------- files
def test_file_box_keeps_a_model_inside_its_folder(tmp_path: Path) -> None:
    (tmp_path / "events.jsonl").write_text("secret")
    box = FileBox(tmp_path / "models" / "glimmer")
    other = FileBox(tmp_path / "models" / "qwen4")
    other.write("idea.txt", "the other model's idea")
    assert box.write("notes/a.txt", "hello") == 5
    assert box.read("notes/a.txt") == "hello"
    for bad in (
        "../../events.jsonl",
        "../qwen4/idea.txt",
        "/etc/hostname",
        "notes/../../../events.jsonl",
        "",
        "a\x00b",
        "~/x",
    ):
        with pytest.raises(FileRefused):
            box.read(bad)
        with pytest.raises(FileRefused):
            box.write(bad, "x")


def test_file_box_refuses_links_and_big_files(tmp_path: Path) -> None:
    box = FileBox(tmp_path / "models" / "glimmer")
    (tmp_path / "outside.txt").write_text("outside")
    os.symlink(tmp_path / "outside.txt", box.root / "link.txt")
    os.symlink(tmp_path, box.root / "dirlink")
    with pytest.raises(FileRefused):
        box.read("link.txt")
    with pytest.raises(FileRefused):
        box.write("dirlink/new.txt", "x")
    with pytest.raises(FileRefused):
        box.write("big.txt", "x" * (MAX_FILE_CHARS + 1))
    with pytest.raises(FileRefused):
        box.read("missing.txt")


# --------------------------------------------------------------------------- score
def test_pattern_score_has_a_self_check_on_good_and_bad_samples() -> None:
    good = Pattern(id="cap", any_of=(r"\b42\b",), good=("It is 42 units.",), bad=("It is 43.",))
    assert self_check([good]) == []
    too_loose = Pattern(id="cap", any_of=(r"\d+",), good=("It is 42.",), bad=("It is 43.",))
    assert any("a bad sample passes" in p for p in self_check([too_loose]))
    too_strict = Pattern(id="cap", any_of=(r"\b41\b",), good=("It is 42.",), bad=())
    assert any("a good sample is refused" in p for p in self_check([too_strict]))
    assert any("no good sample" in p for p in self_check([Pattern(id="x", any_of=("x",))]))
    assert share_of_facts("It is 42 units.", [good, Pattern(id="y", any_of=("zzz",))]) == 0.5


def test_extract_json_reads_fences_and_prose() -> None:
    assert extract_json('Here: ```json\n{"a": 1}\n``` done')[0] == {"a": 1}
    assert extract_json('prose {"a": [1, 2]} more')[0] == {"a": [1, 2]}
    value, problem = extract_json("no json here")
    assert value is None and problem


# --------------------------------------------------------------------------- reads in parts
def test_a_long_prompt_is_cut_so_no_request_adds_more_than_the_part() -> None:
    body = "\n".join(f"[{i}] " + "word " * 40 for i in range(2000))
    messages = [Message(role="system", content="marker"), Message(role="user", content=body)]
    part = 5000
    assert sum(est_tokens(m.content) for m in messages) > 4 * part
    prefixes = split_in_parts(messages, part)
    assert len(prefixes) >= 3
    sizes = [sum(est_tokens(m.content) for m in p) for p in [*prefixes, messages]]
    steps = [b - a for a, b in zip([0, *sizes], sizes, strict=False)]
    assert all(0 < step <= part for step in steps), steps
    for prefix in prefixes:
        assert body.startswith(prefix[-1].content)
        assert prefix[-1].content.endswith("\n")  # cut at a line end
    assert split_in_parts(messages[:1] + [Message(role="user", content="short")], part) == []


def test_item_done_events_keep_their_payload_hash(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    log.emit(ItemDone(item_id="a", payload_hash=log.blob("{}")), durable=True)
    log.close()
    (event,) = read_events(tmp_path)
    assert isinstance(event, ItemDone) and event.item_id == "a"
