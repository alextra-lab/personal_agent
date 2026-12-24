# ruff: noqa: D103
"""FRE-1052 -- the transport event buffer keeps seven days.

A client still replays only what is above its own watermark.

Real Postgres (the test stack). The sweep is the one the gateway runs, with the configured
retention. Rows are aged by an UPDATE of ``created_at``, so no test waits.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from personal_agent.config import settings
from personal_agent.service.database import AsyncSessionLocal, engine
from personal_agent.transport.agui.event_buffer import SessionEventBuffer

pytestmark = pytest.mark.integration

_TEST_USER_ID = UUID("00000000-0000-0000-0000-000000001052")


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_tests() -> AsyncGenerator[None, None]:
    await engine.dispose()
    yield
    await engine.dispose()


async def _session_with_aged_events(ages_hours: list[int]) -> tuple[UUID, list[int]]:
    """Create a session with one event per age (hours old). Return the id and the seqs."""
    session_id = uuid4()
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                text(
                    "INSERT INTO users (user_id, email) VALUES (:uid, :email) "
                    "ON CONFLICT DO NOTHING"
                ),
                {"uid": _TEST_USER_ID, "email": "fre1052@test.local"},
            )
            await db.execute(
                text(
                    "INSERT INTO sessions (session_id, mode, user_id) VALUES (:sid, 'NORMAL', :uid)"
                ),
                {"sid": session_id, "uid": _TEST_USER_ID},
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - environment guard
        pytest.skip(f"test Postgres not reachable ({exc}); run make test-infra-up")
    seqs: list[int] = []
    async with AsyncSessionLocal() as db:
        buf = SessionEventBuffer(db)
        for age in ages_hours:
            seq = await buf.append(session_id, "TEXT_DELTA", {"type": "TEXT_DELTA", "age": age})
            await db.execute(
                text(
                    "UPDATE session_events SET created_at = NOW() - make_interval(hours => :h) "
                    "WHERE session_id = :sid AND seq = :seq"
                ),
                {"h": age, "sid": session_id, "seq": seq},
            )
            await db.commit()
            seqs.append(seq)
    return session_id, seqs


@pytest.mark.asyncio
async def test_the_sweep_deletes_at_the_new_boundary_not_the_old_one() -> None:
    # 8 days, 6 days, 30 hours, 1 hour old.
    session_id, seqs = await _session_with_aged_events([192, 144, 30, 1])

    async with AsyncSessionLocal() as db:
        await SessionEventBuffer(db).cleanup_expired(ttl_hours=settings.ws_event_ttl_hours)
        kept = [e["seq"] for e in await SessionEventBuffer(db).replay(session_id, after_seq=0)]

    assert kept == seqs[1:], "the 6-day and 30-hour rows survive, the 8-day row is gone"


@pytest.mark.asyncio
async def test_a_reconnect_replays_only_above_its_watermark_when_old_rows_are_kept() -> None:
    session_id, seqs = await _session_with_aged_events([144, 100, 30, 1])

    async with AsyncSessionLocal() as db:
        await SessionEventBuffer(db).cleanup_expired(ttl_hours=settings.ws_event_ttl_hours)
        replayed = await SessionEventBuffer(db).replay(session_id, after_seq=seqs[2])

    assert [e["seq"] for e in replayed] == [seqs[3]], "turns the client holds are not sent again"


@pytest.mark.asyncio
async def test_the_attach_start_does_not_depend_on_the_age_of_the_rows() -> None:
    """The attach reads ``latest_seq`` (the allocator). Old rows never move that start."""
    session_id, seqs = await _session_with_aged_events([144, 100, 30, 1])

    async with AsyncSessionLocal() as db:
        buf = SessionEventBuffer(db)
        latest = await buf.latest_seq(session_id)
        assert latest == seqs[-1]
        assert await buf.replay(session_id, after_seq=latest) == []
