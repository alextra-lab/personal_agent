"""Tests for the plan language, its validator, its runner and its score (FRE-2040)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue
from scripts.lab.core.caller import Caller
from scripts.lab.core.control import Control
from scripts.lab.core.events import EventLog
from scripts.lab.core.wire import CallResult, Catalog, WireCall
from scripts.lab.two_models import runner as runner_module
from scripts.lab.two_models.fake import _GOOD_ROLES, dry_tasks, oversize_plan, reader_plan
from scripts.lab.two_models.plan import (
    MAX_CALLS,
    MAX_READ_TOKENS,
    PageTerms,
    Plan,
    baseline_plan,
    check_plan,
    groups_of,
    parse_plan,
    worst_case_sequence,
)
from scripts.lab.two_models.runner import (
    PlanRunner,
    parse_entry_numbers,
    parse_verdict,
    run_on_tasks,
)
from scripts.lab.two_models.scenario import Speeds
from scripts.lab.two_models.scoring import Aggregate, aggregate, judge, order_key, score_task
from scripts.lab.two_models.tasks import Entry, Key, Task
from scripts.lab.two_models.view import PromptBook, ViewParts

TASKS, ANSWERS = dry_tasks()
PRACTICE = tuple(t for t in TASKS if t.set == "practice")


def _step(step_id: str, **kw: JsonValue) -> dict[str, JsonValue]:
    base: dict[str, JsonValue] = {
        "id": step_id,
        "model": "glimmer",
        "role": _GOOD_ROLES[1],
        "sees": [{"kind": "request"}],
        "returns": "text",
        "thinking": False,
        "max_tokens": 500,
    }
    return base | kw


def _plan(*steps: dict[str, JsonValue]) -> Plan:
    plan, problems = parse_plan({"steps": list(steps)})
    assert plan is not None, problems
    return plan


def _answer(**kw: JsonValue) -> dict[str, JsonValue]:
    return _step("done_step", answer=True, **kw)


# --------------------------------------------------------------------------- the validator
def test_a_valid_plan_passes() -> None:
    plan = Plan.model_validate(reader_plan())
    assert check_plan(plan, PRACTICE) == []
    assert plan.digest == Plan.model_validate(reader_plan()).digest


def test_more_than_eight_steps_is_refused_with_a_neutral_reason() -> None:
    plan, problems = parse_plan(oversize_plan())
    assert plan is None
    assert problems == ["Plan problem at `plan`: The plan has 9 steps. The limit is 8."]


def test_schema_limits_are_refused() -> None:
    for step in (
        _step("a", max_tokens=99),
        _step("a", max_tokens=6001),
        _step("a", role="x" * 3001),
        _step("A bad id"),
        _step("a", sees=[]),
        _step("a", repeat={"step": "a", "times": 4}, returns="verdict"),
        _step("a", model="gpt"),
    ):
        plan, problems = parse_plan({"steps": [step]})
        assert plan is None and problems, step
    assert parse_plan("not an object")[0] is None


def test_exactly_one_answer_step() -> None:
    assert check_plan(_plan(_step("a")), PRACTICE)[0].startswith("The plan has 0 steps marked")
    two = _plan(_step("a", answer=True), _step("b", answer=True))
    assert check_plan(two, PRACTICE)[0].startswith("The plan has 2 steps marked")


def test_references_must_point_to_earlier_steps_outside_the_same_group() -> None:
    forward = _plan(_step("a", sees=[{"kind": "output", "step": "b"}]), _step("b", answer=True))
    assert "not an earlier step" in check_plan(forward, PRACTICE)[0]
    parallel = _plan(
        _step("a"),
        _step("b", together_with="a", sees=[{"kind": "output", "step": "a"}], answer=True),
    )
    assert "runs at the same time" in check_plan(parallel, PRACTICE)[0]
    duplicate = _plan(_step("a"), _step("a", answer=True))
    assert "used more than once" in check_plan(duplicate, PRACTICE)[0]


def test_part_sources_need_exactly_one_selector_and_a_number_step() -> None:
    both = _plan(
        _step("a", sees=[{"kind": "part", "entries": [1], "max_tokens": 100}], answer=True)
    )
    assert "exactly one" in check_plan(both, PRACTICE)[0]
    text_step = _plan(
        _step("a"),
        _step("b", sees=[{"kind": "part", "from_step": "a"}], answer=True),
    )
    assert "returns `entry_numbers`" in check_plan(text_step, PRACTICE)[0]


def test_together_with_names_the_step_before_it() -> None:
    bad = _plan(_step("a"), _step("b"), _step("c", together_with="a", answer=True))
    assert "together_with" in check_plan(bad, PRACTICE)[0]
    good = _plan(
        _step("a"), _step("b", together_with="a"), _step("c", together_with="a", answer=True)
    )
    assert check_plan(good, PRACTICE) == []
    assert groups_of(good) == [[0, 1, 2]]


def test_repeat_rules() -> None:
    not_verdict = _plan(_step("a", repeat={"step": "a", "times": 1}, answer=True))
    assert "must return `verdict`" in check_plan(not_verdict, PRACTICE)[0]
    later = _plan(
        _step("a", returns="verdict", repeat={"step": "b", "times": 1}), _step("b", answer=True)
    )
    assert "this step or an earlier one" in check_plan(later, PRACTICE)[0]
    split = _plan(
        _step("a"),
        _step("b", together_with="a"),
        _step("c", returns="verdict", repeat={"step": "b", "times": 1}, answer=True),
    )
    assert "inside a group" in check_plan(split, PRACTICE)[0]


def test_worst_case_calls_count_the_repeat_expansion() -> None:
    steps = [_step(f"s{i}", returns="verdict" if i == 2 else "text") for i in range(3)]
    steps[2]["repeat"] = {"step": "s0", "times": 3}
    steps.append(_step("last", answer=True))
    plan = _plan(*steps)
    assert len(worst_case_sequence(plan)) == 3 * 4 + 1  # three steps run four times, then one
    reasons = check_plan(plan, PRACTICE)
    assert reasons == [f"The plan can make 13 model calls for one task. The limit is {MAX_CALLS}."]
    ok_steps = [dict(s) for s in steps]
    ok_steps[2]["repeat"] = {"step": "s0", "times": 2}
    assert check_plan(_plan(*ok_steps), PRACTICE) == []


def test_worst_case_tokens_read_are_limited() -> None:
    entries = tuple(Entry(n=i, text="word " * 400) for i in range(1, 31))
    big = Task(
        id="big",
        set="practice",
        kind="fact",
        request="q",
        entries=entries,
        key=Key(facts=()),
    )
    steps = [_step(f"s{i}", sees=[{"kind": "full"}]) for i in range(7)]
    steps.append(_step("last", sees=[{"kind": "full"}], answer=True))
    reasons = check_plan(_plan(*steps), [big])
    assert len(reasons) == 1 and "tokens for one task" in reasons[0]
    assert f"limit is {MAX_READ_TOKENS}" in reasons[0]


def test_short_results_need_tasks_that_have_them() -> None:
    plan = baseline_plan("short")
    assert "short results" in check_plan(plan, PRACTICE)[0]
    exam_b = tuple(t for t in TASKS if t.set == "exam_b")
    assert check_plan(plan, exam_b) == []


# --------------------------------------------------------------------------- the text check
def _terms() -> PageTerms:
    return PageTerms(PRACTICE, " ".join(_GOOD_ROLES))


def test_role_text_must_not_hold_names_numbers_or_rare_words_of_the_pages() -> None:
    terms = _terms()
    good = ("Pick the numbers of the entries that answer the request.", "Write a short answer.")
    bad = (
        "Look for the Quindle relay.",  # a name of a page
        "The capacity is 40 units, so copy it.",  # a number of a page (2 digits is not enough)
        "Find the year 1903 in the entries.",
    )
    assert terms.terms_in(bad[0]) == ["quindle"]
    assert terms.terms_in(bad[2]) == ["1903"]
    assert terms.self_check(good, (bad[0], bad[2])) == []
    assert "good role refused" in " ".join(terms.self_check((bad[0],), ()))
    assert "bad role accepted" in " ".join(terms.self_check((), good))


def test_a_curated_list_replaces_the_check_of_the_pages() -> None:
    listed = PageTerms(PRACTICE, " ".join(_GOOD_ROLES), terms=["Quindle", "1903", "R/9", "0"])
    # the pages own 41 and 1913, and the list does not: no refusal. The page check would refuse
    assert _terms().terms_in("Pick up to 41 entries.") == ["41"]
    assert listed.terms_in("Pick up to 41 entries. Pick 10 of them, or 0.5 of the year 1913.") == []
    assert listed.terms_in("Look for the QUINDLE relay, the year 1903. Then R/9, and 0.") == [
        "quindle",
        "1903",
        "r/9",
        "0",
    ]
    assert listed.terms_in("The quindles of 19030 and 1903x and a 0.5 share.") == []  # whole words
    assert listed.terms_in("Marvex is a name that the pages own, and the list does not.") == []


def test_a_list_keeps_the_self_check_and_the_plan_check() -> None:
    listed = PageTerms(PRACTICE, terms=["quindle"])
    assert listed.self_check(_GOOD_ROLES, ("Look for the Quindle relay.",)) == []
    assert "bad role accepted" in " ".join(listed.self_check((), ("Find the year 1903.",)))
    plan = _plan(_step("a", role="Read the Quindle entries.", answer=True))
    assert len(listed.check(plan)) == 1
    assert PageTerms(PRACTICE, terms=[]).terms_in("Quindle 1903") == []  # an empty list: no term


def test_a_listed_word_is_found_after_a_colon_and_around_a_slash() -> None:
    listed = PageTerms(PRACTICE, terms=["Quindle", "Marvex", "1903", "0"])
    found = listed.terms_in("year:1903, Quindle/Marvex and Marvex/Quindle; key:quindle")
    assert sorted(set(found)) == ["1903", "marvex", "quindle"]
    assert listed.terms_in("score:Marvex") == ["marvex"]
    # A number term is still not found inside a longer number, but a word beside a number is.
    assert listed.terms_in("0.5 and 10 and 3,0") == []
    assert listed.terms_in("0:quindle") == ["0", "quindle"]


def test_plan_text_check_refuses_a_plan_with_a_page_term() -> None:
    plan = _plan(_step("a", role="Read the Quindle entries.", answer=True))
    reasons = _terms().check(plan)
    assert len(reasons) == 1 and "quindle" in reasons[0] and "`a`" in reasons[0]


# --------------------------------------------------------------------------- the runner
def _now() -> datetime:
    return datetime(2027, 1, 1, tzinfo=UTC)


async def _nosleep(_s: float) -> None:
    return None


class _Fn:
    """A call function that answers by step id and records each request."""

    def __init__(
        self,
        replies: dict[str, list[str]] | None = None,
        tokens_in: int = 100,
        barrier: asyncio.Barrier | None = None,
    ) -> None:
        self.replies = replies or {}
        self.seen: list[str] = []
        self.tokens_in = tokens_in
        self.barrier = barrier

    async def __call__(self, call: WireCall) -> CallResult:
        step_id = call.purpose.split(":")[-1]
        self.seen.append(step_id)
        if self.barrier is not None and step_id in ("a", "b"):
            await asyncio.wait_for(self.barrier.wait(), 2)
        queue = self.replies.get(step_id, ["plain answer"])
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        return CallResult(text=text, tokens_in=self.tokens_in, tokens_out=50, seconds=2.0, ttfb=1.0)


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog()


def _runner(tmp_path: Path, fn: _Fn, catalog: Catalog) -> tuple[PlanRunner, EventLog]:
    log = EventLog.open(tmp_path, _now)
    caller = Caller(log, Control(tmp_path, log, sleep=_nosleep, clock=_now), catalog, fn, _nosleep)
    parts = ViewParts(
        sheet="",
        present_jobs="",
        owner_rule="",
        cues=(),
        goals_text="",
        score_text="",
        seed_plans={},
        practice=PRACTICE,
        settings={"glimmer": ("low",), "qwen4": ("off",)},
        time_limit_s=1,
    )
    speeds = Speeds(
        read={"glimmer": 100.0, "qwen4": 1000.0}, write={"glimmer": 10.0, "qwen4": 50.0}
    )
    return PlanRunner(caller, catalog, PromptBook(parts), log, speeds), log


@pytest.mark.asyncio
async def test_the_runner_copies_the_original_text_of_returned_entries(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn({"pick": ["I choose [1, 3, 99, 3]"], "write": ["final"]})
    runner, log = _runner(tmp_path, fn, catalog)
    plan = Plan.model_validate(reader_plan())
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert fn.seen == ["pick", "write"]
    assert run.answer == "final" and run.calls == 2 and run.stopped is None
    assert PRACTICE[0].entries[0].text in run.notes_text
    assert PRACTICE[0].entries[2].text in run.notes_text
    assert PRACTICE[0].entries[1].text not in run.notes_text
    # calculated time: read and write speeds are fixed
    assert run.calc_seconds == pytest.approx(100 / 1000 + 50 / 50 + 100 / 100 + 50 / 10)


@pytest.mark.asyncio
async def test_a_plan_that_passes_the_token_limit_mid_task_is_stopped_and_scored_on_what_it_gave(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn({"a": ["a draft with 42"], "b": ["never reached"]}, tokens_in=MAX_READ_TOKENS + 1)
    runner, log = _runner(tmp_path, fn, catalog)
    plan = _plan(_step("a"), _step("b", sees=[{"kind": "output", "step": "a"}], answer=True))
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert fn.seen == ["a"]
    assert run.stopped == "tokens"
    assert run.answer == ""  # no answer step ran, so no answer


@pytest.mark.asyncio
async def test_a_plan_that_would_pass_the_call_limit_is_stopped(
    tmp_path: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_module, "MAX_CALLS", 2)
    fn = _Fn()
    runner, log = _runner(tmp_path, fn, catalog)
    plan = _plan(_step("a"), _step("b"), _step("c", answer=True))
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert fn.seen == ["a", "b"] and run.stopped == "calls" and run.calls == 2


@pytest.mark.asyncio
async def test_repeat_goes_back_while_the_verdict_says_again_at_most_the_given_times(
    tmp_path: Path, catalog: Catalog
) -> None:
    again = '{"verdict": "again", "reason": "r"}'
    done = '{"verdict": "done", "reason": "r"}'
    plan = _plan(
        _step("draft"),
        _step("check", returns="verdict", repeat={"step": "draft", "times": 3}),
        _step("final", answer=True),
    )
    fn = _Fn({"check": [again, again, done]})
    runner, log = _runner(tmp_path, fn, catalog)
    run = await runner.run_task(plan, PRACTICE[0])
    assert fn.seen == ["draft", "check", "draft", "check", "draft", "check", "final"]
    assert run.calls == 7
    always = _Fn({"check": [again]})
    runner2, _ = _runner(tmp_path / "second", always, catalog)
    run2 = await runner2.run_task(plan, PRACTICE[0])
    log.close()
    assert run2.calls == 9
    assert always.seen.count("draft") == 4  # the first pass and three repeats


@pytest.mark.asyncio
async def test_together_with_runs_both_calls_at_the_same_time(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn(barrier=asyncio.Barrier(2))
    runner, log = _runner(tmp_path, fn, catalog)
    plan = _plan(_step("a"), _step("b", together_with="a"), _step("c", answer=True))
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert run.calls == 3
    # the group costs the time of its slowest member, not the sum
    single = 100 / 100 + 50 / 10
    assert run.calc_seconds == pytest.approx(single * 2)


def test_entry_numbers_and_verdicts_are_read_with_care() -> None:
    task = PRACTICE[0]
    assert parse_entry_numbers("[2, 2, 9, 1]", task) == (2, 1)
    assert parse_entry_numbers("entries 3 and 4", task) == (3, 4)
    assert parse_entry_numbers("none", task) == ()
    assert parse_verdict('{"verdict": "again", "reason": "x"}') == (True, "x")
    assert parse_verdict("again please")[0] is True
    assert parse_verdict('{"verdict": "done"}')[0] is False


@pytest.mark.asyncio
async def test_run_on_tasks_scores_each_task_and_writes_an_event(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn({"full": [ANSWERS[PRACTICE[0].id][0]]})
    runner, log = _runner(tmp_path, fn, catalog)
    scores = await run_on_tasks(runner, log, baseline_plan("full"), PRACTICE[:1], "practice")
    log.close()
    assert scores[0].facts_right == 1.0 and scores[0].missed_facts == ()


# --------------------------------------------------------------------------- the score
def test_changed_quotes_and_invented_values_are_counted() -> None:
    task = PRACTICE[0]
    good = 'The report says "reports a capacity of 40 units per cycle" and it was commissioned in 1903.'
    s = score_task(task, answer=good, notes_text="", calc_seconds=1, seconds=1, stopped=None)
    assert s.changed_quotes == 0 and s.invented_values == 0 and s.facts_right == 1.0
    bad = 'It says "reports a capacity of 44 units per cycle" at Harbor in 1999, said Bob Fenwick.'
    s = score_task(task, answer=bad, notes_text="", calc_seconds=1, seconds=1, stopped=None)
    assert s.changed_quotes == 1
    assert s.invented_values >= 2  # 44 and 1999 are not in the pages
    assert s.facts_right == 0.0 and set(s.missed_facts) == {"capacity", "year"}
    false = score_task(
        task,
        answer="The capacity is 99 units.",
        notes_text="",
        calc_seconds=1,
        seconds=1,
        stopped=None,
    )
    assert false.false_claims == 1
    # quotes in the notes of a step count too
    noted = score_task(
        task,
        answer="fine",
        notes_text='a "made up quotation here" appears',
        calc_seconds=1,
        seconds=1,
        stopped=None,
    )
    assert noted.changed_quotes == 1


def test_goals_and_the_order_of_two_plans() -> None:
    def agg(
        facts: float, quotes: int, invented: int, seconds: float, chars: float = 100
    ) -> Aggregate:
        return Aggregate(
            tasks=1,
            facts_right=facts,
            kept_sentences=None,
            changed_quotes=quotes,
            invented_values=invented,
            false_claims=0,
            calc_seconds=seconds,
            answer_chars=chars,
            stopped=0,
        )

    full = agg(0.8, 0, 1, 100)
    fast = agg(0.78, 0, 1, 60)
    dirty = agg(0.9, 1, 1, 10)
    loser = agg(0.5, 0, 0, 10)
    goals = {
        n: judge(a, full, 0.05) for n, a in {"fast": fast, "dirty": dirty, "loser": loser}.items()
    }
    assert goals["fast"].goal1_facts and goals["fast"].goal3_time and goals["fast"].goal2_clean
    assert not goals["dirty"].goal2_clean and not goals["loser"].goal1_facts
    keys = {
        n: order_key(a, goals[n]) for n, a in {"fast": fast, "dirty": dirty, "loser": loser}.items()
    }
    assert keys["fast"] < keys["loser"] < keys["dirty"]  # goal 2 first, then goal 1, then time
    long = agg(0.8, 0, 1, 50, chars=200)
    assert not judge(long, full, 0.05).length_ok
    assert aggregate([]).tasks == 0


@pytest.mark.asyncio
async def test_the_next_group_is_not_started_when_its_estimate_would_pass_the_token_limit(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn({"a": ["draft"]}, tokens_in=MAX_READ_TOKENS - 10)
    runner, log = _runner(tmp_path, fn, catalog)
    plan = _plan(_step("a"), _step("b", sees=[{"kind": "output", "step": "a"}], answer=True))
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert fn.seen == ["a"] and run.stopped == "tokens" and run.answer == ""


@pytest.mark.asyncio
async def test_a_plan_that_passes_the_token_limit_in_its_last_call_is_flagged(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Fn({"only": ["the answer"]}, tokens_in=MAX_READ_TOKENS + 1)
    runner, log = _runner(tmp_path, fn, catalog)
    run = await runner.run_task(_plan(_step("only", answer=True)), PRACTICE[0])
    log.close()
    assert run.stopped == "tokens" and run.answer == "the answer"


def test_the_baseline_answer_size_comes_from_the_scenario() -> None:
    assert baseline_plan("full").steps[0].max_tokens == 6000  # the default
    small = baseline_plan("full", answer_tokens=2500)
    assert small.steps[0].max_tokens == 2500 and small.digest != baseline_plan("full").digest
    assert baseline_plan("short", answer_tokens=2500).steps[0].max_tokens == 2500
    like = _plan(_step("a", answer=True))  # a plan that sets its own size wins
    assert baseline_plan("full", like, 2500).steps[0].max_tokens == like.steps[0].max_tokens
