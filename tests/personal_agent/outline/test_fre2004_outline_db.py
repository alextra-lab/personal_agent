"""FRE-2004 — the living outline on real rows of the test Postgres, with the real routes. Invented data only.

The tables come from migration 0063. The fixture applies the migration file itself (it is idempotent),
so the test also proves the file. Every test refuses a database other than the test stack, because it
writes.

Marker: ``integration`` — excluded from ``make test`` because it needs a live DB.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent.config import settings
from personal_agent.outline import render, store
from personal_agent.outline.model import parse_ops
from personal_agent.service import app as app_module
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.telemetry import TraceContext
from personal_agent.tools import outline as tool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "docker"
    / "postgres"
    / "migrations"
    / "0063_living_outline.sql"
)


@pytest_asyncio.fixture
async def maker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory (the app role) on the test Postgres, migration applied, switch on."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(
            text("DROP TABLE IF EXISTS outline_changes, outline_entries, outlines CASCADE")
        )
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
    monkeypatch.setattr(settings, "outline_enabled", True)
    monkeypatch.setattr(store, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def _user(maker: async_sessionmaker[AsyncSession]) -> UUID:
    uid = uuid4()
    async with maker() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:u, :e)"),
            {"u": uid, "e": f"fre2004-{uid}@test.invalid"},
        )
        await db.commit()
    return uid


async def _session(maker: async_sessionmaker[AsyncSession], uid: UUID) -> UUID:
    sid = uuid4()
    async with maker() as db:
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages) "
                "VALUES (:s, :u, NOW(), NOW(), '[]')"
            ),
            {"s": sid, "u": uid},
        )
        await db.commit()
    return sid


async def _call(
    uid: UUID,
    outline: store.OutlineRow,
    ops: list[dict[str, Any]],
    *,
    author: str = "assistant",
    session_id: UUID | None = None,
    turn_text: str | None = None,
) -> store.CallResult:
    full = [{"reason": "the person said it", "basis": "said", **op} for op in ops]
    result = await store.apply_ops(
        uid,
        outline.id,
        parse_ops(full),
        author=author,  # type: ignore[arg-type]
        session_id=session_id,
        trace_id="t" * 32,
        turn_text=turn_text,
    )
    assert result is not None
    return result


def _add(title: str, section: str = "Childhood", **more: Any) -> dict[str, Any]:
    return {"op": "add", "section": section, "title": title, **more}


async def _count(maker: async_sessionmaker[AsyncSession], table: str, outline_id: UUID) -> int:
    async with maker() as db:
        return int(
            (
                await db.execute(
                    text(f"SELECT count(*) FROM {table} WHERE outline_id = :o"),  # noqa: S608
                    {"o": outline_id},
                )
            ).scalar_one()
        )


# ── each operation, stored and logged ───────────────────────────────────────


async def test_each_operation_is_stored_and_logged_with_the_whole_old_and_new_value(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    outline = await store.create_outline(uid, "My life")
    first = await _call(
        uid,
        outline,
        [
            _add("Moved to Exampleton", when="about 1987", **{"from": "1987", "to": "1987"}),
            _add("Left school", section="School years", when="1994"),
        ],
        session_id=sid,
    )
    assert [r.applied is not None for r in first.results] == [True, True]
    second = await _call(
        uid,
        outline,
        [
            {
                "op": "correct",
                "n": 2,
                "v": 1,
                "when": "1995",
                "from": "1995",
                "to": "1995",
                "quote": "No, I left school in 1995, not in 1994.",
            },
            {"op": "move", "n": 1, "v": 1, "section": "School years", "after": 0},
            {"op": "ask", "text": "Who moved with you?", "about": 1},
            {"op": "contradict", "a": 2, "title": "Left school in 1996", "from": "1996"},
            {"op": "retire", "n": 2, "v": 2},
        ],
        session_id=sid,
        turn_text="No, I left school in 1995, not in 1994. Or was it 1996? I do not know.",
    )
    assert [r.applied is not None for r in second.results] == [True, True, True, True, False]
    assert second.results[4].code == "in_open_contradiction", (
        "the open contradiction blocks the assistant"
    )
    entries = {e.n: e for e in await store.load_entries(uid, outline.id) or []}
    assert entries[1].section == "School years" and entries[1].version == 2
    assert entries[2].state == "active" and entries[2].version == 2
    assert entries[3].kind == "question" and entries[4].kind == "entry"
    assert entries[5].kind == "contradiction" and entries[5].links == (2, 4)
    assert second.results[3].as_json()["also"] == [4], "the statement was made with the link"
    assert entries[4].title == "Left school in 1996" and entries[4].when_to.year == 1996  # type: ignore[union-attr]
    assert (entries[2].when_from.year, entries[2].when_to.year) == (1995, 1995)  # type: ignore[union-attr]
    history = await store.history(uid, outline.id, 2) or []
    assert [c.new_version for c in history] == [2, 1]
    newest = history[0]
    assert newest.old_value and newest.new_value["when_text"] == "1995"
    assert newest.old_value["when_text"] == "1994" and newest.changed_by == "assistant"
    assert newest.session_id == sid and newest.trace_id == "t" * 32 and newest.reason
    assert history[1].old_value is None and history[1].op == "add"


async def test_the_owner_can_retire_an_entry_of_an_open_contradiction_and_resolve_it(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("Year 1994"), _add("Year 1995", section="Other")])
    made = await _call(uid, outline, [{"op": "contradict", "a": 1, "b": 2, "text": "Differ."}])
    assert made.results[0].applied is not None
    blocked = await _call(uid, outline, [{"op": "retire", "n": 1, "v": 1}])
    assert blocked.results[0].code == "in_open_contradiction"
    done = await _call(
        uid,
        outline,
        [
            {"op": "resolve", "n": 3, "v": 1, "note": "1995.", "keep": 2},
            {"op": "retire", "n": 1, "v": 1},
        ],
    )
    assert [r.applied is not None for r in done.results] == [True, True]
    entries = {e.n: e for e in await store.load_entries(uid, outline.id) or []}
    assert entries[3].state == "resolved" and entries[1].state == "retired"
    assert entries[2].state == "active", "the entry that is right stays"


async def test_a_refused_operation_writes_nothing(maker: async_sessionmaker[AsyncSession]) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("A")])
    changes_before = await _count(maker, "outline_changes", outline.id)
    bad = await _call(
        uid,
        outline,
        [
            {"op": "correct", "n": 1, "v": 9, "text": "x"},
            {"op": "retire", "n": 1, "v": 1, "basis": "inferred"},
            _add("A"),
        ],
    )
    assert [r.code for r in bad.results] == [
        "stale_version",
        "needs_person_words",
        "similar_entry_exists",
    ]
    assert bad.applied == 0
    assert await _count(maker, "outline_changes", outline.id) == changes_before
    assert (await store.load_entries(uid, outline.id) or [])[0].version == 1


async def test_two_calls_at_once_on_one_version_apply_exactly_one(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("Left school")])
    calls = [
        _call(uid, outline, [{"op": "correct", "n": 1, "v": 1, "text": f"Version {i}."}])
        for i in range(6)
    ]
    results = await asyncio.gather(*calls)
    applied = [r for r in results if r.results[0].applied is not None]
    refused = [r for r in results if r.results[0].code == "stale_version"]
    assert len(applied) == 1 and len(refused) == 5
    assert all(r.results[0].current is not None for r in refused)
    entry = (await store.load_entries(uid, outline.id) or [])[0]
    assert entry.version == 2 and entry.text == applied[0].results[0].applied.after.text  # type: ignore[union-attr]


async def test_two_new_entries_at_once_get_two_numbers(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await asyncio.gather(*(_call(uid, outline, [_add(f"Entry {i}")]) for i in range(8)))
    numbers = sorted(e.n for e in await store.load_entries(uid, outline.id) or [])
    assert numbers == list(range(1, 9))


# ── undo ────────────────────────────────────────────────────────────────────


async def test_undo_restores_the_old_value_as_a_new_version_and_keeps_the_log(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("Left school", when="1994")])
    said = "No, I left school in 1995, not in 1994."
    await _call(
        uid,
        outline,
        [{"op": "correct", "n": 1, "v": 1, "when": "1995", "text": "At sixteen.", "quote": said}],
        turn_text=said,
    )
    history = await store.history(uid, outline.id, 1) or []
    restored = await store.undo(uid, outline.id, history[0].id)
    assert (restored.when_text, restored.text, restored.version) == ("1994", "", 3)
    after = await store.history(uid, outline.id, 1) or []
    assert [c.op for c in after] == ["undo", "correct", "add"]
    assert after[0].undoes == history[0].id and after[0].changed_by == "owner"
    # The undo is a change like another one: it can be undone too.
    again = await store.undo(uid, outline.id, after[0].id)
    assert (again.when_text, again.text, again.version) == ("1995", "At sixteen.", 4)


async def test_undo_of_the_first_change_retires_the_entry_and_keeps_it(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("Wrong entry", text="Kept words.")])
    first = (await store.history(uid, outline.id, 1) or [])[0]
    entry = await store.undo(uid, outline.id, first.id)
    assert entry.state == "retired" and entry.text == "Kept words."


async def test_a_change_that_is_not_the_latest_cannot_be_undone(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("A")])
    await _call(uid, outline, [{"op": "correct", "n": 1, "v": 1, "text": "one"}])
    await _call(uid, outline, [{"op": "correct", "n": 1, "v": 2, "text": "two"}])
    history = await store.history(uid, outline.id, 1) or []
    with pytest.raises(store.OutlineError) as refused:
        await store.undo(uid, outline.id, history[1].id)
    assert refused.value.code == "later_change"
    with pytest.raises(store.OutlineError) as unknown:
        await store.undo(uid, outline.id, uuid4())
    assert unknown.value.code == "not_found"


# ── who may do what ─────────────────────────────────────────────────────────


async def test_another_user_reads_and_changes_nothing_of_a_private_outline(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    owner, other = await _user(maker), await _user(maker)
    outline = await store.create_outline(owner, "Private life")
    await _call(owner, outline, [_add("Secret entry", text="Plum bread.")])
    change = (await store.history(owner, outline.id, 1) or [])[0]
    before = await _count(maker, "outline_changes", outline.id)
    assert await store.get_outline(other, outline.id) is None
    assert await store.load_entries(other, outline.id) is None
    assert await store.history(other, outline.id, 1) is None
    assert await store.all_changes(other, outline.id) is None
    assert (
        await store.search_entries(other, outline.id, ["plum"], include_retired=True, limit=5)
        is None
    )
    assert (
        await store.apply_ops(
            other,
            outline.id,
            parse_ops([{**_add("Mine now"), "basis": "said", "reason": "r"}]),
            author="owner",
            session_id=None,
            trace_id=None,
        )
        is None
    )
    with pytest.raises(store.OutlineError):
        await store.undo(other, outline.id, change.id)
    with pytest.raises(store.OutlineError):
        await store.update_outline(other, outline.id, title="Stolen", visibility="group")
    assert [s.outline.id for s in await store.list_outlines(other)] == []
    found, own = await store.find_own(other, "Private life")
    assert found is None and own == []
    assert await _count(maker, "outline_changes", outline.id) == before
    assert (await store.get_outline(owner, outline.id)).title == "Private life"  # type: ignore[union-attr]


async def test_a_group_outline_is_read_by_others_and_changed_by_the_owner_only(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    owner, other = await _user(maker), await _user(maker)
    outline = await store.create_outline(owner, "Shared story", "group")
    await _call(owner, outline, [_add("A shared fact", text="Plum bread.")])
    seen = await store.get_outline(other, outline.id)
    assert seen is not None and seen.access == "group"
    assert [e.title for e in await store.load_entries(other, outline.id) or []] == ["A shared fact"]
    assert [s.outline.title for s in await store.list_outlines(other)] == ["Shared story"]
    hits = await store.search_entries(other, outline.id, ["plum"], include_retired=False, limit=5)
    assert hits and hits[0].n == 1
    assert await store.get_outline(other, outline.id, write=True) is None
    assert (
        await store.apply_ops(
            other,
            outline.id,
            parse_ops([{**_add("Not allowed"), "basis": "said", "reason": "r"}]),
            author="owner",
            session_id=None,
            trace_id=None,
        )
        is None
    )
    with pytest.raises(store.OutlineError):
        await store.undo(other, outline.id, (await store.history(owner, outline.id, 1) or [])[0].id)
    # The tool reaches only the outlines that the person owns, also a group one of another person.
    ctx = TraceContext(trace_id="d" * 32, user_id=other)
    read = await tool.outline_read_executor(ctx=ctx)
    assert read["outlines"] == []


async def test_a_title_is_unique_for_one_owner_and_an_owner_has_a_limit(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid, other = await _user(maker), await _user(maker)
    await store.create_outline(uid, "Life")
    with pytest.raises(store.OutlineError) as exists:
        await store.create_outline(uid, "  life ")
    assert exists.value.code == "exists"
    await store.create_outline(other, "Life")
    for i in range(19):
        await store.create_outline(uid, f"Outline {i}")
    with pytest.raises(store.OutlineError) as full:
        await store.create_outline(uid, "One too many")
    assert full.value.code == "too_many_outlines"


# ── the database itself ─────────────────────────────────────────────────────


async def test_deleting_a_conversation_keeps_the_entries_and_clears_its_id_in_the_log(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("Kept entry")], session_id=sid)
    assert (await store.history(uid, outline.id, 1) or [])[0].session_id == sid
    async with maker() as db:
        await db.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        await db.commit()
    assert [e.title for e in await store.load_entries(uid, outline.id) or []] == ["Kept entry"]
    change = (await store.history(uid, outline.id, 1) or [])[0]
    assert change.session_id is None and change.trace_id == "t" * 32


async def test_a_call_for_a_conversation_that_has_no_row_yet_still_writes(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("A")], session_id=uuid4())
    assert (await store.history(uid, outline.id, 1) or [])[0].session_id is None


async def test_the_app_role_cannot_rewrite_or_delete_the_change_log_or_an_entry(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    await _call(uid, outline, [_add("A")])
    for statement in (
        "UPDATE outline_changes SET reason = 'x'",
        "DELETE FROM outline_changes",
        "DELETE FROM outline_entries",
        "DELETE FROM outlines",
    ):
        async with maker() as db:
            with pytest.raises(DBAPIError):
                await db.execute(text(statement))
    assert await _count(maker, "outline_changes", outline.id) == 1


async def test_the_database_refuses_a_bad_state_a_bad_kind_and_a_backwards_period(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Life")
    for column, value in (("kind", "essay"), ("state", "deleted"), ("certainty", "maybe")):
        async with maker() as db:
            with pytest.raises(DBAPIError):
                await db.execute(
                    text(
                        f"INSERT INTO outline_entries (outline_id, n, {column}) VALUES (:o, 1, :v)"  # noqa: S608
                    ),
                    {"o": outline.id, "v": value},
                )
    async with maker() as db:
        with pytest.raises(DBAPIError):
            await db.execute(
                text(
                    "INSERT INTO outline_entries (outline_id, n, when_from, when_to) "
                    "VALUES (:o, 1, '1995-01-01', '1994-01-01')"
                ),
                {"o": outline.id},
            )


async def test_500_entries_stay_fast_and_the_read_stays_under_the_limit(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Big life")
    started = time.perf_counter()
    for batch in range(0, 500, 12):
        ops = [
            _add(
                f"Event number {n} of the invented life",
                section=f"Section {n % 8}",
                text="Something happened that day. " * 10,
                when="about 1987",
            )
            for n in range(batch, min(batch + 12, 500))
        ]
        result = await _call(uid, outline, ops)
        assert result.applied == len(ops)
    writing = time.perf_counter() - started
    started = time.perf_counter()
    entries = await store.load_entries(uid, outline.id) or []
    page = render.overview("Big life", entries, 1)
    reading = time.perf_counter() - started
    assert len(entries) == 500
    assert reading < 1.0, f"a read of 500 entries took {reading:.2f} s"
    assert writing < 60.0, f"500 entries in 42 calls took {writing:.1f} s"
    assert len(json.dumps(page)) // 3 < 12_000
    assert page["page"]["total"] == 500 and page["page"]["of"] > 1
    ctx = TraceContext(trace_id="e" * 32, user_id=uid)
    out = await tool.outline_read_executor(ctx=ctx, search="number 42 ")
    assert any(e["title"].startswith("Event number 42 ") for e in out["entries"])


async def test_the_tools_work_on_the_real_store(maker: async_sessionmaker[AsyncSession]) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    ctx = TraceContext(trace_id="f" * 32, user_id=uid, session_id=str(sid))
    out = await tool.outline_change_executor(
        ctx=ctx,
        outline="My life",
        create=True,
        ops=[{**_add("Moved to Exampleton", when="about 1987"), "basis": "said", "reason": "r"}],
    )
    assert out["created"] and out["results"][0]["n"] == 1
    read = await tool.outline_read_executor(ctx=ctx)
    assert read["outline"] == "My life" and read["counts"]["entries"] == 1
    stale = await tool.outline_change_executor(
        ctx=ctx,
        ops=[{"op": "correct", "n": 1, "v": 5, "basis": "said", "text": "x", "reason": "r"}],
    )
    assert stale["results"][0]["code"] == "stale_version"
    assert stale["results"][0]["current"]["title"] == "Moved to Exampleton"


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.fixture
def as_user() -> Iterator[list[RequestUser]]:
    holder: list[RequestUser] = []
    app_module.app.dependency_overrides[get_request_user] = lambda: holder[0]
    yield holder
    app_module.app.dependency_overrides.pop(get_request_user, None)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app), base_url="http://test"
    )


def _who(uid: UUID) -> RequestUser:
    return RequestUser(user_id=uid, email=f"{uid}@test.invalid")


async def test_the_routes_list_read_change_history_undo_and_export(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    as_user.append(_who(uid))
    async with _client() as client:
        made = await client.post("/api/outlines", json={"title": "My life"})
        assert made.status_code == 201 and made.json()["visibility"] == "private"
        oid = made.json()["id"]
        listing = (await client.get("/api/outlines")).json()
        assert listing["enabled"] is True and [o["title"] for o in listing["outlines"]] == [
            "My life"
        ]
        changed = await client.post(
            f"/api/outlines/{oid}/changes",
            json={
                "ops": [
                    {
                        "op": "add",
                        "section": "Childhood",
                        "title": "Moved",
                        "reason": "owner typed it",
                    },
                    {
                        "op": "add",
                        "section": "Work",
                        "title": "First job",
                        "text": "Harbour.",
                        "reason": "r",
                    },
                    {"op": "ask", "text": "Which year?", "reason": "r"},
                ]
            },
        )
        assert changed.status_code == 200 and changed.json()["applied"] == 3
        edit = await client.post(
            f"/api/outlines/{oid}/changes",
            json={
                "ops": [{"op": "correct", "n": 1, "v": 1, "title": "Moved house", "reason": "typo"}]
            },
        )
        assert edit.json()["results"][0]["v"] == 2 and edit.json()["results"][0]["ok"]
        stale = await client.post(
            f"/api/outlines/{oid}/changes",
            json={"ops": [{"op": "correct", "n": 1, "v": 1, "title": "Other", "reason": "r"}]},
        )
        assert stale.json()["results"][0]["code"] == "stale_version"
        whole = (await client.get(f"/api/outlines/{oid}")).json()
        assert whole["sections"] == ["Childhood", "Work"]
        assert {e["n"]: e["version"] for e in whole["entries"]} == {1: 2, 2: 1, 3: 1}
        assert whole["possible"] == [], "no two entries are near"
        for title, when_from in (
            ("Married in September 2008", "2008-09"),
            ("Married in June 2008", "2008-06"),
        ):
            await client.post(
                f"/api/outlines/{oid}/changes",
                json={
                    "ops": [
                        {
                            "op": "add",
                            "section": "Family",
                            "title": title,
                            "from": when_from,
                            "to": when_from,
                            "reason": "r",
                        }
                    ]
                },
            )
        near = (await client.get(f"/api/outlines/{oid}")).json()["possible"]
        assert near == [{"a": 4, "b": 5}], "the page lists the pair that nobody answered"
        both = await client.post(
            f"/api/outlines/{oid}/changes",
            json={
                "ops": [
                    {
                        "op": "contradict",
                        "a": 4,
                        "b": 5,
                        "text": "Both can be true.",
                        "note": "Two ceremonies.",
                        "reason": "the owner said both can be true",
                    }
                ]
            },
        )
        assert both.json()["results"][0]["ok"] is True
        assert (await client.get(f"/api/outlines/{oid}")).json()["possible"] == []
        history = (await client.get(f"/api/outlines/{oid}/entries/1/history")).json()
        assert [c["new_version"] for c in history["changes"]] == [2, 1]
        assert history["changes"][0]["by"] == "owner"
        undone = await client.post(
            f"/api/outlines/{oid}/changes/{history['changes'][0]['id']}/undo"
        )
        assert undone.status_code == 200 and undone.json()["entry"]["title"] == "Moved"
        late = await client.post(f"/api/outlines/{oid}/changes/{history['changes'][0]['id']}/undo")
        assert late.status_code == 409 and late.json()["detail"]["code"] == "later_change"
        md = await client.get(f"/api/outlines/{oid}/export?format=md")
        assert md.status_code == 200 and "attachment" in md.headers["content-disposition"]
        for fragment in (
            "# My life",
            "## Childhood",
            "Moved",
            "## Work",
            "First job",
            "Which year?",
        ):
            assert fragment in md.text
        exported = (await client.get(f"/api/outlines/{oid}/export?format=json")).json()
        assert [e["n"] for e in exported["entries"]] == [1, 2, 3, 4, 5, 6]
        assert len(exported["changes"]) == 8
        assert {e["id"] for e in exported["entries"]} and exported["outline"]["title"] == "My life"
        patched = await client.patch(f"/api/outlines/{oid}", json={"visibility": "group"})
        assert patched.json()["visibility"] == "group"
        again = await client.post("/api/outlines", json={"title": "my LIFE"})
        assert again.status_code == 409
        bad = await client.post(
            f"/api/outlines/{oid}/changes", json={"ops": [{"op": "fly", "reason": "r"}]}
        )
        assert bad.status_code == 200 and bad.json()["results"][0]["code"] == "invalid"
        empty = await client.post(f"/api/outlines/{oid}/changes", json={"ops": []})
        assert empty.status_code == 422
        assert (await client.get("/api/outlines/not-a-uuid")).status_code == 422


async def test_the_routes_of_another_user_see_no_private_outline_and_a_group_one_only_to_read(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    owner, other = await _user(maker), await _user(maker)
    sid = await _session(maker, owner)
    private = await store.create_outline(owner, "Private")
    shared = await store.create_outline(owner, "Shared", "group")
    await _call(owner, private, [_add("Secret words", text="Plum bread.")], session_id=sid)
    await _call(owner, shared, [_add("Shared words", text="Plum bread.")], session_id=sid)
    as_user.append(_who(other))
    async with _client() as client:
        listing = (await client.get("/api/outlines")).json()["outlines"]
        assert [o["title"] for o in listing] == ["Shared"] and listing[0]["mine"] is False
        for path in (
            f"/api/outlines/{private.id}",
            f"/api/outlines/{private.id}/export?format=md",
            f"/api/outlines/{private.id}/export?format=json",
            f"/api/outlines/{private.id}/entries/1/history",
        ):
            assert (await client.get(path)).status_code == 404, path
        for path, body in (
            (f"/api/outlines/{private.id}/changes", {"ops": [_add("Mine now") | {"reason": "r"}]}),
            (f"/api/outlines/{shared.id}/changes", {"ops": [_add("Mine now") | {"reason": "r"}]}),
        ):
            assert (await client.post(path, json=body)).status_code == 404, path
        assert (
            await client.patch(f"/api/outlines/{shared.id}", json={"title": "Mine"})
        ).status_code == 404
        read = await client.get(f"/api/outlines/{shared.id}")
        assert read.status_code == 200 and read.json()["entries"][0]["title"] == "Shared words"
        exported = (await client.get(f"/api/outlines/{shared.id}/export?format=json")).json()
        assert exported["changes"] and all(
            c["session_id"] is None and c["trace_id"] is None for c in exported["changes"]
        ), "a reader of a group outline gets no conversation id of the owner"
        history = (await client.get(f"/api/outlines/{shared.id}/entries/1/history")).json()
        assert all(c["session_id"] is None for c in history["changes"])
        change_id = exported["changes"][0]["id"]
        assert (
            await client.post(f"/api/outlines/{shared.id}/changes/{change_id}/undo")
        ).status_code == 404
    assert [e.title for e in await store.load_entries(owner, shared.id) or []] == ["Shared words"]


async def test_with_the_switch_off_the_routes_are_closed_and_no_table_is_named(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = await _user(maker)
    as_user.append(_who(uid))
    monkeypatch.setattr(settings, "outline_enabled", False)
    async with _client() as client:
        assert (await client.get("/api/outlines")).json() == {"enabled": False, "outlines": []}
        assert (await client.post("/api/outlines", json={"title": "x"})).status_code == 404
        assert (await client.get(f"/api/outlines/{uuid4()}")).status_code == 404
        assert (await client.get(f"/api/outlines/{uuid4()}/export")).status_code == 404


async def test_no_log_line_of_the_store_holds_the_text_of_an_entry(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[tuple[Any, ...]] = []

    class _Log:
        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: lines.append((name, a, k))

    monkeypatch.setattr(store, "log", _Log())
    uid = await _user(maker)
    outline = await store.create_outline(uid, "Zelda's plum bread diary")
    await _call(uid, outline, [_add("Zelda baked plum bread", text="Zelda baked plum bread.")])
    history = await store.history(uid, outline.id, 1) or []
    await store.undo(uid, outline.id, history[0].id)
    assert lines
    assert "plum" not in repr(lines) and "Zelda" not in repr(lines)
