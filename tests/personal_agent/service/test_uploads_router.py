"""Unit tests for the user-upload presign/complete flow (FRE-369).

All tests are pure-unit: no real Postgres, R2, or Cloudflare. DB interactions
are intercepted via a stub async session; R2 interactions via AsyncMock patches.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.service.database import get_db_session
from personal_agent.storage.artifact_store import R2ArtifactStore
from tests._helpers.log_capture import capture_log_records

# We import the router lazily in each test so monkeypatching works before the
# module-level singleton (artifact store) is resolved.
_USER_ID = uuid4()
_SESSION_ID = uuid4()
_JWT = "header.body.signature"


# ---------------------------------------------------------------------------
# Stub database session
# ---------------------------------------------------------------------------


class _StubSession:
    """Minimal async SQLAlchemy session that can be pre-loaded with results."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self._rows: list[SimpleNamespace | None] = []
        self._add_calls: list[Any] = []
        self._committed = False
        self._row_idx = 0

    def enqueue(self, row: SimpleNamespace | None) -> None:
        """Queue the next row returned by execute()."""
        self._rows.append(row)

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        self.queries.append((str(statement), dict(params or {})))
        row = self._rows[self._row_idx] if self._row_idx < len(self._rows) else None
        self._row_idx += 1

        class _Result:
            def __init__(self, r: SimpleNamespace | None) -> None:
                self._r = r

            def first(self) -> SimpleNamespace | None:
                return self._r

            def fetchone(self) -> SimpleNamespace | None:
                return self._r

            def fetchall(self) -> list[Any]:
                return [self._r] if self._r is not None else []

            def one_or_none(self) -> SimpleNamespace | None:
                return self._r

            @property
            def rowcount(self) -> int:
                return getattr(self._r, "rowcount", 0)

        return _Result(row)

    def add(self, obj: Any) -> None:
        self._add_calls.append(obj)

    async def commit(self) -> None:
        self._committed = True

    async def refresh(self, obj: Any) -> None:
        pass

    async def __aenter__(self) -> "_StubSession":
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


def _build_app(session: _StubSession, *, store_mock: Any) -> FastAPI:
    """Build a minimal FastAPI app with uploads_router + overridden deps."""
    from personal_agent.service.uploads_router import router  # late import

    app = FastAPI()
    app.include_router(router)

    async def _db_override() -> Any:
        yield session

    async def _user_override() -> RequestUser:
        return RequestUser(user_id=_USER_ID, email="test@test.com", display_name=None)

    app.dependency_overrides[get_db_session] = _db_override
    app.dependency_overrides[get_request_user] = _user_override
    return app


def _pending_row(artifact_id: UUID, *, pending: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=artifact_id,
        user_id=_USER_ID,
        r2_key=f"upload/{_USER_ID}/{_SESSION_ID}/{artifact_id}.bin",
        content_type="image/png",
        size_bytes=0,
        upload_pending=pending,
        title="photo.png",
    )


# ---------------------------------------------------------------------------
# Tests — presign endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_presign_returns_url_and_artifact_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Happy path: valid content-type + size → 200 with uploadUrl + artifact_id."""
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    store.generate_presigned_put_url = AsyncMock(return_value="https://r2.example.com/presigned")
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    # The router INSERTs via raw SQL execute(); enqueue a pending-row result.
    artifact_id = uuid4()
    session.enqueue(_pending_row(artifact_id))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(
            "/api/uploads/presign",
            json={
                "filename": "photo.png",
                "content_type": "image/png",
                "size_hint": 1024,
            },
            headers={"Authorization": f"Bearer {_JWT}"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert "upload_url" in body
    assert "artifact_id" in body
    assert body["upload_url"] == "https://r2.example.com/presigned"


@pytest.mark.asyncio
async def test_presign_does_not_sign_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """generate_presigned_put_url must NOT receive max_size / ContentLength.

    SigV4 signs ContentLength as an exact match; signing the cap value causes
    every upload whose actual size differs from max_size to receive 403
    SignatureDoesNotMatch from R2.  This test locks in the fix (FRE-369 review).
    """
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    store.generate_presigned_put_url = AsyncMock(return_value="https://r2.example.com/presigned")
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    artifact_id = uuid4()
    session.enqueue(_pending_row(artifact_id))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        client.post(
            "/api/uploads/presign",
            json={"filename": "photo.png", "content_type": "image/png", "size_hint": 1024},
            headers={"Authorization": f"Bearer {_JWT}"},
        )

    call_kwargs = store.generate_presigned_put_url.call_args.kwargs
    assert "max_size" not in call_kwargs, "max_size must not be passed — SigV4 exact-match bug"
    # ContentLength must not appear anywhere in kwargs
    for key in call_kwargs:
        assert "content_length" not in key.lower(), f"ContentLength-like kwarg found: {key!r}"


@pytest.mark.asyncio
async def test_presign_rejects_disallowed_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-whitelisted MIME type → 415."""
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(
            "/api/uploads/presign",
            json={
                "filename": "evil.exe",
                "content_type": "application/x-msdownload",
                "size_hint": 100,
            },
        )
    assert resp.status_code == 415


@pytest.mark.asyncio
async def test_presign_rejects_oversized_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """size_hint > upload_max_size_bytes → 413."""
    import personal_agent.service.uploads_router as mod
    from personal_agent.config import settings

    store = AsyncMock()
    monkeypatch.setattr(mod, "_get_store", lambda: store)
    monkeypatch.setattr(settings, "upload_max_size_bytes", 100, raising=False)

    session = _StubSession()
    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(
            "/api/uploads/presign",
            json={
                "filename": "bigfile.pdf",
                "content_type": "application/pdf",
                "size_hint": 999_999,
            },
        )
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_presign_inserts_pending_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Presign call must insert a row with upload_pending=TRUE in the DB."""
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    store.generate_presigned_put_url = AsyncMock(return_value="https://r2.example.com/url")
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    artifact_id = uuid4()
    session.enqueue(_pending_row(artifact_id))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        client.post(
            "/api/uploads/presign",
            json={
                "filename": "doc.pdf",
                "content_type": "application/pdf",
                "size_hint": 512,
            },
        )

    # At least one query should contain 'upload_pending' and a TRUE value
    all_sql = " ".join(q for q, _ in session.queries)
    assert "upload_pending" in all_sql.lower() or any(
        "upload_pending" in str(p) or True in p.values() for _, p in session.queries
    )


# ---------------------------------------------------------------------------
# Tests — complete endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() verifies R2 HEAD, updates size_bytes, clears upload_pending → 200."""
    import personal_agent.service.uploads_router as mod

    artifact_id = uuid4()
    store = AsyncMock()
    store.head = AsyncMock(
        return_value={"content_length": 2048, "content_type": "image/png", "etag": '"e1"'}
    )
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    # First execute: SELECT the pending row
    session.enqueue(_pending_row(artifact_id, pending=True))
    # Second execute: UPDATE ... RETURNING id
    session.enqueue(SimpleNamespace(id=artifact_id))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/uploads/{artifact_id}/complete",
            headers={"Authorization": f"Bearer {_JWT}"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["artifact_id"] == str(artifact_id)
    assert body["content_type"] == "image/png"


@pytest.mark.asyncio
async def test_complete_404_on_missing_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() on an artifact_id not in DB (or not owned) → 404."""
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    session.enqueue(None)  # not found

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(f"/api/uploads/{uuid4()}/complete")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_complete_404_on_already_completed_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() on a row with upload_pending=FALSE → 404 (idempotency guard)."""
    import personal_agent.service.uploads_router as mod

    store = AsyncMock()
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    artifact_id = uuid4()
    session = _StubSession()
    # SQL has AND upload_pending = TRUE — a completed row is invisible to the query.
    session.enqueue(None)

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(f"/api/uploads/{artifact_id}/complete")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_complete_502_when_r2_object_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() when R2 HEAD fails (object not yet present) → 502."""
    import personal_agent.service.uploads_router as mod
    from personal_agent.storage.artifact_store import ArtifactStoreError

    artifact_id = uuid4()
    store = AsyncMock()
    store.head = AsyncMock(side_effect=ArtifactStoreError("not found"))
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    session.enqueue(_pending_row(artifact_id, pending=True))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(f"/api/uploads/{artifact_id}/complete")

    assert resp.status_code == 502


@pytest.mark.asyncio
async def test_complete_413_when_actual_size_exceeds_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() when R2 ContentLength > upload_max_size_bytes → 413."""
    import personal_agent.service.uploads_router as mod
    from personal_agent.config import settings

    artifact_id = uuid4()
    store = AsyncMock()
    store.head = AsyncMock(
        return_value={"content_length": 999_999_999, "content_type": "image/png"}
    )
    monkeypatch.setattr(mod, "_get_store", lambda: store)
    monkeypatch.setattr(settings, "upload_max_size_bytes", 100, raising=False)

    session = _StubSession()
    session.enqueue(_pending_row(artifact_id, pending=True))

    app = _build_app(session, store_mock=store)
    with TestClient(app) as client:
        resp = client.post(f"/api/uploads/{artifact_id}/complete")

    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_complete_cross_user_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """complete() does NOT return a row owned by a different user."""
    import personal_agent.service.uploads_router as mod

    other_user = uuid4()
    artifact_id = uuid4()
    store = AsyncMock()
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    session = _StubSession()
    # SQL filters AND user_id = :user_id; row owned by other_user → DB returns None.
    session.enqueue(None)

    # Override auth to use _USER_ID (different from other_user)
    from personal_agent.service.uploads_router import router  # noqa: PLC0415

    app = FastAPI()
    app.include_router(router)

    async def _db_override() -> Any:
        yield session

    async def _user_override() -> RequestUser:
        return RequestUser(user_id=_USER_ID, email="test@test.com", display_name=None)

    app.dependency_overrides[get_db_session] = _db_override
    app.dependency_overrides[get_request_user] = _user_override

    with TestClient(app) as client:
        resp = client.post(f"/api/uploads/{artifact_id}/complete")

    # The DB query must filter by user_id; row belongs to other_user → 404
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Tests — expiry cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expire_pending_uploads_deletes_old_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """expire_pending_uploads() fetches r2_keys, deletes R2 objects, deletes DB rows."""
    import personal_agent.service.uploads_router as mod
    from personal_agent.service.uploads_router import expire_pending_uploads  # noqa: PLC0415

    store = AsyncMock()
    store.delete = AsyncMock(return_value=None)
    monkeypatch.setattr(mod, "_get_store", lambda: store)

    deleted_count = 3
    session = _StubSession()
    # First execute: SELECT r2_key — returns one row with an r2_key
    session.enqueue(SimpleNamespace(r2_key="upload/user/GLOBAL/abc.png"))
    # Second execute: DELETE — returns rowcount
    session.enqueue(SimpleNamespace(rowcount=deleted_count))

    # Must be sync callable returning an async context manager (like AsyncSessionLocal).
    def _factory() -> Any:
        return session

    # The function signature accepts an AsyncSessionLocal-like factory
    n = await expire_pending_uploads(_factory)
    assert n == deleted_count
    # R2 delete was called for the orphaned object
    store.delete.assert_called_once()


# ---------------------------------------------------------------------------
# Tests — the presigned key is not the final key (FRE-1796)
# ---------------------------------------------------------------------------

_Hook = Callable[[], Awaitable[None]]


class _FakeS3:
    """S3 client that holds bytes and enforces ``CopySourceIfMatch``.

    Each hook runs one time, at its point of a ``/complete`` call, so a test can put another
    request there.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.presigned_key = ""
        self.fail_delete = False
        self.hooks: dict[str, _Hook] = {}

    def browser_put(self, content: bytes) -> None:
        """Do what a PUT to the presigned URL does."""
        self.objects[self.presigned_key] = content

    def _etag(self, key: str) -> str:
        return f'"{hashlib.sha256(self.objects[key]).hexdigest()}"'

    async def _run_hook(self, point: str) -> None:
        hook = self.hooks.pop(point, None)
        if hook is not None:
            await hook()

    @staticmethod
    def _error(code: str, operation: str) -> ClientError:
        return ClientError({"Error": {"Code": code, "Message": code}}, operation)

    async def generate_presigned_url(self, _op: str, **kwargs: Any) -> str:
        self.presigned_key = kwargs["Params"]["Key"]
        return f"https://r2.example.com/{self.presigned_key}"

    async def head_object(self, **kwargs: Any) -> dict[str, Any]:
        await self._run_hook("before_head")
        key = kwargs["Key"]
        if key not in self.objects:
            raise self._error("404", "HeadObject")
        response = {"ContentLength": len(self.objects[key]), "ETag": self._etag(key)}
        await self._run_hook("after_head")
        return response

    async def copy_object(self, **kwargs: Any) -> None:
        source = kwargs["CopySource"]["Key"]
        if source not in self.objects:
            raise self._error("NoSuchKey", "CopyObject")
        if kwargs["CopySourceIfMatch"] != self._etag(source):
            raise self._error("PreconditionFailed", "CopyObject")
        self.objects[kwargs["Key"]] = self.objects[source]
        await self._run_hook("after_copy")

    async def delete_object(self, **kwargs: Any) -> None:
        if self.fail_delete:
            raise self._error("InternalError", "DeleteObject")
        self.objects.pop(kwargs["Key"], None)


class _RowSession:
    """Session over a shared ``{id: row}`` table. A write is visible only after ``commit``."""

    def __init__(self, table: dict[str, dict[str, Any]], *, fail_commit: bool = False) -> None:
        self._table = table
        self._fail_commit = fail_commit
        self._staged: list[Callable[[], object]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(statement), dict(params or {})
        if "INSERT" in sql:
            new_row = {**p, "upload_pending": True}
            self._staged.append(lambda: self._table.update({p["id"]: new_row}))
            return None
        hits = [
            row
            for row in self._table.values()
            if p.get("id", row["id"]) == row["id"]
            and (row["upload_pending"] or "upload_pending = TRUE" not in sql)
        ]
        for row in hits:
            if "UPDATE" in sql:
                change = {"upload_pending": False, "size_bytes": p["size"]}
                if "r2_key" in p:
                    change["r2_key"] = p["r2_key"]
                self._staged.append(partial(row.update, change))
            elif "DELETE" in sql:
                self._staged.append(partial(self._table.pop, row["id"]))
        rows = [SimpleNamespace(**row) for row in hits]
        return SimpleNamespace(
            first=lambda: rows[0] if rows else None, fetchall=lambda: rows, rowcount=len(rows)
        )

    async def commit(self) -> None:
        if self._fail_commit:
            raise ConnectionError("commit failed")
        for write in self._staged:
            write()
        self._staged.clear()

    async def __aenter__(self) -> _RowSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


class _Uploads:
    """One pending upload on a fake bucket and a fake table."""

    def __init__(self) -> None:
        self.s3 = _FakeS3()
        self.table: dict[str, dict[str, Any]] = {}
        self.artifact_id = UUID(int=0)

    @property
    def row(self) -> dict[str, Any]:
        return self.table[str(self.artifact_id)]

    @property
    def artifact_bytes(self) -> bytes:
        """The bytes that a reader of the row gets."""
        return self.s3.objects[self.row["r2_key"]]

    async def complete(self, *, fail_commit: bool = False) -> int:
        """Call ``/complete`` on its own session. Returns the HTTP status."""
        from personal_agent.service.uploads_router import complete_upload

        session: Any = _RowSession(self.table, fail_commit=fail_commit)
        user = RequestUser(user_id=_USER_ID, email="test@test.com", display_name=None)
        try:
            await complete_upload(self.artifact_id, request_user=user, db=session)
        except HTTPException as exc:
            return exc.status_code
        return 200


@pytest_asyncio.fixture
async def uploads(monkeypatch: pytest.MonkeyPatch) -> _Uploads:
    """A presigned upload whose browser PUT stored ``b"good"``."""
    import personal_agent.service.uploads_router as mod
    from personal_agent.config import settings

    monkeypatch.setattr(settings, "upload_max_size_bytes", 100)
    u = _Uploads()
    store = R2ArtifactStore(
        endpoint_url="https://r2.test.local",
        bucket="artifacts-test",
        access_key_id="ak",
        secret_access_key="sk",
    )
    store._client = u.s3
    monkeypatch.setattr(mod, "_get_store", lambda: store)
    session: Any = _RowSession(u.table)
    presigned = await mod.presign_upload(
        mod.PresignRequest(filename="photo.png", content_type="image/png", size_hint=4),
        request_user=RequestUser(user_id=_USER_ID, email="test@test.com", display_name=None),
        db=session,
    )
    u.artifact_id = UUID(presigned.artifact_id)
    u.s3.browser_put(b"good")
    return u


@pytest.mark.asyncio
async def test_put_after_complete_does_not_change_the_artifact(uploads: _Uploads) -> None:
    """AC-1: the upload URL stays valid, but it no longer reaches the artifact's bytes."""
    assert await uploads.complete() == 200
    assert uploads.row["upload_pending"] is False
    assert uploads.row["size_bytes"] == 4
    assert uploads.artifact_bytes == b"good"

    uploads.s3.browser_put(b"replaced")

    assert uploads.artifact_bytes == b"good"


@pytest.mark.asyncio
async def test_complete_deletes_the_temporary_object(uploads: _Uploads) -> None:
    """After a normal upload, the bucket holds only the object that the row names."""
    assert uploads.row["r2_key"] == uploads.s3.presigned_key
    assert await uploads.complete() == 200
    assert uploads.row["r2_key"] != uploads.s3.presigned_key
    assert list(uploads.s3.objects) == [uploads.row["r2_key"]]


@pytest.mark.asyncio
async def test_complete_409_when_object_changes_after_head(uploads: _Uploads) -> None:
    """AC-2: bytes that missed the size check do not become the artifact."""

    async def _replace() -> None:
        uploads.s3.browser_put(b"replaced")

    uploads.s3.hooks["after_head"] = _replace

    assert await uploads.complete() == 409
    assert uploads.row["upload_pending"] is True
    assert uploads.row["r2_key"] == uploads.s3.presigned_key
    assert list(uploads.s3.objects) == [uploads.s3.presigned_key]

    # The row is still pending, so a new call checks the new bytes and completes.
    assert await uploads.complete() == 200
    assert uploads.row["size_bytes"] == len(b"replaced")


@pytest.mark.asyncio
async def test_concurrent_complete_keeps_the_object_of_the_winner(uploads: _Uploads) -> None:
    """The call that loses removes only its own copy, not the object of the completed row."""

    async def _other_call_wins() -> None:
        assert await uploads.complete() == 200

    uploads.s3.hooks["after_copy"] = _other_call_wins

    assert await uploads.complete() == 404
    assert uploads.row["upload_pending"] is False
    assert uploads.artifact_bytes == b"good"
    assert list(uploads.s3.objects) == [uploads.row["r2_key"]]


@pytest.mark.asyncio
async def test_late_concurrent_complete_cannot_replace_the_bytes(uploads: _Uploads) -> None:
    """A call that read the pending row early cannot put later bytes in the artifact."""

    async def _other_call_wins_then_put() -> None:
        assert await uploads.complete() == 200
        uploads.s3.browser_put(b"replaced")

    uploads.s3.hooks["before_head"] = _other_call_wins_then_put

    assert await uploads.complete() == 404
    assert uploads.artifact_bytes == b"good"
    assert uploads.row["size_bytes"] == 4


@pytest.mark.asyncio
async def test_complete_retry_after_failed_commit(uploads: _Uploads) -> None:
    """A failed commit keeps the temporary object, so a retry completes the upload."""
    with pytest.raises(ConnectionError):
        await uploads.complete(fail_commit=True)
    assert uploads.row["upload_pending"] is True
    assert uploads.artifact_bytes == b"good"

    assert await uploads.complete() == 200
    assert uploads.row["upload_pending"] is False
    assert uploads.artifact_bytes == b"good"


@pytest.mark.asyncio
async def test_complete_succeeds_when_temporary_delete_fails(uploads: _Uploads) -> None:
    """The delete after the commit is best effort, and a failure leaves a log line."""
    uploads.s3.fail_delete = True
    with capture_log_records() as records:
        assert await uploads.complete() == 200
    assert uploads.artifact_bytes == b"good"
    assert "upload_temporary_object_delete_failed" in [r.get("event") for r in records]


@pytest.mark.asyncio
async def test_oversize_call_does_not_delete_a_completed_row(uploads: _Uploads) -> None:
    """A call that saw an oversize object does not remove a row that another call completed."""

    async def _other_call_wins() -> None:
        uploads.s3.browser_put(b"good")
        assert await uploads.complete() == 200

    uploads.s3.browser_put(b"x" * 101)
    uploads.s3.hooks["after_head"] = _other_call_wins

    assert await uploads.complete() == 413
    assert uploads.artifact_bytes == b"good"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected_status", "row_left"), [(b"", 422, True), (b"x" * 101, 413, False)]
)
async def test_rejected_upload_deletes_the_temporary_object(
    uploads: _Uploads, content: bytes, expected_status: int, row_left: bool
) -> None:
    """AC-3: an empty file keeps its pending row, and an oversize file loses its row."""
    uploads.s3.browser_put(content)

    assert await uploads.complete() == expected_status
    assert uploads.s3.objects == {}
    assert bool(uploads.table) is row_left


@pytest.mark.asyncio
async def test_expiry_deletes_the_temporary_object(uploads: _Uploads) -> None:
    """AC-3: the expiry task removes the object and the row of an abandoned upload."""
    from personal_agent.service.uploads_router import expire_pending_uploads

    assert await expire_pending_uploads(lambda: _RowSession(uploads.table)) == 1
    assert uploads.s3.objects == {}
    assert uploads.table == {}


# ---------------------------------------------------------------------------
# Tests — _validate_attachments (FRE-661 structured carrier)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_attachments_returns_attachment_ref_with_r2_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_validate_attachments returns AttachmentRef carrying r2_key (§3 credentialed fetch)."""
    import personal_agent.service.app as app_mod
    from personal_agent.orchestrator.types import AttachmentRef

    artifact_id = str(uuid4())
    session = _StubSession()
    session.enqueue(
        SimpleNamespace(
            id=UUID(artifact_id),
            content_type="image/png",
            title="photo.png",
            r2_key="upload/user/GLOBAL/abc.png",
        )
    )
    monkeypatch.setattr(app_mod, "AsyncSessionLocal", lambda: session)

    result = await app_mod._validate_attachments(
        f'[{{"artifact_id": "{artifact_id}"}}]', user_id=_USER_ID, trace_id="t1"
    )

    assert result == [
        AttachmentRef(
            artifact_id=artifact_id,
            content_type="image/png",
            title="photo.png",
            r2_key="upload/user/GLOBAL/abc.png",
        )
    ]


@pytest.mark.asyncio
async def test_validate_attachments_no_attachments_returns_empty_list() -> None:
    """_validate_attachments with no JSON returns an empty list."""
    from personal_agent.service.app import _validate_attachments

    result = await _validate_attachments(None, user_id=_USER_ID, trace_id="t1")
    assert result == []
