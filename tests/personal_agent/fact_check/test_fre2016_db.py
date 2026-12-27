"""FRE-2016: the reads of the decisions on the test Postgres. Invented data only.

Uses the fixtures of the FRE-2011 database tests (the tables are made from the migration files).

Marker: ``integration`` (needs the test Postgres on :5433).
"""

# ruff: noqa: D103, F401, F811

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from personal_agent.fact_check import store
from tests.personal_agent.fact_check.test_fre2011_db import (
    TRACE,
    WRONG,
    _checked,
    _events,
    _private_guard,
    _user,
    maker,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_an_item_that_nobody_decided_is_not_read(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid, _ = await _checked(maker, uid)
    assert await store.decided_items(uid, sid) == []
    assert await store.corrected_statements(uid, [TRACE]) == []


async def test_a_correction_is_read_for_its_owner_its_conversation_and_its_turn_only(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    alice, bob = await _user(maker), await _user(maker)
    a_sid, a_item = await _checked(maker, alice)
    b_sid, b_item = await _checked(maker, bob)  # the same trace id in another conversation
    await store.set_decision(alice, UUID(a_item), "corrected", "Alice value.", 0)
    await store.set_decision(bob, UUID(b_item), "corrected", "Bob value.", 0)

    (mine,) = await store.decided_items(alice, a_sid)
    assert (mine.item_id, mine.message_id, mine.decision, mine.correction) == (
        a_item,
        TRACE,
        "corrected",
        "Alice value.",
    )
    assert mine.statement == str(WRONG["statement"])
    assert await store.decided_items(alice, b_sid) == [], "another conversation, another user"
    assert await store.decided_items(bob, a_sid) == []

    assert [c.correction for c in await store.corrected_statements(alice, [TRACE])] == [
        "Alice value."
    ]
    assert [c.correction for c in await store.corrected_statements(bob, [TRACE])] == ["Bob value."]
    assert await store.corrected_statements(alice, ["another-turn"]) == []
    assert await store.corrected_statements(alice, []) == []


async def test_a_withdrawn_decision_is_still_a_decided_item_but_no_longer_a_correction(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid, item = await _checked(maker, uid)
    await store.set_decision(uid, UUID(item), "corrected", "A value.", 0)
    for decision in ("kept", "open", "unimportant"):
        await store.set_decision(uid, UUID(item), decision, None, 0)  # type: ignore[arg-type]
        (row,) = await store.decided_items(uid, sid)
        assert (row.decision, row.correction) == (decision, None)
        assert await store.corrected_statements(uid, [TRACE]) == [], decision
