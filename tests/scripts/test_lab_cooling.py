"""Tests for the cooling rests and for the per-call options of the caller (FRE-2040)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError
from scripts.lab.core.caller import Caller, CallFailed
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.cooling import TEST_PURPOSE, Cooler, CoolingConfig
from scripts.lab.core.events import (
    ControlSignal,
    CoolingNotice,
    EventLog,
    ModelCallDone,
    Rested,
    Waited,
    read_blob,
    read_events,
)
from scripts.lab.core.run import Run
from scripts.lab.core.wire import CallResult, Catalog, Message, WireCall, parse_stream
from scripts.lab.two_models.fake import write_dry_scenario
from scripts.lab.two_models.scenario import Scenario, load_scenario

MESSAGES = [Message(role="system", content="system text"), Message(role="user", content="hello")]


class Clock:
    """A fake clock that moves when the code sleeps or a fake call takes time."""

    def __init__(self) -> None:
        self.now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
        self.slept = 0.0
        self.sleeps = 0
        self.on_sleep: list[object] = []

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.slept += seconds
        self.sleeps += 1
        for hook in list(self.on_sleep):
            hook(self)  # type: ignore[operator]


class Fn:
    """A call function with a scripted speed for each real call."""

    def __init__(self, clock: Clock, speeds: list[float] | None = None) -> None:
        self.clock = clock
        self.speeds = speeds or []
        self.calls: list[WireCall] = []

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls.append(call)
        if call.purpose.startswith(TEST_PURPOSE):
            seconds = 1.0
            result = CallResult(text="ready", tokens_in=20, tokens_out=2, seconds=seconds)
        else:
            speed = self.speeds.pop(0) if self.speeds else 100.0
            seconds = 1 + 100 / speed  # the first token at 1 s, then 100 tokens
            result = CallResult(
                text="ok", tokens_in=1000, tokens_out=100, seconds=seconds, ttft=1.0
            )
        self.clock.now += timedelta(seconds=seconds)
        return result


def _setup(
    tmp_path: Path, config: CoolingConfig, speeds: list[float] | None = None, seed: int = 0
) -> tuple[Caller, Cooler, Fn, Clock, EventLog, Control]:
    clock = Clock()
    log = EventLog.open(tmp_path, clock)
    control = Control(tmp_path, log, sleep=clock.sleep, clock=clock, poll_s=10.0)
    cooler = Cooler(config, control, log)
    cooler.seed([("qwen4", 1000, 100.0)] * seed)
    fn = Fn(clock, speeds)
    caller = Caller(log, control, Catalog(), fn, clock.sleep, cooler=cooler)
    return caller, cooler, fn, clock, log, control


async def _call(caller: Caller, purpose: str = "t") -> CallResult:
    return await caller.call(
        purpose=purpose,
        prompt_name="n",
        model="qwen4",
        setting="off",
        messages=MESSAGES,
        max_tokens=100,
    )


def _events(tmp_path: Path, log: EventLog, kind: type) -> list:  # type: ignore[type-arg]
    log.close()
    return [e for e in read_events(tmp_path) if isinstance(e, kind)]


# --------------------------------------------------------------------------- the rests
@pytest.mark.asyncio
async def test_a_regular_rest_follows_the_work_time(tmp_path: Path) -> None:
    config = CoolingConfig(cool_work_min=1, cool_rest_min=0.5)
    caller, _cooler, fn, clock, log, _ = _setup(tmp_path, config, [2.5] * 3)  # 41 s a call
    await _call(caller)
    assert clock.slept == 0  # 41 s of work, below the 60 s of the config
    await _call(caller)
    assert clock.slept == 30  # 82 s of work: rest 30 s
    await _call(caller)
    assert clock.slept == 30  # the work counter started again
    rests = _events(tmp_path, log, Rested)
    assert [(r.why, r.seconds, r.factor) for r in rests] == [("regular", 30.0, 1)]
    assert len(fn.calls) == 3


@pytest.mark.asyncio
async def test_a_slow_call_gives_an_extra_rest_and_a_test_call_before_the_next_call(
    tmp_path: Path,
) -> None:
    config = CoolingConfig(slow_rest_min=5)
    caller, cooler, fn, clock, log, _ = _setup(tmp_path, config, [75.0, 50.0, 100.0], seed=5)
    await _call(caller, "above_the_line")  # 25 percent below the usual 100: not slow
    assert clock.slept == 0
    await _call(caller, "slow_one")  # 50 percent below
    assert clock.slept == 300
    assert [c.purpose for c in fn.calls] == ["above_the_line", "slow_one"]
    await _call(caller, "next_real_call")
    assert [c.purpose for c in fn.calls] == [
        "above_the_line",
        "slow_one",
        f"{TEST_PURPOSE}:qwen4",
        "next_real_call",
    ]
    test = fn.calls[2]
    assert test.body["max_tokens"] == 16
    assert cooler.take_test() is None  # one test call for one extra rest
    rests = _events(tmp_path, log, Rested)
    assert len(rests) == 1
    assert (rests[0].why, rests[0].seconds, rests[0].speed, rests[0].usual) == (
        "slow_call",
        300.0,
        50.0,
        100.0,
    )
    calls = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert [c.purpose for c in calls][2] == f"{TEST_PURPOSE}:qwen4"  # the test call is recorded


@pytest.mark.asyncio
async def test_three_extra_rests_in_a_row_tell_the_owner_and_double_the_next_rest(
    tmp_path: Path,
) -> None:
    config = CoolingConfig(slow_rest_min=1, notice_after=3)
    caller, _cooler, _fn, _clock, log, _ = _setup(
        tmp_path, config, [50.0] * 4 + [100.0, 50.0], seed=5
    )
    for _ in range(4):
        await _call(caller)
    await _call(caller)  # a call at the usual speed ends the row
    await _call(caller)  # slow again
    events = _events(tmp_path, log, (Rested, CoolingNotice))  # type: ignore[arg-type]
    shown = [(type(e).__name__, getattr(e, "seconds", None)) for e in events]
    assert shown == [
        ("Rested", 60.0),
        ("Rested", 60.0),
        ("Rested", 60.0),
        ("CoolingNotice", None),
        ("Rested", 120.0),  # doubled after the notice
        ("Rested", 60.0),  # back to the usual length after a normal call
    ]
    notice = next(e for e in events if isinstance(e, CoolingNotice))
    assert notice.extra_rests_in_a_row == 3


@pytest.mark.asyncio
async def test_rest_time_does_not_count_against_the_time_limit(tmp_path: Path) -> None:
    config = CoolingConfig(cool_work_min=1, cool_rest_min=5)
    caller, _cooler, _fn, clock, log, control = _setup(tmp_path, config, [2.5] * 2)  # 41 s a call
    run = Run.assemble(tmp_path, log, control, caller, clock)
    await _call(caller)
    await _call(caller)  # 82 s of work, then a rest of 300 s
    assert clock.slept == 300
    assert run.elapsed_s() == pytest.approx(82.0)
    waited = [e for e in read_events(tmp_path) if isinstance(e, Waited)]
    assert [(w.why, w.seconds) for w in waited] == [("cooling", 300.0)]
    log.close()


@pytest.mark.asyncio
async def test_stop_ends_a_rest_and_pause_holds_the_call_after_it(tmp_path: Path) -> None:
    config = CoolingConfig(cool_work_min=1, cool_rest_min=2)
    caller, _cooler, fn, clock, log, _ = _setup(tmp_path, config, [2.5] * 3)
    await _call(caller)

    def pause_in_the_rest(c: Clock) -> None:
        if c.sleeps == 2:
            (tmp_path / "PAUSE").write_text("")
        if c.sleeps == 20:
            (tmp_path / "PAUSE").unlink()

    clock.on_sleep.append(pause_in_the_rest)
    await _call(caller)  # the rest: 12 sleeps of 10 s
    await _call(caller)  # the gate holds this call while PAUSE stands
    assert len(fn.calls) == 3
    assert clock.sleeps >= 20
    signals = [(e.signal, e.state) for e in read_events(tmp_path) if isinstance(e, ControlSignal)]
    assert signals == [("PAUSE", "seen"), ("PAUSE", "released")]
    log.close()


@pytest.mark.asyncio
async def test_stop_during_a_rest_raises_stop_run(tmp_path: Path) -> None:
    config = CoolingConfig(cool_work_min=1, cool_rest_min=2)
    caller, _cooler, _fn, clock, log, _ = _setup(tmp_path, config, [2.5] * 2)
    await _call(caller)
    clock.on_sleep.append(lambda c: (tmp_path / "STOP").write_text("") if c.sleeps == 3 else None)
    with pytest.raises(StopRun):
        await _call(caller)
    waited = _events(tmp_path, log, Waited)
    assert [w.why for w in waited] == ["cooling"]
    assert waited[0].seconds == 30.0  # the rest ended after three polls


@pytest.mark.asyncio
async def test_the_test_call_goes_through_the_gate(tmp_path: Path) -> None:
    config = CoolingConfig(slow_rest_min=1)
    caller, _cooler, fn, clock, log, _ = _setup(tmp_path, config, [50.0], seed=5)
    await _call(caller)
    (tmp_path / "STOP").write_text("")
    # the next call starts with the test call, and the gate stops that call too
    with pytest.raises(StopRun):
        await _call(caller)
    log.close()
    assert [c.purpose for c in fn.calls] == ["t"]


def test_the_numbers_come_from_the_scenario_with_defaults(tmp_path: Path) -> None:
    write_dry_scenario(tmp_path / "s")
    default = load_scenario(tmp_path / "s").scenario.cooling
    assert default == CoolingConfig()
    assert (default.cool_work_min, default.cool_rest_min) == (20, 3)
    assert (default.slow_ratio, default.slow_rest_min, default.notice_after) == (0.30, 5, 3)
    data = json.loads((tmp_path / "s" / "scenario.json").read_text())
    data["cooling"] = {"cool_work_min": 10, "slow_ratio": 0.5}
    (tmp_path / "s" / "scenario.json").write_text(json.dumps(data))
    changed = load_scenario(tmp_path / "s").scenario.cooling
    assert (changed.cool_work_min, changed.slow_ratio, changed.cool_rest_min) == (10, 0.5, 3)
    data["cooling"] = {"heat_limit": 80}
    with pytest.raises(ValidationError):
        Scenario.model_validate(data)


# --------------------------------------------------------------------------- per-call options
def _caller(tmp_path: Path, fn: Fn, clock: Clock) -> tuple[Caller, EventLog]:
    log = EventLog.open(tmp_path, clock)
    control = Control(tmp_path, log, sleep=clock.sleep, clock=clock)
    return Caller(log, control, Catalog(), fn, clock.sleep), log


async def _plain(caller: Caller, **kw: object) -> CallResult:
    return await caller.call(
        purpose="t",
        prompt_name="n",
        model="glimmer",
        setting="low",
        messages=MESSAGES,
        max_tokens=50,
        **kw,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_marker_none_sends_the_messages_byte_equal(tmp_path: Path) -> None:
    clock = Clock()
    fn = Fn(clock)
    caller, log = _caller(tmp_path, fn, clock)
    await _plain(caller, marker="none")
    await _plain(caller)
    log.close()
    sent = fn.calls[0].body["messages"]
    assert json.dumps(sent) == json.dumps([m.to_wire() for m in MESSAGES])
    assert "run marker" not in json.dumps(fn.calls[0].body)
    assert "run marker" in json.dumps(fn.calls[1].body)  # the default is a new marker
    done = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert done[0].nonce == "" and done[1].nonce != ""


@pytest.mark.asyncio
async def test_a_given_marker_is_reused_exactly(tmp_path: Path) -> None:
    clock = Clock()
    fn = Fn(clock)
    caller, log = _caller(tmp_path, fn, clock)
    await _plain(caller, marker="shared-1")
    await _plain(caller, marker="shared-1")
    await _plain(caller)
    log.close()
    firsts = [json.dumps(c.body["messages"][0]) for c in fn.calls]  # type: ignore[index]
    assert firsts[0] == firsts[1] != firsts[2]
    assert "[run marker shared-1]" in firsts[0]
    done = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert [d.nonce for d in done[:2]] == ["shared-1", "shared-1"]


class _Failing:
    def __init__(self, fail: int) -> None:
        self.fail = fail
        self.calls = 0

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls += 1
        if self.calls <= self.fail:
            raise RuntimeError("boom")
        return CallResult(text="ok", tokens_in=5, tokens_out=2, seconds=1.0)


@pytest.mark.asyncio
async def test_retries_are_a_choice_and_a_retried_call_is_flagged(tmp_path: Path) -> None:
    clock = Clock()
    log = EventLog.open(tmp_path, clock)
    control = Control(tmp_path, log, sleep=clock.sleep, clock=clock)
    zero = _Failing(1)
    with pytest.raises(CallFailed):
        await Caller(log, control, Catalog(), zero, clock.sleep).call(
            purpose="t",
            prompt_name="n",
            model="glimmer",
            setting="low",
            messages=MESSAGES,
            max_tokens=5,
            retries=0,
        )
    assert zero.calls == 1  # retries 0 makes one attempt
    twice = _Failing(1)
    await Caller(log, control, Catalog(), twice, clock.sleep).call(
        purpose="t",
        prompt_name="n",
        model="glimmer",
        setting="low",
        messages=MESSAGES,
        max_tokens=5,
    )
    clean = _Failing(0)
    await Caller(log, control, Catalog(), clean, clock.sleep).call(
        purpose="t",
        prompt_name="n",
        model="glimmer",
        setting="low",
        messages=MESSAGES,
        max_tokens=5,
    )
    log.close()
    done = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert [d.retried for d in done] == [1, 0]


@pytest.mark.asyncio
async def test_a_temperature_override_reaches_the_body_and_the_event(tmp_path: Path) -> None:
    clock = Clock()
    fn = Fn(clock)
    caller, log = _caller(tmp_path, fn, clock)
    await _plain(caller, temperature=0.0)
    await _plain(caller)
    log.close()
    assert fn.calls[0].body["temperature"] == 0.0
    mode_temperature = Catalog().mode("glimmer", "low").temperature
    assert fn.calls[1].body.get("temperature") == mode_temperature
    done = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert [d.temperature for d in done] == [0.0, None]


class _Usage:
    def __init__(self, usage: dict[str, JsonValue]) -> None:
        self.usage = usage

    async def __call__(self, call: WireCall) -> CallResult:
        return CallResult(text="ok", tokens_in=5, tokens_out=2, seconds=1.0, usage=self.usage)


@pytest.mark.asyncio
async def test_the_raw_usage_is_recorded_inline_or_as_a_blob_when_large(tmp_path: Path) -> None:
    clock = Clock()
    log = EventLog.open(tmp_path, clock)
    control = Control(tmp_path, log, sleep=clock.sleep, clock=clock)
    small: dict[str, JsonValue] = {
        "prompt_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 3},
    }
    big: dict[str, JsonValue] = {"prompt_tokens": 5, "detail": "x" * 5_000}
    for usage in (small, big):
        await Caller(log, control, Catalog(), _Usage(usage), clock.sleep).call(
            purpose="t",
            prompt_name="n",
            model="glimmer",
            setting="low",
            messages=MESSAGES,
            max_tokens=5,
        )
    log.close()
    first, second = (e for e in read_events(tmp_path) if isinstance(e, ModelCallDone))
    assert first.usage == small and first.usage_hash is None
    assert second.usage is None and second.usage_hash is not None
    assert json.loads(read_blob(tmp_path, second.usage_hash)) == big


def test_parse_stream_keeps_the_raw_usage_object() -> None:
    lines = [
        'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}], '
        '"usage": {"prompt_tokens": 50, "completion_tokens": 2, "total_tokens": 52, "extra": {"a": 1}}}',
    ]
    result = parse_stream(lines, seconds=1.0, ttfb=0.5)
    assert result.usage == {
        "prompt_tokens": 50,
        "completion_tokens": 2,
        "total_tokens": 52,
        "extra": {"a": 1},
    }
