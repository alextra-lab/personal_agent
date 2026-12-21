"""FRE-1917: the prompt states no false step budget and asks for a source for claims about Seshat.

A prompt test shows that the text reaches the model. It cannot show that the model follows it:
master reads the answers of local probe turns after the deploy.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.executor import _render_memory_section_with_ids
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prepend_tool_prompts,
)
from personal_agent.orchestrator.prompts import (
    GROUNDING_CONTRACT_PROMPT,
    TOOL_USE_NATIVE_PROMPT,
    TOOL_USE_PROMPT_INJECTED,
    tool_use_rules,
)

_STANZA = "## Operator\nYou are assisting Test User."
# Distinct text of the FRE-1917 rule, in the words of the final prompt (FRE-1929): memory does not
# count for a claim about the agent itself.
_SELF_CLAIM_RULE = "For a claim about yourself, memory does not count"
_NOT_CHECKED_SENTENCE = '"I don\'t have a source for that" and "not checked" are correct answers.'
_STEP_LIMIT = re.compile(r"≤\s*\d|\b\d+\s+tool calls|Step budget", re.IGNORECASE)

# Tool sets of a turn: every tool, a probe turn with one tool, a turn with no tool, and a turn
# that holds `read`.
_TOOL_SETS: list[tuple[str, ...]] = [
    ("web_search", "fetch_url", "weather", "perplexity_query", "bash", "read"),
    ("web_search",),
    (),
    ("read", "bash"),
]


def _prompt(names: tuple[str, ...]) -> str:
    base = assemble_base_system_prompt(_STANZA, names)
    prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    return prompt


@pytest.mark.parametrize("names", _TOOL_SETS)
def test_the_rendered_prompt_states_no_step_limit_number(names: tuple[str, ...]) -> None:
    """AC-2: no "<= 6 tool calls" and no number that reads as a limit, for any tool set."""
    assert _STEP_LIMIT.search(_prompt(names)) is None


@pytest.mark.parametrize("text", [TOOL_USE_NATIVE_PROMPT, TOOL_USE_PROMPT_INJECTED])
def test_both_prompt_variants_state_no_step_limit_number(text: str) -> None:
    """AC-2: the native and the prompt-injected constants hold no limit number either."""
    assert _STEP_LIMIT.search(text) is None


@pytest.mark.parametrize("names", _TOOL_SETS)
def test_the_prompt_says_the_harness_sets_the_limit_and_announces_the_rounds_left(
    names: tuple[str, ...],
) -> None:
    """The efficiency guidance stays, with one sentence on who sets the real limit."""
    rules = tool_use_rules(names)
    assert "The harness sets the number of tool rounds and tells you when few remain." in rules
    assert "When the results you have answer the question, answer." in rules


def test_the_countdown_the_sentence_names_exists() -> None:
    """The sentence is true only while the harness announces the rounds left."""
    from personal_agent.orchestrator.executor import _tool_budget_message

    assert "2 tool round(s) remaining" in _tool_budget_message(2)
    assert "last round" in _tool_budget_message(0)


@pytest.mark.parametrize("names", _TOOL_SETS)
def test_the_prompt_holds_the_self_claim_source_rule(names: tuple[str, ...]) -> None:
    """AC-2: a claim about Seshat needs a tool result of this turn or the prompt's own text."""
    prompt = _prompt(names)
    assert _SELF_CLAIM_RULE in prompt
    assert "A source is a tool or web result of this turn" in GROUNDING_CONTRACT_PROMPT
    assert "it can be out of date" in GROUNDING_CONTRACT_PROMPT
    assert "or this prompt" in GROUNDING_CONTRACT_PROMPT


@pytest.mark.parametrize("names", [("web_search",), ()])
def test_the_not_checked_sentence_is_in_a_prompt_without_the_read_tool(
    names: tuple[str, ...],
) -> None:
    """AC-3: the sentence does not depend on `read`, and the prompt does not name `read`."""
    prompt = _prompt(names)
    assert _NOT_CHECKED_SENTENCE in prompt
    assert "`read`" not in prompt


def test_the_new_text_is_static_and_in_the_unconditional_grounding_block() -> None:
    """The cache prefix stays shared: no digit, date or name in the added sentences."""
    start = GROUNDING_CONTRACT_PROMPT.index(_SELF_CLAIM_RULE)
    added = GROUNDING_CONTRACT_PROMPT[start:].splitlines()[0]
    assert not re.search(r"\d", added)
    assert _prompt(("web_search",)) == _prompt(("web_search",))


def test_the_exemption_for_what_the_turn_found_does_not_cover_conclusions_about_seshat() -> None:
    """The exemption names what the turn searched and found, and the rule covers claims about the agent."""
    assert "what you searched and found this turn need no source" in GROUNDING_CONTRACT_PROMPT
    assert "every claim you make, about the world and about yourself" in GROUNDING_CONTRACT_PROMPT


def test_the_memory_block_says_memory_about_seshat_may_be_out_of_date() -> None:
    """One sentence, once, in the memory block that offers entities and past conversations."""
    items: list[dict[str, Any]] = [
        {"type": "entity", "name": "Seshat", "description": "the agent", "entity_type": "Concept"},
        {"type": "episode", "summary": "an earlier chat", "key_entities": ["a"]},
    ]
    text, _, _ = _render_memory_section_with_ids(items)
    assert "## Your Memory Graph" in text
    assert text.count("may be out of date") == 1
    assert "configuration" in text.split("may be out of date")[0].splitlines()[-1]
