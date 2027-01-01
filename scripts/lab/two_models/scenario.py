"""The scenario of driver 1: what the models may see, and how the run behaves (FRE-2040).

A scenario is a folder outside the repository: ``scenario.json`` and ``tasks/*.json``. The
scenario file has two kinds of field:

* **Parts of the model view**: ``server_note``, ``present_jobs``, ``owner_rule``, ``cues``,
  ``goals_text``, ``score_text``, ``seed_plans``. Only these (and the practice tasks) can reach
  a model prompt. ``view.py`` builds every prompt from them.
* **Run parameters** that no model sees: speeds, time limits, the noise, the exam rule.

The file has ``extra="forbid"``, so a section that must never reach the models cannot sit in it
by accident: an unknown field is an error.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from scripts.lab.core.cooling import CoolingConfig
from scripts.lab.core.score import self_check
from scripts.lab.core.wire import ModelName
from scripts.lab.two_models.plan import Plan, check_plan
from scripts.lab.two_models.tasks import Task, TaskSet


class Cue(BaseModel):
    """A way to think, as one sentence of method."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    method: str


class Speeds(BaseModel):
    """Fixed speeds for the calculated time, in tokens a second. A step of the plan measures them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    read: dict[ModelName, float]
    write: dict[ModelName, float]


class ExamRule(BaseModel):
    """The rule of exam A, written down before the exam."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    equal_margin: float = Field(ge=0)
    behind_margin: float = Field(ge=0)


class Scenario(BaseModel):
    """The scenario file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    # --- parts of the model view ---
    server_note: str
    present_jobs: str
    owner_rule: str
    cues: tuple[Cue, ...]
    goals_text: str
    score_text: str
    seed_plans: dict[str, Plan]
    # --- run parameters, never shown ---
    speeds: Speeds
    noise_facts: float = Field(ge=0)
    exam_rule: ExamRule
    phase0_s: int = Field(default=3600, gt=0)
    time_limit_s: int = Field(default=21_600, gt=0)
    exchange_rounds: int = Field(default=2, ge=1)
    stale_rounds: int = Field(default=6, ge=1)
    darwin_every: int = Field(default=4, ge=1)
    cooling: CoolingConfig = Field(default_factory=CoolingConfig)
    good_roles: tuple[str, ...] = ()
    bad_roles: tuple[str, ...] = ()


class ScenarioError(ValueError):
    """The scenario folder breaks a rule."""


class LoadedScenario(BaseModel):
    """A scenario with its tasks and a hash of its files."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: Scenario
    tasks: dict[TaskSet, tuple[Task, ...]]
    digest: str

    def of(self, task_set: TaskSet) -> tuple[Task, ...]:
        """Return the tasks of a set."""
        return self.tasks.get(task_set, ())


def load_scenario(folder: Path) -> LoadedScenario:
    """Read a scenario folder and check it.

    Checks: the patterns of every key pass their samples, the entries are numbered, the seed
    plans are valid on the practice tasks.

    Args:
        folder: The scenario folder.

    Returns:
        The scenario, its tasks and the hash of all files.

    Raises:
        ScenarioError: A check failed.
    """
    raw = (folder / "scenario.json").read_bytes()
    scenario = Scenario.model_validate_json(raw)
    hasher = hashlib.sha256(raw)
    tasks: dict[TaskSet, list[Task]] = {}
    for path in sorted((folder / "tasks").glob("*.json")):
        data = path.read_bytes()
        hasher.update(data)
        task = Task.model_validate(json.loads(data))
        tasks.setdefault(task.set, []).append(task)
    loaded = LoadedScenario(
        scenario=scenario,
        tasks={k: tuple(v) for k, v in tasks.items()},
        digest=hasher.hexdigest(),
    )
    problems = [
        p
        for t in sum((list(v) for v in loaded.tasks.values()), [])
        for p in self_check(t.key.facts)
    ]
    practice = loaded.of("practice")
    if not practice:
        problems.append("the scenario has no practice tasks")
    for name, plan in scenario.seed_plans.items():
        problems += [f"seed plan {name}: {r}" for r in check_plan(plan, practice)]
    if problems:
        raise ScenarioError("\n".join(problems))
    return loaded
