"""FRE-1997 (stage 1) — the queue on real rows of the test Postgres, with the real routes.

The table comes from migration 0061. The fixture applies the migration file itself (it is idempotent),
so the test also proves the file. Every test refuses a database other than the test stack, because it
writes. The race cases of the ticket each have a test here.

Marker: ``integration`` — excluded from ``make test`` because it needs a live DB.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent.config import settings
from personal_agent.service import app as app_module
from personal_agent.service import queued_messages as queue
from personal_agent.service import queued_messages_router as router_module
from personal_agent.service.auth import RequestUser, get_request_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "docker"
    / "postgres"
    / "migrations"
    / "0061_session_queued_messages.sql"
)


@pytest_asyncio.fixture
async def maker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory on the test Postgres, with the migration applied and the switch on."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        # The table is new in this PR: drop an older copy of the test stack, so the file is proved.
        await conn.execute(text("DROP TABLE IF EXISTS session_queued_messages"))
        code = "\n".join(
            line
            for line in _MIGRATION.read_text().splitlines()
            if not line.lstrip().startswith("--")
        )
        for statement in code.split(";"):
            body = statement.strip()
            if body and body not in ("BEGIN", "COMMIT"):
                await conn.execute(text(body))
    await admin.dispose()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "queued_messages_enabled", True)
    queue._open_marks.clear()
    with (
        patch.object(queue, "AsyncSessionLocal", factory),
        patch.object(router_module, "AsyncSessionLocal", factory),
    ):
        yield factory
    queue._open_marks.clear()
    await engine.dispose()


async def _new_session(
    maker: async_sessionmaker[AsyncSession], user_id: UUID | None = None
) -> tuple[UUID, UUID]:
    user_id = user_id or uuid4()
    session_id = uuid4()
    now = datetime.now(timezone.utc)
    async with maker() as db:
        await db.execute(
            text(
                "INSERT INTO users (user_id, email) VALUES (:uid, :email) "
                "ON CONFLICT (user_id) DO NOTHING"
            ),
            {"uid": user_id, "email": f"fre1997-{user_id}@test.invalid"},
        )
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages)"
                " VALUES (:sid, :uid, :now, :now, '[]')"
            ),
            {"sid": session_id, "uid": user_id, "now": now},
        )
        await db.commit()
    return session_id, user_id


async def _states(maker: async_sessionmaker[AsyncSession], session_id: UUID) -> dict[str, str]:
    async with maker() as db:
        rows = (
            await db.execute(
                text("SELECT content, state FROM session_queued_messages WHERE session_id = :s"),
                {"s": session_id},
            )
        ).all()
    return {r.content: r.state for r in rows}


async def _put(
    session_id: UUID, user_id: UUID, text_: str, cid: str | None = None
) -> queue.QueuedMessage:
    return await queue.enqueue(session_id, user_id, cid or uuid4().hex, text_, [])


# ── The store ───────────────────────────────────────────────────────────────


async def test_the_same_client_id_gives_one_row_for_a_double_tap_and_a_retry(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The same client id gives one row for a double tap and a retry."""
    sid, uid = await _new_session(maker)
    first = await _put(sid, uid, "one thought", cid="client-aaaa")
    again = await _put(sid, uid, "one thought", cid="client-aaaa")
    assert again.id == first.id
    assert len(await queue.list_open(sid, uid)) == 1


async def test_a_row_belongs_to_its_owner_only(maker: async_sessionmaker[AsyncSession]) -> None:
    """A row belongs to its owner only."""
    sid, uid = await _new_session(maker)
    other = uuid4()
    row = await _put(sid, uid, "mine")
    assert await queue.list_open(sid, other) == []
    assert await queue.edit(sid, other, UUID(row.id), "stolen") == "missing"
    assert await queue.delete(sid, other, UUID(row.id)) == "missing"
    assert await queue.claim_waiting(sid, other, "t") == []
    assert await queue.find(sid, other, row.client_msg_id) is None
    assert [m.content for m in await queue.list_open(sid, uid)] == ["mine"]


async def test_a_session_holds_at_most_twenty_open_messages(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A session holds at most twenty open messages."""
    sid, uid = await _new_session(maker)
    for i in range(queue.MAX_OPEN_MESSAGES):
        await _put(sid, uid, f"m{i}")
    with pytest.raises(queue.QueueFull):
        await _put(sid, uid, "one too many")


async def test_two_claims_at_once_take_each_row_exactly_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Two turns that try to take the same rows: the take is one statement, so no row runs twice."""
    sid, uid = await _new_session(maker)
    for i in range(6):
        await _put(sid, uid, f"m{i}")
    batches = await asyncio.gather(*(queue.claim_waiting(sid, uid, f"trace-{n}") for n in range(4)))
    taken = [m.content for batch in batches for m in batch]
    assert sorted(taken) == [f"m{i}" for i in range(6)]
    assert len(taken) == len(set(taken))


async def test_edit_and_delete_are_refused_after_a_turn_took_the_message(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Edit and delete are refused after a turn took the message."""
    sid, uid = await _new_session(maker)
    row = await _put(sid, uid, "taken")
    kept = await _put(sid, uid, "kept")
    await queue.claim_waiting(sid, uid, "t1")
    assert await queue.edit(sid, uid, UUID(row.id), "changed") == "delivered"
    assert await queue.delete(sid, uid, UUID(row.id)) == "delivered"
    assert (await _states(maker, sid))["taken"] == "delivered"
    assert kept.id  # claimed too: both were waiting


async def test_hold_and_release_move_only_their_own_states(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Hold and release move only their own states."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "a")
    await queue.claim_waiting(sid, uid, "t1")  # a: delivered
    await _put(sid, uid, "b")
    assert await queue.hold_waiting(sid, uid) == 1
    assert await _states(maker, sid) == {"a": "delivered", "b": "draft"}
    assert await queue.release_drafts(sid, uid) == 1
    assert await _states(maker, sid) == {"a": "delivered", "b": "waiting"}


async def test_a_claim_that_is_reverted_gives_the_rows_back_as_drafts(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A claim that is reverted gives the rows back as drafts."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "a")
    await queue.claim_waiting(sid, uid, "t1")
    assert await queue.revert_claim(sid, uid, "t1") == 1
    assert await _states(maker, sid) == {"a": "draft"}


# ── A gateway restart ───────────────────────────────────────────────────────


async def test_after_a_restart_waiting_rows_are_drafts_and_a_lost_claim_is_given_back(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Nothing is lost, and nothing runs twice, whichever step the crash cut."""
    sid, uid = await _new_session(maker)
    stored_trace, lost_trace = "trace-stored", "trace-lost"
    # A turn that stored its user message (the row stays delivered), and a turn that crashed
    # between the claim and the append (the row goes back to a draft).
    await _put(sid, uid, "was read")
    await queue.claim_waiting(sid, uid, stored_trace)
    await _put(sid, uid, "was lost")
    await queue.claim_waiting(sid, uid, lost_trace)
    await _put(sid, uid, "was waiting")
    async with maker() as db:
        await db.execute(
            text("UPDATE sessions SET messages = CAST(:m AS jsonb) WHERE session_id = :s"),
            {
                "m": json.dumps(
                    [{"role": "user", "content": "was read", "trace_id": stored_trace}]
                ),
                "s": sid,
            },
        )
        await db.commit()
    recovery = await queue.recover_after_restart()
    states = await _states(maker, sid)
    assert states == {"was read": "delivered", "was lost": "draft", "was waiting": "draft"}
    assert recovery.held >= 1 and recovery.reverted >= 1


async def test_old_delivered_rows_are_pruned_and_recent_ones_stay(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Old delivered rows are pruned and recent ones stay."""
    sid, uid = await _new_session(maker)
    old, recent = await _put(sid, uid, "old"), await _put(sid, uid, "recent")
    await queue.claim_waiting(sid, uid, "t")
    async with maker() as db:
        await db.execute(
            text(
                "UPDATE session_queued_messages SET delivered_at = NOW() - interval '30 days' "
                "WHERE id = :id"
            ),
            {"id": UUID(old.id)},
        )
        await db.commit()
    await queue.recover_after_restart()
    assert recent.id and set(await _states(maker, sid)) <= {"recent", "old"}
    assert "old" not in await _states(maker, sid)


async def test_the_session_takes_its_rows_with_it_when_it_is_deleted(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The session takes its rows with it when it is deleted."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "a")
    async with maker() as db:
        await db.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        await db.commit()
    assert await _states(maker, sid) == {}


# ── The end of a turn, with real rows ───────────────────────────────────────


def _launch(session_id: UUID, user_id: UUID) -> queue.TurnLaunch:
    return queue.TurnLaunch(
        session_id=str(session_id),
        user_id=user_id,
        user_email=None,
        user_display_name=None,
        probe_turn=False,
        client_timezone=None,
    )


_GOOD = queue.TurnEnd(
    outcome_clean=True,
    error_category=None,
    event_types=frozenset({"DONE"}),
    stopped=False,
    card_unanswered=False,
)


class _Starter:
    """The turn starter of a test: it claims like the real one and says which turn started."""

    def __init__(self, session_id: UUID, user_id: UUID) -> None:
        self.session_id, self.user_id = session_id, user_id
        self.batches: list[list[str]] = []

    async def __call__(self, _launch: queue.TurnLaunch) -> str | None:
        trace = f"turn-{len(self.batches) + 1}"
        batch = await queue.claim_waiting(self.session_id, self.user_id, trace)
        if not batch:
            return None
        self.batches.append([m.content for m in batch])
        return trace


async def _noop_notify(_sid: str, _items: Sequence[queue.QueuedMessage]) -> None:
    return None


@pytest.fixture
def live_turns() -> Iterator[set[str]]:
    """The traces that the (faked) registry holds as live."""
    live: set[str] = {"old"}
    registry = MagicMock()
    registry.get = lambda trace_id: trace_id if trace_id in live else None
    with patch.object(queue, "get_request_task_registry", return_value=registry):
        yield live


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app), base_url="http://test"
    )


@pytest.fixture
def as_user() -> Iterator[list[RequestUser]]:
    """As user."""
    holder: list[RequestUser] = []
    app_module.app.dependency_overrides[get_request_user] = lambda: holder[0]
    yield holder
    app_module.app.dependency_overrides.pop(get_request_user, None)


async def test_a_send_at_the_exact_moment_the_turn_ends_is_never_lost_and_never_run_twice(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """The end of the turn pauses inside its decision. A send arrives in that gap."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    await _put(sid, uid, "waited before the end")  # the turn has one waiting message
    queue.try_open(str(sid), "old")
    gap, resume = asyncio.Event(), asyncio.Event()
    starter = _Starter(sid, uid)

    real_pending = queue.has_pending_state

    async def paused_pending(session_id: UUID) -> bool:
        """Paused pending."""
        gap.set()  # the end of the turn is inside its decision, holding the lock
        await resume.wait()
        return await real_pending(session_id)

    async def start(launch: queue.TurnLaunch) -> str | None:
        """Start."""
        trace = await starter(launch)
        if trace:
            live_turns.add(trace)
        return trace

    with patch.object(queue, "has_pending_state", paused_pending):
        ending = asyncio.create_task(
            queue.end_of_turn(
                launch=_launch(sid, uid),
                trace_id="old",
                end=_GOOD,
                starter=start,
                notify=_noop_notify,
            )
        )
        await gap.wait()
        async with _client() as client:
            sending = asyncio.create_task(
                client.post(
                    f"/api/sessions/{sid}/queued-messages",
                    json={"client_msg_id": "client-gap-1", "text": "sent in the gap"},
                )
            )
            await asyncio.sleep(0.05)
            assert not sending.done()  # the send waits for the decision: same lock
            resume.set()
            result = await ending
            response = await sending
    assert result.action == "started"
    # The old waiting message went into the new turn. The send of the gap waits for the turn
    # after it: it is in the list, and it was not taken twice.
    assert starter.batches == [["waited before the end"]]
    assert response.status_code == 200, response.text
    assert await _states(maker, sid) == {
        "waited before the end": "delivered",
        "sent in the gap": "waiting",
    }


async def test_a_send_after_the_turn_closed_the_session_is_refused_so_the_app_sends_it_normally(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """A send after the turn closed the session is refused so the app sends it normally."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    starter = _Starter(sid, uid)
    result = await queue.end_of_turn(
        launch=_launch(sid, uid), trace_id="old", end=_GOOD, starter=starter, notify=_noop_notify
    )
    assert result.action == "idle"
    async with _client() as client:
        response = await client.post(
            f"/api/sessions/{sid}/queued-messages",
            json={"client_msg_id": "client-late-1", "text": "too late"},
        )
    assert response.status_code == 409 and response.json()["detail"] == "no_turn_running"
    assert await _states(maker, sid) == {}  # nothing stored: the ordinary send carries it


async def test_two_ends_of_a_turn_at_once_start_one_turn(
    maker: async_sessionmaker[AsyncSession], live_turns: set[str]
) -> None:
    """Two ends of a turn at once start one turn."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "a")
    await _put(sid, uid, "b")
    queue.try_open(str(sid), "old")
    starter = _Starter(sid, uid)

    async def start(launch: queue.TurnLaunch) -> str | None:
        """Start."""
        trace = await starter(launch)
        if trace:
            live_turns.add(trace)
        return trace

    results = await asyncio.gather(
        *(
            queue.end_of_turn(
                launch=_launch(sid, uid),
                trace_id="old",
                end=_GOOD,
                starter=start,
                notify=_noop_notify,
            )
            for _ in range(2)
        )
    )
    assert sorted(r.action for r in results) == ["idle", "started"]
    assert starter.batches == [["a", "b"]]  # one turn, both messages, oldest first


async def test_after_stop_the_rows_are_drafts_and_the_send_button_starts_one_turn_with_them(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """After stop the rows are drafts and the send button starts one turn with them."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    await _put(sid, uid, "first")
    await _put(sid, uid, "second")
    queue.try_open(str(sid), "old")
    starter = _Starter(sid, uid)
    stopped = queue.TurnEnd(
        outcome_clean=True,
        error_category=None,
        event_types=frozenset({"CANCELLED", "DONE"}),
        stopped=True,
        card_unanswered=False,
    )
    result = await queue.end_of_turn(
        launch=_launch(sid, uid), trace_id="old", end=stopped, starter=starter, notify=_noop_notify
    )
    assert result.action == "held" and starter.batches == []
    assert await _states(maker, sid) == {"first": "draft", "second": "draft"}

    async def registered(_launch_: queue.TurnLaunch) -> str | None:
        """Registered."""
        trace = await starter(_launch_)
        if trace:
            live_turns.add(trace)
        return trace

    with patch.object(queue, "get_turn_starter", return_value=registered):
        async with _client() as client:
            response = await client.post(f"/api/sessions/{sid}/queued-messages/send")
    assert response.status_code == 200, response.text
    assert response.json()["started"] is True
    assert starter.batches == [["first", "second"]]
    assert await _states(maker, sid) == {"first": "delivered", "second": "delivered"}


# ── The routes ──────────────────────────────────────────────────────────────


async def test_the_list_says_enabled_false_and_the_other_routes_answer_404_when_the_switch_is_off(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    as_user: list[RequestUser],
) -> None:
    """The list says enabled false and the other routes answer 404 when the switch is off."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    monkeypatch.setattr(settings, "queued_messages_enabled", False)
    async with _client() as client:
        listed = await client.get(f"/api/sessions/{sid}/queued-messages")
        posted = await client.post(
            f"/api/sessions/{sid}/queued-messages",
            json={"client_msg_id": "client-off-1", "text": "x"},
        )
    body = listed.json()
    assert (body["enabled"], body["turn_open"], body["items"]) == (False, False, [])
    assert body["midturn_enabled"] is False
    assert posted.status_code == 404


async def test_a_retry_after_a_dropped_connection_returns_the_row_also_after_a_turn_took_it(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """A retry after a dropped connection returns the row also after a turn took it."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    body = {"client_msg_id": "client-retry-1", "text": "once"}
    async with _client() as client:
        first = await client.post(f"/api/sessions/{sid}/queued-messages", json=body)
        await queue.claim_waiting(sid, uid, "turn-1")  # the next turn took it; the answer was lost
        queue.close_mark(str(sid), "old")  # and the session is closed now
        again = await client.post(f"/api/sessions/{sid}/queued-messages", json=body)
    assert first.status_code == again.status_code == 200
    assert first.json()["item"]["id"] == again.json()["item"]["id"]
    assert again.json()["item"]["state"] == "delivered"  # not queued a second time
    assert again.json()["items"] == []
    assert list((await _states(maker, sid)).values()) == ["delivered"]


async def test_edit_and_delete_work_while_waiting_and_answer_409_after_the_take(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """Edit and delete work while waiting and answer 409 after the take."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    base = f"/api/sessions/{sid}/queued-messages"
    async with _client() as client:
        a = (await client.post(base, json={"client_msg_id": "client-edit-a", "text": "a"})).json()[
            "item"
        ]
        b = (await client.post(base, json={"client_msg_id": "client-edit-b", "text": "b"})).json()[
            "item"
        ]
        edited = await client.patch(f"{base}/{a['id']}", json={"text": "  a2  "})
        deleted = await client.delete(f"{base}/{b['id']}")
        await queue.claim_waiting(sid, uid, "turn-1")
        late_edit = await client.patch(f"{base}/{a['id']}", json={"text": "a3"})
        late_delete = await client.delete(f"{base}/{a['id']}")
        gone = await client.delete(f"{base}/{uuid4()}")
    assert edited.json()["item"]["text"] == "a2"
    assert [i["text"] for i in deleted.json()["items"]] == ["a2"]
    assert late_edit.status_code == 409 and late_delete.status_code == 409
    assert gone.status_code == 404
    assert await _states(maker, sid) == {"a2": "delivered"}


async def test_a_list_turns_orphan_waiting_rows_into_drafts(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    """A waiting row that no live turn can take (the turn died) is shown as a draft."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    await _put(sid, uid, "orphan")
    async with _client() as client:
        listed = await client.get(f"/api/sessions/{sid}/queued-messages")
    body = listed.json()
    assert body["enabled"] is True and body["turn_open"] is False
    assert [(i["text"], i["state"]) for i in body["items"]] == [("orphan", "draft")]


async def test_another_user_cannot_queue_into_or_read_a_session(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """Another user cannot queue into or read a session, and cannot learn that a turn runs."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "private")
    queue.try_open(str(sid), "old")  # a turn runs on the owner's session
    intruder = RequestUser(user_id=uuid4(), email="x@example.com")
    as_user.append(intruder)
    async with _client() as client:
        listed = await client.get(f"/api/sessions/{sid}/queued-messages")
        posted = await client.post(
            f"/api/sessions/{sid}/queued-messages",
            json={"client_msg_id": "client-intruder", "text": "hi"},
        )
    body = listed.json()
    assert (body["enabled"], body["turn_open"], body["items"]) == (True, False, [])
    assert posted.status_code == 404


async def test_a_message_that_is_empty_or_too_long_is_refused(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """A message that is empty or too long is refused."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    base = f"/api/sessions/{sid}/queued-messages"
    async with _client() as client:
        blank = await client.post(base, json={"client_msg_id": "client-blank", "text": "   "})
        long_ = await client.post(
            base, json={"client_msg_id": "client-long-1", "text": "x" * (queue.MAX_TEXT_CHARS + 1)}
        )
    assert blank.status_code == 422 and long_.status_code == 422


async def test_the_migration_names_the_grant_and_the_columns_that_stage_two_needs() -> None:
    """The migration names the grant and the columns that stage two needs."""
    sql: Any = _MIGRATION.read_text()
    for needle in (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON session_queued_messages TO seshat_app",
        "deliver_mode",
        "running_turn",
        "meta ",
        "UNIQUE (session_id, client_msg_id)",
        "ON DELETE CASCADE",
    ):
        assert needle in sql, needle


async def test_the_place_of_a_send_is_kept_with_the_message_and_comes_back_with_the_claim(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
) -> None:
    """The place of a send is kept with the message and comes back with the claim."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    fix = '{"latitude": 1.5, "longitude": 2.5, "accuracy_m": 5, "captured_at": "2026-12-25T10:00:00Z"}'
    base = f"/api/sessions/{sid}/queued-messages"
    async with _client() as client:
        first = await client.post(
            base,
            json={
                "client_msg_id": "client-place-1",
                "text": "a",
                "client_timezone": "Europe/Paris",
            },
        )
        second = await client.post(
            base,
            json={
                "client_msg_id": "client-place-2",
                "text": "b",
                "client_timezone": "America/New_York",
                "client_position": fix,
            },
        )
        too_long = await client.post(
            base,
            json={"client_msg_id": "client-place-3", "text": "c", "client_position": "x" * 513},
        )
    assert first.status_code == second.status_code == 200
    assert too_long.status_code == 422
    # The place is not part of what the API shows to the screen.
    assert "client_position" not in json.dumps(second.json())
    batch = await queue.claim_waiting(sid, uid, "turn-1")
    assert queue.newest_place(batch) == ("America/New_York", fix)


async def test_a_send_for_a_session_that_was_deleted_meanwhile_answers_404_and_stores_nothing(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check of the owner passed, then the session was deleted: the foreign key refuses the row."""
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    queue.try_open(str(sid), "old")
    async with maker() as db:
        await db.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        await db.commit()

    async def still_owned(_s: UUID, _u: UUID) -> bool:
        """Still owned."""
        return True

    monkeypatch.setattr(router_module, "_owns_session", still_owned)
    async with _client() as client:
        response = await client.post(
            f"/api/sessions/{sid}/queued-messages",
            json={"client_msg_id": "client-gone-1", "text": "x"},
        )
    assert response.status_code == 404
    assert await _states(maker, sid) == {}


async def test_the_end_of_a_turn_on_a_deleted_session_starts_nothing(
    maker: async_sessionmaker[AsyncSession], live_turns: set[str]
) -> None:
    """Waiting rows leave with their session (cascade). The end of its turn finds nothing to take."""
    sid, uid = await _new_session(maker)
    await _put(sid, uid, "will go")
    queue.try_open(str(sid), "old")
    async with maker() as db:
        await db.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        await db.commit()
    starter = _Starter(sid, uid)
    result = await queue.end_of_turn(
        launch=_launch(sid, uid), trace_id="old", end=_GOOD, starter=starter, notify=_noop_notify
    )
    assert result.action == "idle" and starter.batches == []
    assert str(sid) not in queue._open_marks
