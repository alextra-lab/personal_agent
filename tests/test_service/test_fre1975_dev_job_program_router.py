# ruff: noqa: D101, D102, D103
"""The download route of a job's program (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).

No database and no object store are needed: the pool and the store are fakes. The real tables are in
``tests/personal_agent/dev_agent/test_fre1975_program_budget.py``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from personal_agent.dev_agent.program_file import program_r2_key
from personal_agent.service import app as app_module
from personal_agent.service.auth import PROBE_ALLOWED_ROUTES, RequestUser, get_request_user
from personal_agent.storage.artifact_store import ArtifactStoreError

_USER = RequestUser(user_id=uuid4(), email="owner@example.invalid")
_JOB = UUID("00000000-0000-4000-8000-0000000000bb")
_BODY = b"\x7fELF" + b"\x00" * 100
_SHA = hashlib.sha256(_BODY).hexdigest()
_URL = f"/api/v1/dev-jobs/{_JOB}/programs/linux-x86_64"


@pytest.fixture(autouse=True)
def _identity() -> Iterator[None]:
    app_module.app.dependency_overrides[get_request_user] = lambda: _USER
    yield
    app_module.app.dependency_overrides.pop(get_request_user, None)


@pytest.fixture
def wiring() -> Iterator[SimpleNamespace]:
    row = {"file_name": "prog-linux-x86_64", "size_bytes": len(_BODY), "sha256": _SHA}
    pool = MagicMock(name="pool")
    pool.fetchrow = AsyncMock(return_value=row)
    store = MagicMock(name="store")
    store.get = AsyncMock(return_value=_BODY)
    holder = SimpleNamespace(pool=pool, store=store, row=row)
    with (
        patch("personal_agent.dev_agent.gateway.running_pool", return_value=pool),
        patch("personal_agent.service.dev_jobs_router.get_artifact_store", return_value=store),
    ):
        yield holder


def _client() -> TestClient:
    return TestClient(app_module.app, raise_server_exceptions=False)


class TestTheDownload:
    def test_it_serves_the_bytes_as_an_attachment_that_a_browser_never_runs(
        self, wiring: SimpleNamespace
    ) -> None:
        response = _client().get(_URL)

        assert response.status_code == 200
        assert response.content == _BODY
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"] == 'attachment; filename="prog-linux-x86_64"'
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["x-content-sha256"] == _SHA

    def test_the_row_is_read_for_the_caller_and_the_key_is_built_from_the_caller(
        self, wiring: SimpleNamespace
    ) -> None:
        _client().get(_URL)
        args = wiring.pool.fetchrow.call_args.args
        assert args[1:] == (_JOB, "linux-x86_64", _USER.user_id)
        sql = args[0]
        assert "j.user_id = $3" in sql and "j.state = 'succeeded'" in sql
        assert "repo_deleted_at IS NULL" in sql
        wiring.store.get.assert_awaited_once_with(
            program_r2_key(_USER.user_id, _JOB, "linux-x86_64")
        )

    def test_it_has_no_public_link_or_share_link_route(self) -> None:
        paths = app_module.app.openapi()["paths"]
        program_paths = {p: set(ops) for p, ops in paths.items() if "programs" in p}
        assert program_paths == {"/api/v1/dev-jobs/{job_id}/programs/{system}": {"get"}}

    def test_a_probe_identity_cannot_reach_it(self) -> None:
        assert not any("programs" in path for _, path in PROBE_ALLOWED_ROUTES)

    def test_no_row_for_the_caller_gives_404_and_the_store_is_not_read(
        self, wiring: SimpleNamespace
    ) -> None:
        wiring.pool.fetchrow.return_value = None
        response = _client().get(_URL)
        assert response.status_code == 404
        wiring.store.get.assert_not_called()

    @pytest.mark.parametrize("system", ["macos-arm64", "Linux", "linux-x86-64", "%2e%2e"])
    def test_a_system_that_the_gateway_does_not_know_gives_404_before_any_read(
        self, wiring: SimpleNamespace, system: str
    ) -> None:
        response = _client().get(f"/api/v1/dev-jobs/{_JOB}/programs/{system}")
        assert response.status_code == 404
        wiring.pool.fetchrow.assert_not_called()
        wiring.store.get.assert_not_called()

    def test_a_file_name_in_the_row_that_is_not_plain_is_never_put_in_a_header(
        self, wiring: SimpleNamespace
    ) -> None:
        wiring.pool.fetchrow.return_value = {**wiring.row, "file_name": 'a"; filename="b'}
        response = _client().get(_URL)
        assert response.status_code == 404
        wiring.store.get.assert_not_called()

    def test_a_stored_file_that_does_not_match_its_hash_is_not_served(
        self, wiring: SimpleNamespace
    ) -> None:
        wiring.store.get.return_value = _BODY + b"x"
        response = _client().get(_URL)
        assert response.status_code == 502
        assert b"ELF" not in response.content

    def test_a_lost_object_gives_502(self, wiring: SimpleNamespace) -> None:
        wiring.store.get.side_effect = ArtifactStoreError("gone")
        assert _client().get(_URL).status_code == 502

    def test_no_object_store_gives_503(self, wiring: SimpleNamespace) -> None:
        with patch("personal_agent.service.dev_jobs_router.get_artifact_store", return_value=None):
            assert _client().get(_URL).status_code == 503

    def test_no_supervisor_gives_503(self) -> None:
        with patch("personal_agent.dev_agent.gateway.running_pool", return_value=None):
            assert _client().get(_URL).status_code == 503

    def test_a_job_id_that_is_not_a_uuid_is_422(self, wiring: SimpleNamespace) -> None:
        assert _client().get("/api/v1/dev-jobs/nope/programs/linux-x86_64").status_code == 422


def test_the_delete_route_hands_the_object_store_to_the_delete(wiring: SimpleNamespace) -> None:
    from personal_agent.dev_agent.repo_delete import DeleteOutcome

    deleted: Any = AsyncMock(return_value=DeleteOutcome("program_failed", repo="r", detail=None))
    with (
        patch("personal_agent.dev_agent.gateway.running_repo_host", return_value=MagicMock()),
        patch("personal_agent.service.dev_jobs_router.delete_job_repo", deleted),
    ):
        response = _client().delete(f"/api/v1/dev-jobs/{_JOB}/repo")
    assert response.status_code == 502
    assert "program file could not be deleted" in response.json()["detail"]
    assert deleted.call_args.kwargs["programs"] is wiring.store
