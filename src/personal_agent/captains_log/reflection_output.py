"""The structured answer of a Captain's Log reflection, and the prompt that asks for it (FRE-1938).

One reflection is one model call through :class:`~personal_agent.llm_client.litellm_client.LiteLLMClient`.
The model answers in plain text: one section per output field, each opened by a
``[[ ## name ## ]]`` marker, in the order of the former ``GenerateReflection`` signature, with a
free ``reasoning`` section first. :func:`parse_reflection_text` reads the sections into
:class:`ReflectionOutput`, and :func:`check_substance` refuses a placeholder.

The prompt is the one that DSPy's ``ChatAdapter`` rendered for that signature (field texts,
marker format, order, the closing instruction). It is not a forced tool or a JSON form: a
thinking model analyses in its reasoning channel and then fills a form carelessly. Two
revisions of a forced-tool form stored a placeholder as the rationale (FRE-1938). A section
that opens with the analysis keeps the visible reasoning first.

What the code computes without the model stays outside this module: the metrics (ADR-0014), the
failure excerpt (ADR-0056 Phase 2), the missing-skill filter and the prompt manifest.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: The task statement. It is the docstring of the former ``GenerateReflection`` signature.
REFLECTION_OBJECTIVE = """\
Generate structured reflection on task execution to propose improvements.

Analyzes task execution telemetry to identify patterns, issues, and opportunities
for optimization. Proposes concrete, actionable improvements based on evidence.

Focus areas:
- Performance patterns (slow operations, repeated calls)
- Error patterns (failures, retries)
- Tool usage patterns (effectiveness, unnecessary calls)
- Mode/governance interactions
- Optimization opportunities (caching, parallelization)"""

#: The free analysis that opens the answer. DSPy's ``ChainOfThought`` added it. Never stored.
REASONING_FIELD = "reasoning"
#: The marker that closes the answer.
COMPLETED_FIELD = "completed"


class ReflectionInputs(BaseModel):
    """The inputs of one reflection, in the order of the former signature.

    The description of each field is the text that tells the model what the value is. They are
    the input field texts of the ``GenerateReflection`` signature, word for word.
    """

    model_config = ConfigDict(frozen=True)

    user_message: str = Field(description="The user's original message")
    steps_count: int = Field(description="Number of orchestrator steps executed")
    final_state: str = Field(description="Final task state (e.g., COMPLETED, FAILED)")
    reply_length: int = Field(description="Length of agent's reply in characters")
    telemetry_summary: str = Field(
        description="Summarized telemetry events showing LLM calls, tool executions, errors"
    )
    metrics_summary: str = Field(
        description=(
            "Pre-formatted system metrics from RequestMonitor (e.g., 'cpu: 9.3%, duration: 5.4s')"
        )
    )
    failure_excerpt: str = Field(
        description=(
            "JSON-serialized FailureExcerpt with failed tool calls, error summary, "
            "and recovery actions. Empty string when had_errors is False."
        )
    )
    had_errors: bool = Field(
        description="True when the trace contained at least one tool call failure or error event."
    )
    prompt_manifest: str = Field(
        description=(
            "Snapshot of THIS turn's prompt composition: the ordered active component "
            "IDs and the cacheable static prefix hash. "
            "Use it to notice composition problems and, when warranted, propose a "
            "prompt-composition change that names the specific component_id. "
            "Patterns to watch for: "
            "(1) A component that is always present yet never load-bearing — "
            "e.g. skill_index present but no skill content matched — propose trimming it. "
            "(2) A static prefix hash that changed recently — indicates cacheable prefix "
            "instability that erodes KV-cache reuse — propose stabilising it. "
            "When proposing a prompt change, name the component_id in "
            "proposed_change_what and set proposed_change_scope to "
            "'llm_client' or 'orchestrator'. "
            "Empty string when no manifest is available — skip composition analysis."
        )
    )


_PLACEHOLDERS = frozenset(
    {
        "x", "xx", "xxx", "n a", "na", "none", "null", "nil", "nothing", "empty", "tbd", "todo",
        "placeholder", "no rationale", "no change", "no change proposed", "unknown", "see above",
        "string", "text", "rationale", "analysis", "reason", "why", "how", "what",
    }
)  # fmt: skip


def is_placeholder(text: str) -> bool:
    """Say whether a text is empty or a known stand-in ("x", "N/A", "placeholder", ...)."""
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return words == "" or words in _PLACEHOLDERS


class ReflectionOutput(BaseModel):
    """What the model returns for one reflection (the output fields of the former signature).

    Every field is a string and an empty string means "nothing to say", as before. A category
    or scope outside its vocabulary is not an error here: the caller parses it and keeps the
    proposal without it.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    @field_validator("*", mode="before")
    @classmethod
    def _text(cls, value: object) -> object:
        """Read a stand-in as the empty string and a list as comma-separated text.

        A model that has nothing to say writes "None" or "N/A" where the field says "empty
        string". That means the same, so the field is empty. A required field left empty is
        refused later by :func:`check_substance`.
        """
        if isinstance(value, list):
            return ", ".join(str(item) for item in value)
        if value is None or (isinstance(value, str) and is_placeholder(value)):
            return ""
        return value

    rationale: str = Field(
        description="Analysis of what happened and key observations about the execution"
    )
    proposed_change_what: str = Field(
        default="", description="What to change (empty string if no change proposed)"
    )
    proposed_change_why: str = Field(
        default="",
        description="Why this change would help (empty string if no change proposed)",
    )
    proposed_change_how: str = Field(
        default="",
        description="How to implement this change (empty string if no change proposed)",
    )
    proposed_change_category: str = Field(
        default="",
        description=(
            "Category of proposed change. One of: performance, reliability, "
            "concurrency, knowledge, cost, ux, observability, architecture, safety. "
            "Empty string if no change proposed."
        ),
    )
    proposed_change_scope: str = Field(
        default="",
        description=(
            "Target subsystem of proposed change. One of: llm_client, orchestrator, "
            "second_brain, captains_log, brainstem, tools, telemetry, governance, "
            "insights, config, cross_cutting. Empty string if no change proposed."
        ),
    )
    impact_assessment: str = Field(
        default="",
        description="Expected benefits if change is implemented (empty string if none)",
    )
    failure_path_fix_what: str = Field(
        default="",
        description=(
            "Surgical fix (≤ 80 chars) that would have prevented this exact failure. "
            "Example: 'Add retry-with-scope-reduction note to query_elasticsearch tool "
            "description.' "
            "Return empty string if had_errors is False or no specific fix is identifiable."
        ),
    )
    failure_path_fix_location: str = Field(
        default="",
        description=(
            "File path + symbol of the text to edit, if known. "
            "Example: 'src/personal_agent/tools/fetch_url.py::DESCRIPTION' or "
            "'skills/model-latency/SKILL.md'. Empty string if had_errors is False or unknown."
        ),
    )
    missing_skill_names: str = Field(
        default="",
        description=(
            "Skills you needed but didn't have. "
            "Format: {domain}-{noun}. "
            "Nouns: fetcher, runner, sender, writer, monitor, checker, scanner, "
            "analyzer, summarizer, generator, creator, tracker, detector, validator, notifier. "
            "Same gap = same name every time. "
            "Max 3, comma-separated. Empty string if nothing was missing."
        ),
    )


def _marker(name: str) -> str:
    """Return the section marker of a field."""
    return f"[[ ## {name} ## ]]"


_TYPE_NAMES = {str: "str", int: "int", bool: "bool"}


def _field_lines(fields: dict[str, tuple[str, str]]) -> str:
    """Number the fields as ``1. `name` (type): description``."""
    return "\n".join(
        f"{n}. `{name}` ({type_name}): {description}"
        for n, (name, (type_name, description)) in enumerate(fields.items(), start=1)
    )


def _build_system_prompt() -> str:
    """Build the system prompt in the layout that DSPy's ``ChatAdapter`` used."""
    inputs = {
        name: (_TYPE_NAMES[info.annotation], str(info.description))  # type: ignore[index]
        for name, info in ReflectionInputs.model_fields.items()
    }
    outputs = {REASONING_FIELD: ("str", "")} | {
        name: ("str", str(info.description)) for name, info in ReflectionOutput.model_fields.items()
    }
    layout = "\n\n".join(f"{_marker(name)}\n{{{name}}}" for name in (*inputs, *outputs))
    return (
        f"Your input fields are:\n{_field_lines(inputs)}\n"
        f"Your output fields are:\n{_field_lines(outputs)}\n"
        "All interactions will be structured in the following way, "
        "with the appropriate values filled in.\n\n"
        f"{layout}\n\n{_marker(COMPLETED_FIELD)}\n"
        f"In adhering to this structure, your objective is:\n{REFLECTION_OBJECTIVE}"
    )


#: The system message of every reflection call.
REFLECTION_SYSTEM_PROMPT = _build_system_prompt()

_OUTPUT_ORDER = (REASONING_FIELD, *ReflectionOutput.model_fields)


def render_reflection_prompt(inputs: ReflectionInputs) -> str:
    """Render the user message: one marked section per input, then the closing instruction.

    Args:
        inputs: The inputs of the reflection.

    Returns:
        The prompt text.
    """
    sections = "\n\n".join(
        f"{_marker(name)}\n{getattr(inputs, name)}" for name in ReflectionInputs.model_fields
    )
    order = ", then ".join(f"`{_marker(name)}`" for name in _OUTPUT_ORDER)
    return (
        f"{sections}\n\nRespond with the corresponding output fields, starting with the field "
        f"{order}, and then ending with the marker for "
        f"`{_marker(COMPLETED_FIELD)}`."
    )


_SECTION_RE = re.compile(r"\[\[ ## (\w+) ## \]\]")


class ReflectionRejected(ValueError):
    """The model answered, but the answer cannot be a reflection (no sections, or a placeholder)."""


def parse_reflection_text(text: str) -> ReflectionOutput:
    """Read the marked sections of an answer into :class:`ReflectionOutput`.

    The first section of a name wins. A name that is no output field (``reasoning``, ``completed``,
    anything else) is dropped. Text before the first marker is dropped.

    Args:
        text: The content of the model reply.

    Returns:
        The validated output.

    Raises:
        ReflectionRejected: No ``rationale`` section is present.
    """
    parts = _SECTION_RE.split(text)
    # parts = [before, name1, body1, name2, body2, ...]
    sections: dict[str, str] = {}
    for name, body in zip(parts[1::2], parts[2::2], strict=True):
        sections.setdefault(name, body.strip())
    if "rationale" not in sections:
        raise ReflectionRejected("the answer has no [[ ## rationale ## ]] section")
    wanted = set(ReflectionOutput.model_fields)
    return ReflectionOutput.model_validate({k: v for k, v in sections.items() if k in wanted})


#: A required text under this many characters is not an analysis. Recorded answers of the
#: signature path held 960 characters or more.
MIN_RATIONALE_CHARS = 80
#: The why and the how of a proposal, when it has a ``what``.
MIN_PROPOSAL_CHARS = 20


def check_substance(output: ReflectionOutput) -> None:
    """Refuse a reflection whose required text is a placeholder or too short.

    The ``rationale`` is always required. A proposal (a non-empty ``proposed_change_what``) needs
    a ``why`` and a ``how`` as well. Optional fields are not checked: an empty string is allowed.

    Args:
        output: The parsed output.

    Raises:
        ReflectionRejected: A required text is a placeholder or under its minimum length. The
            message names the fields and never carries their text.
    """
    bad: list[str] = []
    if is_placeholder(output.rationale) or len(output.rationale.strip()) < MIN_RATIONALE_CHARS:
        bad.append("rationale")
    if output.proposed_change_what.strip():
        if is_placeholder(output.proposed_change_what):
            bad.append("proposed_change_what")
        for name in ("proposed_change_why", "proposed_change_how"):
            text: str = getattr(output, name)
            if is_placeholder(text) or len(text.strip()) < MIN_PROPOSAL_CHARS:
                bad.append(name)
    if bad:
        raise ReflectionRejected(f"placeholder or too short: {', '.join(bad)}")
