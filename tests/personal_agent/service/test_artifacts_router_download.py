"""GET /api/v1/artifacts/{id}/download — a zip is served as a download (FRE-1872, ADR-0089 B4).

A minimal FastAPI app with the database and identity dependencies overridden and the artifact
store faked (FRE-375): no Postgres, no R2.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.service import artifacts_router as router_module
from personal_agent.service.artifacts_router import router
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.service.database import get_db_session

_OWNER = uuid4()
_ZIP_BYTES = b"PK\x03\x04 not really a zip, the route does not open it"


class _StubSession:
    def __init__(self, found: SimpleNamespace | None) -> None:
        self._found = found
        self.params: dict[str, Any] = {}

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        self.params = dict(params or {})
        return SimpleNamespace(one_or_none=lambda: self._found)


class _FakeStore:
    async def get(self, r2_key: str, *, trace_id: str | None = None) -> bytes:
        return _ZIP_BYTES


def _row(content_type: str = "application/zip") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(), slug="iban-validator", content_type=content_type, r2_key="artifact/x/y.zip"
    )


def _client(
    monkeypatch: pytest.MonkeyPatch,
    row: SimpleNamespace | None,
    *,
    store: Any = "fake",
) -> tuple[TestClient, _StubSession]:
    app = FastAPI()
    app.include_router(router)
    session = _StubSession(row)

    async def _db() -> Any:
        yield session

    app.dependency_overrides[get_db_session] = _db
    app.dependency_overrides[get_request_user] = lambda: RequestUser(
        user_id=_OWNER, email="owner@example.com"
    )
    monkeypatch.setattr(
        router_module, "get_artifact_store", lambda: _FakeStore() if store == "fake" else store
    )
    return TestClient(app), session


def test_a_zip_is_served_as_an_attachment_and_never_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The response carries attachment, nosniff and the zip type, and the stored bytes."""
    client, session = _client(monkeypatch, _row())

    resp = client.get(f"/api/v1/artifacts/{uuid4()}/download")

    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == 'attachment; filename="iban-validator.zip"'
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.content == _ZIP_BYTES
    assert session.params["user_id"] == _OWNER  # only the owner's artifact


@pytest.mark.parametrize(
    "content_type", ["text/html; charset=utf-8", "image/svg+xml", "application/json"]
)
def test_the_route_does_not_serve_a_page_or_any_other_type(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    """Only a download-only type passes, so the route cannot serve a page."""
    client, _ = _client(monkeypatch, _row(content_type))

    resp = client.get(f"/api/v1/artifacts/{uuid4()}/download")

    assert resp.status_code == 400
    assert resp.content != _ZIP_BYTES


def test_another_users_artifact_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """The query binds the caller, so a row of another user is not found."""
    client, _ = _client(monkeypatch, None)

    assert client.get(f"/api/v1/artifacts/{uuid4()}/download").status_code == 404


def test_no_store_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with no artifact substrate cannot serve the bytes."""
    client, _ = _client(monkeypatch, _row(), store=None)

    assert client.get(f"/api/v1/artifacts/{uuid4()}/download").status_code == 503


def test_the_summary_of_a_zip_has_no_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PWA reads this summary: a zip has no public URL, a page keeps its own."""
    monkeypatch.setattr(router_module.settings, "artifacts_public_base_url", "https://a.test")
    base = {
        "id": uuid4(),
        "slug": "x",
        "title": None,
        "summary": None,
        "tags": [],
        "type": "artifact",
    }

    zipped = router_module._row_to_summary(
        SimpleNamespace(
            **base,
            content_type="application/zip",
            size_bytes=1,
            created_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        )
    )
    page = router_module._row_to_summary(
        SimpleNamespace(
            **base,
            content_type="text/html; charset=utf-8",
            size_bytes=1,
            created_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        )
    )

    assert zipped.public_url is None
    assert page.public_url == f"https://a.test/{base['id']}"
