"""The plan runner of driver 1 (FRE-2040).

Runs a plan on a task: the steps in order, the steps of a group at the same time, a ``repeat``
while a verdict says ``again``. The limits of the plan language are checked again DURING the
run, before each group of calls: a plan that would pass a limit is stopped there and scored on
what it gave. The runner copies the original text of the entries that a step returns by number,
so a copied quote cannot change.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Coroutine, Sequence
from typing import TypeVar

import structlog
from pydantic import BaseModel, ConfigDict

from scripts.lab.core.caller import Caller, CallFailed
from scripts.lab.core.control import StopRun
from scripts.lab.core.events import EventLog, TaskRunDone
from scripts.lab.core.jsonio import extract_json
from scripts.lab.core.wire import CallResult, Catalog
from scripts.lab.two_models.plan import (
    MAX_CALLS,
    MAX_READ_TOKENS,
    Plan,
    Step,
    groups_of,
    next_group,
    step_input_tokens,
)
from scripts.lab.two_models.scenario import Speeds
from scripts.lab.two_models.scoring import TaskScore, score_task
from scripts.lab.two_models.tasks import Task, TaskSet
from scripts.lab.two_models.view import PromptBook

log = structlog.get_logger(__name__)
T = TypeVar("T")


class TaskRun(BaseModel):
    """What a plan gave on one task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    plan_hash: str
    calls: int
    tokens_read: int
    tokens_out: int
    calc_seconds: float
    seconds: float
    stopped: str | None
    answer: str
    notes_text: str


async def gather_all(coros: Sequence[Coroutine[object, object, T]]) -> list[T]:
    """Run coroutines at the same time. A ``STOP`` in one of them stops all of them."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(c) for c in coros]
    except BaseExceptionGroup as group_error:
        # A raise inside ``except*`` would wrap the error in a new group. Unwrap by hand, so
        # that the caller sees a StopRun or a CallFailed as itself.
        leaves = _leaves(group_error)
        for kind in (StopRun, CallFailed):
            found = next((e for e in leaves if isinstance(e, kind)), None)
            if found is not None:
                raise found from None
        raise
    return [t.result() for t in tasks]


def _leaves(error: BaseException) -> list[BaseException]:
    """Return the errors inside a (nested) exception group, or the error itself."""
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaves(inner)]
    return [error]


def parse_entry_numbers(text: str, task: Task) -> tuple[int, ...]:
    """Read entry numbers from a reply: a JSON list, or any integers in the text."""
    value, _ = extract_json(text)
    raw = [v for v in value if isinstance(v, int)] if isinstance(value, list) else []
    if not raw:
        raw = [int(m) for m in re.findall(r"\d+", text)]
    valid = {e.n for e in task.entries}
    seen: list[int] = []
    for n in raw:
        if n in valid and n not in seen:
            seen.append(n)
    return tuple(seen)


def parse_verdict(text: str) -> tuple[bool, str]:
    """Read a verdict. Returns whether it says ``again``, and the reason."""
    value, _ = extract_json(text)
    if isinstance(value, dict):
        verdict = str(value.get("verdict", "")).lower()
        return verdict == "again", str(value.get("reason", ""))
    return bool(re.search(r"\bagain\b", text.lower())), text[:200]


class PlanRunner:
    """Runs plans on tasks through the caller.

    Args:
        caller: The gated model caller.
        catalog: The catalog.
        book: The prompt book.
        events: The event log.
        speeds: The fixed speeds for the calculated time.
    """

    def __init__(
        self, caller: Caller, catalog: Catalog, book: PromptBook, events: EventLog, speeds: Speeds
    ) -> None:
        """Hold the parts."""
        self._caller = caller
        self._catalog = catalog
        self._book = book
        self._events = events
        self._speeds = speeds

    async def run_task(self, plan: Plan, task: Task) -> TaskRun:
        """Run a plan on one task.

        Args:
            plan: A valid plan.
            task: The task.

        Returns:
            What the plan gave. ``stopped`` says which limit ended it early, or ``None``.

        Raises:
            StopRun: The owner's ``STOP`` file stands.
        """
        groups = groups_of(plan)
        outputs: dict[str, str] = {}
        selected: dict[str, tuple[int, ...]] = {}
        used: dict[str, int] = {}
        calls = tokens_read = tokens_out = 0
        calc = real = 0.0
        stopped: str | None = None
        at = 0
        while at < len(groups):
            members = [plan.steps[i] for i in groups[at]]
            if calls + len(members) > MAX_CALLS:
                stopped = "calls"
                break
            estimate = sum(step_input_tokens(plan, s, task) for s in members)
            if tokens_read + estimate > MAX_READ_TOKENS:
                stopped = "tokens"
                break
            results = await gather_all([self._one(s, task, outputs, selected) for s in members])
            calls += len(members)
            group_calc = 0.0
            for step, result in zip(members, results, strict=True):
                tokens_read += result.tokens_in
                tokens_out += result.tokens_out
                group_calc = max(group_calc, self._calc(step, result))
                self._store(step, result, task, outputs, selected)
            calc += group_calc
            real += max(r.seconds for r in results)
            if tokens_read > MAX_READ_TOKENS:
                stopped = "tokens"
                break
            again = False
            stepper = next((s for s in members if s.repeat), None)
            if stepper is not None and stepper.repeat is not None:
                says_again, _ = parse_verdict(outputs[stepper.id])
                if says_again and used.get(stepper.id, 0) < stepper.repeat.times:
                    used[stepper.id] = used.get(stepper.id, 0) + 1
                    again = True
            at = next_group(plan, groups, at, again)
        answer_step = next(s for s in plan.steps if s.answer)
        # A plan that stopped before its answer step has no answer. The output of another step
        # is not the answer, so it is not scored as one.
        answer = outputs.get(answer_step.id, "")
        notes = "\n".join(t for step_id, t in outputs.items() if step_id != answer_step.id)
        run = TaskRun(
            task_id=task.id,
            plan_hash=plan.digest,
            calls=calls,
            tokens_read=tokens_read,
            tokens_out=tokens_out,
            calc_seconds=round(calc, 3),
            seconds=round(real, 3),
            stopped=stopped,
            answer=answer,
            notes_text=notes,
        )
        if stopped:
            log.info("lab_plan_stopped", plan=plan.digest, task=task.id, limit=stopped)
        return run

    def _calc(self, step: Step, result: CallResult) -> float:
        return (
            result.tokens_in / self._speeds.read[step.model]
            + result.tokens_out / self._speeds.write[step.model]
        )

    async def _one(
        self,
        step: Step,
        task: Task,
        outputs: dict[str, str],
        selected: dict[str, tuple[int, ...]],
    ) -> CallResult:
        prompt = self._book.plan_step(step, task, outputs, selected)
        return await self._caller.call(
            purpose=f"plan_step:{task.id}:{step.id}",
            prompt_name=prompt.name,
            model=step.model,
            setting=self._catalog.thinking_setting(step.model, thinking=step.thinking),
            messages=prompt.messages(),
            max_tokens=step.max_tokens,
        )

    @staticmethod
    def _store(
        step: Step,
        result: CallResult,
        task: Task,
        outputs: dict[str, str],
        selected: dict[str, tuple[int, ...]],
    ) -> None:
        if step.returns == "entry_numbers":
            numbers = parse_entry_numbers(result.text, task)
            selected[step.id] = numbers
            outputs[step.id] = task.entries_text(tuple(e for e in task.entries if e.n in numbers))
        else:
            outputs[step.id] = result.text


async def run_on_tasks(
    runner: PlanRunner,
    events: EventLog,
    plan: Plan,
    tasks: Sequence[Task],
    task_set: TaskSet,
    answers: dict[str, str] | None = None,
) -> list[TaskScore]:
    """Run a plan on tasks one after the other, score each run and write its event.

    Args:
        runner: The plan runner.
        events: The event log.
        plan: A valid plan.
        tasks: The tasks, in order.
        task_set: The set name, for the event.
        answers: When given, filled with the answer of each task (for the blind exam packet).

    Returns:
        One score for each task, in order.
    """
    scores: list[TaskScore] = []
    for task in tasks:
        run = await runner.run_task(plan, task)
        score = score_task(
            task,
            answer=run.answer,
            notes_text=run.notes_text,
            calc_seconds=run.calc_seconds,
            seconds=run.seconds,
            stopped=run.stopped,
        )
        events.emit(
            TaskRunDone(
                plan_hash=run.plan_hash,
                task_id=task.id,
                task_set=task_set,
                calls=run.calls,
                tokens_read=run.tokens_read,
                tokens_out=run.tokens_out,
                calc_seconds=run.calc_seconds,
                seconds=run.seconds,
                stopped=run.stopped,
                facts_right=score.facts_right,
            )
        )
        scores.append(score)
        if answers is not None:
            answers[task.id] = run.answer
    return scores
