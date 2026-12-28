"""FRE-2015: the outline of a conversation on real rows of the test Postgres. Invented data only.

The fixture applies migration 0067 itself (it is idempotent), so the test also proves the file. Every
test refuses a database other than the test stack, because it writes. UUIDs are fixed.

Marker: ``integration`` (needs the test Postgres on :5433).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import structlog.testing
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent import conversation_outline as ol
from personal_agent.config import settings
from personal_agent.orchestrator.executor import _load_outline_block
from personal_agent.service import app as app_module
from personal_agent.service import session_outline
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.service.repositories.session_repository import SessionRepository
from personal_agent.telemetry import TraceContext
from personal_agent.tools.outline import OutlineToolError, outline_executor
from personal_agent.transport.agui import transport

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "docker"
    / "postgres"
    / "migrations"
    / "0067_sessions_outline.sql"
)

ALICE = UUID("20150000-0000-4000-8000-0000000000a1")
BOB = UUID("20150000-0000-4000-8000-0000000000b2")
ALICE_SESSION = UUID("20150000-0000-4000-8000-00000000a501")
ALICE_GROUP = UUID("20150000-0000-4000-8000-00000000a502")
ALICE_OLD = UUID("20150000-0000-4000-8000-00000000a503")
BOB_SESSION = UUID("20150000-0000-4000-8000-00000000b501")
SECRET = "Wilma's private plan"


@pytest_asyncio.fixture
async def maker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory (the app role) on the test Postgres, migration applied, rows made again."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        code = "\n".join(
            line
            for line in _MIGRATION.read_text().splitlines()
            if not line.lstrip().startswith("--")
        )
        for statement in code.split(";"):
            if statement.strip():
                await conn.execute(text(statement))
        for uid in (ALICE, BOB):
            await conn.execute(
                text("INSERT INTO users (user_id, email) VALUES (:u, :e) ON CONFLICT DO NOTHING"),
                {"u": uid, "e": f"fre2015-{uid}@test.invalid"},
            )
        for sid, uid, visibility, old in (
            (ALICE_SESSION, ALICE, "private", False),
            (ALICE_GROUP, ALICE, "group", False),
            (ALICE_OLD, ALICE, "private", True),
            (BOB_SESSION, BOB, "private", False),
        ):
            await conn.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
            await conn.execute(
                text(
                    "INSERT INTO sessions (session_id, user_id, visibility, created_at, last_active_at) "
                    "VALUES (:s, :u, :v, NOW(), "
                    "CASE WHEN :old THEN NOW() - INTERVAL '4000 days' ELSE NOW() END)"
                ),
                {"s": sid, "u": uid, "v": visibility, "old": old},
            )
    await admin.dispose()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_outline, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Catch the ``outline`` state events instead of a live stream."""
    sent: list[dict[str, Any]] = []

    async def emit(*, session_id: str, outline: ol.Outline | None) -> bool:
        sent.append(
            {"session_id": session_id, "items": None if outline is None else ol.to_json(outline)}
        )
        return True

    monkeypatch.setattr(transport, "emit_session_outline", emit)
    return sent


def _ctx(user: UUID, session: UUID) -> TraceContext:
    return TraceContext.new_trace(user_id=user, session_id=str(session))


async def _stored(maker: async_sessionmaker[AsyncSession], session: UUID) -> Any:
    async with maker() as db:
        return (
            await db.execute(
                text("SELECT outline FROM sessions WHERE session_id = :s"), {"s": session}
            )
        ).scalar_one()


async def test_the_three_sentences_of_the_owner_work_on_a_stored_conversation(
    maker: async_sessionmaker[AsyncSession], events: list[dict[str, Any]]
) -> None:
    ctx = _ctx(ALICE, ALICE_SESSION)
    built = await outline_executor(
        ctx=ctx,
        op="build",
        items=["The pyramids", "- How the blocks were moved", "Religion", "Daily life"],
    )
    assert built["list"].splitlines()[0] == "1. The pyramids"
    assert "word for word" in built["next_action"]
    added = await outline_executor(ctx=ctx, op="add", items=["Who the workers were"], under="1")
    assert added["lines"] == ["Added 1.2: Who the workers were"] and "list" not in added
    marked = await outline_executor(ctx=ctx, op="mark", n="1.1, 2")
    assert marked["lines"] == [
        "Covered 1.1: How the blocks were moved",
        "Covered 2: Religion",
    ]
    shown = await outline_executor(ctx=ctx, op="show")
    assert shown["list"] == (
        "1. The pyramids\n"
        "   - 1.1 How the blocks were moved ✓\n"
        "   - 1.2 Who the workers were\n"
        "2. Religion ✓\n"
        "3. Daily life"
    )
    assert shown["count"] == 5
    # The state event came after each change, and not after a show.
    assert len(events) == 3 and events[-1]["items"][0]["sub"][0]["done"] is True
    assert events[-1]["session_id"] == str(ALICE_SESSION)
    stored = await _stored(maker, ALICE_SESSION)
    assert stored[1] == {"text": "Religion", "done": True, "sub": []}


async def test_remove_all_sets_the_value_to_null_and_the_next_show_says_there_is_none(
    maker: async_sessionmaker[AsyncSession], events: list[dict[str, Any]]
) -> None:
    ctx = _ctx(ALICE, ALICE_SESSION)
    await outline_executor(ctx=ctx, op="build", items=["One", "Two"])
    gone = await outline_executor(ctx=ctx, op="remove", n="all")
    assert gone["lines"] == ["Outline removed."]
    assert await _stored(maker, ALICE_SESSION) is None
    assert events[-1]["items"] is None
    with pytest.raises(OutlineToolError) as info:
        await outline_executor(ctx=ctx, op="show")
    assert info.value.code == "no_outline"


async def test_a_refused_operation_changes_nothing_and_sends_no_event(
    maker: async_sessionmaker[AsyncSession], events: list[dict[str, Any]]
) -> None:
    ctx = _ctx(ALICE, ALICE_SESSION)
    await outline_executor(ctx=ctx, op="build", items=["One", "Two"])
    before = await _stored(maker, ALICE_SESSION)
    sent = len(events)
    for arguments, code in (
        ({"op": "build", "items": ["again"]}, "outline_exists"),
        ({"op": "mark", "n": "7"}, "invalid_arguments"),
        ({"op": "change", "n": "1", "text": "x" * 121}, "invalid_arguments"),
        ({"op": "nonsense"}, "invalid_arguments"),
    ):
        with pytest.raises(OutlineToolError) as info:
            await outline_executor(ctx=ctx, **arguments)
        assert info.value.code == code
    assert await _stored(maker, ALICE_SESSION) == before
    assert len(events) == sent


async def test_another_user_cannot_read_or_change_the_outline_of_a_session(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await outline_executor(ctx=_ctx(ALICE, ALICE_SESSION), op="build", items=[SECRET, "Two"])
    before = await _stored(maker, ALICE_SESSION)
    mine = await outline_executor(ctx=_ctx(BOB, BOB_SESSION), op="build", items=["Bob's list"])
    assert "Bob" in mine["list"]
    # Bob names the session of Alice: every operation says "not stored", and nothing is read or written.
    for arguments in (
        {"op": "show"},
        {"op": "add", "items": ["intruder"]},
        {"op": "remove", "n": "all"},
        {"op": "build", "items": ["intruder"]},
    ):
        with pytest.raises(OutlineToolError) as info:
            await outline_executor(ctx=_ctx(BOB, ALICE_SESSION), **arguments)
        assert info.value.code == "no_conversation"
        assert SECRET not in info.value.message + info.value.next_action
    assert await _stored(maker, ALICE_SESSION) == before
    assert await _load_outline_block(_ctx_for_turn(BOB, ALICE_SESSION)) == ""


def _ctx_for_turn(user: UUID, session: UUID) -> Any:
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator.channels import Channel
    from personal_agent.orchestrator.types import ExecutionContext

    return ExecutionContext(
        session_id=str(session),
        trace_id="t" * 32,
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[],
        user_id=user,
    )


@pytest.fixture
def as_user() -> Iterator[list[RequestUser]]:
    holder: list[RequestUser] = []
    app_module.app.dependency_overrides[get_request_user] = lambda: holder[0]
    yield holder
    app_module.app.dependency_overrides.pop(get_request_user, None)


async def test_the_route_serves_only_the_own_conversation(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    await outline_executor(ctx=_ctx(ALICE, ALICE_SESSION), op="build", items=[SECRET, "- Sub"])
    transport_ = httpx.ASGITransport(app=app_module.app)
    async with httpx.AsyncClient(transport=transport_, base_url="http://test") as client:
        as_user[:] = [RequestUser(user_id=ALICE, email="a@test.invalid")]
        mine = await client.get(f"/api/sessions/{ALICE_SESSION}/outline")
        assert mine.status_code == 200
        assert mine.json() == {
            "items": [{"text": SECRET, "done": False, "sub": [{"text": "Sub", "done": False}]}]
        }
        none = await client.get(f"/api/sessions/{ALICE_GROUP}/outline")
        assert none.status_code == 200 and none.json() == {"items": None}
        as_user[:] = [RequestUser(user_id=BOB, email="b@test.invalid")]
        other = await client.get(f"/api/sessions/{ALICE_SESSION}/outline")
        assert other.status_code == 404 and SECRET not in other.text
        missing = await client.get("/api/sessions/20150000-0000-4000-8000-00000000ffff/outline")
        assert missing.status_code == 404 and missing.json() == other.json()
        assert (await client.get("/api/sessions/not-a-uuid/outline")).status_code == 404
        # The route only reads.
        assert (await client.post(f"/api/sessions/{ALICE_SESSION}/outline")).status_code == 405


async def test_a_group_conversation_keeps_its_outline_like_its_messages(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ctx = _ctx(ALICE, ALICE_GROUP)
    await outline_executor(ctx=ctx, op="build", items=["Group topic"])
    block = await _load_outline_block(_ctx_for_turn(ALICE, ALICE_GROUP))
    assert "1 [ ] Group topic" in block


async def test_twelve_calls_of_one_round_do_not_overwrite_each_other(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ctx = _ctx(ALICE, ALICE_SESSION)
    await outline_executor(ctx=ctx, op="build", items=["Start"])
    await asyncio.gather(
        *[outline_executor(ctx=ctx, op="add", items=[f"Topic {i}"]) for i in range(12)]
    )
    stored = await _stored(maker, ALICE_SESSION)
    assert len(stored) == 13
    assert {item["text"] for item in stored} == {"Start", *[f"Topic {i}" for i in range(12)]}


async def test_the_turn_block_is_built_from_the_stored_list_and_is_empty_without_one(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    assert await _load_outline_block(_ctx_for_turn(ALICE, ALICE_SESSION)) == ""
    ctx = _ctx(ALICE, ALICE_SESSION)
    await outline_executor(ctx=ctx, op="build", items=["A", "- A1"])
    await outline_executor(ctx=ctx, op="mark", n="1.1")
    block = await _load_outline_block(_ctx_for_turn(ALICE, ALICE_SESSION))
    assert block.endswith("1 [ ] A\n1.1 [x] A1")
    # A session with no row (a new conversation) and a bad id give no block and no error.
    assert await _load_outline_block(_ctx_for_turn(ALICE, UUID(int=15))) == ""


async def test_the_retention_sweep_clears_the_outline_with_the_messages(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await outline_executor(ctx=_ctx(ALICE, ALICE_OLD), op="build", items=["Old topic"])
    await outline_executor(ctx=_ctx(ALICE, ALICE_SESSION), op="build", items=["Fresh topic"])
    async with maker() as db:
        pruned = await SessionRepository(db).prune_expired(30)
    assert pruned >= 1
    assert await _stored(maker, ALICE_OLD) is None
    assert (await _stored(maker, ALICE_SESSION))[0]["text"] == "Fresh topic"


async def test_a_deleted_session_takes_its_outline_with_it_and_the_migration_runs_twice(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await outline_executor(ctx=_ctx(ALICE, ALICE_SESSION), op="build", items=["Gone soon"])
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(text("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS outline JSONB"))
        await conn.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": ALICE_SESSION})
    await admin.dispose()
    with pytest.raises(session_outline.NoSession):
        await session_outline.read(ALICE_SESSION, ALICE)


async def test_no_log_line_holds_an_item_text(maker: async_sessionmaker[AsyncSession]) -> None:
    ctx = _ctx(ALICE, ALICE_SESSION)
    with structlog.testing.capture_logs() as logs:
        await outline_executor(ctx=ctx, op="build", items=[SECRET, f"- {SECRET} sub"])
        await outline_executor(ctx=ctx, op="change", n="1", text=SECRET + " changed")
        await outline_executor(ctx=ctx, op="mark", n="1")
        with pytest.raises(OutlineToolError):
            await outline_executor(ctx=ctx, op="change", n="9", text=SECRET)
        with pytest.raises(OutlineToolError):
            await outline_executor(ctx=ctx, op="change", n="1", text=SECRET * 20)
        await outline_executor(ctx=ctx, op="remove", n="all")
    assert logs, "the tool logs counts"
    assert "Wilma" not in json.dumps(logs, default=str)


# -- FRE-2024: the link of a covered item to the turn where its subject began -----------------------------

TURNS = [f"fre2024-turn-{i}" for i in range(1, 7)]
QUESTIONS = [
    "Make me an outline of ancient Egypt",
    "How were the pyramids built?",
    "And who did the work",
    "Now what about their gods",
    "Tell me about the Nile",
    "What did people eat",
]


async def _say(
    maker: async_sessionmaker[AsyncSession],
    session: UUID,
    upto: int,
    questions: list[str] | None = None,
) -> None:
    """Store the questions and answers of the first ``upto`` turns, as the app stores them."""
    rows: list[dict[str, Any]] = []
    for turn, question in list(zip(TURNS, questions or QUESTIONS, strict=True))[:upto]:
        rows.append({"role": "user", "content": question, "trace_id": turn})
        rows.append({"role": "assistant", "content": "An answer.", "trace_id": turn})
    async with maker() as db, db.begin():
        await db.execute(
            text("UPDATE sessions SET messages = CAST(:m AS jsonb) WHERE session_id = :s"),
            {"m": json.dumps(rows), "s": session},
        )


def _turn_ctx(turn: str, session: UUID = ALICE_SESSION) -> TraceContext:
    return TraceContext(trace_id=turn, user_id=ALICE, session_id=str(session))


def _links(stored: Any) -> list[Any]:
    items = stored["items"] if isinstance(stored, dict) else stored
    return [(i.get("turn"), [s.get("turn") for s in i["sub"]]) for i in items]


async def test_a_mark_links_the_item_to_the_turn_where_its_subject_began(
    maker: async_sessionmaker[AsyncSession], events: list[dict[str, Any]]
) -> None:
    await _say(maker, ALICE_SESSION, 4)
    await outline_executor(
        ctx=_turn_ctx(TURNS[0]), op="build", items=["Pyramids", "- Blocks", "Gods", "Nile"]
    )
    # Turn 4 covers the pyramids, which began with the question of turn 2.
    marked = await outline_executor(ctx=_turn_ctx(TURNS[3]), op="mark", n="1, 1.1")
    assert marked["lines"] == ["Covered 1: Pyramids", "Covered 1.1: Blocks"]
    stored = await _stored(maker, ALICE_SESSION)
    assert _links(stored) == [(TURNS[1], [TURNS[1]]), (None, []), (None, [])]
    # The state event holds the link, and the text for the model does not.
    assert events[-1]["items"][0]["turn"] == TURNS[1]
    assert (await outline_executor(ctx=_turn_ctx(TURNS[3]), op="show"))["list"].count(TURNS[1]) == 0
    block = await _load_outline_block(_ctx_for_turn(ALICE, ALICE_SESSION))
    assert "fre2024" not in block
    # A second mark in the same turn leads to the same place.
    await outline_executor(ctx=_turn_ctx(TURNS[3]), op="mark", n="2")
    assert _links(await _stored(maker, ALICE_SESSION))[1] == (TURNS[1], [])


async def test_the_next_subject_starts_after_the_turn_of_the_mark_before(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _say(maker, ALICE_SESSION, 6)
    await outline_executor(ctx=_turn_ctx(TURNS[0]), op="build", items=["Pyramids", "Nile"])
    await outline_executor(ctx=_turn_ctx(TURNS[3]), op="mark", n="1")
    await outline_executor(ctx=_turn_ctx(TURNS[5]), op="mark", n="2")
    assert [t for t, _ in _links(await _stored(maker, ALICE_SESSION))] == [TURNS[1], TURNS[4]]


async def test_open_again_removes_the_link_and_the_route_serves_the_link(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    await _say(maker, ALICE_SESSION, 3)
    await outline_executor(ctx=_turn_ctx(TURNS[0]), op="build", items=["Pyramids", "Gods"])
    await outline_executor(ctx=_turn_ctx(TURNS[2]), op="mark", n="1, 2")
    transport_ = httpx.ASGITransport(app=app_module.app)
    async with httpx.AsyncClient(transport=transport_, base_url="http://test") as client:
        as_user[:] = [RequestUser(user_id=ALICE, email="a@test.invalid")]
        body = (await client.get(f"/api/sessions/{ALICE_SESSION}/outline")).json()
        assert [i["turn"] for i in body["items"]] == [TURNS[1], TURNS[1]]
    await outline_executor(ctx=_turn_ctx(TURNS[2]), op="mark", n="2", done=False)
    await outline_executor(ctx=_turn_ctx(TURNS[2]), op="change", n="1", text="Great pyramids")
    assert [t for t, _ in _links(await _stored(maker, ALICE_SESSION))] == [TURNS[1], None]


async def test_start_picks_the_turn_when_one_question_matches_and_the_rule_decides_otherwise(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _say(maker, ALICE_SESSION, 6)
    await outline_executor(ctx=_turn_ctx(TURNS[0]), op="build", items=["A", "B", "C"])
    await outline_executor(ctx=_turn_ctx(TURNS[5]), op="mark", n="1", start="now what about their")
    await outline_executor(ctx=_turn_ctx(TURNS[5]), op="mark", n="2", start="words nobody said")
    assert [t for t, _ in _links(await _stored(maker, ALICE_SESSION))] == [
        TURNS[3],
        TURNS[1],
        None,
    ]


async def test_a_turn_of_another_conversation_is_never_linked_or_kept(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    await _say(maker, ALICE_SESSION, 3)
    other = [f"{q} (other)" for q in QUESTIONS]
    await _say(maker, ALICE_GROUP, 6, other)
    ctx = _turn_ctx(TURNS[0])
    await outline_executor(ctx=ctx, op="build", items=["A", "B"])
    # The words of a question of ANOTHER conversation match nothing here.
    await outline_executor(
        ctx=_turn_ctx(TURNS[2]), op="mark", n="1", start="tell me about the nile"
    )
    # A turn that no stored question of this conversation holds (the group conversation has turn 6).
    await outline_executor(ctx=_turn_ctx(TURNS[5]), op="mark", n="2")
    assert [t for t, _ in _links(await _stored(maker, ALICE_SESSION))] == [TURNS[1], None]
    # A link planted in the row, to a turn that is not in this conversation, is not served and not kept.
    planted = [
        {"text": "A", "done": True, "turn": TURNS[5], "sub": []},
        {"text": "B", "done": True, "turn": TURNS[1], "sub": []},
    ]
    async with maker() as db, db.begin():
        await db.execute(
            text("UPDATE sessions SET outline = CAST(:o AS jsonb) WHERE session_id = :s"),
            {"o": json.dumps(planted), "s": ALICE_SESSION},
        )
    transport_ = httpx.ASGITransport(app=app_module.app)
    async with httpx.AsyncClient(transport=transport_, base_url="http://test") as client:
        as_user[:] = [RequestUser(user_id=ALICE, email="a@test.invalid")]
        body = (await client.get(f"/api/sessions/{ALICE_SESSION}/outline")).json()
    assert ["turn" in i for i in body["items"]] == [False, True]
    await outline_executor(ctx=_turn_ctx(TURNS[2]), op="add", items=["C"])
    assert [t for t, _ in _links(await _stored(maker, ALICE_SESSION))] == [None, TURNS[1], None]


async def test_a_turn_whose_question_is_not_stored_gets_no_link(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _say(maker, ALICE_SESSION, 2)
    await outline_executor(ctx=_turn_ctx(TURNS[0]), op="build", items=["A"])
    await outline_executor(ctx=_turn_ctx("fre2024-not-stored"), op="mark", n="1")
    assert _links(await _stored(maker, ALICE_SESSION)) == [(None, [])]


async def test_an_old_outline_without_links_still_marks_and_shows(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _say(maker, ALICE_SESSION, 3)
    old = [{"text": "Old topic", "done": False, "sub": [{"text": "Old sub", "done": False}]}]
    async with maker() as db, db.begin():
        await db.execute(
            text("UPDATE sessions SET outline = CAST(:o AS jsonb) WHERE session_id = :s"),
            {"o": json.dumps(old), "s": ALICE_SESSION},
        )
    shown = await outline_executor(ctx=_turn_ctx(TURNS[2]), op="show")
    assert shown["list"] == "1. Old topic\n   - 1.1 Old sub"
    await outline_executor(ctx=_turn_ctx(TURNS[2]), op="mark", n="1.1")
    # No earlier point: the link is the turn of the mark.
    assert _links(await _stored(maker, ALICE_SESSION)) == [(None, [TURNS[2]])]


async def test_no_log_line_holds_the_words_of_start_or_of_a_question(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _say(maker, ALICE_SESSION, 3, [SECRET, SECRET + " more", "x"] + ["y"] * 3)
    ctx = _turn_ctx(TURNS[2])
    with structlog.testing.capture_logs() as logs:
        await outline_executor(ctx=_turn_ctx(TURNS[0]), op="build", items=["A"])
        await outline_executor(ctx=ctx, op="mark", n="1", start=SECRET)
    assert logs and "Wilma" not in json.dumps(logs, default=str)
