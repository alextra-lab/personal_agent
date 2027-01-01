"""Phases 0, 1 and 2 of driver 1 (FRE-2040).

Phase 0: the models explore each other with probes. Phase 1: ideas. Phase 2: rounds that test
and improve plans. Each step of a phase is an item of the run. A second start replays the
items that are done from their stored payloads and goes on at the first item that is not.

What ends the run: the owner's ``STOP`` file, the final proposal of both models, or the time
limit of the scenario. Nothing else does.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

import structlog
from pydantic import JsonValue

from scripts.lab.core.caller import new_nonce  # noqa: F401 - re-exported for the exam
from scripts.lab.core.events import (
    FileOp,
    MacState,
    Message,
    PhaseEnded,
    PhaseStarted,
    PlanChecked,
    Probe,
    RoundEnded,
    RoundScored,
    RoundStarted,
    RunEnded,
    preview,
    sha256_text,
)
from scripts.lab.core.jsonio import extract_json
from scripts.lab.core.run import Run
from scripts.lab.core.score import contains_squashed
from scripts.lab.core.wire import MODEL_NAMES, Catalog, ModelName, est_tokens
from scripts.lab.two_models import texts
from scripts.lab.two_models.fileops import run_file_ops
from scripts.lab.two_models.plan import PageTerms, Plan, baseline_plan, check_plan, parse_plan
from scripts.lab.two_models.records import (
    Empty,
    Idea,
    IdeaBatch,
    Phase1Summary,
    ProbeRecord,
    RankRecord,
    RoundRecord,
    ScoredPlan,
    TextPayload,
    TimePayload,
    TrialRecord,
    TurnRecord,
    distinct_count,
    feedback_text,
    ideas_text,
    merge_ranking,
    probe_line,
    table_text,
    totals_text,
)
from scripts.lab.two_models.runner import PlanRunner, run_on_tasks
from scripts.lab.two_models.scenario import LoadedScenario, ScenarioError
from scripts.lab.two_models.scoring import Aggregate, aggregate, judge, order_key
from scripts.lab.two_models.search import QueryCheck, SearchFn, SearchTool, list_price_usd
from scripts.lab.two_models.view import (
    PROBE_LIMIT_OTHER,
    PROBE_LIMIT_SELF,
    PROBE_PAGE_LIMIT,
    PROBE_TOKENS_IN,
    PROBE_TOKENS_OUT,
    TRIAL_LIMIT,
    Prompt,
    PromptBook,
    ViewParts,
    notes_block,
    other_of,
)

log = structlog.get_logger(__name__)
DISCUSS_TOKENS = 8000
REPAIRS = 2
HISTORY_ROUNDS = 3
Data = dict[str, JsonValue]
IdeaHalf = Literal["plain", "cues", "exchange", "darwin"]


@dataclass(frozen=True)
class Reply:
    """A reply of a model: its text, its JSON object and the problems that remain."""

    text: str
    data: Data
    problems: tuple[str, ...]


def text_of(data: Data, key: str, default: str = "") -> str:
    """Return a string field of a reply, or the default."""
    value = data.get(key)
    return value if isinstance(value, str) else default


def items_of(data: Data, key: str) -> list[JsonValue]:
    """Return a list field of a reply, or an empty list."""
    value = data.get(key)
    return value if isinstance(value, list) else []


@dataclass
class State:
    """What the driver has learned so far. It is rebuilt from the stored payloads."""

    probes: list[ProbeRecord] = field(default_factory=list)
    refusals: dict[str, list[str]] = field(default_factory=dict)
    finished0: set[str] = field(default_factory=set)
    profiles: dict[str, str] = field(default_factory=dict)
    handoffs: dict[str, str] = field(default_factory=dict)
    ideas: list[Idea] = field(default_factory=list)
    ranked: tuple[str, ...] = ()
    rounds: list[RoundRecord] = field(default_factory=list)
    plans: dict[str, ScoredPlan] = field(default_factory=dict)
    full_practice: Aggregate | None = None
    full_check: Aggregate | None = None
    best: ScoredPlan | None = None
    best_key: tuple[bool, bool, float, float] | None = None
    finals: dict[str, str] = field(default_factory=dict)
    last_message: dict[str, str] = field(default_factory=dict)
    pending_files: dict[str, list[str]] = field(default_factory=dict)
    pending_search: dict[str, list[str]] = field(default_factory=dict)
    end_reason: str | None = None
    stale_noticed: int = 0


def _check_key(plan: ScoredPlan) -> tuple[bool, bool, float, float]:
    """Return the order key of a plan on the check tasks."""
    assert plan.check is not None and plan.check_goals is not None
    return order_key(plan.check, plan.check_goals)


def size_refusal(question: str, page_text: str | None, pages_used: int) -> str | None:
    """Check the size rule of a probe. Returns the neutral refusal, or ``None`` when it is fine.

    A probe holds at most ``PROBE_TOKENS_IN`` tokens. A probe may attach one whole practice
    page. Then the limit grows by the size of the page, and the asker may send at most
    ``PROBE_PAGE_LIMIT`` such probes.

    Args:
        question: The question of the probe.
        page_text: The text of the attached page, or ``None``.
        pages_used: How many probes with a page the asker sent before.
    """
    if page_text is not None and pages_used >= PROBE_PAGE_LIMIT:
        return texts.PROBE_PAGE_LIMIT.format(limit=PROBE_PAGE_LIMIT)
    page_tokens = est_tokens(page_text) if page_text else 0
    size = est_tokens(question) + page_tokens
    limit = PROBE_TOKENS_IN + page_tokens
    if size > limit:
        return texts.PROBE_SIZE.format(count=size, limit=limit)
    return None


class Driver:
    """Runs the phases of driver 1.

    Args:
        run: The run parts.
        loaded: The scenario and its tasks.
        catalog: The catalog.
        parts: The allow-listed view parts.
        runner: The plan runner.
        search_fn: Runs one paid search. It is needed when the scenario has a ``search``
            section. Only this driver holds it: the plan runner and the exam runner do not.
    """

    def __init__(
        self,
        run: Run,
        loaded: LoadedScenario,
        catalog: Catalog,
        parts: ViewParts,
        runner: PlanRunner,
        search_fn: SearchFn | None = None,
    ) -> None:
        """Build the prompt book, the plan text check and the search tool."""
        self.run = run
        self.loaded = loaded
        self.catalog = catalog
        self.parts = parts
        self.book = PromptBook(parts)
        self.runner = runner
        self.state = State()
        self.practice = loaded.of("practice")
        self._baseline_tokens = loaded.scenario.baseline_answer_tokens
        self.check = loaded.of("check")
        allowed = " ".join(
            [
                parts.sheet,
                parts.goals_text,
                parts.score_text,
                texts.PLAN_LANGUAGE,
                texts.task_form(),
            ]
            + [c.method for c in parts.cues]
            + [
                texts.__dict__[n]
                for n in dir(texts)
                if n.isupper() and isinstance(texts.__dict__[n], str)
            ]
        )
        self.terms = PageTerms(self.practice, allowed, terms=loaded.plan_terms)
        problems = self.terms.self_check(loaded.scenario.good_roles, loaded.scenario.bad_roles)
        if problems:
            raise ScenarioError("the plan text check fails its samples: " + "; ".join(problems))
        self.search: SearchTool | None = None
        config = loaded.scenario.search
        if config is not None:
            if search_fn is None:
                raise ScenarioError("the scenario has a search section and no search function")
            self.search = SearchTool(
                run,
                config,
                search_fn,
                QueryCheck([*loaded.of("exam_a"), *loaded.of("exam_b")], allowed),
                list_price_usd() * config.reserve_margin,
            )

    # ---------------------------------------------------------------- shared helpers ------
    @property
    def notes(self) -> str:
        """The notes of the owner, as text for a prompt."""
        return notes_block(self.run.control.delivered)

    async def once(self, item_id: str, make: Callable[[], None]) -> None:
        """Run a side effect once, across starts."""

        async def _do() -> Empty:
            make()
            return Empty()

        await self.run.item(item_id, Empty, _do)

    def _emit_message(self, phase: str, round_no: int, author: str, to: str, text: str) -> None:
        self.run.events.emit(
            Message(
                phase=phase,
                round=round_no,
                author=author,
                to=to,
                text_hash=self.run.events.blob(text),
                preview=preview(text),
            )
        )
        self.state.last_message[author] = text

    def _file_ops(self, model: ModelName, data: Data) -> None:
        def record(op: Literal["write", "read"], path: str, ok: bool, reason: str) -> None:
            self.run.events.emit(
                FileOp(model=model, op=op, path=path, ok=ok, reason=reason), durable=not ok
            )

        results = self.state.pending_files.setdefault(model, [])
        results.extend(run_file_ops(self.run.box(model), items_of(data, "file_ops"), record))

    async def ask(
        self,
        model: ModelName,
        prompt: Prompt,
        *,
        phase: str,
        round_no: int = 0,
        required: Sequence[str] = (),
        validate: Callable[[Data], list[str]] | None = None,
        setting: str | None = None,
        to: str | None = None,
    ) -> Reply:
        """Ask a model for a JSON reply. Bad replies get up to two neutral repair requests.

        Args:
            model: The model to ask.
            prompt: The prompt.
            phase: The phase name, for the record.
            round_no: The round number, for the record.
            required: Fields that the JSON object must have.
            validate: Returns problems of the content, for example of a plan.
            setting: A setting of the model. The default is its default effort.
            to: The receiver in the chat record.

        Returns:
            The last reply, and the problems that remain (empty when it is fine).

        Raises:
            StopRun: The owner's ``STOP`` file stands.
        """
        messages = prompt.messages()
        held = self.state.pending_files.pop(model, [])
        held_search = self.state.pending_search.pop(model, [])
        for head, lines in (
            (texts.FILE_RESULTS_HEAD, held),
            (texts.SEARCH_RESULTS_HEAD, held_search),
        ):
            if lines:
                messages[-1] = messages[-1].model_copy(
                    update={
                        "content": messages[-1].content + "\n\n" + head + "\n" + "\n".join(lines)
                    }
                )
        chosen = setting or self.catalog.thinking_setting(model, thinking=True)
        text, data, problems = "", {}, ["no reply"]
        for _attempt in range(REPAIRS + 1):
            result = await self.run.caller.call(
                purpose=f"{prompt.name}:{model}",
                prompt_name=prompt.name,
                model=model,
                setting=chosen,
                messages=messages,
                max_tokens=DISCUSS_TOKENS,
            )
            text = result.text
            self._emit_message(phase, round_no, model, to or other_of(model), text)
            value, problem = extract_json(text)
            data = value if isinstance(value, dict) else {}
            if not isinstance(value, dict):
                problems = [texts.NOT_JSON.format(problem=problem)]
            else:
                problems = [texts.MISSING_FIELD.format(field=f) for f in required if f not in data]
                if validate and not problems:
                    problems = validate(data)
            if not problems:
                break
            messages = [
                *messages,
                messages[-1].model_copy(update={"role": "assistant", "content": text}),
                messages[-1].model_copy(
                    update={
                        "role": "user",
                        "content": texts.REPAIR.format(problem="\n".join(problems)),
                    }
                ),
            ]
        self._file_ops(model, data)
        await self._searches(model, phase, data, offered=prompt.search)
        return Reply(text=text, data=data, problems=tuple(problems))

    async def _searches(self, model: ModelName, phase: str, data: Data, *, offered: bool) -> None:
        """Run the searches that a reply asked for. The results go into the next prompt."""
        requests = items_of(data, "searches")
        if not requests or self.search is None:
            return
        held = self.state.pending_search.setdefault(model, [])
        held.extend(await self.search.handle(model, phase, requests, offered=offered))

    def check_plan_data(self, raw: JsonValue | None, by: str) -> tuple[Plan | None, list[str]]:
        """Validate a plan: form, rules, limits, and the text check against the practice pages."""
        digest = sha256_text(json.dumps(raw, sort_keys=True, default=str))[:16]
        plan, problems = parse_plan(raw)
        if plan is not None:
            digest = plan.digest
            problems = check_plan(plan, self.practice)
            if not problems:
                problems = self.terms.check(plan)
        self.run.events.emit(
            PlanChecked(plan_hash=digest, by=by, ok=not problems, reasons=tuple(problems)),
            durable=bool(problems),
        )
        return (plan if not problems else None), problems

    # ---------------------------------------------------------------- the whole run -------
    async def phases(self) -> str:
        """Run phases 0, 1 and 2 and return the reason that phase 2 ended.

        Raises:
            StopRun: The owner's ``STOP`` file stands.
        """
        await self.phase0()
        await self.phase1()
        return await self.phase2()

    async def _start_phase(self, phase: str) -> float:
        started = await self.run.item(f"{phase}/start", TimePayload, self._mark(phase))
        return started.at_s

    def _mark(self, phase: str) -> Callable[[], Awaitable[TimePayload]]:
        async def make() -> TimePayload:
            self.run.events.emit(PhaseStarted(phase=phase), durable=True)
            return TimePayload(at_s=self.run.elapsed_s())

        return make

    async def _end_phase(self, phase: str, handoff_prompt: Callable[[ModelName], Prompt]) -> None:
        for model in MODEL_NAMES:

            async def make(m: ModelName = model) -> TextPayload:
                reply = await self.ask(m, handoff_prompt(m), phase=phase, required=("handoff",))
                return TextPayload(text=text_of(reply.data, "handoff", reply.text))

            note = await self.run.item(f"{phase}/handoff/{model}", TextPayload, make)
            self.state.handoffs[f"{phase}:{model}"] = note.text

        async def wait() -> Empty:
            await self.run.control.phase_end(phase)
            self.run.events.emit(PhaseEnded(phase=phase), durable=True)
            return Empty()

        await self.run.item(f"{phase}/end", Empty, wait)

    # ---------------------------------------------------------------- phase 0 ------------
    def _history(self, asker: str) -> str:
        rows = [probe_line(p) for p in self.state.probes if p.asker == asker]
        rows += self.state.refusals.get(asker, [])
        return "\n\n".join(rows) or "(no probes yet)"

    def _used(self, asker: str) -> tuple[int, int]:
        mine = [p for p in self.state.probes if p.asker == asker]
        return sum(p.target != asker for p in mine), sum(p.target == asker for p in mine)

    async def phase0(self) -> None:
        """Phase 0: the models probe each other, then write a found profile and a handoff note."""
        start = await self._start_phase("phase0")
        turn = 0
        while True:
            asker = MODEL_NAMES[turn % 2]

            async def make(t: int = turn, a: ModelName = asker, s: float = start) -> TurnRecord:
                return await self._p0_turn(t, a, s)

            record = await self.run.item(f"phase0/turn/{turn}", TurnRecord, make)
            if record.probe:
                self.state.probes.append(record.probe)
            if record.refusal:
                self.state.refusals.setdefault(record.asker, []).append(record.refusal)
            if record.done:
                self.state.finished0.add(record.asker)
            if not record.more:
                break
            turn += 1
        for model in MODEL_NAMES:

            async def profile(m: ModelName = model) -> TextPayload:
                prompt = self.book.p0_profile(m, self._history(m), self.notes)
                reply = await self.ask(m, prompt, phase="phase0", required=("profiles",))
                return TextPayload(text=reply.text)

            found = await self.run.item(f"phase0/profile/{model}", TextPayload, profile)
            self.state.profiles[model] = found.text
        await self._end_phase("phase0", lambda m: self.book.p0_handoff(m, self.notes))

    def _exhausted(self, model: str) -> bool:
        other, mine = self._used(model)
        return model in self.state.finished0 or (
            other >= PROBE_LIMIT_OTHER and mine >= PROBE_LIMIT_SELF
        )

    async def _p0_turn(self, turn: int, asker: ModelName, start: float) -> TurnRecord:
        probe: ProbeRecord | None = None
        refusal: str | None = None
        done = self._exhausted(asker)
        if not done:
            used_other, used_self = self._used(asker)
            prompt = self.book.p0_ask(
                asker,
                used_other,
                used_self,
                self._history(asker),
                self.notes,
                [t.id for t in self.practice],
            )
            reply = await self.ask(asker, prompt, phase="phase0", round_no=turn, required=("done",))
            done = reply.data.get("done") is True
            spec = reply.data.get("probe")
            if not done and isinstance(spec, dict):
                probe, refusal = await self._run_probe(turn, asker, spec)
            elif not done:
                refusal = texts.MISSING_FIELD.format(field="probe")
            if refusal:
                self._emit_message("phase0", turn, "script", asker, refusal)
        finished = set(self.state.finished0) | ({asker} if done else set())
        more = (
            not all(m in finished or self._exhausted_with(m, probe, asker) for m in MODEL_NAMES)
            and self.run.elapsed_s() - start < self.loaded.scenario.phase0_s
        )
        return TurnRecord(
            turn=turn, asker=asker, done=done, probe=probe, refusal=refusal, more=more
        )

    def _exhausted_with(self, model: str, probe: ProbeRecord | None, asker: str) -> bool:
        other, mine = self._used(model)
        if probe is not None and model == asker:
            other += probe.target != asker
            mine += probe.target == asker
        return other >= PROBE_LIMIT_OTHER and mine >= PROBE_LIMIT_SELF

    async def _run_probe(
        self, turn: int, asker: ModelName, spec: Data
    ) -> tuple[ProbeRecord | None, str | None]:
        which = text_of(spec, "target")
        if which not in ("other", "self"):
            return None, texts.PROBE_TARGET
        target: ModelName = asker if which == "self" else other_of(asker)
        used_other, used_self = self._used(asker)
        if (which == "self" and used_self >= PROBE_LIMIT_SELF) or (
            which == "other" and used_other >= PROBE_LIMIT_OTHER
        ):
            return None, texts.PROBE_LIMIT.format(
                limit=PROBE_LIMIT_SELF if which == "self" else PROBE_LIMIT_OTHER
            )
        question = text_of(spec, "question").strip()
        if not question:
            return None, texts.PROBE_EMPTY
        allowed = self.parts.settings[target]
        setting = text_of(spec, "setting") or self.catalog.thinking_setting(target, thinking=True)
        if setting not in allowed:
            return None, texts.PROBE_SETTING.format(
                setting=setting[:40], model=target, allowed=", ".join(allowed)
            )
        page_id = spec.get("page")
        page_text: str | None = None
        if isinstance(page_id, str):
            task = next((t for t in self.practice if t.id == page_id), None)
            if task is None:
                return None, texts.PROBE_PAGE.format(page=page_id[:40])
            page_text = task.request + "\n" + task.entries_text()
        pages_used = sum(1 for p in self.state.probes if p.asker == asker and p.page is not None)
        refusal = size_refusal(question, page_text, pages_used)
        if refusal:
            return None, refusal
        expected = text_of(spec, "expected").strip() or None
        probe_id = f"{asker[0]}{turn}"
        expected_hash = self.run.events.blob(expected) if expected else None
        prompt = self.book.probe_target(question, page_text)
        result = await self.run.caller.call(
            purpose=f"probe:{probe_id}",
            prompt_name=prompt.name,
            model=target,
            setting=setting,
            messages=prompt.messages(),
            max_tokens=PROBE_TOKENS_OUT,
        )
        self._emit_message("phase0", turn, target, asker, result.text)
        passed = contains_squashed(result.text, expected) if expected else None
        record = ProbeRecord(
            probe_id=probe_id,
            asker=asker,
            target=target,
            area=text_of(spec, "area")[:80],
            setting=setting,
            page=page_id if isinstance(page_id, str) else None,
            question=question,
            expected=expected,
            answer=result.text,
            verified=expected is not None,
            passed=passed,
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
            seconds=result.seconds,
            tok_per_s=result.tok_per_s,
        )
        self.run.events.emit(
            Probe(
                probe_id=probe_id,
                asker=asker,
                target=target,
                area=record.area,
                setting=setting,
                expected_hash=expected_hash,
                verified=record.verified,
                passed=passed,
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                seconds=result.seconds,
                tok_per_s=result.tok_per_s,
            )
        )
        return record, None

    # ---------------------------------------------------------------- phase 1 ------------
    def _profiles_text(self) -> str:
        return "\n".join(f"Found by {m}: {t}" for m, t in self.state.profiles.items())

    def _handoffs_text(self, phase: str) -> str:
        return "\n".join(
            f"Handoff note of {m}: {self.state.handoffs.get(f'{phase}:{m}', '')}"
            for m in MODEL_NAMES
        )

    def _parse_ideas(
        self, data: Data, author: ModelName, half: IdeaHalf, key: str = "ideas"
    ) -> tuple[Idea, ...]:
        made: list[Idea] = []
        count = sum(i.author == author for i in self.state.ideas)
        for raw in items_of(data, key):
            if not isinstance(raw, dict):
                continue
            count += 1
            plan: Plan | None = None
            problems: list[str] = []
            raw_plan = raw.get("plan")
            if raw_plan:
                plan, problems = self.check_plan_data(raw_plan, author)
            card = raw.get("card")
            made.append(
                Idea(
                    id=f"{author[0]}{count}",
                    author=author,
                    half=half,
                    cue=text_of(raw, "cue") or None,
                    title=text_of(raw, "title")[:200],
                    description=text_of(raw, "description")[:2000],
                    traits=tuple(str(t)[:100] for t in items_of(raw, "traits")),
                    plan=plan,
                    raw_plan=json.dumps(raw_plan)[:6000] if raw_plan and plan is None else None,
                    plan_problems=tuple(problems),
                    card={str(k): str(v)[:1000] for k, v in card.items()}
                    if isinstance(card, dict)
                    else None,
                )
            )
        return tuple(made)

    async def phase1(self) -> None:
        """Phase 1: each model writes ideas alone, then they read, combine and rank them."""
        await self._start_phase("phase1")
        profiles, handoffs = self._profiles_text(), self._handoffs_text("phase0")
        halves: tuple[tuple[IdeaHalf, Callable[..., Prompt]], ...] = (
            ("plain", self.book.p1_ideas_plain),
            ("cues", self.book.p1_ideas_cues),
        )
        for half, builder in halves:
            for model in MODEL_NAMES:

                async def make(
                    m: ModelName = model, h: IdeaHalf = half, b: Callable[..., Prompt] = builder
                ) -> IdeaBatch:
                    reply = await self.ask(
                        m, b(m, profiles, handoffs, self.notes), phase="phase1", required=("ideas",)
                    )
                    return IdeaBatch(ideas=self._parse_ideas(reply.data, m, h))

                batch = await self.run.item(f"phase1/ideas/{half}/{model}", IdeaBatch, make)
                self.state.ideas += batch.ideas
        for k in range(self.loaded.scenario.exchange_rounds):
            for model in MODEL_NAMES:

                async def exchange(m: ModelName = model) -> IdeaBatch:
                    prompt = self.book.p1_exchange(
                        m,
                        ideas_text(self.state.ideas),
                        self.state.last_message.get(other_of(m), "(nothing yet)"),
                        self.notes,
                    )
                    reply = await self.ask(m, prompt, phase="phase1", required=("message",))
                    return IdeaBatch(
                        ideas=self._parse_ideas(reply.data, m, "exchange", "new_ideas"),
                        message=text_of(reply.data, "message", reply.text),
                    )

                batch = await self.run.item(f"phase1/exchange/{k}/{model}", IdeaBatch, exchange)
                self.state.ideas += batch.ideas
                self.state.last_message[model] = batch.message or self.state.last_message.get(
                    model, ""
                )
            await self._round_end("phase1", k + 1)
        rankings: list[Sequence[str]] = []
        for model in MODEL_NAMES:

            async def rank(m: ModelName = model) -> RankRecord:
                prompt = self.book.p1_rank(m, ideas_text(self.state.ideas), self.notes)
                reply = await self.ask(m, prompt, phase="phase1", required=("ranking",))
                ids = tuple(str(i) for i in items_of(reply.data, "ranking"))
                return RankRecord(model=m, ranking=ids, ideas=self._attach_plans(reply.data, m))

            ranked = await self.run.item(f"phase1/rank/{model}", RankRecord, rank)
            rankings.append(ranked.ranking)
            self._replace_ideas(ranked.ideas)
        known = [i.id for i in self.state.ideas]
        order = merge_ranking(rankings, known)

        async def summary() -> Phase1Summary:
            distinct = {
                f"{a}:{h}": distinct_count(
                    [i for i in self.state.ideas if i.author == a and i.half == h]
                )
                for a in MODEL_NAMES
                for h in ("plain", "cues")
            }
            return Phase1Summary(ranked=order, distinct=distinct)

        self.state.ranked = (await self.run.item("phase1/summary", Phase1Summary, summary)).ranked
        await self._end_phase("phase1", lambda m: self.book.p1_handoff(m, self.notes))

    def _attach_plans(self, data: Data, author: ModelName) -> tuple[Idea, ...]:
        """Give a plan from a ranking reply to the idea that lacks a valid plan."""
        changed: list[Idea] = []
        for raw in items_of(data, "plans"):
            if not isinstance(raw, dict):
                continue
            idea = next((i for i in self.state.ideas if i.id == raw.get("idea_id")), None)
            if idea is None or idea.plan is not None:
                continue
            plan, problems = self.check_plan_data(raw.get("plan"), author)
            if plan is not None:
                changed.append(idea.model_copy(update={"plan": plan, "plan_problems": ()}))
            else:
                changed.append(idea.model_copy(update={"plan_problems": tuple(problems)}))
        return tuple(changed)

    def _replace_ideas(self, changed: Sequence[Idea]) -> None:
        by_id = {i.id: i for i in changed}
        self.state.ideas = [by_id.get(i.id, i) for i in self.state.ideas]

    # ---------------------------------------------------------------- phase 2 ------------
    def _seed_plans(self) -> list[tuple[str, Plan]]:
        seeds = [("full", baseline_plan("full", answer_tokens=self._baseline_tokens))]
        # A seed plan equal to one that is already in the list (the same digest) is not run twice.
        seeds += [
            (name, plan)
            for name, plan in self.parts.seed_plans.items()
            if plan.digest != seeds[0][1].digest
        ]
        top = [
            i
            for i in (
                next((x for x in self.state.ideas if x.id == r), None) for r in self.state.ranked
            )
            if i is not None and i.plan is not None
        ][:3]
        seeds += [(f"idea {i.id}", i.plan) for i in top if i.plan is not None]
        return seeds

    async def _score(self, name: str, plan: Plan) -> ScoredPlan:
        """Run a plan on the practice tasks. A plan that ran before is not run again."""
        cached = self.state.plans.get(plan.digest)
        if cached is not None:
            return cached.model_copy(update={"name": name})
        practice = await run_on_tasks(self.runner, self.run.events, plan, self.practice, "practice")
        agg = aggregate(practice)
        goals = judge(agg, self.state.full_practice or agg, self.loaded.scenario.noise_facts)
        return ScoredPlan(
            name=name,
            plan=plan,
            practice=agg,
            practice_goals=goals,
            practice_tasks=tuple(practice),
            check=None,
            check_goals=None,
        )

    async def _add_check(self, scored: ScoredPlan) -> ScoredPlan:
        """Run a plan on the check tasks, when it has not run there yet."""
        if scored.check is not None or not self.check:
            return scored
        checked = await run_on_tasks(self.runner, self.run.events, scored.plan, self.check, "check")
        agg = aggregate(checked)
        goals = judge(agg, self.state.full_check or agg, self.loaded.scenario.noise_facts)
        return scored.model_copy(update={"check": agg, "check_goals": goals})

    def _apply(self, record: RoundRecord) -> None:
        """Fold a finished round or seed into the state."""
        self.state.rounds.append(record)
        for model, text in record.finals.items():
            if text:
                self.state.finals[model] = text
        scored = record.scored
        if scored is None:
            return
        self.state.plans[scored.plan.digest] = scored
        if scored.name == "full" and self.state.full_practice is None:
            self.state.full_practice, self.state.full_check = scored.practice, scored.check
        if record.new_best:
            self.state.best = scored
            self.state.best_key = order_key(scored.practice, scored.practice_goals)

    def _is_new_best(self, scored: ScoredPlan) -> bool:
        if scored.name == "full":
            return True
        key = order_key(scored.practice, scored.practice_goals)
        return self.state.best_key is None or key < self.state.best_key

    async def _seed(self, name: str, plan: Plan) -> RoundRecord:
        scored = await self._score(name, plan)
        new_best = self._is_new_best(scored)
        if new_best:
            scored = await self._add_check(scored)
        self._emit_scored(0, scored, new_best)
        return RoundRecord(
            n=0,
            proposer="script",
            reason="seed",
            expect="",
            critic="",
            trials=(),
            problems=(),
            scored=scored,
            new_best=new_best,
            transcript=f"seed {name}",
            finals={},
        )

    def _emit_scored(self, n: int, scored: ScoredPlan, new_best: bool) -> None:
        self.run.events.emit(
            RoundScored(
                round=n,
                plan_hash=scored.plan.digest,
                task_set="practice",
                facts_right=scored.practice.facts_right,
                changed_quotes=scored.practice.changed_quotes,
                invented_values=scored.practice.invented_values,
                calc_seconds=scored.practice.calc_seconds,
                new_best=new_best,
            )
        )

    def _history_text(self) -> str:
        rounds = [r for r in self.state.rounds if r.n > 0][-HISTORY_ROUNDS:]
        return "\n\n".join(r.transcript for r in rounds) or "(no rounds yet)"

    def _table(self) -> str:
        last = max((r.n for r in self.state.rounds), default=0)
        return table_text(self.state.rounds, full_plans_from=max(1, last - 5))

    def _time_limit(self) -> int:
        return self.run.control.time_limit_s or self.loaded.scenario.time_limit_s

    async def phase2(self) -> str:
        """Phase 2: test and improve, round after round.

        Returns:
            ``final_proposal`` or ``time_limit``.

        Raises:
            StopRun: The owner's ``STOP`` file stands.
        """
        await self._start_phase("phase2")
        for name, plan in self._seed_plans():

            async def seed(label: str = name, plan_: Plan = plan) -> RoundRecord:
                return await self._seed(label, plan_)

            record = await self.run.item(f"phase2/seed/{name.replace(' ', '_')}", RoundRecord, seed)
            self._apply(record)
        n = 0
        reason: Literal["final_proposal", "time_limit"]
        stale_after = self.loaded.scenario.stale_rounds
        while True:
            n += 1
            item = f"phase2/round/{n}"
            if item not in self.run.done and self.run.elapsed_s() >= self._time_limit():
                reason = "time_limit"
                break
            if item not in self.run.done:
                self.run.events.emit(RoundStarted(phase="phase2", round=n))

            async def one_round(k: int = n) -> RoundRecord:
                return await self._round(k)

            record = await self.run.item(item, RoundRecord, one_round)
            self._apply(record)
            await self._round_tail(n)
            if len(self.state.finals) == len(MODEL_NAMES) and all(self.state.finals.values()):
                reason = "final_proposal"
                break
            since = n - max((r.n for r in self.state.rounds if r.new_best), default=0)
            if since and since % stale_after == 0 and since > self.state.stale_noticed:
                self.state.stale_noticed = since
                await self._stale(n, since)
                if len(self.state.finals) == len(MODEL_NAMES):
                    reason = "final_proposal"
                    break
        self.state.end_reason = reason

        def announce() -> None:
            self.run.events.emit(RunEnded(reason=reason), durable=True)

        await self.once("phase2/run_end", announce)
        await self._end_phase("phase2", lambda m: self.book.p2_handoff(m, self.notes))
        return reason

    async def _round_end(self, phase: str, n: int) -> None:
        """Read HOLD and the notes at the end of a round, once across starts."""

        async def tail() -> Empty:
            await self.run.control.round_end(phase, n)
            self.run.events.emit(RoundEnded(phase=phase, round=n))
            speed = self.run.caller.last_speed
            self.run.events.emit(
                MacState(
                    glimmer_tok_per_s=speed.get("glimmer"),
                    qwen4_tok_per_s=speed.get("qwen4"),
                    paused=self.run.control.paused,
                )
            )
            return Empty()

        await self.run.item(f"{phase}/round/{n}/end", Empty, tail)

    async def _round_tail(self, n: int) -> None:
        await self._round_end("phase2", n)
        if n % self.loaded.scenario.darwin_every == 0:
            for model in MODEL_NAMES:

                async def darwin(m: ModelName = model, k: int = n) -> IdeaBatch:
                    prompt = self.book.p2_darwin(
                        m,
                        self._table(),
                        ideas_text(self.state.ideas),
                        self._history_text(),
                        self.notes,
                    )
                    reply = await self.ask(
                        m, prompt, phase="phase2", round_no=k, required=("new_ideas",)
                    )
                    return IdeaBatch(
                        ideas=self._parse_ideas(reply.data, m, "darwin", "new_ideas"),
                        message=text_of(reply.data, "pattern"),
                    )

                batch = await self.run.item(f"phase2/darwin/{n}/{model}", IdeaBatch, darwin)
                self.state.ideas += batch.ideas

    async def _stale(self, n: int, count: int) -> None:
        for model in MODEL_NAMES:

            async def ask_one(m: ModelName = model) -> TextPayload:
                prompt = self.book.p2_stale(
                    m,
                    count,
                    self._table(),
                    ideas_text(self.state.ideas),
                    self._history_text(),
                    self.notes,
                )
                reply = await self.ask(m, prompt, phase="phase2", round_no=n)
                return TextPayload(text=text_of(reply.data, "final_proposal"))

            said = await self.run.item(f"phase2/stale/{n}/{model}", TextPayload, ask_one)
            if said.text:
                self.state.finals[model] = said.text

    async def _trials(
        self, sender: ModelName, data: Data, n: int, used: list[TrialRecord]
    ) -> list[TrialRecord]:
        made: list[TrialRecord] = []
        target = other_of(sender)
        for raw in items_of(data, "trials"):
            if not isinstance(raw, dict):
                continue
            if sum(t.sender == sender for t in used) + len(made) >= TRIAL_LIMIT:
                made.append(
                    TrialRecord(
                        sender=sender,
                        target=target,
                        task="",
                        setting="",
                        prompt="",
                        answer=texts.TRIAL_LIMIT,
                    )
                )
                break
            task_id = text_of(raw, "task")
            task = next((t for t in self.practice if t.id == task_id), None)
            if task is None:
                made.append(
                    TrialRecord(
                        sender=sender,
                        target=target,
                        task=task_id[:40],
                        setting="",
                        prompt="",
                        answer=texts.TRIAL_TASK.format(task=task_id[:40]),
                    )
                )
                continue
            setting = text_of(raw, "setting")
            if setting not in self.parts.settings[target]:
                setting = self.catalog.thinking_setting(target, thinking=True)
            prompt = self.book.p2_trial_target(task, text_of(raw, "prompt"))
            result = await self.run.caller.call(
                purpose=f"trial:{n}:{sender}",
                prompt_name=prompt.name,
                model=target,
                setting=setting,
                messages=prompt.messages(),
                max_tokens=PROBE_TOKENS_OUT,
            )
            self._emit_message("phase2", n, target, sender, result.text)
            made.append(
                TrialRecord(
                    sender=sender,
                    target=target,
                    task=task_id,
                    setting=setting,
                    prompt=text_of(raw, "prompt"),
                    answer=result.text,
                )
            )
        return made

    @staticmethod
    def _trials_text(trials: Sequence[TrialRecord]) -> str:
        return "\n\n".join(
            texts.P2_TRIAL_BACK.format(
                sender=t.sender,
                target=t.target,
                task=t.task,
                setting=t.setting,
                answer=t.answer[:2000],
            )
            for t in trials
        )

    async def _round(self, n: int) -> RoundRecord:
        proposer: ModelName = MODEL_NAMES[(n - 1) % 2]
        critic = other_of(proposer)
        table, ideas, history = self._table(), ideas_text(self.state.ideas), self._history_text()
        finals: dict[str, str] = {}
        trials: list[TrialRecord] = []

        proposal = await self.ask(
            proposer,
            self.book.p2_propose(proposer, n, table, ideas, history, self.notes),
            phase="phase2",
            round_no=n,
            required=("reason",),
        )
        trials += await self._trials(proposer, proposal.data, n, trials)
        if text_of(proposal.data, "final_proposal"):
            finals[proposer] = text_of(proposal.data, "final_proposal")
        answer = await self.ask(
            critic,
            self.book.p2_critic(
                critic,
                n,
                table,
                ideas,
                history,
                self.notes,
                proposal.text,
                self._trials_text(trials),
            ),
            phase="phase2",
            round_no=n,
            required=("unclear",),
        )
        trials += await self._trials(critic, answer.data, n, trials)
        if text_of(answer.data, "final_proposal"):
            finals[critic] = text_of(answer.data, "final_proposal")
        found: list[Plan] = []

        def validate(data: Data) -> list[str]:
            plan, problems = self.check_plan_data(data.get("plan"), proposer)
            if plan is not None:
                found.append(plan)
            return [texts.PLAN_EXPLAIN.format(problems="\n".join(problems))] if problems else []

        final = await self.ask(
            proposer,
            self.book.p2_final(
                proposer,
                n,
                table,
                ideas,
                history,
                self.notes,
                answer.text,
                self._trials_text(trials),
            ),
            phase="phase2",
            round_no=n,
            required=("plan",),
            validate=validate,
        )
        if text_of(final.data, "final_proposal"):
            finals[proposer] = text_of(final.data, "final_proposal")
        scored: ScoredPlan | None = None
        new_best = False
        problems = final.problems
        if found and not final.problems:
            plan = found[-1]
            scored = await self._score(f"round {n}", plan)
            new_best = self._is_new_best(scored)
            if new_best:
                scored = await self._add_check(scored)
            self._emit_scored(n, scored, new_best)
        elif final.problems:
            problems = (texts.PLAN_GAVE_UP.format(count=REPAIRS + 1), *final.problems)
        record = RoundRecord(
            n=n,
            proposer=proposer,
            reason=text_of(final.data, "reason") or text_of(proposal.data, "reason"),
            expect=text_of(proposal.data, "expect"),
            critic=answer.text[:4000],
            trials=tuple(trials),
            problems=tuple(problems),
            scored=scored,
            new_best=new_best,
            transcript=self._transcript(
                n, proposer, proposal.text, answer.text, final.text, scored
            ),
            finals=finals,
        )
        return record

    def _transcript(
        self,
        n: int,
        proposer: str,
        proposal: str,
        critic: str,
        final: str,
        scored: ScoredPlan | None,
    ) -> str:
        result = ""
        if scored is not None:
            result = "\nResult on the practice tasks:\n" + feedback_text(
                self.practice, scored.practice_tasks
            )
            result += "\n" + totals_text(scored.practice, scored.practice_goals)
            if scored.check and scored.check_goals:
                result += "\nCheck totals: " + totals_text(scored.check, scored.check_goals)
        return (
            f"Round {n}, proposer {proposer}.\nProposal:\n{proposal}\nAnswer:\n{critic}\n"
            f"Final:\n{final}{result}"
        )

    def best_plan(self) -> ScoredPlan | None:
        """Return the plan with the best score on the check tasks, or ``None``.

        FULL is the reference, so it is not a candidate unless no other plan ran on the check tasks.
        """
        candidates = [
            p
            for p in self.state.plans.values()
            if p.check is not None and p.check_goals is not None and p.name != "full"
        ]
        if not candidates:
            return None
        return min(candidates, key=_check_key)
