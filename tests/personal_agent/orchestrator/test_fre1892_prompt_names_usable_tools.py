"""FRE-1892: the system prompt names only the tools and skills that the turn can use.

Criterion 1: a probe-turn prompt names exactly the probe tools and holds no skill catalogue when
``read_skill`` is not held. Criterion 2: the owner's prompt start is byte-identical to the one
built before this change (FRE-1815: the llama.cpp cache reuses it). Criterion 3: a tool that the
prompt names is in the tool list that the turn passes to the model.

The registry is built as production builds it: the primitive tools and ``get_location`` on.
The probe list is read from the shipped governance file, so these tests hold before and after a
change of that list.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.executor import _prompt_tool_names, execute_task_safe
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prepend_tool_prompts,
    primary_tool_definitions,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import (
    _TOOL_RULES,
    GROUNDING_CONTRACT_PROMPT,
    REASONING_DISCIPLINE_PROMPT,
    SKILLS_HEADER_PROMPT,
    TOOL_FAILURE_PROMPT,
    TOOL_USE_NATIVE_PROMPT,
    TOOL_USE_PROMPT_INJECTED,
    WHO_YOU_ARE_PROMPT,
    get_tool_awareness_prompt,
    how_you_work_prompt,
    tool_use_prompt,
    tool_use_rules,
)
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.skills import assemble_skill_catalog as _assemble_skill_catalog
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.tools.registry import ToolRegistry

_STANZA = "## Operator\nYou are assisting Test User."


def assemble_skill_catalog() -> str:
    """The skill catalog of the primary: its own header (FRE-1929) and every skill."""
    return _assemble_skill_catalog(header=SKILLS_HEADER_PROMPT)


# Names that are also plain English words: counted as named only inside backticks.
_GENERIC_NAMES = frozenset({"read", "write", "edit", "bash"})


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry as production builds it, also the default one that the awareness block reads."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _probe_tools() -> list[str]:
    return list(load_governance_config().probe_tools)


def _build(
    reg: ToolRegistry, mode: Mode, probe_tools: Collection[str] | None = None
) -> tuple[str, list[str], str]:
    """Build the primary's system prompt as a turn does; return it, the passed tool names, the awareness."""
    names = prompt_tool_names(reg, mode, probe_tools)
    base = assemble_base_system_prompt(_STANZA, names)
    prompt, awareness = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    passed = [d["function"]["name"] for d in primary_tool_definitions(reg, mode, (), probe_tools)]
    return prompt, passed, awareness


def _legacy_prompt() -> str:
    """The prompt as every-tool naming builds it (test environment): every tool is named.

    It is made from the constants, not from the tools of the turn, so it names ``web_search``,
    ``fetch_url``, ``weather`` and ``perplexity_query`` also in a mode that withholds them. The
    registry of these tests holds no ``start_dev_job``, so the head has no line on it. The test
    environment has no deployment block. The production start, with the block of FRE-1901, is
    pinned in ``test_fre1901_deployment_block.py``, and the whole text in
    ``test_fre1929_primary_prompt.py``.
    """
    catalog = assemble_skill_catalog()
    head = (
        f"{WHO_YOU_ARE_PROMPT}\n{how_you_work_prompt(holds_dev_job=False, holds_trace_skill=True)}"
    )
    body = (
        f"{GROUNDING_CONTRACT_PROMPT}\n{REASONING_DISCIPLINE_PROMPT}\n{TOOL_FAILURE_PROMPT}"
        f"\n\n{_STANZA}\n\n{catalog}"
    )
    tools = f"{TOOL_USE_NATIVE_PROMPT.rstrip()}\n{get_tool_awareness_prompt()}"
    return f"{head}\n{tools}\n\n{body}"


def _named_tools(prompt: str, registered: Collection[str]) -> set[str]:
    """The registered tools that ``prompt`` names. The skill catalogue is skill content, so it is cut."""
    text = prompt.replace(assemble_skill_catalog(), "")
    found = set()
    for name in registered:
        word = re.escape(name)
        pattern = (
            rf"`{word}`" if name in _GENERIC_NAMES else rf"(?<![A-Za-z0-9_]){word}(?![A-Za-z0-9_])"
        )
        if re.search(pattern, text):
            found.add(name)
    return found


def _awareness_tools(awareness: str) -> list[str]:
    """The tool names in the 'Available tools' lines of the awareness block."""
    names: list[str] = []
    for line in awareness.splitlines():
        if line.startswith("- ") and ": " in line:
            names.extend(n.strip() for n in line.split(": ", 1)[1].split(","))
    return names


# -- criterion 2: the owner's prompt start does not change ------------------------------------


def test_the_owner_prompt_start_is_byte_identical_to_the_one_before_the_change(
    registry: ToolRegistry,
) -> None:
    """Criterion 2: the owner's NORMAL prompt equals the one that every-tool naming built."""
    prompt, _, _ = _build(registry, Mode.NORMAL)
    assert prompt == _legacy_prompt()


def test_the_owner_rules_are_the_rules_of_a_turn_that_holds_every_tool(
    registry: ToolRegistry,
) -> None:
    """The rules block of the owner's turn equals the constant, which is built for every tool."""
    names = prompt_tool_names(registry, Mode.NORMAL)
    assert {"web_search", "fetch_url", "weather", "perplexity_query", "bash"} <= set(names)
    assert tool_use_rules(names) == _TOOL_RULES
    assert _TOOL_RULES in TOOL_USE_NATIVE_PROMPT


def test_a_turn_without_fetch_url_or_bash_names_neither_in_the_rules() -> None:
    """The rules keep the bullet about web_search results and drop the clauses of absent tools."""
    rules = tool_use_rules(["web_search", "weather"])
    assert "Results of web_search are citable." in rules
    assert "fetch_url" not in rules
    assert "bash" not in rules
    assert "perplexity_query" not in rules
    assert "call weather" in rules


def test_the_owner_prompt_start_does_not_change_when_a_skill_tool_is_revealed(
    registry: ToolRegistry,
) -> None:
    """ADR-0156 simple form: a reveal adds a tool to the array, never to the prompt start."""
    ctx = ExecutionContext(
        session_id="s", trace_id="t", user_message="hi", mode=Mode.NORMAL, channel=Channel.CHAT
    )
    with patch("personal_agent.orchestrator.executor._tool_registry", registry):
        before = _prompt_tool_names(ctx)
        ctx.revealed_tools = {"search_logs"}
        after = _prompt_tool_names(ctx)
    assert "search_logs" in {
        d["function"]["name"]
        for d in primary_tool_definitions(registry, Mode.NORMAL, ["search_logs"])
    }
    assert before == after
    assert "search_logs" not in after


# -- criterion 1: a probe turn names exactly the probe tools ----------------------------------


def test_a_probe_prompt_names_exactly_the_probe_tools(registry: ToolRegistry) -> None:
    """Criterion 1: the awareness block, the rules and the tool array name the probe tools only."""
    probe_tools = _probe_tools()
    with patch.object(settings, "environment", Environment.PRODUCTION):
        prompt, passed, awareness = _build(registry, Mode.NORMAL, probe_tools)

    assert sorted(_awareness_tools(awareness)) == sorted(probe_tools)
    assert f"Available tools ({len(probe_tools)} total)" in awareness
    assert sorted(passed) == sorted(probe_tools)
    # No other registered tool is named anywhere in the prompt (the skill catalogue aside).
    assert _named_tools(prompt, registry.list_tool_names()) <= set(probe_tools)


def test_a_probe_prompt_holds_no_skill_catalogue_without_read_skill(registry: ToolRegistry) -> None:
    """Criterion 1: without ``read_skill`` the prompt holds no skill catalogue."""
    probe_tools = [t for t in _probe_tools() if t != "read_skill"]
    prompt, _, _ = _build(registry, Mode.NORMAL, probe_tools)
    catalog = assemble_skill_catalog()
    assert catalog
    assert catalog not in prompt
    assert "read_skill" not in prompt


def test_a_probe_prompt_holds_the_catalogue_when_read_skill_is_held(registry: ToolRegistry) -> None:
    """Seeded negative for the test above: the same turn with ``read_skill`` has the catalogue."""
    prompt, _, _ = _build(registry, Mode.NORMAL, [*_probe_tools(), "read_skill"])
    assert assemble_skill_catalog() in prompt


def test_the_probe_prompt_start_is_stable(registry: ToolRegistry) -> None:
    """A probe turn gets its own prompt start, and two builds of it are equal."""
    first, _, _ = _build(registry, Mode.NORMAL, _probe_tools())
    prompts_module._tool_awareness_cache = None
    second, _, _ = _build(registry, Mode.NORMAL, _probe_tools())
    assert first == second


# -- criterion 3: a tool that the prompt names is in the list that the turn passes -------------


@pytest.mark.parametrize("environment", [Environment.TEST, Environment.PRODUCTION])
@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("probe", [False, True])
def test_every_tool_the_prompt_names_is_passed_to_the_model(
    registry: ToolRegistry, mode: Mode, probe: bool, environment: Environment
) -> None:
    """Criterion 3: no tool is named in the prompt that the turn does not pass, in any mode."""
    probe_tools = _probe_tools() if probe else None
    with patch.object(settings, "environment", environment):
        prompt, passed, awareness = _build(registry, mode, probe_tools)

    named = _named_tools(prompt, registry.list_tool_names())
    assert named <= set(passed), f"named but not passed: {sorted(named - set(passed))}"
    assert set(_awareness_tools(awareness)) == set(passed)


def test_the_guard_catches_the_prompt_built_before_the_change(registry: ToolRegistry) -> None:
    """Seeded negative: the old prompt in a mode that filters tools names tools it does not pass."""
    passed = {d["function"]["name"] for d in primary_tool_definitions(registry, Mode.LOCKDOWN, ())}
    named = _named_tools(_legacy_prompt(), registry.list_tool_names())
    assert named - passed, "the guard has nothing to catch: the legacy prompt names only held tools"


# -- the executor builds the prompt from the same list ----------------------------------------


def _mock_client() -> AsyncMock:
    mock = AsyncMock()
    mock.model_configs = {}
    mock.respond.return_value = {
        "role": "assistant",
        "content": "Done.",
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2},
        "raw": {},
        "cost_usd": 0.0,
    }
    return mock


async def _first_call(*, probe_turn: bool) -> dict[str, Any]:
    import personal_agent.orchestrator.executor as ex

    saved = ex._tool_registry
    ex._tool_registry = None
    try:
        client = _mock_client()
        session_manager = SessionManager()
        session_id = session_manager.create_session(Mode.NORMAL, Channel.CHAT)
        ctx = ExecutionContext(
            session_id=session_id,
            trace_id="fre1892trace0000000000000000000",
            user_message="What is the weather in Lisbon?",
            mode=Mode.NORMAL,
            channel=Channel.CHAT,
            probe_turn=probe_turn,
        )
        ctx.turn_started_at = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)
        with patch("personal_agent.llm_client.factory.get_llm_client", return_value=client):
            await execute_task_safe(ctx, session_manager)
        first_call: dict[str, Any] = client.respond.call_args_list[0].kwargs
        return first_call
    finally:
        ex._tool_registry = saved


@pytest.mark.asyncio
async def test_the_executor_builds_a_probe_prompt_from_the_tools_it_passes() -> None:
    """The real pipeline: a probe turn's awareness block equals the array it sends."""
    kwargs = await _first_call(probe_turn=True)
    passed = {t["function"]["name"] for t in kwargs["tools"]}
    awareness = kwargs["system_prompt"].split("Available tools", 1)[1].split("\n\n", 1)[0]

    assert passed <= set(_probe_tools())
    assert set(_awareness_tools("Available tools" + awareness)) == passed
    if "read_skill" not in passed:
        assert assemble_skill_catalog() not in kwargs["system_prompt"]


@pytest.mark.asyncio
async def test_the_executor_builds_an_owner_prompt_with_the_catalogue_and_every_tool() -> None:
    """The real pipeline: an owner turn keeps the catalogue and names every tool it sends."""
    kwargs = await _first_call(probe_turn=False)
    passed = {t["function"]["name"] for t in kwargs["tools"]}
    awareness = kwargs["system_prompt"].split("Available tools", 1)[1].split("\n\n", 1)[0]

    assert set(_awareness_tools("Available tools" + awareness)) == passed
    assert assemble_skill_catalog() in kwargs["system_prompt"]


async def _location_line_turn(
    registry: ToolRegistry, *, mode: Mode, probe_turn: bool
) -> tuple[str, set[str]]:
    """Drive a turn with no position; return the messages as text and the tools it passed."""
    import personal_agent.orchestrator.executor as ex

    saved = ex._tool_registry
    ex._tool_registry = registry
    try:
        client = _mock_client()
        session_manager = SessionManager()
        session_id = session_manager.create_session(mode, Channel.CHAT)
        ctx = ExecutionContext(
            session_id=session_id,
            trace_id="fre1892location000000000000000000",
            user_message="Where am I?",
            mode=mode,
            channel=Channel.CHAT,
            probe_turn=probe_turn,
        )
        ctx.turn_started_at = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)
        with patch("personal_agent.llm_client.factory.get_llm_client", return_value=client):
            await execute_task_safe(ctx, session_manager)
        kwargs = client.respond.call_args_list[0].kwargs
        passed = {t["function"]["name"] for t in kwargs.get("tools") or []}
        return json.dumps(kwargs["messages"]), passed
    finally:
        ex._tool_registry = saved


@pytest.mark.asyncio
async def test_the_location_line_is_in_an_owner_normal_turn_that_holds_get_location(
    registry: ToolRegistry,
) -> None:
    """The owner NORMAL turn keeps the line, so its text is unchanged."""
    text, passed = await _location_line_turn(registry, mode=Mode.NORMAL, probe_turn=False)
    assert "get_location" in passed
    assert "Call get_location for the last stored position" in text


@pytest.mark.asyncio
async def test_the_probe_turn_that_holds_get_location_keeps_the_location_line(
    registry: ToolRegistry,
) -> None:
    """Seeded negative for the test below: the probe list holds get_location."""
    text, passed = await _location_line_turn(registry, mode=Mode.NORMAL, probe_turn=True)
    assert "get_location" in passed
    assert "Call get_location for the last stored position" in text


@pytest.mark.asyncio
async def test_a_turn_without_get_location_gets_no_instruction_to_call_it(
    registry: ToolRegistry,
) -> None:
    """DEGRADED does not allow get_location, so the line must not tell the model to call it."""
    text, passed = await _location_line_turn(registry, mode=Mode.DEGRADED, probe_turn=False)
    assert "get_location" not in passed
    assert "Place: unknown." in text
    assert "Call get_location" not in text


# -- the tool-use prompt is built for the turn, not cut from a constant ------------------------


def test_the_tool_use_prompts_for_every_tool_are_the_constants() -> None:
    """The constants, and the builder with no tool filter, are one text."""
    assert tool_use_prompt(prompt_injected=False) == TOOL_USE_NATIVE_PROMPT
    assert tool_use_prompt(prompt_injected=True) == TOOL_USE_PROMPT_INJECTED


def test_the_native_owner_text_is_the_constant_for_the_full_normal_tool_list(
    registry: ToolRegistry,
) -> None:
    """The prompts of an owner NORMAL turn (production flags) are the constants."""
    names = prompt_tool_names(registry, Mode.NORMAL)
    assert tool_use_prompt(prompt_injected=False, tool_names=names) == TOOL_USE_NATIVE_PROMPT
    assert tool_use_prompt(prompt_injected=True, tool_names=names) == TOOL_USE_PROMPT_INJECTED


def test_a_probe_gets_no_rule_even_when_the_constants_do_not_hold_the_rules(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rules are built for the turn. A constant that lacks them cannot let the full text through."""
    monkeypatch.setattr(prompts_module, "_TOOL_RULES", "marker that no prompt holds")
    monkeypatch.setattr(prompts_module, "TOOL_USE_NATIVE_PROMPT", "an old prompt")
    monkeypatch.setattr(prompts_module, "TOOL_USE_PROMPT_INJECTED", "an old injected prompt")
    prompt, passed, _ = _build(registry, Mode.NORMAL, _probe_tools())
    assert "## Tools" in prompt
    assert _named_tools(prompt, registry.list_tool_names()) <= set(passed)
    assert "fetch_url" not in prompt


def test_the_injected_examples_follow_the_held_tools() -> None:
    """Each example is in the prompt only when the turn holds its tool."""
    both = tool_use_prompt(prompt_injected=True, tool_names=["web_search", "perplexity_query"])
    only_search = tool_use_prompt(prompt_injected=True, tool_names=["web_search", "weather"])
    neither = tool_use_prompt(prompt_injected=True, tool_names=["weather"])

    assert '"name": "web_search"' in both and '"name": "perplexity_query"' in both
    assert '"name": "web_search"' in only_search
    assert "perplexity_query" not in only_search
    assert "Examples:" in only_search
    assert "Examples:" not in neither
    assert "web_search" not in neither and "perplexity_query" not in neither


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("probe", [False, True])
def test_an_injected_prompt_names_only_the_passed_tools(
    registry: ToolRegistry, mode: Mode, probe: bool
) -> None:
    """Criterion 3 for the prompt-injected strategy: the examples name no tool that is not passed."""
    probe_tools = _probe_tools() if probe else None
    names = prompt_tool_names(registry, mode, probe_tools)
    base = assemble_base_system_prompt(_STANZA, names)
    prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.PROMPT_INJECTED,
        prompt_injected_tool_text="TOOLS RENDERED HERE",
        tool_names=names,
    )
    assert _named_tools(prompt, registry.list_tool_names()) <= set(names)
