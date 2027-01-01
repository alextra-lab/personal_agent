"""The exam of driver 1 (FRE-2040): FULL, SHORT and the best plan, with the rule fixed before.

Arms: FULL, SHORT (exam B only, on real results) and the best plan by the check set. FULL and
SHORT take the answer settings of the winner, so that a shorter answer alone cannot look like a
gain of the team. Two repetitions with a rotated order. The cache is empty in every request.

* Exam A is scored by script. Lead = the sum over the questions of the winner's right facts
  minus FULL's. The rule (``equal_margin``, ``behind_margin``) comes from the scenario, written
  before the exam. A lead between "equal" and "clearly behind" gets a third repetition.
* Exam B is judged blind by two judges. This stage writes the blind packet only: the answers
  under random labels, and the key in a separate file. It does not judge.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from statistics import mean

from scripts.lab.core.events import sha256_text
from scripts.lab.core.wire import MODEL_NAMES, ModelName
from scripts.lab.two_models.phases import Driver, text_of
from scripts.lab.two_models.plan import Plan, baseline_plan
from scripts.lab.two_models.records import Decision, ExamArm, ExamVerdict, TextPayload
from scripts.lab.two_models.runner import run_on_tasks
from scripts.lab.two_models.scoring import TaskScore
from scripts.lab.two_models.tasks import Task, TaskSet

REPS = 2
MAX_REPS = 3


def decide(
    best: Sequence[TaskScore], full: Sequence[TaskScore], equal_margin: float, behind_margin: float
) -> tuple[float, int, int, Decision]:
    """Apply the rule of exam A to the mean scores of each question.

    Args:
        best: The mean score of the best plan for each question.
        full: The mean score of FULL for each question, in the same order.
        equal_margin: The lead at or below which the arms are equal.
        behind_margin: The lead at or below which the plan is clearly behind.

    Returns:
        The lead, the wins, the losses and the decision.
    """
    diffs = [b.facts_right - f.facts_right for b, f in zip(best, full, strict=True)]
    lead = sum(diffs)
    wins, losses = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
    if lead >= equal_margin and wins > losses:
        decision: Decision = "ahead"
    elif lead <= -behind_margin and losses > wins:
        decision = "behind"
    elif abs(lead) <= equal_margin:
        decision = "equal"
    else:
        decision = "between"
    return lead, wins, losses, decision


def _mean_scores(arms: Sequence[ExamArm]) -> list[TaskScore]:
    """Average the facts of the repetitions for each task, keeping the first score's other fields."""
    out: list[TaskScore] = []
    for i, first in enumerate(arms[0].scores):
        facts = mean(a.scores[i].facts_right for a in arms)
        out.append(first.model_copy(update={"facts_right": facts}))
    return out


async def _arm(
    driver: Driver, task_set: TaskSet, rep: int, name: str, plan: Plan, tasks: Sequence[Task]
) -> ExamArm:
    async def make() -> ExamArm:
        answers: dict[str, str] = {}
        scores = await run_on_tasks(
            driver.runner, driver.run.events, plan, tasks, task_set, answers=answers
        )
        return ExamArm(task_set=task_set, rep=rep, arm=name, scores=tuple(scores), answers=answers)

    return await driver.run.item(f"exam/{task_set}/{rep}/{name}", ExamArm, make)


async def run_exam(driver: Driver) -> dict[str, ExamVerdict | None]:
    """Run exam A and exam B, write the blind packet, and collect the proposals.

    Args:
        driver: The driver after phase 2.

    Returns:
        The verdict of exam A, under the key ``a``. It is ``None`` when no plan ran on the
        check tasks, or when the scenario has no exam A tasks.

    Raises:
        StopRun: The owner's ``STOP`` file stands.
    """
    best = driver.best_plan()
    like = best.plan if best else None
    tokens = driver.loaded.scenario.baseline_answer_tokens
    plans: dict[str, Plan] = {"full": baseline_plan("full", like, tokens)}
    if best:
        plans["best"] = best.plan
    verdict: ExamVerdict | None = None
    arms_a: dict[str, list[ExamArm]] = {}
    exam_a = driver.loaded.of("exam_a")
    rule = driver.loaded.scenario.exam_rule
    if exam_a:
        rep = 0
        while rep < MAX_REPS:
            rep += 1
            names = list(plans)
            rotated = names[rep % len(names) :] + names[: rep % len(names)]
            for name in rotated:
                arms_a.setdefault(name, []).append(
                    await _arm(driver, "exam_a", rep, name, plans[name], exam_a)
                )
            if "best" not in plans or rep < REPS:
                continue
            lead, wins, losses, decision = decide(
                _mean_scores(arms_a["best"]),
                _mean_scores(arms_a["full"]),
                rule.equal_margin,
                rule.behind_margin,
            )
            verdict = ExamVerdict(
                lead=round(lead, 4),
                wins=wins,
                losses=losses,
                decision=decision,
                reps=rep,
            )
            if decision != "between":
                break
    await _exam_b(driver, plans, like)
    await _proposals(driver, verdict)
    return {"a": verdict}


async def _exam_b(driver: Driver, plans: dict[str, Plan], like: Plan | None) -> None:
    exam_b = driver.loaded.of("exam_b")
    if not exam_b:
        return
    arms = dict(plans)
    arms["short"] = baseline_plan("short", like, driver.loaded.scenario.baseline_answer_tokens)
    packet: dict[str, dict[str, str]] = {}
    key: dict[str, dict[str, str]] = {}
    for rep in range(1, REPS + 1):
        names = list(arms)
        rotated = names[rep % len(names) :] + names[: rep % len(names)]
        for name in rotated:
            arm = await _arm(driver, "exam_b", rep, name, arms[name], exam_b)
            for task_id, answer in arm.answers.items():
                label = sha256_text(f"{driver.run.events.run_id}/{name}/{task_id}/{rep}")[:10]
                packet[label] = {"task": task_id, "answer": answer}
                key[label] = {"arm": name, "rep": str(rep)}
    write_blind_packet(driver.run.dir, packet, key)


def write_blind_packet(
    run_dir: Path, packet: dict[str, dict[str, str]], key: dict[str, dict[str, str]]
) -> None:
    """Write the blind packet and its key, both in the order of the labels.

    The labels are hashes. Their order does not follow the order of the arms, so the packet
    does not show which answers came from the same arm.
    """
    folder = run_dir / "exam_b"
    folder.mkdir(exist_ok=True)
    blind = dict(sorted(packet.items()))
    (folder / "blind.json").write_text(json.dumps(blind, ensure_ascii=False, indent=1))
    keyed = {label: key[label] for label in blind}
    (folder / "key.json").write_text(json.dumps(keyed, ensure_ascii=False, indent=1))


async def _proposals(driver: Driver, verdict: ExamVerdict | None) -> None:
    results = (
        f"exam A: lead {verdict.lead}, decision {verdict.decision}"
        if verdict
        else "no exam A verdict"
    )
    for model in MODEL_NAMES:

        async def make(m: ModelName = model) -> TextPayload:
            prompt = driver.book.exam_proposal(m, results, driver.notes)
            reply = await driver.ask(m, prompt, phase="exam", required=("proposal",))
            return TextPayload(text=text_of(reply.data, "proposal", reply.text))

        await driver.run.item(f"exam/proposal/{model}", TextPayload, make)
