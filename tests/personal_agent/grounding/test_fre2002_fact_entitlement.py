"""FRE-2002: a fact grants trust by who stated it, and an unknown shape denies.

The check runs through the real registry, with the exact keys that ``search_memory`` emits.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import json

import pytest

from personal_agent.grounding.source_registry import Entitlement, SourceRegistry


def _fact(stated_by: str = "user", **extra: object) -> dict[str, object]:
    return {
        "date": "2026-02-07",
        "stated_by": stated_by,
        "text": "The Kestrel pump needs a 12 millimetre hose.",
        "about": ["Kestrel pump"],
        **extra,
    }


def _entitlement(output: dict[str, object]) -> Entitlement:
    registration = SourceRegistry(turn_id="turn-fre2002").register_tool_result(
        tool_name="search_memory", arguments={"query": "zzz"}, content=json.dumps(output)
    )
    assert registration.source is not None
    return registration.source.entitlement


def _result(facts: object, **extra: object) -> dict[str, object]:
    return {"matched_turns": [], "entities": [], "claims": [], "facts": facts, **extra}


def test_a_result_with_only_facts_of_the_assistant_is_not_external() -> None:
    """Before FRE-2002, a result with only unknown keys fell to EXTERNAL, the highest tier."""
    assert _entitlement(_result([_fact("assistant")])) is Entitlement.AGENT_DERIVED


def test_a_fact_of_the_user_is_user_stated_never_above() -> None:
    assert _entitlement(_result([_fact("user")])) is Entitlement.USER_STATED


def test_one_fact_of_the_assistant_among_facts_of_the_user_demotes_the_call() -> None:
    assert _entitlement(_result([_fact("user"), _fact("assistant")])) is Entitlement.AGENT_DERIVED


def test_a_label_user_that_the_words_do_not_support_is_agent_derived() -> None:
    assert _entitlement(_result([_fact("user", unconfirmed=True)])) is Entitlement.AGENT_DERIVED


def test_an_empty_list_of_facts_changes_nothing() -> None:
    assert _entitlement(_result([])) is Entitlement.EXTERNAL


def test_facts_of_the_user_and_passages_of_the_user_are_user_stated() -> None:
    passage = {"date": "d", "said_by": "user", "session_id": "s", "turn_id": "t", "text": "x"}
    assert _entitlement(_result([_fact("user")], passages=[passage])) is Entitlement.USER_STATED


def test_a_passage_of_the_assistant_demotes_a_call_with_facts_of_the_user() -> None:
    passage = {"date": "d", "said_by": "assistant", "session_id": "s", "turn_id": "t", "text": "x"}
    assert _entitlement(_result([_fact("user")], passages=[passage])) is Entitlement.AGENT_DERIVED


def test_a_fact_of_the_user_does_not_lift_an_agent_derived_entity() -> None:
    entity = {
        "name": "E",
        "type": "Event",
        "description": None,
        "mentions": 1,
        "provenance_state": "unprovenanced",
        "extractor_model": "qwen",
        "source_referents": [],
    }
    assert _entitlement(_result([_fact("user")], entities=[entity])) is Entitlement.AGENT_DERIVED


@pytest.mark.parametrize(
    "facts",
    [
        "not a list",
        [("not", "a", "mapping")],
        [_fact("user", surprise="a key that nobody audited")],
        [_fact("somebody else")],
        [{"text": "no speaker"}],
        [_fact("user", text=7)],
        [_fact("user", about="not a list")],
    ],
    ids=[
        "not-a-list",
        "not-a-mapping",
        "unknown-key",
        "other-speaker",
        "no-speaker",
        "text-not-string",
        "about-not-list",
    ],
)
def test_a_shape_that_is_not_understood_is_denied(facts: object) -> None:
    assert _entitlement(_result(facts)) is Entitlement.AGENT_DERIVED
