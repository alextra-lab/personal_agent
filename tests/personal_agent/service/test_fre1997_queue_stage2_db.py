"""FRE-1997 (stage 2) — a message for the running turn, on real rows of the test Postgres.

The take marks the rows and stores the user message in ``sessions.messages`` in ONE transaction.
The tests cut that transaction, restart the gateway, retry with the same key, race two takers, and
read the routes. They share the fixtures of the stage 1 file (the migration is applied by it).

Marker: ``integration`` — excluded from ``make test`` because it needs a live DB.
"""

# ruff: noqa: F811
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from personal_agent.config import settings
from personal_agent.service import queued_messages as queue
from personal_agent.service.auth import RequestUser
from tests.personal_agent.service.test_fre1997_queue_db import (  # noqa: F401
    _client,
    _new_session,
    _put,
    _states,
    as_user,
    live_turns,
    maker,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TRACE = "trace-running-turn"
_BIG = 1_000_000


async def _messages(maker_: async_sessionmaker[AsyncSession], sid: UUID) -> list[dict[str, Any]]:
    async with maker_() as db:
        raw = (
            await db.execute(
                text("SELECT messages FROM sessions WHERE session_id = :s"), {"s": sid}
            )
        ).scalar_one()
    return list(raw if not isinstance(raw, str) else json.loads(raw))


async def _wait_running(
    sid: UUID, uid: UUID, content: str, cid: str | None = None
) -> queue.QueuedMessage:
    return await queue.enqueue(
        sid, uid, cid or f"cid-{content}-aaaa", content, [], deliver_mode="running_turn"
    )


# ── AC2: the take is one transaction ─────────────────────────────────────────────────────


async def test_the_take_stores_the_message_and_marks_the_row_in_one_step(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The take stores the message and marks the row in one step."""
    sid, uid = await _new_session(maker)
    first = await _wait_running(sid, uid, "first thought")
    second = await _wait_running(sid, uid, "second thought")

    batch = await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    assert batch is not None
    assert batch.text == "first thought\n\nsecond thought"
    assert batch.ids == (first.id, second.id)
    stored = await _messages(maker, sid)
    assert len(stored) == 1
    assert stored[0]["role"] == "user" and stored[0]["content"] == batch.text
    assert stored[0]["trace_id"] == _TRACE and stored[0]["mid_turn"] is True
    assert stored[0]["metadata"]["queued_message_ids"] == [first.id, second.id]
    assert await _states(maker, sid) == {
        "first thought": "delivered",
        "second thought": "delivered",
    }


async def test_a_crash_between_the_mark_and_the_conversation_leaves_nothing_half_done(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The commit fails: the row is waiting and the conversation is empty. Nothing is lost."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "kept safe")

    class _Failing:
        """A session whose commit fails, as a lost connection does."""

        def __init__(self) -> None:
            self._inner = maker()

        async def __aenter__(self) -> Any:
            db = await self._inner.__aenter__()

            async def boom() -> None:
                raise ConnectionError("lost")

            db.commit = boom  # type: ignore[method-assign]
            return db

        async def __aexit__(self, *exc: Any) -> Any:
            return await self._inner.__aexit__(*exc)

    with patch.object(queue, "AsyncSessionLocal", _Failing), pytest.raises(ConnectionError):
        await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    assert await _states(maker, sid) == {"kept safe": "waiting"}
    assert await _messages(maker, sid) == []
    # After the restart the row is a draft, once. Nothing is in the conversation.
    await queue.recover_after_restart()
    assert await _states(maker, sid) == {"kept safe": "draft"}


async def test_after_a_restart_a_taken_message_is_in_the_conversation_once_and_not_a_draft(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The commit went through and the process died: the message stays delivered, once."""
    sid, uid = await _new_session(maker)
    # The request of the turn is already stored, as it always is when a take can happen.
    async with maker() as db:
        await db.execute(
            text("UPDATE sessions SET messages = CAST(:m AS jsonb) WHERE session_id = :s"),
            {
                "m": json.dumps([{"role": "user", "content": "request", "trace_id": _TRACE}]),
                "s": sid,
            },
        )
        await db.commit()
    await _wait_running(sid, uid, "mid thought")
    await _wait_running(sid, uid, "still waiting", cid="cid-late-aaaa")
    batch = await queue.take_running_turn(sid, uid, _TRACE, 3)  # room for the first row only
    assert batch is not None and batch.text == "mid thought"

    recovery = await queue.recover_after_restart()

    states = await _states(maker, sid)
    assert states == {"mid thought": "delivered", "still waiting": "draft"}
    texts = [m["content"] for m in await _messages(maker, sid)]
    assert texts == ["request", "mid thought"]
    assert recovery.reverted == 0 and recovery.settled == 1
    assert [m.content for m in await queue.list_open(sid, uid)] == ["still waiting"]


async def test_a_retry_with_the_same_key_after_the_take_makes_no_new_row(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A retry with the same key after the take makes no new row."""
    sid, uid = await _new_session(maker)
    row = await _wait_running(sid, uid, "once", cid="client-retry-bbbb")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    again = await queue.enqueue(
        sid, uid, "client-retry-bbbb", "once", [], deliver_mode="running_turn"
    )

    assert again.id == row.id and again.state == "delivered"
    assert len(await _messages(maker, sid)) == 1
    async with maker() as db:
        count = (
            await db.execute(text("SELECT count(*) FROM session_queued_messages"))
        ).scalar_one()
    assert count == 1


async def test_edit_delete_and_a_mode_change_after_the_take_are_refused(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Edit delete and a mode change after the take are refused."""
    sid, uid = await _new_session(maker)
    row = await _wait_running(sid, uid, "taken")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)
    rid = UUID(row.id)

    assert await queue.edit(sid, uid, rid, "changed") == "delivered"
    assert await queue.delete(sid, uid, rid) == "delivered"
    assert await queue.set_mode(sid, uid, rid, "after_turn") == "delivered"
    assert (await _messages(maker, sid))[0]["content"] == "taken"


# ── The rules of the take ────────────────────────────────────────────────────────────────


async def test_two_takers_at_once_take_each_row_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Two takers at once take each row once."""
    sid, uid = await _new_session(maker)
    for i in range(5):
        await _wait_running(sid, uid, f"m{i}")

    batches = await asyncio.gather(
        *(queue.take_running_turn(sid, uid, f"trace-{n}", _BIG) for n in range(4))
    )

    taken = [i for b in batches if b is not None for i in b.ids]
    assert len(taken) == len(set(taken)) == 5
    stored = await _messages(maker, sid)
    assert sum(m["content"].count("m") for m in stored) == 5  # each text once in the conversation


async def test_only_the_waiting_running_turn_rows_without_attachments_are_taken(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Only the waiting running turn rows without attachments are taken."""
    sid, uid = await _new_session(maker)
    await queue.enqueue(sid, uid, "cid-after-aaaa", "after it", [], deliver_mode="after_turn")
    await queue.enqueue(
        sid,
        uid,
        "cid-file-aaaa",
        "with a file",
        [{"artifact_id": "a1", "content_type": "image/png", "title": "x.png"}],
        deliver_mode="running_turn",  # also a forced mode never reaches the running turn
    )
    await _wait_running(sid, uid, "for the turn")
    batch = await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    assert batch is not None
    assert batch.text == "for the turn"
    assert "after it" not in batch.text and "with a file" not in batch.text
    states = await _states(maker, sid)
    assert states["after it"] == "waiting" and states["with a file"] == "waiting"
    # The end of the turn takes what still waits, in both modes (rule 4).
    rest = await queue.claim_waiting(sid, uid, "trace-next")
    assert sorted(m.content for m in rest) == ["after it", "with a file"]


async def test_a_draft_is_not_taken(maker: async_sessionmaker[AsyncSession]) -> None:
    """A draft is not taken."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "held")
    await queue.hold_waiting(sid, uid)
    assert await queue.take_running_turn(sid, uid, _TRACE, _BIG) is None
    assert await _messages(maker, sid) == []


async def test_the_take_is_bounded_by_the_headroom_oldest_first(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Rows that do not fit stay waiting and start the next turn, as in stage 1."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "short one")
    await _wait_running(sid, uid, "word " * 4000)
    await _wait_running(sid, uid, "short two")

    assert await queue.take_running_turn(sid, uid, _TRACE, 0) is None
    batch = await queue.take_running_turn(sid, uid, _TRACE, 200)

    assert batch is not None and batch.text == "short one"  # the big row stops the batch
    states = await _states(maker, sid)
    assert states["short one"] == "delivered"
    assert states["short two"] == "waiting"  # never taken ahead of an older row


async def test_a_take_is_scoped_to_the_owner(maker: async_sessionmaker[AsyncSession]) -> None:
    """A take is scoped to the owner."""
    from uuid import uuid4

    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "mine")
    assert await queue.take_running_turn(sid, uuid4(), _TRACE, _BIG) is None
    assert await _states(maker, sid) == {"mine": "waiting"}


# ── Sent to Seshat, then read ────────────────────────────────────────────────────────────


async def test_a_taken_message_stays_in_the_list_until_the_call_returned(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A taken message stays in the list until the call returned."""
    sid, uid = await _new_session(maker)
    row = await _wait_running(sid, uid, "in flight")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    shown = await queue.list_open(sid, uid)
    assert [(m.content, m.state, m.read) for m in shown] == [("in flight", "delivered", False)]

    assert await queue.mark_read(sid, uid, [row.id]) == 1
    assert await queue.list_open(sid, uid) == []
    assert await queue.mark_read(sid, uid, [row.id]) == 0  # once


async def test_a_message_that_the_next_turn_takes_never_shows_as_in_flight(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Rule 4: the end of the turn takes what waits. That take is not a mid-turn take."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "late")
    await queue.claim_waiting(sid, uid, "trace-next")
    assert await queue.list_open(sid, uid) == []


async def test_the_end_of_a_turn_settles_what_a_failed_call_left_in_flight(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The end of a turn settles what a failed call left in flight."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "in flight")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    assert await queue.settle_unread(sid, uid, "another-trace") == []
    closed = await queue.settle_unread(sid, uid, _TRACE)
    assert [(b.ids, b.text) for b in closed] == [((closed[0].ids[0],), "in flight")]
    assert await queue.list_open(sid, uid) == []
    assert await queue.settle_unread(sid, uid, _TRACE) == []  # once
    # The call did not return, so the row is closed, never read.
    async with maker() as db:
        meta = (
            await db.execute(
                text("SELECT meta FROM session_queued_messages WHERE session_id = :s"), {"s": sid}
            )
        ).scalar_one()
    meta = json.loads(meta) if isinstance(meta, str) else meta
    assert "closed_at" in meta and "read_at" not in meta


async def test_a_turn_that_took_twice_gets_one_batch_for_each_take(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Each take is one bubble: the settle groups the closed rows by the take that held them."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "one")
    await _wait_running(sid, uid, "two")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)
    await _wait_running(sid, uid, "three", cid="cid-three-aaaa")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)

    closed = await queue.settle_unread(sid, uid, _TRACE)

    assert [b.text for b in closed] == ["one\n\ntwo", "three"]
    assert [len(b.ids) for b in closed] == [2, 1]


async def test_the_history_route_says_which_taken_message_a_call_returned_for(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A reload shows "read" only for a message whose call returned. A pruned row counts as read."""
    from personal_agent.gateway.session_api import _attach_mid_turn_read

    sid, uid = await _new_session(maker)
    read_row = await _wait_running(sid, uid, "read one")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)
    await queue.mark_read(sid, uid, [read_row.id])
    open_row = await _wait_running(sid, uid, "open one", cid="cid-open-aaaa")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "request"},
        {
            "role": "user",
            "content": "read one",
            "mid_turn": True,
            "metadata": {"queued_message_ids": [read_row.id]},
        },
        {
            "role": "user",
            "content": "open one",
            "mid_turn": True,
            "metadata": {"queued_message_ids": [open_row.id]},
        },
        {
            "role": "user",
            "content": "pruned",
            "mid_turn": True,
            "metadata": {"queued_message_ids": [str(UUID(int=7))]},
        },
    ]
    async with maker() as db:
        await _attach_mid_turn_read(messages, db, uid, sid, ctx_trace_id="t")
        # Another owner's session reads nothing of these rows (every statement keeps user_id).
        other: list[dict[str, Any]] = [dict(messages[2])]
        await _attach_mid_turn_read(other, db, UUID(int=9), sid, ctx_trace_id="t")

    assert [m.get("read") for m in messages] == [None, True, False, True]
    assert other[0]["read"] is True  # the row is not the other owner's: it counts as pruned


async def test_a_save_with_a_mode_is_one_statement_and_never_half_done(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The text and the mode change in ONE statement."""
    from sqlalchemy import event

    sid, uid = await _new_session(maker)
    row = await _wait_running(sid, uid, "before")
    await queue.set_mode(sid, uid, UUID(row.id), "after_turn")
    seen: list[str] = []
    sync_engine = maker.kw["bind"].sync_engine

    def _spy(conn: Any, cursor: Any, statement: str, *_a: Any) -> None:
        if "session_queued_messages" in statement:
            seen.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _spy)
    try:
        saved = await queue.set_mode(sid, uid, UUID(row.id), "running_turn", content="after")
    finally:
        event.remove(sync_engine, "before_cursor_execute", _spy)

    assert isinstance(saved, queue.QueuedMessage)
    assert (saved.content, saved.deliver_mode) == ("after", "running_turn")
    assert len(seen) == 1 and seen[0].lstrip().upper().startswith("UPDATE")


# ── The routes ───────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def _open_turn(sid: UUID) -> AsyncIterator[None]:
    queue.try_open(str(sid), "old")
    yield
    queue.close_mark(str(sid), "old")


async def test_a_message_is_for_the_running_turn_by_default_and_with_a_file_after_the_answer(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message is for the running turn by default and with a file after the answer."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    base = f"/api/sessions/{sid}/queued-messages"
    file = {"artifact_id": "a1", "content_type": "image/png", "title": "x.png"}
    async with _open_turn(sid), _client() as client:
        plain = (
            await client.post(base, json={"client_msg_id": "client-mode-aaaa", "text": "a"})
        ).json()
        late = (
            await client.post(
                base, json={"client_msg_id": "client-mode-bbbb", "text": "b", "mode": "after_turn"}
            )
        ).json()
        filed = (
            await client.post(
                base,
                json={"client_msg_id": "client-mode-cccc", "text": "c", "attachments": [file]},
            )
        ).json()
        listing = (await client.get(base)).json()
    assert plain["item"]["mode"] == "running_turn"
    assert late["item"]["mode"] == "after_turn"
    assert filed["item"]["mode"] == "after_turn"
    assert listing["midturn_enabled"] is True and listing["turn_open"] is True


async def test_with_the_kept_results_off_every_message_waits_for_the_end_of_the_turn(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the kept results off every message waits for the end of the turn."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", False)
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    base = f"/api/sessions/{sid}/queued-messages"
    async with _open_turn(sid), _client() as client:
        row = (
            await client.post(base, json={"client_msg_id": "client-off-aaaa", "text": "a"})
        ).json()
        refused = await client.patch(f"{base}/{row['item']['id']}", json={"mode": "running_turn"})
        listing = (await client.get(base)).json()
    assert row["item"]["mode"] == "after_turn"
    assert refused.status_code == 409 and refused.json()["detail"] == "mode_unavailable"
    assert listing["midturn_enabled"] is False


async def test_the_mode_can_change_while_the_message_waits_and_not_for_a_file(
    maker: async_sessionmaker[AsyncSession],
    live_turns: set[str],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mode can change while the message waits and not for a file."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid, uid = await _new_session(maker)
    as_user.append(RequestUser(user_id=uid, email="t@example.com"))
    base = f"/api/sessions/{sid}/queued-messages"
    file = {"artifact_id": "a1", "content_type": "image/png", "title": "x.png"}
    async with _open_turn(sid), _client() as client:
        row = (
            await client.post(base, json={"client_msg_id": "client-chg-aaaa", "text": "a"})
        ).json()
        filed = (
            await client.post(
                base, json={"client_msg_id": "client-chg-bbbb", "text": "f", "attachments": [file]}
            )
        ).json()
        later = await client.patch(f"{base}/{row['item']['id']}", json={"mode": "after_turn"})
        back = await client.patch(f"{base}/{row['item']['id']}", json={"mode": "running_turn"})
        both = await client.patch(
            f"{base}/{row['item']['id']}", json={"mode": "after_turn", "text": " a2 "}
        )
        for_file = await client.patch(
            f"{base}/{filed['item']['id']}", json={"mode": "running_turn"}
        )
        empty = await client.patch(f"{base}/{row['item']['id']}", json={})
        await queue.take_running_turn(sid, uid, _TRACE, _BIG)  # nothing is for the running turn now
        after = await client.patch(f"{base}/{row['item']['id']}", json={"mode": "running_turn"})
    assert later.json()["item"]["mode"] == "after_turn"
    assert back.json()["item"]["mode"] == "running_turn"
    assert both.json()["item"]["mode"] == "after_turn" and both.json()["item"]["text"] == "a2"
    assert for_file.status_code == 409 and for_file.json()["detail"] == "attachments"
    assert empty.status_code == 422
    assert after.status_code == 200  # it waits still: the take found nothing for the turn


async def test_giving_back_the_rows_of_a_turn_never_touches_a_message_that_the_turn_read(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A row that the running turn took stays delivered: its text is in the conversation."""
    sid, uid = await _new_session(maker)
    await _wait_running(sid, uid, "taken in the turn")
    await queue.take_running_turn(sid, uid, _TRACE, _BIG)
    await queue.enqueue(sid, uid, "cid-claim-aaaa", "claimed at the start", [])
    # A claim of the same trace, as the start of a queued turn makes it, can be given back.
    async with maker() as db:
        await db.execute(
            text(
                "UPDATE session_queued_messages SET state = 'delivered', "
                "delivered_trace_id = :t WHERE content = 'claimed at the start'"
            ),
            {"t": _TRACE},
        )
        await db.commit()

    assert await queue.revert_claim(sid, uid, _TRACE) == 1

    states = await _states(maker, sid)
    assert states == {"taken in the turn": "delivered", "claimed at the start": "draft"}
    assert [m["content"] for m in await _messages(maker, sid)] == ["taken in the turn"]
