"""The payloads of the items of driver 1, and their text forms for prompts (FRE-2040)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict

from scripts.lab.two_models.plan import Plan
from scripts.lab.two_models.scoring import Aggregate, Goals, TaskScore
from scripts.lab.two_models.tasks import Task


class _Rec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Empty(_Rec):
    """A payload with no content, for an item that only marks a step."""


class TimePayload(_Rec):
    """A point in the run, in seconds since the first start."""

    at_s: float


class TextPayload(_Rec):
    """One text."""

    text: str


class ProbeRecord(_Rec):
    """A probe of phase 0 with its answer and its check."""

    probe_id: str
    asker: str
    target: str
    area: str
    setting: str
    page: str | None
    question: str
    expected: str | None
    answer: str
    verified: bool
    passed: bool | None
    tokens_in: int
    tokens_out: int
    seconds: float
    tok_per_s: float


class TurnRecord(_Rec):
    """One turn of phase 0: a probe, a refusal, or an end."""

    turn: int
    asker: str
    done: bool
    probe: ProbeRecord | None
    refusal: str | None
    more: bool


class Idea(_Rec):
    """An idea for a way of working, as a plan, a card or both."""

    id: str
    author: str
    half: Literal["plain", "cues", "exchange", "darwin"]
    cue: str | None
    title: str
    description: str
    traits: tuple[str, ...]
    plan: Plan | None
    raw_plan: str | None
    plan_problems: tuple[str, ...]
    card: dict[str, str] | None


class IdeaBatch(_Rec):
    """The ideas that one reply gave."""

    ideas: tuple[Idea, ...]
    message: str = ""


class RankRecord(_Rec):
    """A ranking of the idea ids by one model."""

    model: str
    ranking: tuple[str, ...]
    ideas: tuple[Idea, ...]


class Phase1Summary(_Rec):
    """The merged ranking and the distinct counts of the halves."""

    ranked: tuple[str, ...]
    distinct: dict[str, int]


class TrialRecord(_Rec):
    """A trial call that one model sent to the other."""

    sender: str
    target: str
    task: str
    setting: str
    prompt: str
    answer: str


class ScoredPlan(_Rec):
    """A plan with its scores on the practice and the check tasks."""

    name: str
    plan: Plan
    practice: Aggregate
    practice_goals: Goals
    practice_tasks: tuple[TaskScore, ...]
    check: Aggregate | None
    check_goals: Goals | None


class RoundRecord(_Rec):
    """One round of phase 2, or a seed (round 0)."""

    n: int
    proposer: str
    reason: str
    expect: str
    critic: str
    trials: tuple[TrialRecord, ...]
    problems: tuple[str, ...]
    scored: ScoredPlan | None
    new_best: bool
    transcript: str
    finals: dict[str, str]


class ExamArm(_Rec):
    """One arm of the exam on one set in one repetition."""

    task_set: str
    rep: int
    arm: str
    scores: tuple[TaskScore, ...]
    answers: dict[str, str] = {}


Decision = Literal["equal", "ahead", "behind", "between"]


class ExamVerdict(_Rec):
    """The decision of exam A, by the rule written before the exam."""

    lead: float
    wins: int
    losses: int
    decision: Decision
    reps: int


def plan_json(plan: Plan) -> str:
    """Return a plan as compact JSON."""
    return plan.model_dump_json(exclude_none=True, exclude_defaults=True)


def probe_line(p: ProbeRecord) -> str:
    """Render a probe result for the model that sent it."""
    from scripts.lab.two_models import texts  # noqa: PLC0415

    return texts.P0_PROBE_BACK.format(
        probe_id=p.probe_id,
        target=p.target,
        setting=p.setting,
        seconds=round(p.seconds, 1),
        tokens_in=p.tokens_in,
        tokens_out=p.tokens_out,
        speed=p.tok_per_s,
        checkable="yes" if p.verified else "no (unverified)",
        passed="-" if p.passed is None else ("yes" if p.passed else "no"),
        answer=p.answer[:1500],
    )


def ideas_text(ideas: Sequence[Idea]) -> str:
    """Render ideas for a prompt, with the plan of each one that passed the validator."""
    if not ideas:
        return "(none yet)"
    rows = []
    for idea in ideas:
        cue = f", cue {idea.cue}" if idea.cue else ""
        body = f"plan {plan_json(idea.plan)}" if idea.plan else "no valid plan"
        card = f" card {idea.card}" if idea.card else ""
        rows.append(
            f"{idea.id} ({idea.author}{cue}) {idea.title}: {idea.description} | {body}{card}"
        )
    return "\n".join(rows)


def feedback_text(tasks: Sequence[Task], scores: Sequence[TaskScore]) -> str:
    """Render the practice result: each task with its misses, the right values and the time."""
    by_id = {t.id: t for t in tasks}
    rows = []
    for s in scores:
        task = by_id[s.task_id]
        misses = []
        for fact in task.key.facts:
            if fact.id in s.missed_facts:
                misses.append(f"{fact.id} (right value: {fact.good[0] if fact.good else '?'})")
        stop = f", stopped at the {s.stopped} limit" if s.stopped else ""
        rows.append(
            f"- {s.task_id}: facts {s.facts_right:.2f}, changed quotes {s.changed_quotes}, "
            f"invented values {s.invented_values}, false claims {s.false_claims}, time "
            f"{s.calc_seconds:.0f} s{stop}; missed: {', '.join(misses) or 'none'}"
        )
    return "\n".join(rows)


def totals_text(agg: Aggregate, goals: Goals) -> str:
    """Render totals only, as the models see them for the check set."""
    return (
        f"facts {agg.facts_right:.2f}, changed quotes {agg.changed_quotes}, invented values "
        f"{agg.invented_values}, time {agg.calc_seconds:.0f} s; goals: 1 {goals.goal1_facts}, "
        f"2 {goals.goal2_clean}, 3 {goals.goal3_time}, length {goals.length_ok}"
    )


def table_text(rows: Sequence[RoundRecord], full_plans_from: int) -> str:
    """Render the table of all rounds. Plans are written in full from a given round on."""
    if not rows:
        return "(no rounds yet)"
    lines = []
    for r in rows:
        if r.scored is None:
            lines.append(
                f"round {r.n} ({r.proposer}): no valid plan. {'; '.join(r.problems)[:300]}"
            )
            continue
        s = r.scored
        check = totals_text(s.check, s.check_goals) if s.check and s.check_goals else "not run"
        plan = plan_json(s.plan) if r.n >= full_plans_from or r.n == 0 else f"plan {s.plan.digest}"
        lines.append(
            f"round {r.n} ({r.proposer}) {s.name}: practice "
            f"{totals_text(s.practice, s.practice_goals)}; check {check}; "
            f"{'NEW BEST; ' if r.new_best else ''}{plan}"
        )
    return "\n".join(lines)


_SPLIT = re.compile(r"[^a-zà-ÿ]+")


def distinct_count(ideas: Sequence[Idea], threshold: float = 0.6) -> int:
    """Count distinct ideas: two ideas are the same when their word sets overlap by ``threshold``.

    Args:
        ideas: The ideas of one half.
        threshold: The Jaccard overlap of the word sets (words of four letters or more) at or
            above which two ideas count as one.

    Returns:
        The number of clusters that a greedy pass finds.
    """
    kept: list[set[str]] = []
    for idea in ideas:
        words = {w for w in _SPLIT.split(f"{idea.title} {idea.description}".lower()) if len(w) >= 4}
        if not any(words and k and len(words & k) / len(words | k) >= threshold for k in kept):
            kept.append(words)
    return len(kept)


def merge_ranking(rankings: Sequence[Sequence[str]], known: Sequence[str]) -> tuple[str, ...]:
    """Merge rankings by a Borda count. Ideas that no model ranked come last, in order."""
    score: dict[str, int] = {}
    for ranking in rankings:
        unique = [i for i in dict.fromkeys(ranking) if i in known]
        for position, idea_id in enumerate(unique):
            score[idea_id] = score.get(idea_id, 0) + len(known) - position
    order = sorted(known, key=lambda i: (-score.get(i, 0), list(known).index(i)))
    return tuple(order)
