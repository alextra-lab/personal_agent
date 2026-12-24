# ruff: noqa: D101, D102, D103
"""The owner's list of old coding jobs and the delete of a job's repo (ADR-0159 D8.3, FRE-1976).

The routes run on the real service app with a fixed identity. The pool and GitHub are fakes: no
call reaches GitHub or a database.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from personal_agent.dev_agent.job_card import CardContext
from personal_agent.dev_agent.repo_delete import DeleteOutcome, DeleteResult, OwnerJobRepo
from personal_agent.service import app as app_module
from personal_agent.service.auth import RequestUser, get_request_user

_USER = RequestUser(user_id=uuid4(), email="owner@example.invalid")
_JOB = UUID("00000000-0000-4000-8000-0000000000aa")
_REPO = "page-click-counter-1234abcd"
_AT = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)
_CONTEXT = CardContext(cap_usd=None, repo_base_url="https://github.com/example-org")


@pytest.fixture(autouse=True)
def _identity() -> Iterator[None]:
    app_module.app.dependency_overrides[get_request_user] = lambda: _USER
    yield
    app_module.app.dependency_overrides.pop(get_request_user, None)


@pytest.fixture
def running() -> Iterator[SimpleNamespace]:
    """A supervisor that runs: a pool and a repo host, both fakes."""
    wiring = SimpleNamespace(pool=MagicMock(name="pool"), host=MagicMock(name="host"))
    with (
        patch("personal_agent.dev_agent.gateway.running_pool", return_value=wiring.pool),
        patch("personal_agent.dev_agent.gateway.running_repo_host", return_value=wiring.host),
        patch("personal_agent.service.dev_jobs_router.card_context", return_value=_CONTEXT),
    ):
        yield wiring


def _client() -> TestClient:
    return TestClient(app_module.app, raise_server_exceptions=False)


def _item(*, deleted: bool = False, can_delete: bool = True) -> OwnerJobRepo:
    return OwnerJobRepo(
        job_id=_JOB,
        kind="page",
        mode="build",
        state="succeeded",
        repo=_REPO,
        created_at=_AT,
        ended_at=_AT,
        repo_deleted_at=_AT if deleted else None,
        spend_usd="0.420000",
        can_delete=can_delete,
    )


class TestTheList:
    def test_it_lists_only_the_callers_jobs_with_a_repo_link(
        self, running: SimpleNamespace
    ) -> None:
        listed = AsyncMock(return_value=[_item()])
        with patch("personal_agent.service.dev_jobs_router.list_owner_repos", listed):
            response = _client().get("/api/v1/dev-jobs")

        assert response.status_code == 200
        (item,) = response.json()["items"]
        assert item["job_id"] == str(_JOB)
        assert item["repo"] == _REPO
        assert item["repo_url"] == f"https://github.com/example-org/{_REPO}"
        assert item["repo_deleted_at"] is None
        assert item["can_delete"] is True
        assert item["state"] == "succeeded" and item["kind"] == "page"
        assert listed.call_args.kwargs["user_id"] == _USER.user_id

    def test_a_deleted_repo_has_no_link(self, running: SimpleNamespace) -> None:
        with patch(
            "personal_agent.service.dev_jobs_router.list_owner_repos",
            AsyncMock(return_value=[_item(deleted=True, can_delete=False)]),
        ):
            response = _client().get("/api/v1/dev-jobs")

        (item,) = response.json()["items"]
        assert item["repo_url"] is None
        assert item["repo_deleted_at"] == _AT.isoformat().replace("+00:00", "Z") or item[
            "repo_deleted_at"
        ].startswith("2026-12-24T09:30")
        assert item["can_delete"] is False

    def test_it_answers_503_when_no_supervisor_runs(self) -> None:
        with patch("personal_agent.dev_agent.gateway.running_pool", return_value=None):
            response = _client().get("/api/v1/dev-jobs")
        assert response.status_code == 503


class TestTheDelete:
    def _delete(self, outcome: DeleteOutcome, **kwargs: Any) -> tuple[Any, AsyncMock]:
        deleted = AsyncMock(return_value=outcome)
        with patch("personal_agent.service.dev_jobs_router.delete_job_repo", deleted):
            if kwargs:
                response = _client().request("DELETE", f"/api/v1/dev-jobs/{_JOB}/repo", **kwargs)
            else:
                response = _client().delete(f"/api/v1/dev-jobs/{_JOB}/repo")
        return response, deleted

    def test_it_deletes_for_the_caller_and_names_the_repo_and_the_date(
        self, running: SimpleNamespace
    ) -> None:
        response, deleted = self._delete(DeleteOutcome("deleted", repo=_REPO, deleted_at=_AT))

        assert response.status_code == 200
        body = response.json()
        assert body["result"] == "deleted" and body["repo"] == _REPO
        assert body["repo_deleted_at"].startswith("2026-12-24T09:30")
        kwargs = deleted.call_args.kwargs
        assert kwargs["job_id"] == _JOB and kwargs["user_id"] == _USER.user_id
        assert deleted.call_args.args == (running.pool, running.host)

    def test_a_repo_that_github_no_longer_has_says_so(self, running: SimpleNamespace) -> None:
        response, _ = self._delete(DeleteOutcome("already_gone", repo=_REPO, deleted_at=_AT))

        assert response.status_code == 200
        body = response.json()
        assert body["result"] == "already_gone"
        assert "no longer" in body["message"]
        assert _REPO in body["message"]

    @pytest.mark.parametrize(
        ("result", "status"),
        [
            ("not_found", 404),
            ("already_deleted", 409),
            ("job_active", 409),
            ("org_policy", 502),
            ("not_private", 502),
            ("github_failed", 502),
            ("program_failed", 502),
        ],
    )
    def test_a_refusal_has_a_status_and_a_reason_text(
        self, running: SimpleNamespace, result: str, status: int
    ) -> None:
        outcome = DeleteOutcome(
            cast(DeleteResult, result),
            repo=_REPO,
            detail="GitHub repo deletion failed with HTTP 403",
        )

        response, _ = self._delete(outcome)

        assert response.status_code == status
        detail = response.json()["detail"]
        assert isinstance(detail, str) and detail
        if result in ("org_policy", "github_failed"):
            assert "HTTP 403" in detail

    def test_a_body_that_names_a_repo_is_ignored_and_never_reaches_the_delete(
        self, running: SimpleNamespace
    ) -> None:
        """AC-4: the client sends no repo name that the server trusts."""
        response, deleted = self._delete(
            DeleteOutcome("deleted", repo=_REPO, deleted_at=_AT),
            json={"repo": "page-other-owner-deadbeef"},
        )

        assert response.status_code == 200
        # FRE-1975: the object store is the server's own, never the client's.
        assert set(deleted.call_args.kwargs) == {"job_id", "user_id", "now", "programs"}
        assert "page-other-owner-deadbeef" not in str(deleted.call_args)

    def test_a_job_id_that_is_not_a_uuid_is_422(self, running: SimpleNamespace) -> None:
        response = _client().delete("/api/v1/dev-jobs/not-a-uuid/repo")
        assert response.status_code == 422

    def test_it_answers_503_when_no_supervisor_runs(self) -> None:
        deleted = AsyncMock()
        with (
            patch("personal_agent.dev_agent.gateway.running_pool", return_value=None),
            patch("personal_agent.service.dev_jobs_router.delete_job_repo", deleted),
        ):
            response = _client().delete(f"/api/v1/dev-jobs/{_JOB}/repo")
        assert response.status_code == 503
        deleted.assert_not_called()

    def test_it_answers_503_when_github_is_not_set_up(self) -> None:
        deleted = AsyncMock()
        with (
            patch("personal_agent.dev_agent.gateway.running_pool", return_value=MagicMock()),
            patch("personal_agent.dev_agent.gateway.running_repo_host", return_value=None),
            patch("personal_agent.service.dev_jobs_router.delete_job_repo", deleted),
        ):
            response = _client().delete(f"/api/v1/dev-jobs/{_JOB}/repo")
        assert response.status_code == 503
        deleted.assert_not_called()


def test_the_routes_need_an_identity() -> None:
    """Seeded negative: with no override and no identity header, nothing is served."""
    app_module.app.dependency_overrides.pop(get_request_user, None)
    with patch("personal_agent.dev_agent.gateway.running_pool", return_value=MagicMock()):
        response = _client().get("/api/v1/dev-jobs")
    assert response.status_code in (401, 403, 503)
