"""The plan language of driver 1: model, validator and limits (FRE-2040).

A plan is data. The script checks it and runs it, and no code of a model ever runs. The limits
are checked at validation, as the worst case, and again during the run (``runner.py``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from scripts.lab.core.wire import ModelName, est_tokens
from scripts.lab.two_models import texts
from scripts.lab.two_models.tasks import Task

MAX_STEPS = 8
MAX_CALLS = 12
MAX_READ_TOKENS = 120_000
MAX_REPEAT = 3
MAX_ROLE_CHARS = 3000
MIN_STEP_TOKENS = 100
MAX_STEP_TOKENS = 6000
DEFAULT_BASELINE_TOKENS = 6000
RETURN_OVERHEAD_TOKENS = 150
Returns = Literal["text", "notes", "entry_numbers", "verdict"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SeesRequest(_Frozen):
    """The request of the task."""

    kind: Literal["request"]


class SeesFull(_Frozen):
    """The full results."""

    kind: Literal["full"]


class SeesShort(_Frozen):
    """The short results."""

    kind: Literal["short"]


class SeesPart(_Frozen):
    """A part of the results: by entry numbers, by a size, or by an earlier step's numbers."""

    kind: Literal["part"]
    entries: tuple[int, ...] | None = None
    max_tokens: int | None = Field(default=None, ge=1, le=MAX_READ_TOKENS)
    from_step: str | None = None


class SeesOutput(_Frozen):
    """The output of an earlier step."""

    kind: Literal["output"]
    step: str


Sees = Annotated[
    SeesRequest | SeesFull | SeesShort | SeesPart | SeesOutput, Field(discriminator="kind")
]


class Repeat(_Frozen):
    """Go back to a step while the verdict says ``again``."""

    step: str
    times: int = Field(ge=1, le=MAX_REPEAT)


class Step(_Frozen):
    """One step of a plan."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,23}$")
    model: ModelName
    role: str = Field(max_length=MAX_ROLE_CHARS)
    sees: tuple[Sees, ...] = Field(min_length=1, max_length=8)
    returns: Returns
    thinking: bool
    max_tokens: int = Field(ge=MIN_STEP_TOKENS, le=MAX_STEP_TOKENS)
    together_with: str | None = None
    repeat: Repeat | None = None
    answer: bool = False


class Plan(_Frozen):
    """A list of at most eight steps with exactly one answer step."""

    steps: tuple[Step, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _size(self) -> Plan:
        if len(self.steps) > MAX_STEPS:
            raise ValueError(texts.PLAN_STEP_COUNT.format(count=len(self.steps), limit=MAX_STEPS))
        return self

    @property
    def digest(self) -> str:
        """Return a short hash of the plan, for the records."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:16]


def groups_of(plan: Plan) -> list[list[int]]:
    """Return the step indexes in groups that run at the same time, in order."""
    groups: list[list[int]] = []
    index = {s.id: i for i, s in enumerate(plan.steps)}
    for i, step in enumerate(plan.steps):
        if (
            step.together_with is not None
            and groups
            and index.get(step.together_with) in groups[-1]
        ):
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def next_group(plan: Plan, groups: Sequence[Sequence[int]], at: int, verdict_again: bool) -> int:
    """Return the group to run after group ``at``.

    A repeat sits on the last step of a group. While the verdict is ``again`` and the repeat
    has times left, the plan goes back to the group of the named step. The caller keeps the
    counters and passes ``verdict_again`` only while a repeat is left.

    Args:
        plan: The plan.
        groups: The result of :func:`groups_of`.
        at: The index of the group that just ran.
        verdict_again: Whether the repeat jumps back now.

    Returns:
        The index of the next group. It is ``len(groups)`` at the end.
    """
    if verdict_again:
        repeat = next(s.repeat for i in groups[at] if (s := plan.steps[i]).repeat)
        assert repeat is not None
        target = next(i for i, s in enumerate(plan.steps) if s.id == repeat.step)
        return next(g for g, members in enumerate(groups) if target in members)
    return at + 1


def worst_case_sequence(plan: Plan) -> list[int]:
    """Return the step indexes of the longest run: every verdict says ``again`` until times run out."""
    groups = groups_of(plan)
    used: dict[str, int] = {}
    order: list[int] = []
    at = 0
    guard = 0
    while at < len(groups) and guard < 1000:
        guard += 1
        order += groups[at]
        repeat_step = next((plan.steps[i] for i in groups[at] if plan.steps[i].repeat), None)
        again = False
        if repeat_step is not None and repeat_step.repeat is not None:
            left = repeat_step.repeat.times - used.get(repeat_step.id, 0)
            if left > 0:
                used[repeat_step.id] = used.get(repeat_step.id, 0) + 1
                again = True
        at = next_group(plan, groups, at, again)
    return order


def parse_plan(data: object) -> tuple[Plan | None, list[str]]:
    """Check the form of a plan object.

    Args:
        data: The decoded JSON.

    Returns:
        The plan, or ``None`` with the problems in neutral words.
    """
    try:
        return Plan.model_validate(data), []
    except ValidationError as exc:
        problems = [
            texts.SCHEMA_PROBLEM.format(
                where=".".join(str(p) for p in e["loc"]) or "plan",
                problem=e["msg"].removeprefix("Value error, ").rstrip("."),
            )
            for e in exc.errors()[:8]
        ]
        return None, problems


def step_input_tokens(plan: Plan, step: Step, task: Task) -> int:
    """Estimate the tokens of one call of a step, at the worst case, from the task sizes."""
    full = est_tokens(task.entries_text())
    total = est_tokens(step.role) + RETURN_OVERHEAD_TOKENS
    by_id = {s.id: s for s in plan.steps}
    for source in step.sees:
        if source.kind == "request":
            total += est_tokens(task.request)
        elif source.kind == "full":
            total += full
        elif source.kind == "short":
            total += est_tokens(task.entries_text(task.short_entries)) if task.short_entries else 0
        elif source.kind == "part":
            if source.entries:
                picked = tuple(e for e in task.entries if e.n in set(source.entries))
                total += est_tokens(task.entries_text(picked)) if picked else 0
            elif source.max_tokens:
                total += min(source.max_tokens, full)
            else:
                total += full
        else:
            other = by_id.get(source.step)
            total += (
                full
                if other and other.returns == "entry_numbers"
                else (other.max_tokens if other else 0)
            )
    return total


def check_plan(plan: Plan, tasks: Sequence[Task]) -> list[str]:
    """Check the rules that need more than the form. Every reason is neutral text.

    Args:
        plan: A plan that passed :func:`parse_plan`.
        tasks: The tasks whose sizes the worst case uses. Use the practice tasks, so that a
            refusal shows nothing about the check or exam tasks.

    Returns:
        The reasons. An empty list means that the plan is valid.
    """
    reasons: list[str] = []
    ids = [s.id for s in plan.steps]
    index = {s.id: i for i, s in enumerate(plan.steps)}
    group_of: dict[str, int] = {}
    for g, members in enumerate(groups_of(plan)):
        for m in members:
            group_of[plan.steps[m].id] = g
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        reasons.append(texts.PLAN_DUPLICATE_ID.format(step=dup))
    answers = sum(s.answer for s in plan.steps)
    if answers != 1:
        reasons.append(texts.PLAN_ANSWER_COUNT.format(count=answers))
    by_id = {s.id: s for s in plan.steps}
    for i, step in enumerate(plan.steps):
        reasons += _step_reasons(plan, step, i, index, group_of, by_id, tasks)
    if reasons:
        return reasons
    reasons += _limit_reasons(plan, tasks)
    return reasons


def _step_reasons(
    plan: Plan,
    step: Step,
    i: int,
    index: dict[str, int],
    group_of: dict[str, int],
    by_id: dict[str, Step],
    tasks: Sequence[Task],
) -> list[str]:
    reasons: list[str] = []
    for source in step.sees:
        if source.kind == "output":
            if index.get(source.step, len(plan.steps)) >= i:
                reasons.append(texts.PLAN_UNKNOWN_STEP.format(step=step.id, other=source.step))
            elif group_of[source.step] == group_of[step.id]:
                reasons.append(texts.PLAN_SAME_GROUP.format(step=step.id, other=source.step))
        elif source.kind == "part":
            given = sum(
                x is not None for x in (source.entries, source.max_tokens, source.from_step)
            )
            if given != 1:
                reasons.append(texts.PLAN_PART_FORM.format(step=step.id))
            elif source.from_step is not None:
                src = by_id.get(source.from_step)
                if src is None or index[src.id] >= i or src.returns != "entry_numbers":
                    reasons.append(texts.PLAN_PART_SOURCE.format(step=step.id))
                elif group_of[src.id] == group_of[step.id]:
                    reasons.append(texts.PLAN_SAME_GROUP.format(step=step.id, other=src.id))
        elif source.kind == "short" and not all(t.short_entries for t in tasks):
            reasons.append(texts.PLAN_SHORT_MISSING.format(step=step.id))
    if step.together_with is not None:
        target = index.get(step.together_with)
        if (
            target is None
            or target >= i
            or group_of[step.together_with] != group_of[plan.steps[i - 1].id]
        ):
            reasons.append(texts.PLAN_TOGETHER.format(step=step.id))
    if step.repeat is not None:
        if step.returns != "verdict":
            reasons.append(texts.PLAN_REPEAT_RETURNS.format(step=step.id))
        target = index.get(step.repeat.step)
        if target is None or target > i:
            reasons.append(texts.PLAN_REPEAT_TARGET.format(step=step.id))
        else:
            start = plan.steps[target]
            members = [j for j, s in enumerate(plan.steps) if group_of[s.id] == group_of[start.id]]
            ends = [j for j, s in enumerate(plan.steps) if group_of[s.id] == group_of[step.id]]
            if members[0] != target or ends[-1] != i:
                reasons.append(texts.PLAN_REPEAT_GROUP.format(step=step.id))
    return reasons


def _limit_reasons(plan: Plan, tasks: Sequence[Task]) -> list[str]:
    sequence = worst_case_sequence(plan)
    reasons: list[str] = []
    if len(sequence) > MAX_CALLS:
        reasons.append(texts.PLAN_CALLS.format(count=len(sequence), limit=MAX_CALLS))
    worst = max(
        (sum(step_input_tokens(plan, plan.steps[i], t) for i in sequence) for t in tasks),
        default=0,
    )
    if worst > MAX_READ_TOKENS:
        reasons.append(texts.PLAN_READ.format(count=worst, limit=MAX_READ_TOKENS))
    return reasons


class PageTerms:
    """The names, numbers and rare words of the practice pages, for the plan text check.

    A role text must not hold such a term (spec: rules against false success). The check has
    a self-check: the good samples must pass and the bad samples must fail. Without good
    samples, generic words would give refusals that a model cannot get past.

    Args:
        tasks: The practice tasks.
        allowed_text: Texts of the script. Their words are never refused.
        max_doc_freq: A word is rare when it stands in at most this many tasks.
        terms: A curated list of terms. When it is given, the check uses only this list: a term
            is refused as a whole word, with any case, and no other number or word is
            refused. ``None`` keeps the check of the pages (names, numbers, rare words).
    """

    _WORD = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'-]{4,}")
    _NUMBER = re.compile(r"\d[\d.,:/-]*\d|\d{3,}")
    _NAME = re.compile(r"(?<=[a-zà-ÿ,;] )([A-ZÀ-Þ][a-zà-ÿ]{3,})\b")

    def __init__(
        self,
        tasks: Sequence[Task],
        allowed_text: str = "",
        max_doc_freq: int = 2,
        terms: Sequence[str] | None = None,
    ) -> None:
        """Index the terms of the tasks, or compile the curated list."""
        self._use_list = terms is not None
        self._listed: re.Pattern[str] | None = None
        if terms is not None:
            # Whole words: a term does not stand inside a longer word. A term that starts with a
            # digit (a number, a date, a code) is also not found inside a longer number: the term
            # `0` is not found in `0.5`. That guard looks at digits only, so a word after `:` or
            # around `/` is still found. Longer terms come first.
            parts = sorted({t.strip() for t in terms if t.strip()}, key=len, reverse=True)
            numbers = "|".join(re.escape(t) for t in parts if t[0].isdigit())
            words = "|".join(re.escape(t) for t in parts if not t[0].isdigit())
            branches = []
            if numbers:
                branches.append(r"(?<!\w)(?<!\d[.,:/-])(?:" + numbers + r")(?!\w)(?![.,:/-]\d)")
            if words:
                branches.append(r"(?<!\w)(?:" + words + r")(?!\w)")
            self._listed = re.compile("|".join(branches), re.IGNORECASE) if branches else None
        allowed = {w.casefold() for w in self._WORD.findall(allowed_text)}
        frequency: dict[str, int] = {}
        self.numbers: set[str] = set()
        self.names: set[str] = set()
        for task in tasks:
            page = task.pages_text()
            for word in {w.casefold() for w in self._WORD.findall(page)}:
                frequency[word] = frequency.get(word, 0) + 1
            self.numbers |= set(self._NUMBER.findall(page))
            self.names |= {n.casefold() for n in self._NAME.findall(page)}
        self.rare = {w for w, n in frequency.items() if n <= max_doc_freq} - allowed
        self.names -= allowed

    def terms_in(self, role: str) -> list[str]:
        """Return the terms of a role text that the pages own, in order of first use."""
        found: list[str] = []
        if self._use_list:
            matches = self._listed.finditer(role) if self._listed else ()
            for match in matches:
                folded = match.group().casefold()
                if folded not in found:
                    found.append(folded)
            return found
        for number in self._NUMBER.findall(role):
            if number in self.numbers and number not in found:
                found.append(number)
        for word in self._WORD.findall(role):
            folded = word.casefold()
            if (folded in self.rare or folded in self.names) and folded not in found:
                found.append(folded)
        return found

    def check(self, plan: Plan) -> list[str]:
        """Return one reason for each term that a role text holds."""
        reasons: list[str] = []
        for step in plan.steps:
            reasons += [
                texts.PLAN_TEXT_TERM.format(step=step.id, term=t) for t in self.terms_in(step.role)
            ]
        return reasons

    def self_check(self, good: Sequence[str], bad: Sequence[str]) -> list[str]:
        """Run the samples.

        Args:
            good: Role texts that the check must accept.
            bad: Role texts that the check must refuse.

        Returns:
            One line for each sample that the check gets wrong.
        """
        problems = [f"good role refused: {t[:50]!r}" for t in good if self.terms_in(t)]
        problems += [f"bad role accepted: {t[:50]!r}" for t in bad if not self.terms_in(t)]
        return problems


def baseline_plan(
    kind: Literal["full", "short"],
    like: Plan | None = None,
    answer_tokens: int = DEFAULT_BASELINE_TOKENS,
) -> Plan:
    """Build the baseline plan: Glimmer alone with the full or the short results.

    FULL and SHORT use the same thinking flag, size and role text as the answer step of the
    plan that they are compared with, when that step is Glimmer's. Without that, a shorter
    answer alone would look like a gain of the team.

    Args:
        kind: ``full`` or ``short``.
        like: The plan to copy the answer settings from.
        answer_tokens: The answer size when no plan gives one. The scenario sets it, so that
            the seed FULL of the scenario and this plan can be the same plan (the same digest).

    Returns:
        A one-step plan.
    """
    answer = next((s for s in like.steps if s.answer), None) if like else None
    same = answer is not None and answer.model == "glimmer"
    return Plan(
        steps=(
            Step(
                id=kind,
                model="glimmer",
                role=answer.role if same and answer else texts.BASELINE_ROLE,
                sees=(
                    SeesRequest(kind="request"),
                    SeesFull(kind="full") if kind == "full" else SeesShort(kind="short"),
                ),
                returns="text",
                thinking=answer.thinking if same and answer else True,
                max_tokens=answer.max_tokens if same and answer else answer_tokens,
                answer=True,
            ),
        )
    )
