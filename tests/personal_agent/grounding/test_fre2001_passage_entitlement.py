"""FRE-2001: a passage of an original message grants no more trust than a turn summary does today.

An answer of the assistant can hold the text of a web page, and it is the model's own earlier
output. The words of the user are the user's. The check runs through the real registry, with the
exact keys that ``search_memory_executor`` emits.
"""

from __future__ import annotations

import json

import pytest

from personal_agent.grounding.source_registry import Entitlement, SourceRegistry
from personal_agent.tools.memory_search import _PASSAGES_NOTE


def _passage(said_by: str = "user", **extra: object) -> dict[str, object]:
    return {
        "date": "2026-02-07",
        "said_by": said_by,
        "session_id": "s",
        "turn_id": "t",
        "text": "The battery is 418 Wh.",
        **extra,
    }


def _entitlement(output: dict[str, object]) -> Entitlement:
    registration = SourceRegistry(turn_id="turn-fre2001").register_tool_result(
        tool_name="search_memory", arguments={"query": "zzz"}, content=json.dumps(output)
    )
    assert registration.source is not None
    return registration.source.entitlement


def _result(passages: object, **extra: object) -> dict[str, object]:
    return {
        "matched_turns": [],
        "entities": [],
        "claims": [],
        "passages": passages,
        "passages_note": _PASSAGES_NOTE,
        **extra,
    }


def test_the_baseline_a_turns_only_result_is_external_today() -> None:
    assert _entitlement({"matched_turns": [{"turn_id": "t"}], "claims": []}) is Entitlement.EXTERNAL


def test_a_passage_of_the_user_is_user_stated_never_above() -> None:
    assert _entitlement(_result([_passage("user")])) is Entitlement.USER_STATED


def test_a_passage_of_the_assistant_is_agent_derived() -> None:
    assert _entitlement(_result([_passage("assistant")])) is Entitlement.AGENT_DERIVED


def test_one_assistant_passage_among_user_passages_demotes_the_call() -> None:
    assert (
        _entitlement(_result([_passage("user"), _passage("assistant")]))
        is Entitlement.AGENT_DERIVED
    )


def test_a_passage_of_a_turn_with_web_text_is_agent_derived() -> None:
    passage = _passage("assistant", web_text_possible=True)
    assert _entitlement(_result([passage])) is Entitlement.AGENT_DERIVED


def test_an_empty_list_of_passages_changes_nothing() -> None:
    assert _entitlement(_result([])) is Entitlement.EXTERNAL


def test_a_user_passage_does_not_lift_an_agent_derived_entity() -> None:
    entity = {
        "name": "E",
        "type": "Event",
        "description": None,
        "mentions": 1,
        "provenance_state": "unprovenanced",
        "extractor_model": "qwen",
        "source_referents": [],
    }
    output = _result([_passage("user")], entities=[entity])
    assert _entitlement(output) is Entitlement.AGENT_DERIVED


@pytest.mark.parametrize(
    "passages",
    [
        "not a list",
        [("not", "a", "mapping")],
        [_passage("user", surprise="a key that nobody audited")],
        [_passage("somebody else")],
        [{"text": "no speaker"}],
    ],
    ids=["not-a-list", "not-a-mapping", "unknown-key", "other-speaker", "no-speaker"],
)
def test_a_shape_that_is_not_understood_is_denied(passages: object) -> None:
    assert _entitlement(_result(passages)) is Entitlement.AGENT_DERIVED
