"""FRE-1999 AC-5 -- the artifact list and the metadata fetch name the models that built a page.

Both endpoints read the new ``built_by`` column. A row that has no model (an old page) gives an
empty list, so the app shows nothing for it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.service import artifacts_router as router_module
from personal_agent.service.artifacts_router import router
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.service.database import get_db_session

_OWNER = uuid4()


def _row(built_by: list[str] | None, artifact_id: UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=artifact_id or uuid4(),
        type="artifact",
        slug="trip",
        title="Trip",
        summary="A page",
        content_type="text/html; charset=utf-8",
        size_bytes=10,
        tags=[],
        created_at=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
        built_by=built_by,
    )


class _Session:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.queries: list[str] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        self.queries.append(str(statement))
        return SimpleNamespace(all=lambda: self._rows, one_or_none=lambda: self._rows[0])


def _client(
    monkeypatch: pytest.MonkeyPatch, rows: list[SimpleNamespace]
) -> tuple[TestClient, _Session]:
    app = FastAPI()
    app.include_router(router)
    session = _Session(rows)

    async def _db() -> Any:
        yield session

    app.dependency_overrides[get_db_session] = _db
    app.dependency_overrides[get_request_user] = lambda: RequestUser(
        user_id=_OWNER, email="owner@example.com"
    )
    monkeypatch.setattr(router_module.settings, "artifacts_public_base_url", "https://a.test")
    return TestClient(app), session


def test_the_list_gives_the_models_in_order_and_an_empty_list_for_an_old_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list keeps the order of the models. An old row gives an empty list."""
    client, session = _client(monkeypatch, [_row(["m1", "m2"]), _row([]), _row(None)])

    items = client.get("/api/v1/artifacts").json()["items"]

    assert [i["built_by"] for i in items] == [["m1", "m2"], [], []]
    assert "built_by" in session.queries[0]


def test_the_metadata_fetch_gives_the_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fetch of one page names its models too."""
    art = uuid4()
    client, session = _client(monkeypatch, [_row(["m1"], art)])

    body = client.get(f"/api/v1/artifacts/{art}").json()

    assert body["built_by"] == ["m1"]
    assert "built_by" in session.queries[0]
