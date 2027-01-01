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
    RoundScored,
    RunEnded,
    RunStarted,
    SearchIntent,
    SearchPaid,
    SearchRefused,
    SpendNotice,
    Waited,
    read_blob,
    read_events,
)
from scripts.lab.two_models.app import ScenarioChanged, execute
from scripts.lab.two_models.dry import PHASE_WAIT_S, POLL_S, run_scripted_dry, script
from scripts.lab.two_models.fake import dry_tasks
from scripts.lab.two_models.scenario import ScenarioError, load_scenario
from scripts.lab.two_models.view import PROMPT_NAMES, SEARCH_PROMPTS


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


# --------------------------------------------------------------------------- stage 2: search
def test_the_dry_run_searches_with_a_fake_search_and_only_in_phase_1_and_2(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, summary = dry
    events = read_events(run_dir)
    intents = [e for e in events if isinstance(e, SearchIntent)]
    assert {e.phase for e in intents} == {"phase1", "phase2"}
    refused = [(e.phase, e.reason) for e in events if isinstance(e, SearchRefused)]
    assert ("phase0", "not_offered") in refused and ("exam", "not_offered") in refused
    assert {"cap", "query", "too_many"} <= {reason for _, reason in refused}
    assert not any(e.phase in ("phase0", "exam") for e in intents)
    assert summary["first_start"] == "stop" and summary["second_start"] == "final_proposal"


def test_each_paid_call_is_an_event_and_the_spend_file_holds_the_same_total(
    dry: tuple[Path, dict[str, object]],
) -> None:
    run_dir, _ = dry
    events = read_events(run_dir)
    paid = [e for e in events if isinstance(e, SearchPaid)]
    assert paid and {e.provider for e in paid} == {"exa", "brave"}
    assert all(e.model in ("glimmer", "qwen4") and e.query and e.cost_usd > 0 for e in paid)
    ledger = [
        json.loads(x) for x in (run_dir / "lab-spend" / "spend.jsonl").read_text().splitlines()
    ]
    settled = sum(x["cost_usd"] for x in ledger if x["t"] == "settled")
    assert settled == pytest.approx(sum(e.cost_usd for e in paid))
    assert paid[-1].total_usd == pytest.approx(settled)  # nothing open: every intent settled
    assert [x["t"] for x in ledger].count("intent") == len(
        [e for e in events if isinstance(e, SearchIntent)]
    )
    assert any(isinstance(e, SpendNotice) for e in events)


def test_only_the_discussion_prompts_offer_search(dry: tuple[Path, dict[str, object]]) -> None:
    run_dir, _ = dry
    calls = [e for e in read_events(run_dir) if isinstance(e, ModelCallDone)]
    offering = {
        c.prompt_name
        for c in calls
        if "`searches`" in json.loads(read_blob(run_dir, c.prompt_hash))[0]["content"]
    }
    assert offering and offering <= SEARCH_PROMPTS
    assert {"p0_ask", "p0_profile", "p0_handoff", "p1_rank", "p2_final", "p2_stale"}.isdisjoint(
        offering
    )
    for call in calls:
        if call.prompt_name in ("plan_step", "exam_proposal", "probe_target", "p2_trial_target"):
            assert call.prompt_name not in offering


def test_the_hash_ignores_the_two_limits_of_the_search_section_and_nothing_else(
    tmp_path: Path,
) -> None:
    from scripts.lab.two_models.fake import write_dry_scenario

    folder = tmp_path / "scenario"
    write_dry_scenario(folder, tmp_path / "spend")
    before = load_scenario(folder).digest
    data = json.loads((folder / "scenario.json").read_text())
    data["search"]["hard_limit_usd"] = 20.0  # the owner raises the limit
    data["search"]["notice_usd"] = 8.0
    (folder / "scenario.json").write_text(json.dumps(data))
    assert load_scenario(folder).digest == before
    assert load_scenario(folder).scenario.search.hard_limit_usd == 20.0  # type: ignore[union-attr]
    moved = json.loads(json.dumps(data))
    moved["search"]["spend_file"] = str(tmp_path / "other" / "spend.jsonl")  # a new, empty ledger
    (folder / "scenario.json").write_text(json.dumps(moved))
    assert load_scenario(folder).digest != before
    for field, value in (("max_per_model_phase", 9), ("reserve_margin", 1.0)):
        other = json.loads(json.dumps(data))
        other["search"][field] = value
        (folder / "scenario.json").write_text(json.dumps(other))
        assert load_scenario(folder).digest != before, field
    (folder / "scenario.json").write_text(json.dumps(data))
    data["time_limit_s"] += 1
    (folder / "scenario.json").write_text(json.dumps(data))
    assert load_scenario(folder).digest != before


def test_a_search_section_needs_absolute_paths_and_a_notice_below_the_limit(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError
    from scripts.lab.two_models.scenario import SearchConfig

    with pytest.raises(ValidationError):
        SearchConfig(spend_file=Path("spend.jsonl"), copy_file=tmp_path / "copy")
    with pytest.raises(ValidationError):
        SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c", notice_usd=11.0)
    for bad in (51.0, float("inf"), float("nan"), 0.0, -1.0):
        with pytest.raises(ValueError):
            SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c", hard_limit_usd=bad)
    for bad in (float("inf"), float("nan"), 51.0):
        with pytest.raises(ValueError):
            SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c", notice_usd=bad)
    for bad in (float("inf"), float("nan")):
        with pytest.raises(ValueError):
            SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c", reserve_margin=bad)
    with pytest.raises(ValueError):
        SearchConfig(
            spend_file=tmp_path / "s", copy_file=tmp_path / "c", copy_max_age_s=float("inf")
        )
    assert SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c", hard_limit_usd=50.0)
    config = SearchConfig(spend_file=tmp_path / "s", copy_file=tmp_path / "c")
    assert (config.notice_usd, config.hard_limit_usd, config.copy_max_age_s) == (5.0, 10.0, 900.0)


@pytest.mark.asyncio
async def test_a_scenario_with_search_and_no_search_function_is_refused(tmp_path: Path) -> None:
    fake, clock = script(tmp_path, search=True)
    with pytest.raises(ScenarioError):
        await execute(
            tmp_path, tmp_path / "scenario", fake, sleep=clock.sleep, clock=clock, dry=True
        )


def test_the_rendered_prompts_show_search_only_in_the_discussion_prompts(tmp_path: Path) -> None:
    from scripts.lab.core.wire import Catalog
    from scripts.lab.two_models.fake import write_dry_scenario
    from scripts.lab.two_models.view import render_all, view_parts

    write_dry_scenario(tmp_path / "scenario", tmp_path / "spend")
    parts = view_parts(load_scenario(tmp_path / "scenario"), Catalog())
    written = render_all(parts, tmp_path / "out")
    with_search = {p.stem for p in written if "`searches`" in p.read_text()}
    assert with_search == SEARCH_PROMPTS
    assert not any("searches" in p.read_text() for p in written if p.stem.startswith("plan_step"))


@pytest.mark.asyncio
async def test_no_search_starts_inside_a_cooling_rest(tmp_path: Path) -> None:
    fake, clock = script(tmp_path, search=True)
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
        search_fn=fake.search,
    )
    events = read_events(tmp_path)
    assert reason == "final_proposal" and any(isinstance(e, SearchIntent) for e in events)
    assert any(isinstance(e, Rested) for e in events)
    resting = False
    for event in events:
        if isinstance(event, Rested):
            resting = True
        elif isinstance(event, Waited) and event.why == "cooling":
            resting = False
        elif isinstance(event, SearchIntent | SearchRefused):
            assert not resting, event.seq


@pytest.mark.asyncio
async def test_the_driver_checks_role_texts_with_the_list_of_the_scenario(tmp_path: Path) -> None:
    fake, clock = script(tmp_path)
    folder = tmp_path / "scenario"
    data = json.loads((folder / "scenario.json").read_text())
    data["plan_terms_file"] = "terms.txt"
    (folder / "scenario.json").write_text(json.dumps(data))

    async def start(name: str) -> str:
        return await execute(
            tmp_path / name, folder, fake, sleep=clock.sleep, clock=clock, dry=True,
            phase_wait_s=PHASE_WAIT_S, poll_s=POLL_S,
        )  # fmt: skip

    (folder / "terms.txt").write_text("nothing-of-the-pages\n")  # the bad role holds no listed term
    with pytest.raises(ScenarioError, match="bad role accepted"):
        await start("first")
    (folder / "terms.txt").write_text("Quindle\n41\n")  # the bad role holds two
    fake.actions.clear()
    clock.on_sleep.clear()
    assert await start("second") == "final_proposal"


@pytest.mark.asyncio
async def test_a_seed_plan_equal_to_the_baseline_is_not_run_twice(tmp_path: Path) -> None:
    from scripts.lab.core.events import TaskRunDone
    from scripts.lab.two_models.plan import baseline_plan

    fake, clock = script(tmp_path)
    fake.actions.clear()
    clock.on_sleep.clear()
    scenario = tmp_path / "scenario" / "scenario.json"
    data = json.loads(scenario.read_text())
    full = baseline_plan("full", answer_tokens=2000)
    data["baseline_answer_tokens"] = 2000
    data["seed_plans"]["reference"] = json.loads(
        full.model_dump_json()
    )  # the same plan as the lab's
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
    assert reason == "final_proposal"
    runs = [e for e in read_events(tmp_path) if isinstance(e, TaskRunDone)]
    full_runs = [e for e in runs if e.plan_hash == full.digest and e.task_set == "practice"]
    assert len(full_runs) == 3  # the three practice tasks, once
    seeds = [e.item_id for e in read_events(tmp_path) if isinstance(e, ItemDone)]
    scored = [e for e in read_events(tmp_path) if isinstance(e, RoundScored)]
    assert len([e for e in scored if e.plan_hash == full.digest and e.task_set == "practice"]) == 1
    named = [s for s in seeds if s.startswith("phase2/seed/")]
    assert named[:2] == ["phase2/seed/full", "phase2/seed/reader"]  # no seed "reference"
    assert len(named) == len(set(named))
