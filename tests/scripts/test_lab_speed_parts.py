"""The writing speed of a call read in parts, and the settable part size (FRE-2040).

No test here calls the Mac or a paid service.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts.lab.core.caller import Caller
from scripts.lab.core.control import Control
from scripts.lab.core.cooling import Cooler, CoolingConfig
from scripts.lab.core.events import EventLog, ModelCallDone, Rested, read_events
from scripts.lab.core.wire import (
    CallResult,
    Catalog,
    Message,
    PartUsage,
    WireCall,
    encode_body,
)
from scripts.lab.two_models.app import execute
from scripts.lab.two_models.dry import PHASE_WAIT_S, POLL_S, script
from scripts.lab.two_models.fake import write_dry_scenario
from scripts.lab.two_models.scenario import Scenario, load_scenario

# Three prefix requests and the last one, at a part size of 2,000 tokens.
LONG = [Message(role="user", content="\n".join("line " + "x" * 90 for _ in range(200)))]


class _Parts:
    """A fake server: a prefix request is a long read, the last request writes."""

    def __init__(self, write_s: float = 8.0, ttft: float = 2.0) -> None:
        self.calls: list[WireCall] = []
        self.write_s = write_s
        self.ttft = ttft

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls.append(call)
        if call.part < call.of_parts - 1:
            return CallResult(text="", tokens_in=2_000, tokens_out=1, seconds=60.0, ttfb=59.0)
        return CallResult(
            text="ok",
            tokens_in=7_000,
            tokens_out=192,
            seconds=self.ttft + self.write_s,
            ttfb=0.5,
            ttft=self.ttft,
        )


async def _nosleep(_s: float) -> None:
    return None


def _caller(
    tmp_path: Path, fn: _Parts, part_tokens: int = 2_000, cooler_seed: float = 0.0
) -> tuple[Caller, EventLog]:
    now = datetime(2027, 1, 1, tzinfo=UTC)
    log = EventLog.open(tmp_path, lambda: now)

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += timedelta(seconds=seconds)

    control = Control(tmp_path, log, sleep=sleep, clock=lambda: now)
    cooler = None
    if cooler_seed:
        cooler = Cooler(CoolingConfig(cool_work_min=1_000), control, log)
        cooler.seed([("qwen4", 7_000, cooler_seed)] * 5)
    caller = Caller(log, control, Catalog(), fn, _nosleep, part_tokens=part_tokens, cooler=cooler)
    return caller, log


async def _call(caller: Caller, marker: str = "m") -> CallResult:
    return await caller.call(
        purpose="t",
        prompt_name="n",
        model="qwen4",
        setting="off",
        messages=LONG,
        max_tokens=200,
        marker=marker,
    )


# --------------------------------------------------------------------------- the speed
def test_the_speed_is_the_output_over_the_last_request_after_its_first_token() -> None:
    """The read time of the parts and of the last request does not count."""
    result = CallResult(
        text="ok",
        tokens_in=7_000,
        tokens_out=192,
        seconds=110.0,  # the sum of the parts
        ttfb=0.5,
        ttft=2.0,
        parts=(
            PartUsage(tokens_in=2_000, seconds=100.0),
            PartUsage(tokens_in=7_000, seconds=10.0, ttft=2.0),
        ),
    )
    assert result.tok_per_s == 24.0


def test_a_single_request_counts_from_its_first_token() -> None:
    """The start is the first token, not the first data line."""
    result = CallResult(text="ok", tokens_in=10, tokens_out=192, seconds=10.0, ttfb=0.5, ttft=2.0)
    assert result.tok_per_s == 24.0


def test_no_first_token_time_gives_no_speed() -> None:
    """The cooling rests ignore a speed of 0."""
    result = CallResult(text="ok", tokens_in=10, tokens_out=192, seconds=10.0, ttfb=0.5)
    assert result.tok_per_s == 0.0


@pytest.mark.asyncio
async def test_a_call_read_in_parts_is_not_slow_for_its_read_time(tmp_path: Path) -> None:
    """A long read with a usual write speed gives no rest."""
    fn = _Parts()  # 192 tokens in 8 s: 24 tok/s, after 180 s of reading
    caller, log = _caller(tmp_path, fn, cooler_seed=24.0)
    result = await _call(caller)
    log.close()
    events = read_events(tmp_path)
    assert len(fn.calls) > 1
    assert result.tok_per_s == 24.0
    assert [e.tok_per_s for e in events if isinstance(e, ModelCallDone)] == [24.0]
    assert not [e for e in events if isinstance(e, Rested)]


@pytest.mark.asyncio
async def test_a_slow_last_request_of_a_call_in_parts_gives_a_rest(tmp_path: Path) -> None:
    """A hot Mac still shows in a call read in parts."""
    caller, log = _caller(tmp_path, _Parts(write_s=32.0), cooler_seed=24.0)  # 6 tok/s
    await _call(caller)
    log.close()
    (rest,) = [e for e in read_events(tmp_path) if isinstance(e, Rested)]
    assert (rest.why, rest.speed, rest.usual) == ("slow_call", 6.0, 24.0)


# --------------------------------------------------------------------------- the part size
def _scenario_with(folder: Path, **fields: object) -> None:
    path = folder / "scenario.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | fields))


def test_the_part_size_is_a_scenario_field_with_a_lower_bound(tmp_path: Path) -> None:
    """The default is 40,000 and the least is 2,000."""
    write_dry_scenario(tmp_path)
    assert load_scenario(tmp_path).scenario.part_tokens == 40_000
    data = json.loads((tmp_path / "scenario.json").read_text())
    assert Scenario.model_validate_json(json.dumps(data | {"part_tokens": 2_000}))
    with pytest.raises(ValidationError):
        Scenario.model_validate_json(json.dumps(data | {"part_tokens": 1_999}))


@pytest.mark.asyncio
async def test_the_driver_and_the_exam_read_in_parts_of_the_scenario_size(
    tmp_path: Path,
) -> None:
    """The size of the scenario reaches the prompts of the phases and of the exam."""
    run_dir = tmp_path / "run"
    fake, clock = script(run_dir)
    goals = "\n".join("A goal line " + "y" * 80 for _ in range(100))  # about 3,000 tokens
    _scenario_with(run_dir / "scenario", part_tokens=2_000, goals_text=goals)
    split: set[str] = set()

    async def record(call: WireCall) -> CallResult:
        if call.of_parts > 1:
            split.add(call.purpose.split(":")[0])
        return await fake(call)

    async def start() -> str:
        return await execute(
            run_dir,
            run_dir / "scenario",
            record,
            sleep=clock.sleep,
            clock=clock,
            dry=True,
            phase_wait_s=PHASE_WAIT_S,
            poll_s=POLL_S,
        )

    assert await start() == "stop"
    (run_dir / "STOP").unlink()
    assert await start() == "final_proposal"
    assert {"p1_rank", "p2_critic", "exam_proposal"} <= split


@pytest.mark.asyncio
async def test_the_part_size_does_not_change_the_final_request(tmp_path: Path) -> None:
    """The last request has the same bytes with and without parts."""
    small, large = _Parts(), _Parts()
    for name, fn, size in (("small", small, 2_000), ("large", large, 40_000)):
        caller, log = _caller(tmp_path / name, fn, part_tokens=size)
        await _call(caller)
        log.close()
    assert len(small.calls) > 1 and len(large.calls) == 1
    assert encode_body(small.calls[-1].body) == encode_body(large.calls[-1].body)
