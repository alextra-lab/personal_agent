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

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from scripts.lab.core.cooling import CoolingConfig
from scripts.lab.core.score import self_check
from scripts.lab.core.wire import PART_TOKENS, ModelName
from scripts.lab.two_models.plan import (
    DEFAULT_BASELINE_TOKENS,
    MAX_STEP_TOKENS,
    MIN_STEP_TOKENS,
    Plan,
    check_plan,
)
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


#: The highest limit that a scenario may name. A larger number is a typing error.
MAX_LIMIT_USD = 50.0


class SearchConfig(BaseModel):
    """Web search and its spend guard (stage 2). No model sees this section.

    The owner raises a limit by editing ``notice_usd`` or ``hard_limit_usd``. These two fields
    are left out of the scenario hash, so an edit does not stop a second start of a run. Every
    other field is in the hash: a new spend file would reset the spend.

    Attributes:
        spend_file: The ONE spend file of the experiment, shared by every run of it. Absolute.
        copy_file: The file that master's copy step writes. Absolute.
        notice_usd: The spend at which a notice event is written.
        hard_limit_usd: The spend at which the search tool makes no paid call.
        max_per_model_phase: The most paid searches of one model in one phase of one run.
        copy_max_age_s: The oldest copy file that lets a paid call go ahead.
        reserve_margin: The reservation is the list price of one search times this number.
        max_results: The most hits that a model reads for one query.
        hit_chars: The most characters of the excerpt of one hit.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    spend_file: Path
    copy_file: Path
    notice_usd: float = Field(default=5.0, gt=0, le=MAX_LIMIT_USD, allow_inf_nan=False)
    hard_limit_usd: float = Field(default=10.0, gt=0, le=MAX_LIMIT_USD, allow_inf_nan=False)
    max_per_model_phase: int = Field(default=5, ge=1)
    copy_max_age_s: float = Field(default=900.0, gt=0, le=86_400, allow_inf_nan=False)
    reserve_margin: float = Field(default=2.0, ge=1, le=10, allow_inf_nan=False)
    max_results: int = Field(default=6, ge=1)
    hit_chars: int = Field(default=700, ge=100)

    @field_validator("spend_file", "copy_file")
    @classmethod
    def _absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("the path must be absolute, so that every run finds the same file")
        return value

    @model_validator(mode="after")
    def _notice_below_limit(self) -> SearchConfig:
        if self.notice_usd > self.hard_limit_usd:
            raise ValueError("notice_usd is above hard_limit_usd")
        return self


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
    part_tokens: int = Field(default=PART_TOKENS, ge=2_000)  # new tokens of one request
    baseline_answer_tokens: int = Field(
        default=DEFAULT_BASELINE_TOKENS, ge=MIN_STEP_TOKENS, le=MAX_STEP_TOKENS
    )
    plan_terms_file: Path | None = None  # terms that a role text must not hold; else the pages
    search: SearchConfig | None = None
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
    plan_terms: tuple[str, ...] | None = None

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
        The scenario, its tasks, its term list (when it names one) and the hash of all files.

    Raises:
        ScenarioError: A check failed.
    """
    raw = (folder / "scenario.json").read_bytes()
    scenario = Scenario.model_validate_json(raw)
    # The two limits of the search section are not part of the hash: the owner raises a limit by
    # editing them, and a second start of a run must still go on. The paths and the caps are
    # part of it, so that a new spend file cannot reset the spend of an experiment.
    fixed = json.loads(raw)
    if isinstance(fixed.get("search"), dict):
        fixed["search"] = {
            k: v for k, v in fixed["search"].items() if k not in ("notice_usd", "hard_limit_usd")
        }
    hasher = hashlib.sha256(json.dumps(fixed, sort_keys=True).encode("utf-8"))
    tasks: dict[TaskSet, list[Task]] = {}
    for path in sorted((folder / "tasks").glob("*.json")):
        data = path.read_bytes()
        hasher.update(data)
        task = Task.model_validate(json.loads(data))
        tasks.setdefault(task.set, []).append(task)
    plan_terms: tuple[str, ...] | None = None
    if scenario.plan_terms_file is not None:
        listed = folder / scenario.plan_terms_file  # an absolute path stays as it is
        try:
            data = listed.read_bytes()
        except OSError as exc:
            raise ScenarioError(f"the term list {listed.name} cannot be read") from exc
        hasher.update(data)
        plan_terms = tuple(t.strip() for t in data.decode("utf-8").splitlines() if t.strip())
        if not plan_terms:
            raise ScenarioError(f"the term list {listed.name} is empty")
    loaded = LoadedScenario(
        scenario=scenario,
        tasks={k: tuple(v) for k, v in tasks.items()},
        digest=hasher.hexdigest(),
        plan_terms=plan_terms,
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
