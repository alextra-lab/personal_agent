"""The structured answer of a Captain's Log reflection, and the prompt that asks for it (FRE-1938).

One reflection is one model call through :class:`~personal_agent.llm_client.litellm_client.LiteLLMClient`.
The model answers through a single forced tool whose parameters are the JSON schema of
:class:`ReflectionOutput`, and the answer is validated with Pydantic. The field texts below are
the ones of the ``GenerateReflection`` signature that this module replaces, word for word,
because a changed field text is a changed prompt.

What the code computes without the model stays outside this module: the metrics (ADR-0014), the
failure excerpt (ADR-0056 Phase 2), the missing-skill filter and the prompt manifest.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

REFLECTION_TOOL_NAME = "emit_reflection"

#: The task statement. It is the docstring of the former ``GenerateReflection`` signature.
REFLECTION_SYSTEM_PROMPT = """\
Generate structured reflection on task execution to propose improvements.

Analyzes task execution telemetry to identify patterns, issues, and opportunities \
for optimization. Proposes concrete, actionable improvements based on evidence.

Focus areas:
- Performance patterns (slow operations, repeated calls)
- Error patterns (failures, retries)
- Tool usage patterns (effectiveness, unnecessary calls)
- Mode/governance interactions
- Optimization opportunities (caching, parallelization)

Write the rationale in full: what happened in this run and what the evidence shows, in \
a few paragraphs. A placeholder is not an answer. \
Answer only by calling the `emit_reflection` tool, once."""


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
        """Read ``null`` as the empty string and a list as comma-separated text.

        A model that has nothing to say sometimes sends ``null``, and one asked for
        "comma-separated" names sometimes sends an array. Both mean what the field says, so
        neither fails the reflection (the signature path coerced the same way).
        """
        if value is None:
            return ""
        if isinstance(value, list):
            return ", ".join(str(item) for item in value)
        return value

    # ``minLength`` sits in the schema only, so a grammar-constrained server (llama.cpp) cannot
    # emit a placeholder such as "x" (FRE-1938: 2 of 10 first-draft answers did). It is not
    # validated: a short but real rationale from a deployment that ignores it stays valid.
    rationale: str = Field(
        description="Analysis of what happened and key observations about the execution",
        json_schema_extra={"minLength": 200},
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


def reflection_tool() -> dict[str, Any]:
    """Build the OpenAI-format tool definition that carries the output schema.

    A forced tool rather than ``response_format``, as ``session_summary`` does
    (``second_brain/session_summary.py``): every dialect accepts a tool, while
    ``response_format`` is declared for only some of them (``LANDING_ACCEPTS_JSON_SCHEMA``).

    Returns:
        The tool definition, ready to pass as ``tools=[...]``.
    """
    return {
        "type": "function",
        "function": {
            "name": REFLECTION_TOOL_NAME,
            "description": "Emit the reflection on this task execution.",
            "parameters": ReflectionOutput.model_json_schema(),
        },
    }


def reflection_tool_choice() -> dict[str, Any]:
    """Force selection of the reflection tool, so the model cannot answer in prose."""
    return {"type": "function", "function": {"name": REFLECTION_TOOL_NAME}}


def render_reflection_prompt(inputs: ReflectionInputs) -> str:
    """Render the user message: each input, named and described, then its value.

    Args:
        inputs: The inputs of the reflection.

    Returns:
        The prompt text.
    """
    return "\n\n".join(
        f"[{name}] ({field.description})\n{getattr(inputs, name)}"
        for name, field in ReflectionInputs.model_fields.items()
    )
