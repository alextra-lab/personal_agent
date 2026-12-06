"""FRE-1515 (ADR-0154 D2, D7, AC-10) — the decline prompt that ships is the prompt the probe qualifies.

On a ``planner_asked`` turn the planner system prompt carries the FRE-1498 decline rule and a
schema that admits ``SINGLE``. The D7 probe renders that prompt in
``scripts/eval/fre1537/render.py`` and records its SHA-256 in the configuration fingerprint.
If production rendered it differently, the qualified hash would not be the deployed one.
"""

from __future__ import annotations

import pytest
from scripts.eval.fre1537 import render

from personal_agent.config.seshat_effort import (
    EffortLevel,
    effort_spec,
    reset_current_effort,
    set_current_effort,
)
from personal_agent.orchestrator.expansion_controller import (
    _P2_DECOMPOSITION_POLICY,
    _build_planner_system_prompt,
)

SURFACES = [
    [],
    ["web_search"],
    ["web_search", "fetch_url", "read", "search_memory"],
]


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("level", ["fast", "standard", "deep", None])
def test_the_decline_prompt_equals_the_probe_rendering(
    surface: list[str], level: EffortLevel | None
) -> None:
    """FRE-1622 (ADR-0157 D7 rule 1): every level's D2 prompt, rendered as the turn renders it."""
    token = set_current_effort(effort_spec(level))
    try:
        production = _build_planner_system_prompt(surface, admit_single=True)
    finally:
        reset_current_effort(token)
    assert production == render.render_system_prompt(surface, level)
    assert render.prompt_hash(production) == render.prompt_hash(
        render.render_system_prompt(surface, level)
    )


def test_the_probe_carries_the_production_p2_block() -> None:
    assert render.P2_BLOCK == _P2_DECOMPOSITION_POLICY


@pytest.mark.parametrize("surface", SURFACES)
def test_without_the_flag_the_prompt_offers_no_decline(surface: list[str]) -> None:
    prompt = _build_planner_system_prompt(surface)
    assert prompt == _build_planner_system_prompt(surface, admit_single=False)
    assert "SINGLE" not in prompt
    assert '"strategy": "HYBRID|DECOMPOSE"' in prompt


def test_the_decline_prompt_carries_the_decline_rule() -> None:
    prompt = _build_planner_system_prompt(["web_search"], admit_single=True)
    assert render.DECLINE_RULE in prompt
    # The rule is the first rule, as the probe placed it.
    assert prompt.index("Rules:\n") + len("Rules:\n") == prompt.index(render.DECLINE_RULE)


@pytest.mark.parametrize("surface", SURFACES)
def test_the_decline_prompt_gives_the_single_answer_first_and_the_plan_schema_second(
    surface: list[str],
) -> None:
    """FRE-1837 AC-1: the schema lines of a decline turn lead with the default SINGLE answer."""
    prompt = _build_planner_system_prompt(surface, admit_single=True)
    lead = (
        "Output ONLY valid JSON. The default answer is:\n"
        '{"strategy": "SINGLE", "tasks": []}\n'
        "Only when the query needs sub-tasks, use this schema instead:\n"
        '{"strategy": "HYBRID|DECOMPOSE", "tasks": [{"name": "string", '
    )
    assert lead in prompt
    # The old one-schema form and the three-way strategy list are gone from this prompt.
    assert "matching this schema" not in prompt
    assert "SINGLE|HYBRID|DECOMPOSE" not in prompt
    # The plan schema after the lead is the one of the prompt without a decline.
    plain = _build_planner_system_prompt(surface)
    assert plain.count('{"strategy": "HYBRID|DECOMPOSE", "tasks": [{"name": "string", ') == 1
    after = '{"strategy": "HYBRID|DECOMPOSE", "tasks": [{"name": "string", '
    assert (
        prompt[prompt.index(after) :].split("Rules:\n", 1)[0]
        == (plain[plain.index(after) :].split("Rules:\n", 1)[0])
    )


@pytest.mark.parametrize("surface", SURFACES)
def test_the_prompt_without_a_decline_keeps_its_one_schema_lead(surface: list[str]) -> None:
    """FRE-1837: ``admit_single`` false is not changed (its bytes are also pinned by the fixture)."""
    prompt = _build_planner_system_prompt(surface)
    assert 'Output ONLY valid JSON matching this schema:\n{"strategy": "HYBRID|DECOMPOSE"' in prompt
    assert "The default answer is" not in prompt


def test_the_decline_rule_names_single_actions_and_replies_about_an_earlier_answer() -> None:
    """FRE-1837 AC-1: the rendered D2 prompt holds the two new decline categories.

    The categories are named by kind and not with the wording of a probe fixture, so a pass of
    the D7 probe is evidence about the rule and not about a copied phrase.
    """
    prompt = _build_planner_system_prompt(["web_search"], admit_single=True)
    rule = prompt[prompt.index(render.DECLINE_RULE) :].split("\n", 1)[0].lower()
    # Category 1: one action that one assistant can do with its own tools.
    assert "one action" in rule
    assert "run one tool or skill" in rule
    assert "check one log or status" in rule
    # Category 2: a reply about an earlier answer.
    assert "reply about an earlier answer" in rule
    for kind in ("correction", "complaint", "clarification"):
        assert kind in rule
    # Expansion needs two or more independent parts.
    assert "two or more independent parts" in rule
