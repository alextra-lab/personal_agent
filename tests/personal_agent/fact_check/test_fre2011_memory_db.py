"""FRE-2011: the memory correction on the test Neo4j (:7688). Invented facts only.

Seeded nodes carry the prefix ``fre2011-`` in their turn ids and are removed at the end.
"""

# ruff: noqa: D103

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio

from personal_agent.fact_check import corrections
from personal_agent.memory.service import MemoryService

pytestmark = pytest.mark.integration

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
PREFIX = "fre2011-"
TURN = f"{PREFIX}turn-1"
STATEMENT = "The Sunwell Tower opened in 1887."


@pytest_asyncio.fixture
async def service() -> AsyncIterator[MemoryService]:
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    yield svc
    async with svc.driver.session() as session:
        await session.run("MATCH (f:Fact) WHERE f.turn_id STARTS WITH $p DETACH DELETE f", p=PREFIX)
    await svc.disconnect()


def _fact(content: str) -> dict[str, Any]:
    when = datetime.now(timezone.utc) - timedelta(days=1)
    return {
        "content": content,
        "about": [],
        "stated_by": "assistant",
        "asserted_by": "agent",
        "provenance": {"observed_at": when.isoformat()},
    }


async def _write(
    svc: MemoryService, *contents: str, turn: str = TURN, user: uuid.UUID = OWNER
) -> None:
    await svc.write_facts(
        [_fact(c) for c in contents],
        turn_id=turn,
        session_id=f"{PREFIX}s",
        user_id=user,
        visibility="private",
        extractor_model="test-model",
    )


async def _rows(svc: MemoryService, turn: str = TURN) -> dict[str, dict[str, Any]]:
    async with svc.driver.session() as session:
        result = await session.run(
            "MATCH (f:Fact {turn_id: $t}) RETURN f.content AS content, "
            "f.content_before_correction AS before, f.corrected_by AS by, f.user_id AS user",
            t=turn,
        )
        rows = await result.data()
    return {str(r["content"]): r for r in rows}


async def _correct(
    svc: MemoryService, item: uuid.UUID, correction: str, *, user: uuid.UUID = OWNER
) -> int:
    return await corrections.apply_to_memory(
        svc, user_id=user, turn_id=TURN, item_id=item, statement=STATEMENT, correction=correction
    )


@pytest.mark.asyncio
async def test_only_the_one_fact_with_the_highest_share_changes(service: MemoryService) -> None:
    await _write(
        service,
        "The Sunwell Tower opened in 1887.",
        "The Sunwell Tower is a lattice of iron.",
        "Tea is green.",
    )
    item = uuid.uuid4()
    assert await _correct(service, item, "1889") == 1
    rows = await _rows(service)
    assert "The Sunwell Tower opened in 1889." in rows
    assert (
        rows["The Sunwell Tower opened in 1889."]["before"] == "The Sunwell Tower opened in 1887."
    )
    assert rows["The Sunwell Tower opened in 1889."]["by"] == str(item)
    assert rows["The Sunwell Tower is a lattice of iron."]["before"] is None
    assert rows["Tea is green."]["before"] is None


@pytest.mark.asyncio
async def test_a_tie_changes_nothing(service: MemoryService) -> None:
    await _write(
        service, "The Sunwell Tower opened in 1887.", "The Sunwell Tower opened in 1887, they say."
    )
    # both facts hold every word of the statement, so they tie
    assert await _correct(service, uuid.uuid4(), "1889") == 0
    assert all(r["before"] is None for r in (await _rows(service)).values())


@pytest.mark.asyncio
async def test_a_second_correction_replaces_the_first_and_keeps_the_first_old_text(
    service: MemoryService,
) -> None:
    await _write(service, "The Sunwell Tower opened in 1887.", "Tea is green.")
    item = uuid.uuid4()
    await _correct(service, item, "1889")
    assert await _correct(service, item, "The Sunwell Tower opened in 1890, for the fair.") == 1
    rows = await _rows(service)
    new = rows["The Sunwell Tower opened in 1890, for the fair."]
    assert new["before"] == "The Sunwell Tower opened in 1887."
    assert "The Sunwell Tower opened in 1889." not in rows


@pytest.mark.asyncio
async def test_leaving_corrected_gives_the_old_text_back(service: MemoryService) -> None:
    await _write(service, "The Sunwell Tower opened in 1887.", "Tea is green.")
    item, later = uuid.uuid4(), uuid.uuid4()
    await _correct(service, item, "1889")
    assert (
        await corrections.restore_in_memory(service, user_id=OWNER, turn_id=TURN, item_id=later)
    ) == 0, "another item does not restore it"
    assert (
        await corrections.restore_in_memory(service, user_id=OWNER, turn_id=TURN, item_id=item)
    ) == 1
    rows = await _rows(service)
    assert rows["The Sunwell Tower opened in 1887."]["before"] is None
    assert rows["The Sunwell Tower opened in 1887."]["by"] is None
    assert "The Sunwell Tower opened in 1889." not in rows


@pytest.mark.asyncio
async def test_another_users_facts_are_never_read_or_changed(service: MemoryService) -> None:
    await _write(service, "The Sunwell Tower opened in 1887.", user=OTHER)
    assert await _correct(service, uuid.uuid4(), "1889") == 0
    assert (
        await corrections.restore_in_memory(
            service, user_id=OWNER, turn_id=TURN, item_id=uuid.uuid4()
        )
        == 0
    )
    ((row,),) = [[r] for r in (await _rows(service)).values()]
    assert row["content"] == "The Sunwell Tower opened in 1887." and row["before"] is None


@pytest.mark.asyncio
async def test_fre2016_a_correction_before_the_consolidation_can_still_be_given_back(
    service: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person corrects first, the consolidator writes later, and a later "kept" restores the text."""
    from personal_agent.config import settings
    from personal_agent.fact_check import store

    item = uuid.UUID("00000000-0000-4000-8000-0000000000a1")

    async def corrected(
        user_id: uuid.UUID, message_ids: list[str]
    ) -> list[store.CorrectedStatement]:
        return [
            store.CorrectedStatement(TURN, item, STATEMENT, "The Sunwell Tower opened in 1889.")
        ]

    monkeypatch.setattr(corrections.store, "corrected_statements", corrected)
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    extracted = [_fact("The Sunwell Tower opened in 1887."), _fact("Tea is green.")]
    facts = await corrections.apply_to_extraction(OWNER, TURN, extracted)
    await service.write_facts(
        facts,
        turn_id=TURN,
        session_id=f"{PREFIX}s",
        user_id=OWNER,
        visibility="private",
        extractor_model="test-model",
    )
    rows = await _rows(service)
    written = rows["The Sunwell Tower opened in 1889."]
    assert written["before"] == "The Sunwell Tower opened in 1887." and written["by"] == str(item)
    assert rows["Tea is green."]["before"] is None and rows["Tea is green."]["by"] is None
    # A later decision that leaves "corrected" gives the extracted text back.
    assert (
        await corrections.restore_in_memory(service, user_id=OWNER, turn_id=TURN, item_id=item) == 1
    )
    restored = await _rows(service)
    assert set(restored) == {"The Sunwell Tower opened in 1887.", "Tea is green."}
    assert restored["The Sunwell Tower opened in 1887."]["before"] is None
    assert restored["The Sunwell Tower opened in 1887."]["by"] is None
