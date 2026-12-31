"""FRE-1944: the base prompt of an owner conversation has a size limit.

The first call of an owner's conversation sends the system prompt and every tool definition,
before any history, memory or user text. Each addition to it was approved alone, and nothing
showed the sum: 12,000 tokens in autumn, 15,652 on 2026-12-22. This test builds that start through
the production functions of a turn and fails when it grows past ``LIMIT_CHARS``.

It builds the largest start that an owner can get: the owner-only tools, the tools that a
configuration gates (R2, dev jobs, location, primitives, calendar) and the production deployment
block are all in. CI has no such configuration, so the test sets it.

It counts characters, not tokens. No tokenizer of the local model is in the repository, and the
tiktoken one downloads its table at first use. ``CHARS_PER_TOKEN`` is the measured ratio.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
import personal_agent.tools.read_skill as read_skill_module
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prepend_tool_prompts,
    primary_tool_definitions,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import (
    ARTIFACT_GUIDANCE_PROMPT,
    DEPLOYMENT_CONTEXT_PROMPT,
    GROUNDING_CONTRACT_PROMPT,
    REASONING_DISCIPLINE_PROMPT,
    TOOL_FAILURE_PROMPT,
    WHO_YOU_ARE_PROMPT,
    get_owner_identity,
)
from personal_agent.owner_context import bind_owner_turn, reset_owner_turn
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter, ToolResult

# The one number. It is the size in characters of the start of an owner's first call, as of the
# change that set it. It goes down when the prompt gets smaller. A change that raises it edits
# this line in the same PR, so that the reviewer and the owner see the price (FRE-1944).
# FRE-1966: the tool text offers ``rust`` and is 25 characters shorter than before (62,414 to 62,389),
# so the limit goes down to the new size plus 3.
# FRE-1988: the `spend-and-tokens` description names the price check (62,385 to 62,399: 14 characters
# on every call, as the owner's small version needs the skill to be found). The limit is the new size plus 3.
# FRE-1991: the text of the `type` parameter of `start_dev_job` is 4 characters shorter (it says that
# the model may leave `type` out). Both together measure 62,399, so the limit is 62,402.
# FRE-2004: the living outline added a skill line and a name in the ``read_skill`` list, 218 characters (the
# fixture set a switch, which is gone since FRE-2015). The start measured 62,617 with it.
# FRE-2015: the outline of a conversation replaces that skill. Its catalog line and its name in the
# ``read_skill`` list are 168 characters (50 fewer than before), and the skill is always on, with no switch.
# The tool is skill-provided, so it is not in the first call. Measured 62,607. The limit is the new size
# plus 3.
# FRE-2005: the web_search rule is 40 characters longer (about 10 tokens on every call). Measured gain:
# a search before the answer in 58 of 60 fact questions, 24 before, and none in 20 that need none.
# FRE-2006: pictures in the chat. The fixture sets ``pictures_enabled``: the skill adds one catalog line and one
# name in the ``read_skill`` list, 152 characters in all (about 39 tokens on every call). Measured 62,657
# before and 62,809 after. The tool is skill-provided, so its definition is not in the first call. The limit
# is the new size plus 3.
# Both together (FRE-2015 outline skill, 168; FRE-2006 pictures skill, 152) measure 62,759, so the limit is 62,762.
# FRE-2032: a false sentence on the workers became a true one that is 11 characters longer. Measured 62,770, so the
# limit is 62,773.
# FRE-2036 (owner-approved): the `size` option of `web_search` returns for the main model, with the tested
# text word for word: the size paragraph, the `size` property and the example. 591 characters (about 152
# tokens) on every owner call. Measured 63,364, so the limit is 63,364.
LIMIT_CHARS = 63_364

# Measured on 2026-12-22 (FRE-1944): the production configuration (this start without
# ``expand_tool_result``, 61,318 characters) over the 15,652 input tokens of the owner's first call
# that evening is 3.92. The real call also holds the user text and the chat template. A Qwen3
# tokenizer, as a proxy, counts 15,110 tokens for the start alone. Use the ratio for the size of
# a change: ``tokens = chars / CHARS_PER_TOKEN``.
CHARS_PER_TOKEN = 3.9

_LISTED = 10  # parts named in the failure message

_TOOL_NAME_CALENDAR = ("calendar_list", "calendar_create", "calendar_update", "calendar_delete")


@dataclass(frozen=True)
class Part:
    """One part of the start: a system prompt section, a skill line or a tool definition."""

    kind: str
    name: str
    chars: int


@dataclass(frozen=True)
class FirstPrompt:
    """The start of an owner's first call, measured."""

    parts: tuple[Part, ...]
    system_chars: int
    tools_chars: int

    @property
    def total(self) -> int:
        """Characters of the system prompt and of the tool array together."""
        return self.system_chars + self.tools_chars


def size_message(prompt: FirstPrompt, limit: int) -> str | None:
    """Return the failure message when the start is past ``limit``, else ``None``.

    Args:
        prompt: The measured start.
        limit: The limit in characters.

    Returns:
        The message: the excess, the largest parts and what to do.
    """
    if prompt.total <= limit:
        return None
    largest = sorted(prompt.parts, key=lambda part: part.chars, reverse=True)[:_LISTED]
    lines = "\n".join(f"  {part.chars:>6}  {part.kind}: {part.name}" for part in largest)
    over = prompt.total - limit
    return (
        f"The base prompt of an owner conversation grew past its limit: {prompt.total} characters "
        f"(about {round(prompt.total / CHARS_PER_TOKEN)} tokens), limit {limit}, "
        f"{over} over (about {round(over / CHARS_PER_TOKEN)} tokens). "
        f"Every call of every owner conversation pays this.\n"
        f"The {_LISTED} largest parts:\n{lines}\n"
        "What to do: shorten the text that you added, or make the tool skill-provided. If the "
        "price is worth it, raise LIMIT_CHARS in "
        "tests/personal_agent/orchestrator/test_fre1944_base_prompt_size.py in the same PR and "
        "name the price in the PR body. To see what grew, diff the tool and prompt files against "
        "origin/main."
    )


@pytest.fixture
def owner_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """The registry of the largest owner turn: every gated tool on, as the default registry."""
    monkeypatch.setattr(settings, "environment", Environment.PRODUCTION)
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "tool_result_compression_enabled", True)
    monkeypatch.setattr(settings, "dev_agent_supervisor_enabled", True)
    monkeypatch.setattr(settings, "r2_endpoint_url", "https://r2.example.invalid")
    monkeypatch.setattr(settings, "r2_access_key_id", "test-key")
    monkeypatch.setattr(settings, "r2_secret_access_key", "test-secret")
    monkeypatch.setattr(settings, "google_calendar_sa_key_b64", SecretStr("made-up-key"))
    monkeypatch.setattr(settings, "google_calendar_id", SecretStr("made-up-id"))
    # FRE-2006: the pictures skill. The name list of `read_skill` is built when the module loads, so the
    # switch needs the rebuilt tool.
    monkeypatch.setattr(settings, "pictures_enabled", True)
    monkeypatch.setattr(
        read_skill_module, "read_skill_tool", read_skill_module.build_read_skill_tool()
    )
    registry = ToolRegistry()
    tools_module.register_mvp_tools(registry)
    # The tool list of the prompt reads the default registry.
    monkeypatch.setattr(tools_module, "_default_registry", registry)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    token = bind_owner_turn(True)
    try:
        yield registry
    finally:
        reset_owner_turn(token)


async def _operator_stanza() -> str:
    """Render the operator stanza as a turn does, for an invented user."""
    memory = MagicMock()
    memory.get_or_provision_user_person = AsyncMock(
        return_value={
            "name": "Example Owner",
            "location": "Exampleville",
            "pronouns": "they/them",
            "role": "tester",
            "languages": "English",
        }
    )
    identity = await get_owner_identity(memory, uuid4(), "owner@example.invalid", "Example Owner")
    assert identity.stanza
    return identity.stanza


async def measure_first_prompt(registry: ToolRegistry) -> FirstPrompt:
    """Build the start of an owner's first call as a turn builds it, and measure it.

    Uses ``prompt_tool_names``, ``primary_tool_definitions``, ``assemble_base_system_prompt``
    and ``prepend_tool_prompts``: the functions of ``step_llm_call`` and of the prefix warm-up.

    Args:
        registry: The registry of the owner turn.

    Returns:
        The measured start, with its parts.
    """
    stanza = await _operator_stanza()
    names = prompt_tool_names(registry, Mode.NORMAL)
    definitions = primary_tool_definitions(registry, Mode.NORMAL, ())
    base = assemble_base_system_prompt(stanza, names)
    system_prompt, awareness = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )

    parts: list[Part] = []
    known = {
        "Who you are": WHO_YOU_ARE_PROMPT,
        "Grounding": GROUNDING_CONTRACT_PROMPT,
        "Reasoning": REASONING_DISCIPLINE_PROMPT,
        "Tool errors": TOOL_FAILURE_PROMPT,
        "Artifacts": ARTIFACT_GUIDANCE_PROMPT,
        "Where you run": DEPLOYMENT_CONTEXT_PROMPT,
        "Operator stanza": stanza,
        "Tool list (Available tools)": awareness,
    }
    for name, text in known.items():
        assert text in system_prompt, f"{name} is not in the prompt that a turn builds"
        parts.append(Part("system prompt", name, len(text)))
    # How you work, the tool rules and the skills header have no constant of their own.
    catalog_lines = base.skill_catalog.splitlines(keepends=True)
    skill_lines = [line for line in catalog_lines if line.startswith("- ")]
    for line in skill_lines:
        parts.append(Part("skill line", line[2:].split(":", 1)[0], len(line)))
    skills_header = len(base.skill_catalog) - sum(len(line) for line in skill_lines)
    parts.append(Part("system prompt", "Skills header", skills_header))
    accounted = sum(part.chars for part in parts)
    parts.append(
        Part(
            "system prompt", "How you work, tool rules, separators", len(system_prompt) - accounted
        )
    )
    tool_chars = 0
    for definition in definitions:
        size = len(json.dumps(definition, ensure_ascii=False))
        tool_chars += size
        parts.append(Part("tool", definition["function"]["name"], size))
    return FirstPrompt(tuple(parts), len(system_prompt), tool_chars)


@pytest.mark.asyncio
async def test_the_base_prompt_of_an_owner_conversation_is_within_its_limit(
    owner_registry: ToolRegistry,
) -> None:
    """The start of an owner's first call does not grow past ``LIMIT_CHARS`` unseen."""
    prompt = await measure_first_prompt(owner_registry)
    message = size_message(prompt, LIMIT_CHARS)
    assert message is None, message


@pytest.mark.asyncio
async def test_the_start_counts_the_calendar_tools_where_no_calendar_is_configured(
    owner_registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: CI has no calendar, and the four calendar tools are still in the count."""
    prompt = await measure_first_prompt(owner_registry)
    counted = {part.name for part in prompt.parts if part.kind == "tool"}
    assert set(_TOOL_NAME_CALENDAR) <= counted

    # The same build without the fixture's calendar settings registers none: the fixture is
    # what puts them in the count.
    monkeypatch.setattr(settings, "google_calendar_sa_key_b64", None)
    monkeypatch.setattr(settings, "google_calendar_id", None)
    bare = ToolRegistry()
    tools_module.register_mvp_tools(bare)
    assert not set(_TOOL_NAME_CALENDAR) & set(bare.list_tool_names())


@pytest.mark.asyncio
async def test_a_tool_with_a_long_description_fails_the_check_and_is_named(
    owner_registry: ToolRegistry,
) -> None:
    """Criterion 1: a seeded tool with a 2,000 character description fails the check by name."""
    before = await measure_first_prompt(owner_registry)
    assert size_message(before, before.total) is None

    async def _executor(**_: object) -> ToolResult:
        return ToolResult(
            tool_name="seeded_wordy_tool", success=True, output={}, error=None, latency_ms=0
        )

    owner_registry.register(
        ToolDefinition(
            name="seeded_wordy_tool",
            description="x" * 2000,
            category="read_only",
            parameters=[ToolParameter(name="q", type="string", description="q", required=True)],
            risk_level="low",
            allowed_modes=["NORMAL"],
        ),
        _executor,
    )
    after = await measure_first_prompt(owner_registry)
    assert after.total - before.total >= 2000
    message = size_message(after, before.total)
    assert message is not None
    assert "seeded_wordy_tool" in message
    assert f"{after.total - before.total} over" in message
    assert "LIMIT_CHARS" in message


@pytest.mark.asyncio
async def test_an_owner_only_tool_is_counted_and_a_tool_of_another_turn_is_not(
    owner_registry: ToolRegistry,
) -> None:
    """The count is the owner's: an identity that is not the owner gets a smaller start."""
    owner = await measure_first_prompt(owner_registry)
    token = bind_owner_turn(False)
    try:
        other = await measure_first_prompt(owner_registry)
    finally:
        reset_owner_turn(token)
    assert other.total < owner.total
