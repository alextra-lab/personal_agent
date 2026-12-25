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
    PASSAGE_SHARE_CHARS,
    FactHit,
    fact_cost,
    fact_id_for,
    fact_visibility,
    fill_result,
    select_facts,
)
from personal_agent.memory.passages import RESULT_CHARS, Piece, _json_chars
from personal_agent.memory.service import MemoryService

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _fact(n: int, text: str, days: int = 0, about: tuple[str, ...] = ()) -> FactHit:
    return FactHit(f"f{n}", text, about, "user", "user", _T0 + timedelta(days=days), f"t{n}", "s")


def _piece(n: int, text: str) -> Piece:
    return Piece(f"p{n}", "s", _T0 + timedelta(days=n), "user", 0, text)


def test_the_default_split_is_3500_and_7500_of_11000() -> None:
    assert FACT_CHARS == 3_500
    assert PASSAGE_SHARE_CHARS == 7_500
    assert RESULT_CHARS == 11_000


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


def test_both_full_gives_about_3500_and_7500() -> None:
    facts, pieces = fill_result(_many_facts(60), _many_pieces(30), "pump hose")
    f, p = _chars(facts, pieces)
    # A passage is one block of 1,000 characters, so the part that does not fit goes to the facts.
    assert FACT_CHARS - 250 < f <= FACT_CHARS + 1_100
    assert PASSAGE_SHARE_CHARS - 1_100 < p <= PASSAGE_SHARE_CHARS
    assert RESULT_CHARS - 250 < f + p <= RESULT_CHARS


def test_what_the_passages_leave_goes_to_the_facts() -> None:
    facts, pieces = fill_result(_many_facts(100), _many_pieces(2), "pump hose")
    f, p = _chars(facts, pieces)
    assert p < 2_500 and f > FACT_CHARS
    assert f + p <= RESULT_CHARS


def test_what_the_facts_leave_goes_to_the_passages() -> None:
    facts, pieces = fill_result(_many_facts(2), _many_pieces(30), "pump hose")
    f, p = _chars(facts, pieces)
    assert f < 600 and p > PASSAGE_SHARE_CHARS
    assert f + p <= RESULT_CHARS


def test_facts_only_and_passages_only_use_the_whole_space() -> None:
    facts, none = fill_result(_many_facts(100), [], "pump hose")
    assert none == [] and RESULT_CHARS - 250 < sum(map(fact_cost, facts)) <= RESULT_CHARS
    nothing, pieces = fill_result([], _many_pieces(30), "pump hose")
    assert nothing == [] and sum(_json_chars(p.text) for p in pieces) > RESULT_CHARS - 1_100


def test_the_facts_never_lose_one_when_the_passages_take_the_leftover() -> None:
    facts = _many_facts(60)
    first = select_facts(facts, "pump hose", limit_chars=FACT_CHARS)
    chosen, _ = fill_result(facts, _many_pieces(30), "pump hose")
    assert {f.fact_id for f in first} <= {f.fact_id for f in chosen}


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
