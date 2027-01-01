"""The score of a plan on a task, by a script and never by a model (FRE-2040).

Right facts, kept sentences, changed quotes, invented values, false claims, the calculated
time (from token counts and fixed speeds, so that a slow hour of the Mac cannot decide), and
the length of the answer. The goals and the order of two plans follow the spec.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from statistics import mean

from pydantic import BaseModel, ConfigDict

from scripts.lab.core.score import contains_squashed, has_fact, share_of_facts, squash
from scripts.lab.two_models.tasks import Task

_QUOTE = re.compile(r"[\"“«]([^\"”»]{12,})[\"”»]")
_VALUE = re.compile(r"\d[\d.,:/-]*\d|\d|(?<=[a-zà-ÿ,;] )[A-ZÀ-Þ][a-zà-ÿ]{2,}")
LENGTH_SLACK = 1.2
TIME_SAVING = 0.25


class TaskScore(BaseModel):
    """The score of one plan on one task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    facts_right: float
    missed_facts: tuple[str, ...]
    kept_sentences: float | None
    changed_quotes: int
    invented_values: int
    false_claims: int
    calc_seconds: float
    seconds: float
    answer_chars: int
    stopped: str | None


class Aggregate(BaseModel):
    """The totals of one plan over a set of tasks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tasks: int
    facts_right: float
    kept_sentences: float | None
    changed_quotes: int
    invented_values: int
    false_claims: int
    calc_seconds: float
    answer_chars: float
    stopped: int


def score_task(
    task: Task,
    *,
    answer: str,
    notes_text: str,
    calc_seconds: float,
    seconds: float,
    stopped: str | None,
) -> TaskScore:
    """Score one answer against the key.

    Args:
        task: The task with its key.
        answer: The answer to the owner.
        notes_text: The text of the other steps (notes, copied entries, drafts).
        calc_seconds: The calculated time of the plan on this task.
        seconds: The real seconds.
        stopped: Why the plan stopped early, or ``None``.

    Returns:
        The score.
    """
    pages = task.pages_text()
    quotes = [
        q for q in _QUOTE.findall(answer + "\n" + notes_text) if not contains_squashed(pages, q)
    ]
    asked = squash(pages)
    values = {v for v in _VALUE.findall(answer) if squash(v) not in asked}
    kept: float | None = None
    if task.key.key_sentences and notes_text:
        kept = sum(contains_squashed(notes_text, s) for s in task.key.key_sentences) / len(
            task.key.key_sentences
        )
    return TaskScore(
        task_id=task.id,
        facts_right=share_of_facts(answer, task.key.facts),
        missed_facts=tuple(p.id for p in task.key.facts if not has_fact(answer, p)),
        kept_sentences=kept,
        changed_quotes=len(quotes),
        invented_values=len(values),
        false_claims=sum(bool(re.search(p, squash(answer))) for p in task.key.false_claims),
        calc_seconds=calc_seconds,
        seconds=seconds,
        answer_chars=len(answer),
        stopped=stopped,
    )


def aggregate(scores: Sequence[TaskScore]) -> Aggregate:
    """Add up the scores of a plan over a set of tasks."""
    kept = [s.kept_sentences for s in scores if s.kept_sentences is not None]
    return Aggregate(
        tasks=len(scores),
        facts_right=mean(s.facts_right for s in scores) if scores else 0.0,
        kept_sentences=mean(kept) if kept else None,
        changed_quotes=sum(s.changed_quotes for s in scores),
        invented_values=sum(s.invented_values for s in scores),
        false_claims=sum(s.false_claims for s in scores),
        calc_seconds=mean(s.calc_seconds for s in scores) if scores else 0.0,
        answer_chars=mean(s.answer_chars for s in scores) if scores else 0.0,
        stopped=sum(s.stopped is not None for s in scores),
    )


class Goals(BaseModel):
    """The three goals of the spec, judged against FULL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal1_facts: bool
    goal2_clean: bool
    goal3_time: bool
    length_ok: bool


def judge(plan: Aggregate, full: Aggregate, noise: float) -> Goals:
    """Judge a plan against FULL.

    Goal 1: right facts not below FULL by more than the noise. Goal 2: no changed quote and
    no more invented values than FULL. Goal 3: at least 25 percent less time than FULL. A plan
    that wins on quality (more right facts, time at most FULL plus 20 percent) also meets goal 3.
    The answer is at most the mean length of FULL plus 20 percent.
    """
    quality_win = (
        plan.facts_right > full.facts_right and plan.calc_seconds <= full.calc_seconds * 1.2
    )
    return Goals(
        goal1_facts=plan.facts_right >= full.facts_right - noise,
        goal2_clean=plan.changed_quotes == 0 and plan.invented_values <= full.invented_values,
        goal3_time=plan.calc_seconds <= full.calc_seconds * (1 - TIME_SAVING) or quality_win,
        length_ok=plan.answer_chars <= full.answer_chars * LENGTH_SLACK,
    )


def order_key(plan: Aggregate, goals: Goals) -> tuple[bool, bool, float, float]:
    """Return a sort key: the smaller plan is better.

    Order of two plans: goal 2 first, then goal 1 (with the length rule), then the time. A plan
    that misses goal 1 sorts by its facts, so that the closer plan wins.
    """
    meets1 = goals.goal1_facts and goals.length_ok
    time_or_facts = plan.calc_seconds if meets1 else -plan.facts_right
    return (not goals.goal2_clean, not meets1, time_or_facts, -plan.facts_right)
