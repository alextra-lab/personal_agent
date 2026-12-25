"""FRE-2002: choose the facts and share the space of the result with the passages."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.exceptions import FactsWriteFailedError
from personal_agent.memory.facts import (
    FACT_CHARS,
    FACT_ITEM_CHARS,
    PASSAGE_CHARS,
    FactHit,
    fact_cost,
    fact_id_for,
    fact_visibility,
    fill_result,
    select_facts,
)
from personal_agent.memory.passages import Piece, _json_chars
from personal_agent.memory.service import MemoryService

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _fact(n: int, text: str, days: int = 0, about: tuple[str, ...] = ()) -> FactHit:
    return FactHit(f"f{n}", text, about, "user", "user", _T0 + timedelta(days=days), f"t{n}", "s")


def _piece(n: int, text: str) -> Piece:
    return Piece(f"p{n}", "s", _T0 + timedelta(days=n), "user", 0, text)


def test_the_id_is_stable_for_the_same_turn_and_sentence_only() -> None:
    a = fact_id_for("u", "t", "The pump  needs a hose.")
    assert a == fact_id_for("u", "t", "the pump needs a hose.")
    assert a != fact_id_for("u", "t2", "The pump needs a hose.")
    assert a != fact_id_for("u2", "t", "The pump needs a hose.")


def test_the_best_facts_fill_the_budget_and_come_back_in_time_order() -> None:
    facts = [
        _fact(1, "The pump hose is 12 millimetre.", days=9),
        _fact(2, "Unrelated sentence about the weather.", days=1),
        _fact(3, "The pump hose changed to 16 millimetre.", days=3),
    ]
    one = select_facts(facts, "pump hose", limit_chars=sum(map(fact_cost, facts[::2])))
    assert [f.fact_id for f in one] == ["f3", "f1"]  # time order, the weather fact is out


def test_a_fact_costs_its_text_and_its_names() -> None:
    assert fact_cost(_fact(1, "ab", about=("cd", "e"))) == FACT_ITEM_CHARS + 2 + 2 + 1


def test_nothing_in_a_zero_budget() -> None:
    assert select_facts([_fact(1, "pump")], "pump", limit_chars=0) == []


def _many_facts(count: int) -> list[FactHit]:
    return [_fact(i, f"pump hose fact {i} " + "x" * 180, days=i) for i in range(count)]


def _many_pieces(count: int) -> list[Piece]:
    return [_piece(i, f"pump hose passage {i} " + "y" * 1000) for i in range(count)]


def _chars(facts: list[FactHit], pieces: list[Piece]) -> tuple[int, int]:
    return sum(map(fact_cost, facts)), sum(_json_chars(p.text) for p in pieces)


def test_each_side_has_its_own_11000_characters_and_nothing_is_shared() -> None:
    facts, pieces = fill_result(_many_facts(200), _many_pieces(60), "pump hose")
    f, p = _chars(facts, pieces)
    assert FACT_CHARS == 11_000 and PASSAGE_CHARS == 11_000
    assert FACT_CHARS - 250 < f <= FACT_CHARS
    assert PASSAGE_CHARS - 1_100 < p <= PASSAGE_CHARS
    assert f + p <= FACT_CHARS + PASSAGE_CHARS


def test_what_one_side_leaves_unused_is_not_given_to_the_other() -> None:
    few_facts, many_pieces = fill_result(_many_facts(2), _many_pieces(60), "pump hose")
    f, p = _chars(few_facts, many_pieces)
    assert f < 600 and PASSAGE_CHARS - 1_100 < p <= PASSAGE_CHARS
    many_facts, few_pieces = fill_result(_many_facts(200), _many_pieces(2), "pump hose")
    f, p = _chars(many_facts, few_pieces)
    assert p < 2_500 and FACT_CHARS - 250 < f <= FACT_CHARS


def test_a_fact_takes_the_visibility_of_its_conversation_and_never_widens() -> None:
    assert fact_visibility("group", "u-1") == "group"
    assert fact_visibility("private:u-1", "u-1") == "private:u-1"
    assert fact_visibility("private", "u-1") == "private:u-1"
    assert fact_visibility("", "u-1") == "private:u-1"
    assert fact_visibility("anything new", "u-1") == "private:u-1"


@pytest.mark.asyncio
async def test_a_database_error_in_the_facts_write_is_raised_not_hidden_as_zero() -> None:
    session = MagicMock()
    session.run = AsyncMock(side_effect=RuntimeError("connection lost"))
    driver = MagicMock()
    driver.session.return_value.__aenter__ = AsyncMock(return_value=session)
    driver.session.return_value.__aexit__ = AsyncMock(return_value=False)
    service = MemoryService()  # fre-375-allow: the driver is a mock, nothing connects
    service.driver = driver
    service.connected = True
    fact = {"content": "A sentence.", "about": [], "stated_by": "user", "asserted_by": "user"}
    with pytest.raises(FactsWriteFailedError):
        await service.write_facts(
            [fact],
            turn_id="t",
            session_id="s",
            user_id=uuid.uuid4(),
            visibility="group",
            extractor_model="m",
        )
