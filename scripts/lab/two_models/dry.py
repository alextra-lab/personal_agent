"""The scripted dry run of driver 1 (FRE-2040).

It runs every phase from phase 0 to the report with the fake call function, and it acts on the
control files at scripted points, so that the events show: PAUSE, STOP, HOLD, a delivered note
with its author, a note that is not delivered, a refused plan above the limits, a refused file
path, and a second start that goes on from the finished items.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

from scripts.lab.core.events import (
    ControlSignal,
    FileOp,
    ModelCallDone,
    Note,
    PlanChecked,
    RunEnded,
    RunStarted,
    SearchIntent,
    SearchPaid,
    SearchRefused,
    SpendNotice,
    read_events,
)
from scripts.lab.two_models.app import execute
from scripts.lab.two_models.fake import (
    FakeCalls,
    FakeClock,
    FakeCopyStep,
    FakeSearch,
    dry_tasks,
    write_dry_scenario,
)

PHASE_WAIT_S = 30.0
POLL_S = 10.0


def _note(folder: Path, name: str, body: dict[str, object]) -> None:
    (folder / "notes").mkdir(exist_ok=True)
    (folder / "notes" / name).write_text(json.dumps(body))


def _release_after(clock: FakeClock, flag: Path, sleeps: int) -> None:
    """Remove a control file after a number of sleeps while it stands."""
    seen = {"n": 0}

    def hook(_total: float) -> None:
        if flag.exists():
            seen["n"] += 1
            if seen["n"] >= sleeps:
                flag.unlink()

    clock.on_sleep.append(hook)


def script(run_dir: Path, *, search: bool = False) -> tuple[FakeCalls, FakeClock]:
    """Build the fake call function with the scripted control actions.

    Args:
        run_dir: The run folder. The scenario is written to ``run_dir/scenario``.
        search: Whether the scenario has a ``search`` section. Then the models ask for
            searches, a fake copy step keeps the copy file fresh, and ``fake.search`` is the
            fake search function to pass to ``execute``.

    Returns:
        The fake call function and its clock. Use the same objects for every start of a run.
    """
    write_dry_scenario(run_dir / "scenario", run_dir / "lab-spend" if search else None)
    clock = FakeClock()
    tasks, answers = dry_tasks()
    practice = tuple(t.id for t in tasks if t.set == "practice")
    fake = FakeCalls(clock=clock, practice_ids=practice, answers=answers)
    if search:
        fake.search_asks = True
        fake.search = FakeSearch()
        fake.copy_step = FakeCopyStep(run_dir / "lab-spend" / "copy.seq", clock)

    def notes() -> None:
        _note(
            run_dir, "001.json", {"author": "owner", "kind": "focus", "text": "Look at the time."}
        )
        _note(run_dir, "002.json", {"author": "master", "kind": "note", "text": "A proposal."})
        _note(run_dir, "003.json", {"kind": "note", "text": "No author."})

    fake.actions[("p0_ask", 2)] = notes

    def touch(name: str) -> Callable[[], None]:
        def action() -> None:
            (run_dir / name).write_text("")

        return action

    fake.actions[("p0_ask", 3)] = touch("PAUSE")
    fake.actions[("p0_handoff", 2)] = touch("HOLD")
    fake.actions[("p2_propose", 2)] = touch("STOP")
    _release_after(clock, run_dir / "PAUSE", 3)
    _release_after(clock, run_dir / "HOLD", 5)
    return fake, clock


async def run_scripted_dry(run_dir: Path) -> dict[str, object]:
    """Run the dry run: a first start that the owner stops, then a second start.

    Args:
        run_dir: The run folder. It must be new or hold an earlier dry run.

    Returns:
        A summary of the events that the run wrote.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    fake, clock = script(run_dir, search=True)

    def start() -> Awaitable[str]:
        return execute(
            run_dir,
            run_dir / "scenario",
            fake,
            sleep=clock.sleep,
            clock=clock,
            dry=True,
            phase_wait_s=PHASE_WAIT_S,
            poll_s=POLL_S,
            search_fn=fake.search,
        )

    first = await start()
    (run_dir / "STOP").unlink()
    _note(run_dir, "004.json", {"author": "owner", "kind": "note", "text": "Go on."})
    second = await start()
    return summarize(run_dir) | {"first_start": first, "second_start": second}


def summarize(run_dir: Path) -> dict[str, object]:
    """Summarize the events that a dry run must show."""
    events = read_events(run_dir)
    return {
        "events": len(events),
        "control": sorted(
            {f"{e.signal} {e.state}" for e in events if isinstance(e, ControlSignal)}
        ),
        "notes": [
            f"{e.author or '-'}:{'delivered' if e.delivered else e.reason}"
            for e in events
            if isinstance(e, Note)
        ],
        "refused_plans": sum(isinstance(e, PlanChecked) and not e.ok for e in events),
        "refused_files": [e.reason for e in events if isinstance(e, FileOp) and not e.ok],
        "starts": [e.resumed for e in events if isinstance(e, RunStarted)],
        "run_ended": [e.reason for e in events if isinstance(e, RunEnded)],
        "searches": {
            "intents": sum(isinstance(e, SearchIntent) for e in events),
            "paid": [
                (e.phase, e.provider, e.cost_usd) for e in events if isinstance(e, SearchPaid)
            ],
            "refused": [(e.phase, e.reason) for e in events if isinstance(e, SearchRefused)],
            "notices": sum(isinstance(e, SpendNotice) for e in events),
        },
        "model_calls": sum(isinstance(e, ModelCallDone) for e in events),
        "report": (run_dir / "REPORT.md").exists(),
    }
