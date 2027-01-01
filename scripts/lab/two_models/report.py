"""The report of a run of driver 1 (FRE-2040).

``REPORT.md`` in the run folder lists what happened, from the event log and the state of the
driver: the control signals, the notes with their authors (so that "the models found it" stays
true where it is claimed), the probes, the found profiles, all ideas, the table of rounds, the
refused plans, the refused file operations, the exam and the proposals.
"""

from __future__ import annotations

from pathlib import Path

from scripts.lab.core.events import (
    ControlSignal,
    FileOp,
    Note,
    PlanChecked,
    RunEnded,
    RunStarted,
    read_blob,
    read_events,
)
from scripts.lab.two_models.phases import Driver
from scripts.lab.two_models.records import ExamVerdict, TextPayload, plan_json, table_text
from scripts.lab.two_models.scoring import Aggregate


def _agg(a: Aggregate) -> str:
    return f"facts {a.facts_right:.2f}, quotes {a.changed_quotes}, values {a.invented_values}, time {a.calc_seconds:.0f} s"


def write_report(driver: Driver, verdicts: dict[str, ExamVerdict | None]) -> Path:
    """Write ``REPORT.md`` and return its path.

    Args:
        driver: The driver after the exam.
        verdicts: The verdicts of the exam.

    Returns:
        The path of the report.
    """
    run_dir = driver.run.dir
    events = read_events(run_dir)
    state = driver.state
    lines: list[str] = [f"# Report of run {driver.run.events.run_id}", ""]
    starts = [e for e in events if isinstance(e, RunStarted)]
    lines.append(
        f"Scenario `{driver.loaded.scenario.name}`, commit `{starts[0].commit if starts else '?'}`. "
        f"Starts: {len(starts)} ({sum(e.resumed for e in starts)} resumed). Dry run: "
        f"{starts[0].dry if starts else '?'}. End of phase 2: {state.end_reason}."
    )
    ends = [e.reason for e in events if isinstance(e, RunEnded)]
    lines += [f"Run end events: {', '.join(ends) or 'none'}.", "", "## Control signals"]
    lines += [
        f"- {e.ts:%H:%M:%S} {e.signal} {e.state} at `{e.where}`"
        for e in events
        if isinstance(e, ControlSignal)
    ]
    lines += ["", "## Notes (author, and whether it reached the models)"]
    for e in events:
        if isinstance(e, Note):
            text = read_blob(run_dir, e.text_hash)[:200].replace("\n", " ")
            lines.append(
                f"- `{e.note_id}` by **{e.author or '?'}**, {e.note_kind}, "
                f"{'delivered' if e.delivered else 'NOT delivered (' + e.reason + ')'}, "
                f"{e.phase}: {text}"
            )
    lines += ["", "## Phase 0: probes"]
    for p in state.probes:
        checked = "unverified" if not p.verified else f"passed={p.passed}"
        lines.append(
            f"- {p.probe_id} {p.asker}->{p.target} [{p.setting}] {p.area}: {checked}, "
            f"{p.tokens_in} in, {p.tokens_out} out, {p.seconds:.1f} s, {p.tok_per_s} tok/s"
        )
    lines += ["", "### Found profiles"]
    lines += [f"**{m}**: {t[:1500]}" for m, t in state.profiles.items()]
    lines += ["", "## Phase 1: ideas"]
    for i in state.ideas:
        plan = "plan ok" if i.plan else ("plan refused" if i.plan_problems else "card only")
        lines.append(f"- {i.id} [{i.half}{', ' + i.cue if i.cue else ''}] {i.title} ({plan})")
    lines.append(f"Ranked: {', '.join(state.ranked)}")
    lines += ["", "## Phase 2: table of rounds", "```", table_text(state.rounds, 10**6), "```"]
    lines += ["", "## Plans that the validator refused"]
    for e in events:
        if isinstance(e, PlanChecked) and not e.ok:
            lines.append(f"- {e.plan_hash} by {e.by}: {' | '.join(e.reasons)[:400]}")
    lines += ["", "## File operations that were refused"]
    lines += [
        f"- {e.model} {e.op} `{e.path}`: {e.reason}"
        for e in events
        if isinstance(e, FileOp) and not e.ok
    ]
    best = driver.best_plan()
    lines += ["", "## Best plan by the check tasks"]
    if best and best.check:
        lines += [f"{best.name}: {_agg(best.check)}", "```json", plan_json(best.plan), "```"]
    else:
        lines.append("none")
    lines += ["", "## Exam"]
    for key, verdict in verdicts.items():
        lines.append(f"- exam {key}: {verdict.model_dump() if verdict else 'no verdict'}")
    lines += ["", "## Proposals of the models"]
    for model in ("glimmer", "qwen4"):
        stored = driver.run.done.get(f"exam/proposal/{model}")
        if stored:
            proposal = TextPayload.model_validate_json(read_blob(run_dir, stored)).text
            lines.append(f"**{model}**: {proposal[:3000]}")
    lines += ["", "## Final proposals given during phase 2"]
    lines += [f"**{m}**: {t[:1500]}" for m, t in state.finals.items()]
    path = run_dir / "REPORT.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
