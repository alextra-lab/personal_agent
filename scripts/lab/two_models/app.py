"""Assemble and run one start of driver 1 (FRE-2040)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import structlog

from scripts.lab.core.caller import Caller, CallFailed
from scripts.lab.core.control import Control, SleepFn, StopRun
from scripts.lab.core.cooling import TEST_PURPOSE, Cooler
from scripts.lab.core.events import (
    EventLog,
    ModelCallDone,
    ReportWritten,
    RunEnded,
    RunStarted,
    read_events,
)
from scripts.lab.core.run import Run
from scripts.lab.core.wire import CallFn, Catalog
from scripts.lab.two_models.exam import run_exam
from scripts.lab.two_models.phases import Driver
from scripts.lab.two_models.report import write_report
from scripts.lab.two_models.runner import PlanRunner
from scripts.lab.two_models.scenario import LoadedScenario, load_scenario
from scripts.lab.two_models.search import SearchFn
from scripts.lab.two_models.view import PromptBook, view_parts

log = structlog.get_logger(__name__)


class ScenarioChanged(RuntimeError):
    """A second start found a scenario that differs from the first start."""


def _commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            cwd=Path(__file__).resolve().parent,
        )
        return out.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


async def execute(
    run_dir: Path,
    scenario_dir: Path,
    call_fn: CallFn,
    *,
    sleep: SleepFn,
    clock: Callable[[], datetime],
    dry: bool,
    phase_wait_s: float = 600.0,
    poll_s: float = 5.0,
    search_fn: SearchFn | None = None,
) -> str:
    """Run driver 1 from phase 0 to the report, or go on from where an earlier start stopped.

    Args:
        run_dir: The run folder, outside the repository.
        scenario_dir: The scenario folder.
        call_fn: The call function. Tests and the dry run pass a fake.
        sleep: Async sleep. A fake advances a fake clock.
        clock: Returns the current UTC time.
        dry: Whether the call function is a fake.
        phase_wait_s: How long a phase end waits for the owner.
        poll_s: Seconds between two reads of a control file.
        search_fn: Runs one paid search. The dry run passes a fake. A scenario with a
            ``search`` section needs one.

    Returns:
        ``stop`` when the owner's ``STOP`` file ended this start, else the reason that
        phase 2 ended (``final_proposal`` or ``time_limit``), or
        ``call_failed`` when a model call failed on every attempt.

    Raises:
        ScenarioChanged: A second start found another scenario than the first.
        LockBusy: Another process writes to this run.
    """
    loaded = load_scenario(scenario_dir)
    events = EventLog.open(run_dir, clock)
    try:
        earlier = [e for e in read_events(run_dir) if isinstance(e, RunStarted)]
        if earlier and earlier[0].scenario_hash != loaded.digest:
            raise ScenarioChanged("the scenario differs from the one of the first start")
        events.emit(
            RunStarted(
                scenario=loaded.scenario.name,
                scenario_hash=loaded.digest,
                commit=_commit(),
                dry=dry,
                resumed=bool(earlier),
            ),
            durable=True,
        )
        control = Control(
            run_dir, events, sleep=sleep, clock=clock, poll_s=poll_s, phase_wait_s=phase_wait_s
        )
        catalog = Catalog()
        cooler = Cooler(loaded.scenario.cooling, control, events)
        cooler.seed(
            (e.model, e.tokens_in, e.tok_per_s)
            for e in read_events(run_dir)
            if isinstance(e, ModelCallDone) and not e.purpose.startswith(TEST_PURPOSE)
        )
        caller = Caller(
            events,
            control,
            catalog,
            call_fn,
            sleep,
            part_tokens=loaded.scenario.part_tokens,
            cooler=cooler,
        )
        run = Run.assemble(run_dir, events, control, caller, clock)
        return await _drive(run, loaded, catalog, search_fn)
    finally:
        events.close()


async def _drive(
    run: Run, loaded: LoadedScenario, catalog: Catalog, search_fn: SearchFn | None
) -> str:
    parts = view_parts(loaded, catalog)
    runner = PlanRunner(run.caller, catalog, PromptBook(parts), run.events, loaded.scenario.speeds)
    driver = Driver(run, loaded, catalog, parts, runner, search_fn)
    try:
        reason = await driver.phases()
        verdicts = await run_exam(driver)
        path = write_report(driver, verdicts)
        run.events.emit(ReportWritten(path=path.name), durable=True)
        return reason
    except StopRun:
        run.events.emit(RunEnded(reason="stop"), durable=True)
        log.info("lab_run_stopped_by_owner")
        return "stop"
    except CallFailed as exc:
        run.events.emit(RunEnded(reason="call_failed"), durable=True)
        log.error("lab_run_ended_by_failed_call", error=str(exc)[:200])
        return "call_failed"
