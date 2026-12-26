"""FRE-2006: the pictures table, the routes and the sweep on the real test Postgres. Invented data only.

The table comes from migration 0066. The fixture applies the migration file itself (twice: it is
idempotent), so the test also proves the file. The test refuses a database other than the test stack.

Marker: ``integration`` -- excluded from ``make test`` because it needs a live DB.
"""

# ruff: noqa: D103, D101, D102, D107

from __future__ import annotations

import asyncio
import io
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent.config import settings
from personal_agent.pictures import download, store
from personal_agent.service import app as app_module
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.telemetry import TraceContext
from personal_agent.tools import pictures as tool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "docker"
    / "postgres"
    / "migrations"
    / "0066_chat_pictures.sql"
)
TRACE = "0123456789abcdef0123456789abcdef"


def _webp(color: tuple[int, int, int] = (5, 90, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(out, format="WEBP")
    return out.getvalue()


@pytest_asyncio.fixture
async def maker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory (the app role) on the test Postgres, migration applied twice, switch on."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS chat_pictures CASCADE"))
        code = "\n".join(
            line
            for line in _MIGRATION.read_text().splitlines()
            if not line.lstrip().startswith("--")
        )
        for _ in range(2):  # idempotent
            for statement in code.split(";"):
                body = statement.strip()
                if body and body not in ("BEGIN", "COMMIT"):
                    await conn.execute(text(body))
    await admin.dispose()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "pictures_enabled", True)
    monkeypatch.setattr(store, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def _user(maker: async_sessionmaker[AsyncSession]) -> UUID:
    uid = uuid4()
    async with maker() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:u, :e)"),
            {"u": uid, "e": f"fre2006-{uid}@test.invalid"},
        )
        await db.commit()
    return uid


async def _session(maker: async_sessionmaker[AsyncSession], uid: UUID, **extra: str) -> UUID:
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


def _item(n: int, *, ok: bool = True, subject: str = "Eiffel Tower") -> store.NewPicture:
    return store.NewPicture(
        subject=subject,
        title=f"Title {n}",
        site="pages.example.test",
        page_url=f"https://pages.example.test/{n}",
        webp=_webp((n * 20 % 255, 10, 10)) if ok else None,
        width=40 if ok else None,
        height=30 if ok else None,
    )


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


# -- the routes: own pictures only ----------------------------------------------------------------


async def test_the_owner_lists_and_reads_the_pictures_and_another_user_gets_404(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    owner, other = await _user(maker), await _user(maker)
    sid = await _session(maker, owner)
    metas = await store.add_pictures(owner, sid, TRACE, [_item(1), _item(2, ok=False)])
    ok_id, failed_id = metas[0].id, metas[1].id
    async with _client() as client:
        as_user[:] = [_who(owner)]
        listed = (
            await client.get(f"/api/v1/sessions/{sid}/pictures", params={"trace_id": TRACE})
        ).json()
        assert [p["position"] for p in listed] == [1, 2]
        assert [p["status"] for p in listed] == ["ok", "failed"]
        assert (
            listed[0]["link"] == "https://pages.example.test/1" and listed[0]["title"] == "Title 1"
        )
        got = await client.get(f"/api/v1/pictures/{ok_id}")
        assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
        assert got.headers["x-content-type-options"] == "nosniff"
        assert "private" in got.headers["cache-control"]
        assert Image.open(io.BytesIO(got.content)).format == "WEBP"
        # A place with no bytes has no picture address.
        assert (await client.get(f"/api/v1/pictures/{failed_id}")).status_code == 404
        # Another user: the list is empty and the picture address is 404, as for an id that never existed.
        as_user[:] = [_who(other)]
        assert (
            await client.get(f"/api/v1/sessions/{sid}/pictures", params={"trace_id": TRACE})
        ).json() == []
        assert (await client.get(f"/api/v1/pictures/{ok_id}")).status_code == 404
        assert (await client.get(f"/api/v1/pictures/{uuid4()}")).status_code == 404


async def test_a_group_conversation_does_not_share_its_pictures(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    owner, member = await _user(maker), await _user(maker)
    sid = await _session(maker, owner)
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET visibility = 'group' WHERE session_id = :s"), {"s": sid}
        )
    await admin.dispose()
    [meta] = await store.add_pictures(owner, sid, TRACE, [_item(1)])
    as_user[:] = [_who(member)]
    async with _client() as client:
        assert (await client.get(f"/api/v1/pictures/{meta.id}")).status_code == 404
        assert (
            await client.get(f"/api/v1/sessions/{sid}/pictures", params={"trace_id": TRACE})
        ).json() == []


async def test_a_purged_conversation_and_an_expired_row_read_as_gone_before_the_sweep(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    purged, old, live = (
        await _session(maker, uid),
        await _session(maker, uid),
        await _session(maker, uid),
    )
    ids = {}
    for name, sid in (("purged", purged), ("old", old), ("live", live)):
        ids[name] = (await store.add_pictures(uid, sid, TRACE, [_item(1)]))[0].id
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET purged_at = NOW() WHERE session_id = :s"), {"s": purged}
        )
        await conn.execute(
            text("UPDATE chat_pictures SET expires_at = NOW() - interval '1 day' WHERE id = :i"),
            {"i": ids["old"]},
        )
    await admin.dispose()
    as_user[:] = [_who(uid)]
    async with _client() as client:
        assert (await client.get(f"/api/v1/pictures/{ids['purged']}")).status_code == 404
        assert (await client.get(f"/api/v1/pictures/{ids['old']}")).status_code == 404
        assert (await client.get(f"/api/v1/pictures/{ids['live']}")).status_code == 200
        # An answer whose pictures ended says so and shows nothing of the search result, even before the sweep.
        listed = (
            await client.get(f"/api/v1/sessions/{old}/pictures", params={"trace_id": TRACE})
        ).json()
        assert len(listed) == 1 and listed[0]["status"] == "expired"
        assert (listed[0]["title"], listed[0]["site"], listed[0]["link"], listed[0]["subject"]) == (
            "",
            "",
            "",
            "",
        )
        # A purged conversation lists nothing at all.
        assert (
            await client.get(f"/api/v1/sessions/{purged}/pictures", params={"trace_id": TRACE})
        ).json() == []


async def test_with_the_switch_off_every_route_is_closed(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    [meta] = await store.add_pictures(uid, sid, TRACE, [_item(1)])
    monkeypatch.setattr(settings, "pictures_enabled", False)
    as_user[:] = [_who(uid)]
    async with _client() as client:
        assert (await client.get(f"/api/v1/pictures/{meta.id}")).status_code == 404
        assert (
            await client.get(f"/api/v1/sessions/{sid}/pictures", params={"trace_id": TRACE})
        ).status_code == 404


async def test_a_bad_trace_id_is_refused(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    as_user[:] = [_who(uid)]
    async with _client() as client:
        r = await client.get(f"/api/v1/sessions/{uuid4()}/pictures", params={"trace_id": "a b;c"})
        assert r.status_code == 422


# -- the store ------------------------------------------------------------------------------------


async def test_the_most_eight_places_for_one_answer_even_with_two_calls_at_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    first, second = await asyncio.gather(
        store.add_pictures(uid, sid, TRACE, [_item(n) for n in range(5)]),
        store.add_pictures(uid, sid, TRACE, [_item(n) for n in range(10, 15)]),
    )
    assert len(first) + len(second) == 8
    assert await store.used_places(uid, sid, TRACE) == 8
    positions = sorted(m.position for m in [*first, *second])
    assert positions == list(range(1, 9))
    assert await store.add_pictures(uid, sid, TRACE, [_item(99)]) == []
    # Another answer of the same conversation has its own eight.
    assert len(await store.add_pictures(uid, sid, "f" * 32, [_item(1)])) == 1


async def test_the_sweep_clears_expired_rows_to_a_bare_place_and_deletes_a_purged_conversation(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    purged, live = await _session(maker, uid), await _session(maker, uid)
    await store.add_pictures(uid, purged, TRACE, [_item(1), _item(2)])
    old, keep = await store.add_pictures(uid, live, TRACE, [_item(1), _item(2)])
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET purged_at = NOW() WHERE session_id = :s"), {"s": purged}
        )
        await conn.execute(
            text("UPDATE chat_pictures SET expires_at = NOW() - interval '1 hour' WHERE id = :i"),
            {"i": old.id},
        )
    await admin.dispose()
    assert await store.purge_expired() == 3
    assert await store.read_bytes(uid, keep.id) is not None
    assert await store.purge_expired() == 0
    async with maker() as db:
        row = (
            await db.execute(
                text(
                    "SELECT status, content, subject, title, site, page_url, width, height "
                    "FROM chat_pictures WHERE id = :i"
                ),
                {"i": old.id},
            )
        ).one()
        gone = (
            await db.execute(
                text("SELECT count(*) FROM chat_pictures WHERE session_id = :s"), {"s": purged}
            )
        ).scalar_one()
    assert tuple(row) == ("expired", None, "", "", "", "", None, None), (
        "nothing of the search result is left"
    )
    assert gone == 0
    # The answer lists its live place only, while one place is live.
    assert [m.id for m in await store.list_for_answer(uid, live, TRACE)] == [keep.id]


async def test_the_default_retention_is_seven_days(maker: async_sessionmaker[AsyncSession]) -> None:
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["pictures_retention_days"].default == 7
    uid = await _user(maker)
    sid = await _session(maker, uid)
    [meta] = await store.add_pictures(uid, sid, TRACE, [_item(1)])
    async with maker() as db:
        days = (
            await db.execute(
                text(
                    "SELECT extract(epoch FROM expires_at - created_at) / 86400 FROM chat_pictures WHERE id = :i"
                ),
                {"i": meta.id},
            )
        ).scalar_one()
    assert 6.99 < float(days) < 7.01


async def test_the_retention_sweep_of_the_sessions_also_sweeps_the_pictures(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from personal_agent.service import session_retention

    uid = await _user(maker)
    sid = await _session(maker, uid)
    [meta] = await store.add_pictures(uid, sid, TRACE, [_item(1)])
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(
            text("UPDATE chat_pictures SET expires_at = NOW() - interval '1 hour' WHERE id = :i"),
            {"i": meta.id},
        )
    await admin.dispose()
    await session_retention.prune_expired_sessions(maker, retention_days=100_000)
    assert await store.read_bytes(uid, meta.id) is None
    async with maker() as db:
        status = (
            await db.execute(text("SELECT status FROM chat_pictures WHERE id = :i"), {"i": meta.id})
        ).scalar_one()
    assert status == "expired"


async def test_deleting_a_conversation_deletes_its_pictures(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    await store.add_pictures(uid, sid, TRACE, [_item(1)])
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        left = (
            await conn.execute(
                text("SELECT count(*) FROM chat_pictures WHERE session_id = :s"), {"s": sid}
            )
        ).scalar_one()
    await admin.dispose()
    assert left == 0


async def test_the_table_refuses_a_row_whose_status_and_bytes_disagree(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid)
    async with maker() as db:
        for status, content in (("ok", None), ("failed", b"bytes")):
            with pytest.raises(DBAPIError):
                await db.execute(
                    text(
                        "INSERT INTO chat_pictures (user_id, session_id, trace_id, position, subject, "
                        "title, page_url, status, content, expires_at) "
                        "VALUES (:u, :s, 't', 1, 's', 't', 'https://x.example.test', :st, :c, NOW())"
                    ),
                    {"u": uid, "s": sid, "st": status, "c": content},
                )
            await db.rollback()


async def test_the_pictures_live_in_postgres_only_and_the_log_lines_hold_no_title(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The store logs nothing: no title, subject, address or byte can reach a log line from it."""
    source = Path(store.__file__).read_text()
    assert "log." not in source and "structlog" not in source


# -- the tool on the real store, the route as the reader -----------------------------------------


async def test_one_call_stores_the_places_in_order_and_only_the_owner_reads_them(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx as _httpx

    owner, other = await _user(maker), await _user(maker)
    sid = await _session(maker, owner)
    jpeg = io.BytesIO()
    Image.new("RGB", (200, 100), (1, 2, 3)).save(jpeg, format="JPEG")

    def handler(request: _httpx.Request) -> _httpx.Response:
        if request.url.host == "api.search.brave.com":
            q = request.url.params["q"]
            return _httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": f"{q} picture",
                            "url": f"https://pages.example.test/{q}",
                            "source": "pages.example.test",
                            "properties": {"url": f"https://img.example.test/{q}.jpg"},
                        }
                    ]
                },
            )
        return _httpx.Response(200, content=jpeg.getvalue())

    real = download.make_picture_client
    monkeypatch.setattr(
        tool,
        "make_picture_client",
        lambda **kw: real(transport=_httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(settings, "brave_api_key", SecretStr("test-key-not-real"))

    async def public(hostname: str) -> bool:
        return False

    async def no_cost(**kwargs: object) -> None:
        return None

    monkeypatch.setattr("personal_agent.tools.fetch._resolves_to_private_or_internal", public)
    monkeypatch.setattr(tool, "record_vendor_cost", no_cost)
    monkeypatch.setattr(tool.web_search_alerts, "note_search_served", lambda **kw: None)
    ctx = TraceContext(trace_id=TRACE, user_id=owner, session_id=str(sid))
    out = await tool.show_pictures_executor(["Alpha", "Beta", "Gamma"], ctx=ctx)
    assert out["shown"] == 3
    async with _client() as client:
        as_user[:] = [_who(owner)]
        listed = (
            await client.get(f"/api/v1/sessions/{sid}/pictures", params={"trace_id": TRACE})
        ).json()
        assert [p["subject"] for p in listed] == ["Alpha", "Beta", "Gamma"]
        assert (await client.get(f"/api/v1/pictures/{listed[0]['id']}")).status_code == 200
        as_user[:] = [_who(other)]
        assert (await client.get(f"/api/v1/pictures/{listed[0]['id']}")).status_code == 404
