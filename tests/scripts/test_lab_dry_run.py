"""The dry run of driver 1, from phase 0 to the report, with an injected call function (FRE-2040).

No test here calls the Mac or a paid service. The fake call function answers by the purpose
tag of each request, and it acts on the control files at scripted points.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.lab.core.events import (
    ControlSignal,
    FileOp,
    ItemDone,
    ModelCallDone,
    Note,
    PhaseEnded,
    PhaseStarted,
    PlanChecked,
    Probe,
    ReportWritten,
    Rested,
    RunEnded,
    RunStarted,
    Waited,
    read_blob,
    read_events,
)
from scripts.lab.two_models.app import ScenarioChanged, execute
from scripts.lab.two_models.dry import PHASE_WAIT_S, POLL_S, run_scripted_dry, script
from scripts.lab.two_models.fake import dry_tasks
from scripts.lab.two_models.view import PROMPT_NAMES


@pytest.fixture(scope="module")
def dry(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, object]]:
    import asyncio

    run_dir = tmp_path_factory.mktemp("dry") / "run"
    summary = asyncio.run(run_scripted_dry(run_dir))
    return run_dir, summary


def test_the_run_goes_from_phase_0_to_the_report(dry: tuple[Path, dict[str, object]]) -> None:
    run_dir, summary = dry
    events = read_events(run_dir)
    started = [e.phase for e in events if isinstance(e, PhaseStarted)]
    ended = [e.phase for e in events if isinstance(e, PhaseEnded)]
    assert started == ["phase0", "phase1", "phase2"]
    assert ended == ["phase0", "phase1", "phase2"]
    assert summary["first_start"] == "stop" and summary["second_start"] == "final_proposal"
    assert any(isinstance(e, ReportWritten) for e in events)
    report = (run_dir / "REPORT.md").read_text()
    for heading in (
        "## Control signals",
        "## Notes",
        "## Phase 0",
        "## Phase 1",
        "## Phase 2",
        "## Exam",
    ):
        assert heading in report
    assert [seq.seq for seq in events] == list(range(1, len(events) + 1))


def test_pause_stop_and_hold_show_in_the_events(dry: tuple[Path, dict[str, object]]) -> None:
    run_dir, _ = dry
    signals = [
        (e.signal, e.state, e.where) for e in read_events(run_dir) if isinstance(e, ControlSignal)
    ]
    kinds = {(s, st) for s, st, _ in signals}
    assert {("PAUSE", "seen"), ("PAUSE", "released"), ("STOP", "seen")} <= kinds
    assert {("HOLD", "seen"), ("HOLD", "released")} <= kinds
    # PAUSE and STOP are read before a model call, HOLD at a phase end
    assert next(w for s, st, w in signals if s == "PAUSE" and st == "seen").startswith("p0_ask")
    assert next(w for s, st, w in signals if s == "STOP").startswith("p2_")
    assert next(w for s, st, w in signals if s == "HOLD" and st == "seen") == "phase0/end"
    ends = [e.reason for e in read_events(run_dir) if isinstance(e, RunEnded)]
    assert ends == ["stop", "final_proposal"]


def test_notes_carry_their_author_and_reach_the_next_prompt(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    notes = {e.note_id: e for e in read_events(run_dir) if isinstance(e, Note)}
    assert (notes["001.json"].author, notes["001.json"].delivered) == ("owner", True)
    assert (notes["002.json"].author, notes["002.json"].delivered) == ("master", False)
    assert notes["003.json"].author == "" and not notes["003.json"].delivered
    assert notes["004.json"].delivered and notes["004.json"].phase == "phase2"
    prompts = [
        json.loads(read_blob(run_dir, e.prompt_hash))[1]["content"]
        for e in read_events(run_dir)
        if isinstance(e, ModelCallDone) and e.prompt_name in {"p1_ideas_plain", "p2_propose"}
    ]
    assert any("Look at the time." in p for p in prompts)  # a note of phase 0 reaches phase 1
    assert not any(
        "A proposal." in p for p in prompts
    )  # a note of master does not reach the models
    assert "Go on." in prompts[-1]


def test_a_plan_above_its_limits_is_refused_and_the_model_gets_the_reason(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    refused = [e for e in read_events(run_dir) if isinstance(e, PlanChecked) and not e.ok]
    assert refused and "The plan has 9 steps. The limit is 8." in refused[0].reasons[0]
    repair = [
        json.loads(read_blob(run_dir, e.prompt_hash))
        for e in read_events(run_dir)
        if isinstance(e, ModelCallDone) and e.prompt_name == "p2_final"
    ]
    assert any("The plan is not accepted yet" in m[-1]["content"] for m in repair)


def test_a_file_path_outside_the_folder_is_refused(dry: tuple[Path, dict[str, object]]) -> None:
    run_dir, _ = dry
    ops = [e for e in read_events(run_dir) if isinstance(e, FileOp)]
    refused = {e.path: e.reason for e in ops if not e.ok}
    assert refused == {
        "../events.jsonl": "the path leaves your folder",
        "../qwen4/leak.txt": "the path leaves your folder",
        "/etc/hostname": "the path is not relative to your folder",
    }
    assert any(e.ok and e.op == "write" for e in ops) and any(e.ok and e.op == "read" for e in ops)
    assert (run_dir / "models" / "glimmer" / "notes.txt").read_text() == "my notes"
    assert not (run_dir / "models" / "qwen4" / "leak.txt").exists()


def test_a_second_start_goes_on_from_the_finished_items(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    events = read_events(run_dir)
    assert [e.resumed for e in events if isinstance(e, RunStarted)] == [False, True]
    items = [e.item_id for e in events if isinstance(e, ItemDone)]
    assert len(items) == len(set(items))  # no finished item ran twice
    first_stop = next(e.seq for e in events if isinstance(e, ControlSignal) and e.signal == "STOP")
    resumed = next(e.seq for e in events if isinstance(e, RunStarted) and e.resumed)
    before = {e.item_id for e in events if isinstance(e, ItemDone) and e.seq < first_stop}
    assert "phase0/end" in before and "phase1/summary" in before and "phase2/round/1" in before
    after_calls = [e for e in events if isinstance(e, ModelCallDone) and e.seq > resumed]
    assert after_calls and not any(e.prompt_name == "p0_ask" for e in after_calls)


def test_probes_are_tested_and_unverified_ones_are_marked(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    probes = {e.probe_id: e for e in read_events(run_dir) if isinstance(e, Probe)}
    assert probes["g0"].verified and probes["g0"].passed is True
    assert probes["q1"].verified and probes["q1"].passed is False
    assert not probes["q3"].verified and probes["q3"].passed is None
    assert all(p.seconds > 0 and p.tokens_in > 0 for p in probes.values())


def test_no_prompt_holds_a_check_or_exam_task_and_every_name_is_rendered(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    hidden = [t for t in dry_tasks()[0] if t.set != "practice"]
    calls = [e for e in read_events(run_dir) if isinstance(e, ModelCallDone)]
    assert calls
    for call in calls:
        prompt = read_blob(run_dir, call.prompt_hash)
        if call.purpose.startswith("plan_step:") and call.purpose.split(":")[1] in {
            t.id for t in hidden
        }:
            continue  # a plan step of a check or exam task holds its own task and no other
        for task in hidden:
            assert task.entries[0].text not in prompt, (call.purpose, task.id)
    assert {c.prompt_name for c in calls} <= set(PROMPT_NAMES)
    # a model call of a discussion never holds the other exam content either
    for call in calls:
        if not call.purpose.startswith(("plan_step", "probe", "trial")):
            prompt = read_blob(run_dir, call.prompt_hash)
            for task in hidden:
                assert task.request not in prompt


def test_a_plan_step_is_given_the_task_it_runs_on_and_no_tools(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    for call in (e for e in read_events(run_dir) if isinstance(e, ModelCallDone)):
        if call.prompt_name == "plan_step":
            prompt = read_blob(run_dir, call.prompt_hash)
            assert "write_file" not in prompt and "file_ops" not in prompt


@pytest.mark.asyncio
async def test_the_run_ends_at_the_time_limit_and_the_scenario_cannot_change_on_restart(
    tmp_path: Path,
) -> None:
    fake, clock = script(tmp_path)
    scenario = tmp_path / "scenario" / "scenario.json"
    data = json.loads(scenario.read_text())
    data["time_limit_s"] = 60
    scenario.write_text(json.dumps(data))
    fake.actions.clear()
    clock.on_sleep.clear()
    reason = await execute(
        tmp_path,
        tmp_path / "scenario",
        fake,
        sleep=clock.sleep,
        clock=clock,
        dry=True,
        phase_wait_s=PHASE_WAIT_S,
        poll_s=POLL_S,
    )
    assert reason == "time_limit"
    assert [e.reason for e in read_events(tmp_path) if isinstance(e, RunEnded)] == ["time_limit"]
    data["time_limit_s"] = 61
    scenario.write_text(json.dumps(data))
    with pytest.raises(ScenarioChanged):
        await execute(
            tmp_path,
            tmp_path / "scenario",
            fake,
            sleep=clock.sleep,
            clock=clock,
            dry=True,
        )


@pytest.mark.asyncio
async def test_the_driver_rests_by_the_numbers_of_its_scenario(tmp_path: Path) -> None:
    fake, clock = script(tmp_path)
    fake.actions.clear()
    clock.on_sleep.clear()
    scenario = tmp_path / "scenario" / "scenario.json"
    data = json.loads(scenario.read_text())
    data["cooling"] = {"cool_work_min": 2, "cool_rest_min": 1}
    scenario.write_text(json.dumps(data))
    reason = await execute(
        tmp_path,
        tmp_path / "scenario",
        fake,
        sleep=clock.sleep,
        clock=clock,
        dry=True,
        phase_wait_s=PHASE_WAIT_S,
        poll_s=POLL_S,
    )
    events = read_events(tmp_path)
    rests = [e for e in events if isinstance(e, Rested)]
    assert reason == "final_proposal"
    assert rests and all(r.why == "regular" and r.seconds == 60.0 for r in rests)
    waited = [e for e in events if isinstance(e, Waited) and e.why == "cooling"]
    assert len(waited) == len(rests)
