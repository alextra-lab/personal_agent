"""The model view: every prompt is built from an allow-list of scenario parts (FRE-2040).

:class:`ViewParts` holds the only scenario data that can reach a model: the configuration
sheet (from the catalog), the cues, the goals text, the score text, the seed plans and the
practice tasks. The check, exam A and exam B tasks, the keys of those tasks, the speeds, the
time limits and the exam rule are not in it, so a prompt builder cannot reach them.

An allow-list is a first guard and not a full one. The other guards: the scenario file refuses
unknown fields, the script texts live in ``texts.py`` and are neutral, and
:func:`render_all` writes every prompt to a folder so that the owner can read them before a
run. Every prompt of a run carries a name, and a test checks that the rendered names cover the
names that a run used.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.lab.core.control import DeliveredNote
from scripts.lab.core.cooling import TEST_PROMPT, TEST_PURPOSE
from scripts.lab.core.wire import MODEL_NAMES, Catalog, Message, ModelName, est_tokens
from scripts.lab.two_models import texts
from scripts.lab.two_models.plan import (
    MAX_CALLS,
    MAX_READ_TOKENS,
    MAX_REPEAT,
    MAX_ROLE_CHARS,
    MAX_STEP_TOKENS,
    MAX_STEPS,
    MIN_STEP_TOKENS,
    Plan,
    Step,
)
from scripts.lab.two_models.scenario import Cue, LoadedScenario
from scripts.lab.two_models.tasks import Entry, Task

PROBE_LIMIT_OTHER = 25
PROBE_LIMIT_SELF = 5
PROBE_TOKENS_IN = 8_000
PROBE_TOKENS_OUT = 2_000
PROBE_PAGE_LIMIT = 5
TRIAL_LIMIT = 2
#: The requests in which a model may search: the discussions of phases 1 and 2. Never phase 0,
#: never a step of a plan, never the exam (spec section 10).
SEARCH_PROMPTS = frozenset(
    {"p1_ideas_plain", "p1_ideas_cues", "p1_exchange", "p2_propose", "p2_critic", "p2_darwin"}
)
SEARCH_PHASES = frozenset({"phase1", "phase2"})
MAX_SEARCHES_PER_REPLY = 2


@dataclass(frozen=True)
class Prompt:
    """A prompt with its name, as it is sent."""

    name: str
    system: str
    user: str
    search: bool = False

    def messages(self) -> list[Message]:
        """Return the chat messages."""
        return [
            Message(role="system", content=self.system),
            Message(role="user", content=self.user),
        ]

    def text(self) -> str:
        """Return the prompt as one readable text."""
        return f"=== system ===\n{self.system}\n\n=== user ===\n{self.user}\n"


@dataclass(frozen=True)
class ViewParts:
    """The allow-list: all that a model prompt may hold from the scenario."""

    sheet: str
    present_jobs: str
    owner_rule: str
    cues: tuple[Cue, ...]
    goals_text: str
    score_text: str
    seed_plans: Mapping[str, Plan]
    practice: tuple[Task, ...]
    settings: Mapping[ModelName, tuple[str, ...]]
    time_limit_s: int
    search_per_phase: int | None = None


def _yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


def config_sheet(catalog: Catalog, server_note: str) -> str:
    """Build the configuration sheet from the catalog fields, with the note of the scenario."""
    lines = [server_note] if server_note else []
    for name in MODEL_NAMES:
        definition = catalog.definition(name)
        lines.append(
            f"- {name}: `{definition.id}`, quantization {definition.quantization}, window "
            f"{definition.context_length:,} tokens, at most {definition.max_tokens:,} output "
            f"tokens, at most {definition.max_concurrency} requests at a time, "
            f"function calling {_yes_no(definition.supports_function_calling)}, "
            f"vision {_yes_no(definition.supports_vision)}."
        )
        for setting in catalog.settings(name):
            mode = catalog.mode(name, setting)
            values = ", ".join(
                f"{key} {value}"
                for key, value in (
                    ("temperature", mode.temperature),
                    ("top_p", mode.top_p),
                    ("top_k", mode.top_k),
                    ("presence_penalty", mode.presence_penalty),
                )
                if value is not None
            )
            lines.append(f"  - setting `{setting}`: {values}")
    return "\n".join(lines)


def view_parts(loaded: LoadedScenario, catalog: Catalog) -> ViewParts:
    """Pick the allow-listed parts of a scenario. This is the only door to a prompt."""
    scenario = loaded.scenario
    return ViewParts(
        sheet=config_sheet(catalog, scenario.server_note),
        present_jobs=scenario.present_jobs,
        owner_rule=scenario.owner_rule,
        cues=scenario.cues,
        goals_text=scenario.goals_text,
        score_text=scenario.score_text,
        seed_plans=dict(scenario.seed_plans),
        practice=loaded.of("practice"),
        settings={n: catalog.settings(n) for n in MODEL_NAMES},
        time_limit_s=scenario.time_limit_s,
        search_per_phase=scenario.search.max_per_model_phase if scenario.search else None,
    )


def notes_block(notes: Sequence[DeliveredNote]) -> str:
    """Render the notes of the owner for a prompt."""
    if not notes:
        return texts.NOTE_NONE
    lines = [texts.NOTE_HEAD] + [
        texts.NOTE_LINE.format(kind=n.kind, round=n.round, text=n.text) for n in notes
    ]
    return "\n".join(lines)


def other_of(model: ModelName) -> ModelName:
    """Return the other model."""
    return "qwen4" if model == "glimmer" else "glimmer"


class PromptBook:
    """Builds every prompt of driver 1 from the view parts.

    Args:
        parts: The allow-listed parts.
    """

    def __init__(self, parts: ViewParts) -> None:
        """Hold the parts."""
        self._p = parts

    # --- system prompts ---------------------------------------------------------------------
    def _limits(self) -> str:
        return "\n".join(
            [
                texts.SYSTEM_LIMITS_HEAD,
                f"- A plan has at most {MAX_STEPS} steps, at most {MAX_CALLS} model calls and "
                f"{MAX_READ_TOKENS:,} tokens read for each task, `repeat` at most {MAX_REPEAT} "
                "times, and exactly one answer step.",
                f"- A probe is at most {PROBE_TOKENS_IN:,} tokens in and {PROBE_TOKENS_OUT:,} "
                f"tokens out. At most {PROBE_LIMIT_OTHER} probes to the other model and "
                f"{PROBE_LIMIT_SELF} to yourself.",
                "- A probe may attach one whole practice page by its id. A probe with a page may "
                f"hold more than {PROBE_TOKENS_IN:,} tokens: up to the size of the page plus "
                f"{PROBE_TOKENS_IN:,}. At most {PROBE_PAGE_LIMIT} probes with a page from each "
                "model.",
                f"- At most {TRIAL_LIMIT} trial calls to the other model in a round.",
                f"- The run ends when both models give their final proposal, at the time limit "
                f"of {self._p.time_limit_s // 60} minutes, or when the owner stops it.",
            ]
        )

    def _system(self, you: ModelName, *, phase: int) -> str:
        parts = [
            texts.SYSTEM_ROLE.format(you=you, other=other_of(you)),
            texts.SYSTEM_SHEET_HEAD,
            self._p.sheet,
            self._p.present_jobs,
            self._p.owner_rule,
        ]
        if phase == 0:
            parts.append(texts.SYSTEM_PHASE0)
        else:
            cues = "\n".join(f"- {c.name}: {c.method}" for c in self._p.cues)
            parts += [
                texts.SYSTEM_CUES_HEAD + "\n" + cues,
                texts.PLAN_LANGUAGE.format(
                    max_steps=MAX_STEPS,
                    max_role=MAX_ROLE_CHARS,
                    min_tokens=MIN_STEP_TOKENS,
                    max_tokens=MAX_STEP_TOKENS,
                    max_repeat=MAX_REPEAT,
                    example=texts.PLAN_EXAMPLE,
                ),
                texts.IDEA_CARD_FORM,
                texts.SYSTEM_TASK_FORM,
                texts.SYSTEM_SCORE_HEAD + "\n" + self._p.score_text,
                texts.SYSTEM_GOALS_HEAD + "\n" + self._p.goals_text,
            ]
        parts += [self._limits(), texts.SYSTEM_FILES]
        return "\n\n".join(p for p in parts if p)

    def _prompt(self, name: str, you: ModelName, phase: int, user: str) -> Prompt:
        system = self._system(you, phase=phase)
        search = name in SEARCH_PROMPTS and self._p.search_per_phase is not None
        if search:
            system += "\n\n" + texts.SYSTEM_SEARCH.format(
                per_reply=MAX_SEARCHES_PER_REPLY, limit=self._p.search_per_phase
            )
        return Prompt(name, system, user, search=search)

    # --- phase 0 ----------------------------------------------------------------------------
    def p0_ask(
        self,
        you: ModelName,
        used_other: int,
        used_self: int,
        history: str,
        notes: str,
        pages: Sequence[str],
    ) -> Prompt:
        """The request for the next probe."""
        other = other_of(you)
        user = texts.P0_ASK.format(
            you=you,
            other=other,
            used_other=used_other,
            used_self=used_self,
            limit_other=PROBE_LIMIT_OTHER,
            limit_self=PROBE_LIMIT_SELF,
            history=history,
            owner_notes=notes,
            settings_other=", ".join(self._p.settings[other]),
            settings_self=", ".join(self._p.settings[you]),
            pages=", ".join(pages) or "none",
            probe_in=PROBE_TOKENS_IN,
            probe_out=PROBE_TOKENS_OUT,
        )
        return self._prompt("p0_ask", you, 0, user)

    def probe_target(self, question: str, page: str | None) -> Prompt:
        """What the target of a probe sees: the question, and a practice page if asked."""
        user = texts.P0_TARGET_PAGE.format(page=page, question=question) if page else question
        return Prompt("probe_target", texts.P0_TARGET_SYSTEM, user)

    def p0_profile(self, you: ModelName, history: str, notes: str) -> Prompt:
        """The request for a found profile."""
        user = texts.P0_PROFILE.format(
            you=you, other=other_of(you), history=history, owner_notes=notes
        )
        return self._prompt("p0_profile", you, 0, user)

    def p0_handoff(self, you: ModelName, notes: str) -> Prompt:
        """The request for the handoff note of phase 0."""
        return self._prompt(
            "p0_handoff", you, 0, texts.P0_HANDOFF.format(you=you, owner_notes=notes)
        )

    # --- phase 1 ----------------------------------------------------------------------------
    def _p1_intro(self, you: ModelName, profiles: str, handoffs: str, notes: str) -> str:
        return texts.P1_INTRO.format(
            you=you, profiles=profiles, handoffs=handoffs, owner_notes=notes
        )

    def p1_ideas_plain(self, you: ModelName, profiles: str, handoffs: str, notes: str) -> Prompt:
        """The request for five ideas with no cue."""
        user = self._p1_intro(you, profiles, handoffs, notes) + texts.P1_IDEAS_PLAIN
        return self._prompt("p1_ideas_plain", you, 1, user)

    def p1_ideas_cues(self, you: ModelName, profiles: str, handoffs: str, notes: str) -> Prompt:
        """The request for five ideas, each with a cue that the model chooses."""
        user = self._p1_intro(you, profiles, handoffs, notes) + texts.P1_IDEAS_CUES
        return self._prompt("p1_ideas_cues", you, 1, user)

    def p1_exchange(self, you: ModelName, ideas: str, last: str, notes: str) -> Prompt:
        """The request to read, question and combine the ideas."""
        user = texts.P1_EXCHANGE.format(you=you, ideas=ideas, last=last, owner_notes=notes)
        return self._prompt("p1_exchange", you, 1, user)

    def p1_rank(self, you: ModelName, ideas: str, notes: str) -> Prompt:
        """The request to rank the ideas and write the top ones as plans."""
        user = texts.P1_RANK.format(you=you, ideas=ideas, owner_notes=notes)
        return self._prompt("p1_rank", you, 1, user)

    def p1_handoff(self, you: ModelName, notes: str) -> Prompt:
        """The request for the handoff note of phase 1."""
        return self._prompt(
            "p1_handoff", you, 1, texts.P1_HANDOFF.format(you=you, owner_notes=notes)
        )

    # --- phase 2 ----------------------------------------------------------------------------
    def _p2_intro(self, you: ModelName, table: str, ideas: str, history: str, notes: str) -> str:
        return texts.P2_INTRO.format(
            you=you, table=table, ideas=ideas, history=history, owner_notes=notes
        )

    def p2_propose(
        self, you: ModelName, round_no: int, table: str, ideas: str, history: str, notes: str
    ) -> Prompt:
        """The request for a proposal."""
        user = self._p2_intro(you, table, ideas, history, notes) + texts.P2_PROPOSE.format(
            round=round_no
        )
        return self._prompt("p2_propose", you, 2, user)

    def p2_critic(
        self,
        you: ModelName,
        round_no: int,
        table: str,
        ideas: str,
        history: str,
        notes: str,
        proposal: str,
        trials: str,
    ) -> Prompt:
        """The request to answer the proposal."""
        user = self._p2_intro(you, table, ideas, history, notes) + texts.P2_CRITIC.format(
            round=round_no, proposal=proposal, trial_results=trials
        )
        return self._prompt("p2_critic", you, 2, user)

    def p2_final(
        self,
        you: ModelName,
        round_no: int,
        table: str,
        ideas: str,
        history: str,
        notes: str,
        critic: str,
        trials: str,
    ) -> Prompt:
        """The request for the final plan of the round."""
        user = self._p2_intro(you, table, ideas, history, notes) + texts.P2_FINAL.format(
            round=round_no, critic=critic, trial_results=trials
        )
        return self._prompt("p2_final", you, 2, user)

    def p2_trial_target(self, task: Task, prompt: str) -> Prompt:
        """What the target of a trial call sees: a practice task and the message of the sender."""
        user = texts.P2_TRIAL_TARGET.format(
            request=task.request, entries=task.entries_text(), prompt=prompt
        )
        return Prompt("p2_trial_target", texts.P0_TARGET_SYSTEM, user)

    def p2_darwin(self, you: ModelName, table: str, ideas: str, history: str, notes: str) -> Prompt:
        """The request for a pattern and new ideas, after every few rounds."""
        user = self._p2_intro(you, table, ideas, history, notes) + texts.P2_DARWIN.format(you=you)
        return self._prompt("p2_darwin", you, 2, user)

    def p2_stale(
        self, you: ModelName, count: int, table: str, ideas: str, history: str, notes: str
    ) -> Prompt:
        """The notice after rounds with no better plan."""
        user = self._p2_intro(you, table, ideas, history, notes) + texts.P2_STALE.format(
            count=count
        )
        return self._prompt("p2_stale", you, 2, user)

    def p2_handoff(self, you: ModelName, notes: str) -> Prompt:
        """The request for the handoff note of phase 2."""
        return self._prompt(
            "p2_handoff", you, 2, texts.P2_HANDOFF.format(you=you, owner_notes=notes)
        )

    def exam_proposal(self, you: ModelName, results: str, notes: str) -> Prompt:
        """The request for the one-page proposal after the exam."""
        user = texts.EXAM_PROPOSAL.format(you=you, results=results, owner_notes=notes)
        return self._prompt("exam_proposal", you, 2, user)

    # --- a step of a plan -------------------------------------------------------------------
    def plan_step(
        self,
        step: Step,
        task: Task,
        outputs: Mapping[str, str],
        selected: Mapping[str, tuple[int, ...]],
    ) -> Prompt:
        """The prompt of one step on one task. The role text is the model's own."""
        blocks = [texts.STEP_JOB.format(role=step.role)]
        for source in step.sees:
            if source.kind == "request":
                blocks.append(texts.STEP_REQUEST.format(request=task.request))
            elif source.kind == "full":
                blocks.append(texts.STEP_ENTRIES.format(entries=task.entries_text()))
            elif source.kind == "short":
                blocks.append(
                    texts.STEP_ENTRIES.format(entries=task.entries_text(task.short_entries or ()))
                )
            elif source.kind == "part":
                chosen = _part_entries(
                    task, source.entries, source.max_tokens, source.from_step, selected
                )
                blocks.append(texts.STEP_ENTRIES.format(entries=task.entries_text(chosen)))
            else:
                blocks.append(
                    texts.STEP_OUTPUT.format(step=source.step, text=outputs.get(source.step, ""))
                )
        blocks.append(
            {
                "text": texts.STEP_RETURN_TEXT,
                "notes": texts.STEP_RETURN_NOTES,
                "entry_numbers": texts.STEP_RETURN_ENTRIES,
                "verdict": texts.STEP_RETURN_VERDICT,
            }[step.returns]
        )
        system = texts.STEP_SYSTEM.format(you=step.model)
        return Prompt("plan_step", system, "\n\n".join(blocks))


def _part_entries(
    task: Task,
    numbers: tuple[int, ...] | None,
    max_tokens: int | None,
    from_step: str | None,
    selected: Mapping[str, tuple[int, ...]],
) -> tuple[Entry, ...]:
    """Pick the entries of a ``part`` source."""
    if numbers is not None:
        return tuple(e for e in task.entries if e.n in set(numbers))
    if from_step is not None:
        wanted = set(selected.get(from_step, ()))
        return tuple(e for e in task.entries if e.n in wanted)
    chosen: list[Entry] = []
    used = 0
    for entry in task.entries:
        used += est_tokens(entry.text)
        if max_tokens is not None and used > max_tokens:
            break
        chosen.append(entry)
    return tuple(chosen)


PLACEHOLDER = "<filled in from the run>"
PROMPT_NAMES = (
    "p0_ask",
    "probe_target",
    "p0_profile",
    "p0_handoff",
    "p1_ideas_plain",
    "p1_ideas_cues",
    "p1_exchange",
    "p1_rank",
    "p1_handoff",
    "p2_propose",
    "p2_critic",
    "p2_final",
    "p2_trial_target",
    "p2_darwin",
    "p2_stale",
    "p2_handoff",
    "exam_proposal",
    "plan_step",
    TEST_PURPOSE,
)


def render_all(parts: ViewParts, folder: Path) -> list[Path]:
    """Write every prompt of the scenario to a folder, so that the owner can read them.

    Prompts that depend on run data hold a placeholder where that data goes. The plan steps
    are rendered for every seed plan on the first practice task.

    Args:
        parts: The allow-listed parts.
        folder: Where to write. It is created when it is missing.

    Returns:
        The files that were written.
    """
    book = PromptBook(parts)
    ph = PLACEHOLDER
    me: ModelName = "glimmer"
    task = parts.practice[0]
    prompts: list[Prompt] = [
        book.p0_ask(me, 0, 0, ph, ph, [t.id for t in parts.practice]),
        book.probe_target(ph, None),
        book.p0_profile(me, ph, ph),
        book.p0_handoff(me, ph),
        book.p1_ideas_plain(me, ph, ph, ph),
        book.p1_ideas_cues(me, ph, ph, ph),
        book.p1_exchange(me, ph, ph, ph),
        book.p1_rank(me, ph, ph),
        book.p1_handoff(me, ph),
        book.p2_propose(me, 1, ph, ph, ph, ph),
        book.p2_critic(me, 1, ph, ph, ph, ph, ph, ph),
        book.p2_final(me, 1, ph, ph, ph, ph, ph, ph),
        book.p2_trial_target(task, ph),
        book.p2_darwin(me, ph, ph, ph, ph),
        book.p2_stale(me, 6, ph, ph, ph, ph),
        book.p2_handoff(me, ph),
        book.exam_proposal(me, ph, ph),
        Prompt(TEST_PURPOSE, "(no system message)", TEST_PROMPT),
    ]
    folder.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for prompt in prompts:
        path = folder / f"{prompt.name}.txt"
        path.write_text(prompt.text(), encoding="utf-8")
        written.append(path)
    for plan_name, plan in parts.seed_plans.items():
        outputs: dict[str, str] = {}
        for step in plan.steps:
            prompt = book.plan_step(step, task, outputs, {})
            path = folder / f"plan_step--{plan_name}--{step.id}.txt"
            path.write_text(prompt.text(), encoding="utf-8")
            written.append(path)
            outputs[step.id] = ph
    return written
