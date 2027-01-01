"""Cooling rests: the Mac does not stay at full load for hours (FRE-2040).

* A regular rest: after ``cool_work_min`` minutes of model work, rest ``cool_rest_min`` minutes.
* An extra rest: when a call is more than ``slow_ratio`` slower than the usual speed of that
  model for a similar input size (a running median for each model and size band), rest
  ``slow_rest_min`` minutes. One short test call goes before the next real call. The test call
  is recorded and it is not scored.
* After ``notice_after`` extra rests in a row, an event tells the owner (the watch page shows
  it), and the rests are doubled until a call is at its usual speed again. A run never stops
  for heat.

Each rest is an event with its reason. A rest does not count against the time limit, and the
control files are honoured during it. The numbers come from the scenario file.
"""

from __future__ import annotations

import asyncio
import statistics
from collections import defaultdict, deque
from collections.abc import Iterable

import structlog
from pydantic import BaseModel, ConfigDict, Field

from scripts.lab.core.control import Control
from scripts.lab.core.events import CoolingNotice, EventLog, Rested
from scripts.lab.core.wire import CallResult, ModelName

log = structlog.get_logger(__name__)

TEST_PROMPT = "Reply with the one word: ready."
TEST_PURPOSE = "cooling_test"
TEST_MAX_TOKENS = 16
SIZE_BANDS = (2_000, 8_000, 20_000, 40_000)
MIN_SAMPLES = 5
WINDOW = 21
MIN_TOKENS_OUT = 20


class CoolingConfig(BaseModel):
    """The numbers of the cooling rests. The scenario file may set each one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cool_work_min: float = Field(default=20.0, gt=0)
    cool_rest_min: float = Field(default=3.0, ge=0)
    slow_ratio: float = Field(default=0.30, gt=0, lt=1)
    slow_rest_min: float = Field(default=5.0, ge=0)
    notice_after: int = Field(default=3, ge=1)


def band_of(tokens_in: int) -> int:
    """Return the size band of an input: 0 for the smallest."""
    return sum(tokens_in > edge for edge in SIZE_BANDS)


class Cooler:
    """Decides the rests of a run, and performs them.

    Args:
        config: The numbers.
        control: The control files. A rest is a control wait, so ``STOP`` ends it.
        events: The event log.
    """

    def __init__(self, config: CoolingConfig, control: Control, events: EventLog) -> None:
        """Start with no samples and no work."""
        self._config = config
        self._control = control
        self._events = events
        self._samples: dict[tuple[str, int], deque[float]] = defaultdict(
            lambda: deque(maxlen=WINDOW)
        )
        self._work_s = 0.0
        self._streak = 0
        self._rests = 0
        self._lock = asyncio.Lock()
        self._test_due: ModelName | None = None

    def seed(self, samples: Iterable[tuple[str, int, float]]) -> None:
        """Load earlier calls of the run as (model, tokens in, speed), oldest first."""
        for model, tokens_in, speed in samples:
            if speed > 0:
                self._samples[(model, band_of(tokens_in))].append(speed)

    def take_test(self) -> ModelName | None:
        """Return the model that needs a test call before the next real call, once."""
        due, self._test_due = self._test_due, None
        return due

    def usual_speed(self, model: str, tokens_in: int) -> float | None:
        """Return the running median speed for a model and size, or ``None`` with few samples."""
        samples = self._samples[(model, band_of(tokens_in))]
        return statistics.median(samples) if len(samples) >= MIN_SAMPLES else None

    async def after_call(self, model: ModelName, result: CallResult) -> None:
        """Record a finished real call, and rest when the rules say so.

        Args:
            model: The model that answered.
            result: The final result. ``seconds`` is the whole time of the call.

        Raises:
            StopRun: ``STOP`` appeared during a rest.
        """
        rests_before = self._rests
        speed = result.tok_per_s if result.tokens_out >= MIN_TOKENS_OUT else 0.0
        usual = self.usual_speed(model, result.tokens_in) if speed else None
        slow = usual is not None and speed < usual * (1 - self._config.slow_ratio)
        if speed:
            self._samples[(model, band_of(result.tokens_in))].append(speed)
        self._work_s += result.seconds
        if not slow and speed:
            self._streak = 0
        regular = self._work_s >= self._config.cool_work_min * 60
        if not (slow or regular):
            return
        async with self._lock:
            if self._rests != rests_before:
                return  # another call rested while this one ended
            await self._rest(model, slow=slow, speed=speed or None, usual=usual)

    async def _rest(
        self, model: ModelName, *, slow: bool, speed: float | None, usual: float | None
    ) -> None:
        factor = 2 if self._streak >= self._config.notice_after else 1
        minutes = self._config.slow_rest_min if slow else self._config.cool_rest_min
        seconds = minutes * 60 * factor
        self._events.emit(
            Rested(
                why="slow_call" if slow else "regular",
                model=model,
                seconds=seconds,
                factor=factor,
                speed=speed,
                usual=usual,
            ),
            durable=True,
        )
        log.info("lab_cooling_rest", model=model, slow=slow, seconds=seconds)
        self._rests += 1
        self._work_s = 0.0
        if slow:
            self._streak += 1
            self._test_due = model
            if self._streak == self._config.notice_after:
                self._events.emit(
                    CoolingNotice(extra_rests_in_a_row=self._streak, model=model), durable=True
                )
        await self._control.rest(seconds, f"cooling/{model}")
