"""FRE-2032: a statement whose quote is not in the answer is not checked. Invented text only.

No database, no network. Criterion 4 of the ticket: the Taiwan example never gives a statement with the
changed quote.
"""

# ruff: noqa: D103

from __future__ import annotations

import json

import pytest

from personal_agent.config import settings
from personal_agent.fact_check import runner
from personal_agent.fact_check.pipeline import Statement, list_statements
from personal_agent.fact_check.quote import quote_in_answer
from personal_agent.fact_check.store import NOT_CHECKED_REASONS
from tests.personal_agent.fact_check.fakes import FakeModel

TAIWAN = "The chips are made in Taiwan, to be exact — they're made in China, where the lines stand."
CHANGED = "made in China, to be exact"


@pytest.mark.parametrize(
    ("answer", "quote"),
    [
        ("Water boils at 100 degrees at sea level.", "Water boils at 100 degrees"),
        ("Water **boils** at 100 degrees.", "Water boils at 100 degrees"),  # marks do not count
        ("It was “made” in China — to be exact.", 'It was "made" in China - to be exact.'),
        ("Read [the docs](https://example.org/a) for the limit.", "Read the docs for the limit"),
        (
            "Read [the docs](https://example.org/a) for the limit.",
            "Read [the docs](https://example.org/a) for the limit",
        ),
        ("See ![chart](https://example.org/c.png) for the limit.", "See chart for the limit"),
        ("- first fact is here\n- second fact is here", "first fact is here second fact is here"),
        ("The a   b\n\nc line.", "a b c line"),
    ],
)
def test_a_quote_that_the_answer_holds_is_found(answer: str, quote: str) -> None:
    assert quote_in_answer(answer, quote)


@pytest.mark.parametrize(
    ("answer", "quote"),
    [
        (TAIWAN, CHANGED),
        ("Water boils at 100 degrees.", "Water boils at 90 degrees"),
        ("Water boils at 100 degrees.", ""),
        ("Water boils at 100 degrees.", "  "),
        ("", "Water boils"),
    ],
)
def test_a_quote_that_the_answer_does_not_hold_is_not_found(answer: str, quote: str) -> None:
    assert not quote_in_answer(answer, quote)


def test_the_new_reason_is_in_the_list_of_reasons() -> None:
    assert "quote_not_in_answer" in NOT_CHECKED_REASONS


def _statement(text: str, quote: str, *, main: bool = False, level: str = "act") -> Statement:
    return Statement(text, quote, main, level)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_taiwan_example_gives_no_statement_with_the_changed_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_min_relevance", "act")
    listing = json.dumps(
        {
            "main": {
                "statement": "The chips are made in China, to be exact.",
                "quote": CHANGED,
                "relevance": "core",
            },
            "facts": [
                {
                    "statement": "The chips are made in Taiwan.",
                    "quote": "The chips are made in Taiwan, to be exact",
                    "relevance": "act",
                }
            ],
        }
    )
    model = FakeModel(listing=listing)
    listed = await list_statements(model, "Where are the chips made?", TAIWAN)
    assert len(listed) == 2  # the model did list the changed quote: the guard below stops it

    plan, not_checked = await runner._make_plan(model, listed, 3, TAIWAN)

    assert [s.statement for s in plan] == ["The chips are made in Taiwan."]
    assert all(s.quote != CHANGED for s in plan)
    assert not_checked == {"quote_not_in_answer": {"core": 1, "act": 0, "detail": 0}}
    assert model.privates == [
        "The chips are made in Taiwan."
    ]  # the guard never saw the changed one


@pytest.mark.asyncio
async def test_when_every_quote_is_off_nothing_is_searched_and_the_counts_say_why() -> None:
    model = FakeModel()
    listed = [_statement("A", "words that are not there", main=True, level="core")]
    plan, not_checked = await runner._make_plan(model, listed, 3, "An answer with other words.")
    assert plan == []
    assert not_checked == {"quote_not_in_answer": {"core": 1, "act": 0, "detail": 0}}
    assert model.privates == []


@pytest.mark.asyncio
async def test_a_quote_across_a_markdown_link_stays_in_the_plan() -> None:
    answer = "Read [the docs](https://example.org/a) for the limit of 5 units."
    listed = [
        _statement("The limit is 5 units.", "Read the docs for the limit of 5 units", main=True)
    ]
    plan, not_checked = await runner._make_plan(FakeModel(), listed, 3, answer)
    assert [s.statement for s in plan] == ["The limit is 5 units."]
    assert not_checked == {}
