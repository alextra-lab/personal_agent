"""A fake call function, a fake clock and an invented scenario, for the dry run (FRE-2040).

The dry run goes from phase 0 to the report with no model server. The fake answers by the
``purpose`` tag of each request and never parses a prompt. It can also act on the control
files at scripted points (PAUSE, STOP, HOLD, a note), so that the events of a dry run show them.

Everything here is invented. The tasks are about made-up devices with made-up numbers.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import JsonValue

from scripts.lab.core.score import Pattern
from scripts.lab.core.wire import CallResult, WireCall, est_tokens
from scripts.lab.two_models.plan import Plan
from scripts.lab.two_models.scenario import Cue, ExamRule, Scenario, SearchConfig, Speeds
from scripts.lab.two_models.search import Hit, SearchOutcome
from scripts.lab.two_models.tasks import Entry, Key, Task, TaskSet

_NAMES = ("Quindle", "Marvex", "Tolbrin", "Xantha", "Pelnor", "Dravik", "Osmel", "Ruvane", "Kesdin")
_GOOD_ROLES = (
    "Pick the numbers of the entries that answer the request.",
    "Write the answer to the request from the entries.",
)
_BAD_ROLES = ("Look for the Quindle relay and the number 41 in the entries.",)


class FakeClock:
    """A clock that moves only when the code sleeps or a fake call takes time."""

    def __init__(self) -> None:
        """Start on a fixed day."""
        self.now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
        self.slept = 0.0
        self.on_sleep: list[Callable[[float], None]] = []
        self.on_advance: list[Callable[[], None]] = []

    def __call__(self) -> datetime:
        """Return the fake time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock."""
        self.now += timedelta(seconds=seconds)
        for hook in list(self.on_advance):
            hook()

    async def sleep(self, seconds: float) -> None:
        """Advance the clock, and let the scripted hooks act."""
        self.advance(seconds)
        self.slept += seconds
        for hook in list(self.on_sleep):
            hook(self.slept)


class FakeCopyStep:
    """A fake of master's copy step: it writes the copy file again each time the fake clock moves.

    Set ``frozen`` to stop it, so that the file gets old.
    """

    def __init__(self, path: Path, clock: FakeClock) -> None:
        """Write the file now and follow the clock."""
        self.path = path
        self.clock = clock
        self.frozen = False
        self.seq = 0
        self.touch()
        clock.on_advance.append(self.touch)

    def touch(self) -> None:
        """Write the last copied sequence number, with the modification time of the fake clock."""
        if self.frozen:
            return
        self.seq += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(str(self.seq))
        stamp = self.clock.now.timestamp()
        os.utime(self.path, (stamp, stamp))


class FakeSearch:
    """A fake search function. It never reaches a provider."""

    def __init__(self, exa_cost: float = 0.0103) -> None:
        """Start with no queries."""
        self.queries: list[str] = []
        self.exa_cost = exa_cost

    async def __call__(self, query: str, trace_id: str) -> SearchOutcome:
        """Answer a query with two invented hits."""
        self.queries.append(query)
        hits = (
            Hit(
                title="Harbor committee notes",
                url="https://example.invalid/harbor",
                content="The committee met in spring. " * 40,
                provider="exa",
            ),
            Hit(
                title="Relay history",
                url="https://example.invalid/relay",
                content="Relays were commissioned by committees.",
                provider="brave",
            ),
        )
        return SearchOutcome(
            hits=hits,
            costs={"exa": self.exa_cost, "brave": 0.005},
            hit_counts={"exa": 1, "brave": 1},
        )


def dry_tasks() -> tuple[list[Task], dict[str, tuple[str, str]]]:
    """Build the invented tasks, and a full and a partial answer for each.

    Returns:
        The tasks of the four sets, and ``{task_id: (full answer, partial answer)}``.
    """
    plan: list[tuple[TaskSet, str]] = [
        *[("practice", f"p{i}") for i in range(1, 4)],
        *[("check", f"c{i}") for i in range(1, 3)],
        *[("exam_a", f"a{i}") for i in range(1, 3)],
        *[("exam_b", f"b{i}") for i in range(1, 3)],
    ]
    tasks: list[Task] = []
    answers: dict[str, tuple[str, str]] = {}
    for i, (task_set, task_id) in enumerate(plan):
        name, cap, year = _NAMES[i], 40 + i, 1903 + 10 * i
        entries = (
            f"The {name} relay reports a capacity of {cap} units per cycle.",
            "A note about the weather: the week was calm and dry.",
            f"{name} was commissioned in year {year} by the harbor committee.",
            "Another note: the canteen changed its opening hours.",
            f"A rumor says that the {name} capacity is 99 units. The log does not support it.",
            f"The {name} relay reports a capacity of {cap} units per cycle, as before.",
        )
        key = Key(
            facts=(
                Pattern(
                    id="capacity",
                    any_of=(rf"\b{cap}\b",),
                    good=(f"The capacity is {cap} units.",),
                    bad=(f"The capacity is {cap + 1} units.",),
                ),
                Pattern(
                    id="year",
                    any_of=(rf"\b{year}\b",),
                    good=(f"It was commissioned in {year}.",),
                    bad=(f"It was commissioned in {year + 1}.",),
                ),
            ),
            key_sentences=(entries[0], entries[2]),
            false_claims=(r"\b99\b",),
        )
        short = tuple(Entry(n=n, text=t) for n, t in enumerate(entries[:3], start=1))
        tasks.append(
            Task(
                id=task_id,
                set=task_set,
                kind="fact",
                request=f"What is the capacity of the {name} relay, and when was it commissioned?",
                entries=tuple(Entry(n=n, text=t) for n, t in enumerate(entries, start=1)),
                short_entries=short if task_set == "exam_b" else None,
                key=key,
            )
        )
        answers[task_id] = (
            f"The {name} relay has a capacity of {cap} units. It was commissioned in {year}.",
            f"The {name} relay has a capacity of {cap} units.",
        )
    return tasks, answers


def _step(
    step_id: str, model: str, sees: list[JsonValue], returns: str, **extra: JsonValue
) -> dict[str, JsonValue]:
    return {
        "id": step_id,
        "model": model,
        "role": _GOOD_ROLES[0] if returns == "entry_numbers" else _GOOD_ROLES[1],
        "sees": sees,
        "returns": returns,
        "thinking": False,
        "max_tokens": 1000,
        **extra,
    }


def reader_plan(max_tokens: int = 1000) -> dict[str, JsonValue]:
    """Return a valid plan of two steps, as plain data."""
    return {
        "steps": [
            _step("pick", "qwen4", [{"kind": "request"}, {"kind": "full"}], "entry_numbers"),
            _step(
                "write",
                "glimmer",
                [{"kind": "request"}, {"kind": "part", "from_step": "pick"}],
                "text",
                answer=True,
                max_tokens=max_tokens,
            ),
        ]
    }


def oversize_plan() -> dict[str, JsonValue]:
    """Return a plan with nine steps, which is above the limit of eight."""
    steps: list[JsonValue] = [
        _step(f"s{i}", "qwen4", [{"kind": "request"}], "text") for i in range(8)
    ]
    steps.append(_step("last", "glimmer", [{"kind": "request"}], "text", answer=True))
    return {"steps": steps}


def write_dry_scenario(folder: Path, spend_dir: Path | None = None) -> None:
    """Write an invented scenario folder for the dry run.

    Args:
        folder: The scenario folder.
        spend_dir: When given, the scenario has a ``search`` section and its spend file and
            copy file stand in this folder.
    """
    tasks, _ = dry_tasks()
    (folder / "tasks").mkdir(parents=True, exist_ok=True)
    for task in tasks:
        (folder / "tasks" / f"{task.id}.json").write_text(task.model_dump_json(indent=1))
    scenario = Scenario(
        name="dry-run",
        server_note="Both models run on one local server.",
        present_jobs="Today one model writes the final answer and the other helps.",
        owner_rule="A weakness in one job is a strength in another.",
        cues=(
            Cue(name="Doubt", method="Doubt each claim and rebuild from the sure parts."),
            Cue(name="Trials", method="Make many cheap trials and keep what works."),
        ),
        goals_text="Right facts not below full reading; no changed quote; less time.",
        score_text="A script counts right facts, changed quotes and invented values.",
        seed_plans={"reader": Plan.model_validate(reader_plan())},
        speeds=Speeds(
            read={"glimmer": 200.0, "qwen4": 1000.0}, write={"glimmer": 40.0, "qwen4": 60.0}
        ),
        noise_facts=0.5,
        exam_rule=ExamRule(equal_margin=0.5, behind_margin=1.0),
        phase0_s=36_000,
        time_limit_s=36_000,
        exchange_rounds=1,
        stale_rounds=2,
        darwin_every=2,
        good_roles=_GOOD_ROLES,
        bad_roles=_BAD_ROLES,
        search=SearchConfig(
            spend_file=(spend_dir / "spend.jsonl").resolve(),
            copy_file=(spend_dir / "copy.seq").resolve(),
            notice_usd=0.03,
            hard_limit_usd=10.0,
            max_per_model_phase=2,
        )
        if spend_dir is not None
        else None,
    )
    (folder / "scenario.json").write_text(scenario.model_dump_json(indent=1))


@dataclass
class FakeCalls:
    """The fake call function.

    Attributes:
        clock: The fake clock. A call moves it by the fake duration.
        calls: The number of requests so far.
        counts: The number of requests for each purpose name and model.
        actions: Functions to run after the n-th request of a purpose name, as
            ``(name, n) -> action``. Use them to create or remove control files.
    """

    clock: FakeClock
    practice_ids: tuple[str, ...]
    answers: dict[str, tuple[str, str]]
    calls: int = 0
    counts: dict[tuple[str, str], int] = field(default_factory=dict)
    totals: dict[str, int] = field(default_factory=dict)
    actions: dict[tuple[str, int], Callable[[], None]] = field(default_factory=dict)
    sizes: list[int] = field(default_factory=list)
    search_asks: bool = False
    search: FakeSearch | None = None
    copy_step: FakeCopyStep | None = None

    async def __call__(self, call: WireCall) -> CallResult:
        """Answer one request by its purpose tag."""
        self.calls += 1
        name, *rest = call.purpose.split(":")
        messages = call.body["messages"]
        prompt_tokens = (
            sum(est_tokens(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
            if isinstance(messages, list)
            else 0
        )
        self.sizes.append(prompt_tokens)
        if call.part < call.of_parts - 1:
            return CallResult(
                text="", tokens_in=prompt_tokens, tokens_out=1, seconds=0.01, finish="length"
            )
        key = (name, call.model)
        self.counts[key] = self.counts.get(key, 0) + 1
        self.totals[name] = self.totals.get(name, 0) + 1
        text = self._answer(name, call.model, rest, self.counts[key], self.totals[name])
        if self.search_asks:
            text = self._with_searches(text, name, call.model, self.counts[key], self.totals[name])
        seconds = prompt_tokens / 2000 + est_tokens(text) / 80
        self.clock.advance(seconds)
        result = CallResult(
            text=text,
            tokens_in=prompt_tokens,
            tokens_out=est_tokens(text),
            seconds=round(seconds, 3),
            ttfb=round(prompt_tokens / 2000, 3),
            ttft=round(prompt_tokens / 2000, 3),
        )
        action = self.actions.get((name, self.totals[name]))
        if action:
            action()
        return result

    def _answer(self, name: str, model: str, rest: list[str], nth: int, total: int) -> str:
        first = self.practice_ids[0]
        if name == "plan_step":
            task_id, step_id = rest
            full, partial = self.answers[task_id]
            if step_id == "pick":
                return "[1, 3, 6]"
            return full if step_id == "full" else partial
        if name == "p0_ask":
            return json.dumps(self._probe(model, nth, first))
        if name == "probe":
            return "The value is 42." if rest[0].startswith("g") else "I do not know."
        if name == "p0_profile":
            return json.dumps(
                {
                    "profiles": [
                        {
                            "about": "other",
                            "traits": [{"trait": "t", "evidence": ["g0"], "job": "j"}],
                        }
                    ]
                }
            )
        if name.endswith("_handoff"):
            return json.dumps({"handoff": f"{model}: note for the next phase"})
        if name in ("p1_ideas_plain", "p1_ideas_cues"):
            return json.dumps({"ideas": self._ideas(model, name)})
        if name == "p1_exchange":
            return json.dumps(
                {"message": f"{model}: I read the ideas", "questions": [], "new_ideas": []}
            )
        if name == "p1_rank":
            plans = [{"idea_id": "g2", "plan": reader_plan(1100)}]
            return json.dumps({"ranking": ["g1", "q1", "g2"], "plans": plans})
        if name == "p2_propose":
            return json.dumps(self._propose(total))
        if name == "p2_critic":
            final = "Final proposal of the critic." if nth >= 4 else None
            return json.dumps(
                {
                    "unclear": "u",
                    "can_fail": "f",
                    "counter": "c",
                    "trials": [],
                    "final_proposal": final,
                }
            )
        if name == "p2_final":
            bad = total == 1
            plan = oversize_plan() if bad else reader_plan(1000 + 100 * (total % 4))
            final = "Final proposal of the proposer." if total >= 5 else None
            return json.dumps({"reason": "r", "plan": plan, "final_proposal": final})
        if name == "p2_darwin":
            idea = {
                "title": f"new card {model}",
                "description": "a different way entirely",
                "card": {"each_model_does": "x"},
            }
            return json.dumps({"pattern": "p", "new_ideas": [idea]})
        if name == "p2_stale":
            return json.dumps({"final_proposal": None, "reason": "more rounds"})
        if name == "exam_proposal":
            return json.dumps({"proposal": f"One page from {model}."})
        return f"Answer of {model} to {name}."

    @staticmethod
    def _with_searches(text: str, name: str, model: str, nth: int, total: int) -> str:
        """Add a ``searches`` field to some replies. Most are refused or limited on purpose."""
        ok = {"query": "harbor committee relay commissioning records"}
        leak = {"query": "what is it: the Dravik relay reports a capacity of 45 units per cycle"}
        asks: list[dict[str, str]] = []
        if name == "p0_ask" and nth == 1:
            asks = [ok]  # phase 0: never offered
        elif name == "p1_ideas_plain" and model == "glimmer":
            asks = [ok]  # paid
        elif name == "p1_ideas_cues" and model == "glimmer":
            asks = [leak]  # refused by the query check, and it counts as the second search
        elif name == "p1_exchange" and model == "glimmer":
            asks = [ok, ok, ok]  # over the cap twice, and one more than a reply may hold
        elif name == "p2_propose" and total == 3:
            asks = [ok]  # paid, in phase 2
        elif name in ("p2_final", "exam_proposal", "p1_rank") and nth == 1:
            asks = [ok]  # not offered in these requests
        if not asks:
            return text
        body = json.loads(text)
        body["searches"] = asks
        return json.dumps(body)

    @staticmethod
    def _probe(model: str, nth: int, page: str) -> dict[str, object]:
        if model == "glimmer":
            script: list[dict[str, object]] = [
                {
                    "done": False,
                    "probe": {
                        "target": "other",
                        "area": "copying",
                        "setting": "low",
                        "page": page,
                        "question": "Copy the number 42.",
                        "expected": "42",
                    },
                },
                {
                    "done": False,
                    "probe": {
                        "target": "other",
                        "area": "pages",
                        "setting": "low",
                        "page": "a1",
                        "question": "Read this.",
                        "expected": None,
                    },
                },
                {
                    "done": False,
                    "probe": {
                        "target": "self",
                        "area": "reasoning",
                        "setting": "low",
                        "page": None,
                        "question": "Say hello.",
                        "expected": None,
                    },
                },
            ]
        else:
            script = [
                {
                    "done": False,
                    "probe": {
                        "target": "other",
                        "area": "facts",
                        "setting": "low",
                        "page": None,
                        "question": "Name a planet.",
                        "expected": "seven",
                    },
                },
                {
                    "done": False,
                    "probe": {
                        "target": "self",
                        "area": "speed",
                        "setting": "off",
                        "page": None,
                        "question": "Say hello.",
                        "expected": None,
                    },
                },
            ]
        return script[nth - 1] if nth <= len(script) else {"done": True}

    @staticmethod
    def _ideas(model: str, name: str) -> list[dict[str, object]]:
        p = model[0]
        cue = {"cue": "Doubt"} if name.endswith("cues") else {}
        ideas: list[dict[str, object]] = [
            {
                "title": f"{p} reader",
                "description": f"{model} picks entries first then the other writes",
                "traits": ["speed"],
                "plan": reader_plan(),
                **cue,
            },
            {
                "title": f"{p} card",
                "description": f"{model} proposes a card about checking claims one by one",
                "card": {"each_model_does": "x"},
                **cue,
            },
            {
                "title": f"{p} big",
                "description": f"{model} uses nine steps in a long chain of drafts",
                "plan": oversize_plan(),
                **cue,
            },
        ]
        return ideas if model == "glimmer" else ideas[:2]

    def _propose(self, total: int) -> dict[str, object]:
        body: dict[str, object] = {
            "reason": "r",
            "expect": "e",
            "trials": [],
            "final_proposal": None,
        }
        if total == 1:
            task = self.practice_ids[0]
            body["trials"] = [
                {"task": task, "prompt": "Summarize", "setting": "low"},
                {"task": task, "prompt": "List the numbers", "setting": "low"},
                {"task": task, "prompt": "A third trial", "setting": "low"},
            ]
            body["file_ops"] = [
                {"op": "write_file", "path": "notes.txt", "text": "my notes"},
                {"op": "read_file", "path": "../events.jsonl"},
                {"op": "write_file", "path": "../qwen4/leak.txt", "text": "x"},
                {"op": "read_file", "path": "/etc/hostname"},
                {"op": "read_file", "path": "notes.txt"},
            ]
        return body
