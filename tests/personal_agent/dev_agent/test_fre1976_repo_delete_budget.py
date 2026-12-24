# ruff: noqa: D101, D102, D103, D107
"""The owner deletes the repo of an old job (ADR-0159 D8.3, FRE-1976).

The file name holds ``budget`` so that the CI filter of the integration job (``dev_agent and
budget``) runs it, as for ``test_owner_stop_budget.py``. The tests need the test database (:5433,
FRE-375) with migration 0053. GitHub is a fake that records each call: no call reaches GitHub.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timezone
from typing import Literal
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent.github_app import RepoDeleteRefused
from personal_agent.dev_agent.jobs import JobStore
from personal_agent.dev_agent.repo_delete import delete_job_repo, list_owner_repos
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.exceptions import DevAgentRepoError, DevJobRefusedError

from .conftest import MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_NOW = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)


class FakeGitHub:
    """Records each deletion. ``answer`` is what GitHub says, ``error`` makes it refuse."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answer: Literal["deleted", "already_gone"] = "deleted"
        self.error: Exception | None = None

    async def delete_repo(self, name: str) -> Literal["deleted", "already_gone"]:
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        return self.answer


@pytest_asyncio.fixture
async def pool(admin_pool: asyncpg.Pool) -> asyncpg.Pool:
    has_column = await admin_pool.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'dev_jobs' AND column_name = 'repo_deleted_at'"
    )
    if not has_column:
        pytest.skip("migration 0053 is not applied to the test stack")
    return admin_pool


def _repo() -> str:
    return f"page-click-counter-{uuid4().hex[:8]}"


async def _ended(
    make_job: MakeJob,
    pool: asyncpg.Pool,
    *,
    user: UUID,
    repo: str | None,
    state: str = "succeeded",
    spend: str = "0.42",
    result_artifact_id: UUID | None = None,
    **overrides: object,
) -> UUID:
    """Create one job and move it to an end state with ``repo``. One job slot: one at a time."""
    job = await make_job(user_id=user, **overrides)
    await pool.execute(
        "UPDATE dev_jobs SET state = $2, repo = $3, result_commit = 'c1', spend_usd = $4, "
        "result_artifact_id = $5, ended_at = clock_timestamp() WHERE id = $1",
        job.id,
        state,
        repo,
        spend,
        result_artifact_id,
    )
    return job.id


async def _row(pool: asyncpg.Pool, job_id: UUID) -> asyncpg.Record:
    row = await pool.fetchrow("SELECT * FROM dev_jobs WHERE id = $1", job_id)
    assert row is not None
    return row


async def _delete(pool: asyncpg.Pool, host: FakeGitHub, job_id: UUID, user: UUID):  # type: ignore[no-untyped-def]
    return await delete_job_repo(pool, host, job_id=job_id, user_id=user, now=_NOW)


class TestTheList:
    async def test_it_holds_every_job_of_the_owner_that_has_a_repo_and_no_one_elses(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        """AC-1."""
        owner, stranger = uuid4(), uuid4()
        repo_a, repo_b = _repo(), _repo()
        a = await _ended(make_job, pool, user=owner, repo=repo_a)
        failed_early = await _ended(make_job, pool, user=owner, repo=None, state="failed")
        b = await _ended(make_job, pool, user=owner, repo=repo_b, state="failed_check")
        theirs = await _ended(make_job, pool, user=stranger, repo=_repo())

        items = await list_owner_repos(pool, user_id=owner)

        ids = {item.job_id for item in items}
        assert ids == {a, b}
        assert failed_early not in ids and theirs not in ids
        by_id = {item.job_id: item for item in items}
        assert by_id[a].repo == repo_a
        assert by_id[b].state == "failed_check"
        assert by_id[a].kind == "page" and by_id[a].mode == "build"
        assert by_id[a].spend_usd == "0.420000"
        assert [item.job_id for item in items] == [b, a]  # newest first

    async def test_a_job_that_ended_can_be_deleted_and_a_deleted_one_cannot(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner = uuid4()
        live = await _ended(make_job, pool, user=owner, repo=_repo())
        gone = await _ended(make_job, pool, user=owner, repo=_repo())
        await pool.execute("UPDATE dev_jobs SET repo_deleted_at = $2 WHERE id = $1", gone, _NOW)

        by_id = {i.job_id: i for i in await list_owner_repos(pool, user_id=owner)}

        assert by_id[live].can_delete is True and by_id[live].repo_deleted_at is None
        assert by_id[gone].can_delete is False and by_id[gone].repo_deleted_at == _NOW

    async def test_a_repo_with_an_active_job_cannot_be_deleted(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner, repo = uuid4(), _repo()
        done = await _ended(make_job, pool, user=owner, repo=repo)
        await make_job(user_id=owner, mode="fix", source_artifact_id=uuid4(), planned_repo=repo)

        (item,) = await list_owner_repos(pool, user_id=owner)

        assert item.job_id == done
        assert item.can_delete is False


class TestTheDelete:
    async def test_it_deletes_the_repo_that_the_row_names_and_marks_every_row_of_it(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        """A fix job keeps the repo of the job that built the page, so both rows get the date."""
        owner, repo = uuid4(), _repo()
        build = await _ended(make_job, pool, user=owner, repo=repo)
        fix = await _ended(
            make_job, pool, user=owner, repo=repo, mode="fix", source_artifact_id=uuid4()
        )
        other = await _ended(make_job, pool, user=owner, repo=_repo())
        github = FakeGitHub()

        outcome = await _delete(pool, github, build, owner)

        assert outcome.result == "deleted"
        assert outcome.repo == repo and outcome.deleted_at == _NOW
        assert github.calls == [repo]
        assert (await _row(pool, build))["repo_deleted_at"] == _NOW
        assert (await _row(pool, fix))["repo_deleted_at"] == _NOW
        assert (await _row(pool, other))["repo_deleted_at"] is None

    async def test_the_job_row_its_cost_and_its_history_stay(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        """AC-6."""
        owner = uuid4()
        job = await _ended(make_job, pool, user=owner, repo=_repo(), spend="1.234567")
        before = dict(await _row(pool, job))

        await _delete(pool, FakeGitHub(), job, owner)

        after = dict(await _row(pool, job))
        assert after.pop("repo_deleted_at") == _NOW
        assert before.pop("repo_deleted_at") is None
        assert after == before  # state, repo, spend, result commit, task, times: all kept

    async def test_a_second_delete_asks_github_nothing(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner = uuid4()
        job = await _ended(make_job, pool, user=owner, repo=_repo())
        github = FakeGitHub()
        await _delete(pool, github, job, owner)

        outcome = await _delete(pool, github, job, owner)

        assert outcome.result == "already_deleted"
        assert len(github.calls) == 1

    async def test_a_repo_of_an_active_job_is_not_deleted(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        """AC-3: also for the queued fix job that only the card named."""
        owner, repo = uuid4(), _repo()
        done = await _ended(make_job, pool, user=owner, repo=repo)
        await make_job(user_id=owner, mode="fix", source_artifact_id=uuid4(), planned_repo=repo)
        github = FakeGitHub()

        outcome = await _delete(pool, github, done, owner)

        assert outcome.result == "job_active"
        assert github.calls == []
        assert (await _row(pool, done))["repo_deleted_at"] is None

    async def test_the_active_job_itself_is_not_deleted(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner, repo = uuid4(), _repo()
        job = await make_job(user_id=owner)
        await pool.execute(
            "UPDATE dev_jobs SET state = 'running', repo = $2 WHERE id = $1", job.id, repo
        )
        github = FakeGitHub()

        outcome = await _delete(pool, github, job.id, owner)

        assert outcome.result == "job_active"
        assert github.calls == []

    async def test_a_job_of_another_owner_is_refused_and_github_is_not_called(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        """AC-4: the only input is the job id, and the repo comes from a row of this owner."""
        owner, stranger = uuid4(), uuid4()
        theirs = await _ended(make_job, pool, user=stranger, repo=_repo())
        github = FakeGitHub()

        outcome = await _delete(pool, github, theirs, owner)

        assert outcome.result == "not_found"
        assert github.calls == []
        assert (await _row(pool, theirs))["repo_deleted_at"] is None

    async def test_a_job_with_no_repo_and_an_unknown_job_are_refused(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner = uuid4()
        no_repo = await _ended(make_job, pool, user=owner, repo=None, state="failed")
        github = FakeGitHub()

        assert (await _delete(pool, github, no_repo, owner)).result == "not_found"
        assert (await _delete(pool, github, uuid4(), owner)).result == "not_found"
        assert github.calls == []

    async def test_the_function_takes_no_repo_name(self) -> None:
        """AC-4: a caller cannot name a repo, so no caller can name one that no row holds."""
        parameters = inspect.signature(delete_job_repo).parameters
        assert not [name for name in parameters if "repo" in name]
        assert set(parameters) == {"pool", "host", "job_id", "user_id", "now", "programs"}

    async def test_a_name_in_the_row_that_breaks_the_convention_is_never_sent(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner = uuid4()
        job = await _ended(make_job, pool, user=owner, repo="../orgs/x")

        class Strict(FakeGitHub):
            async def delete_repo(self, name: str) -> Literal["deleted", "already_gone"]:
                self.calls.append(name)
                raise ValueError(name)

        outcome = await _delete(pool, Strict(), job, owner)

        assert outcome.result == "not_found"
        assert (await _row(pool, job))["repo_deleted_at"] is None

    @pytest.mark.parametrize(
        ("error", "result"),
        [
            (
                RepoDeleteRefused("org_policy", "GitHub repo deletion failed with HTTP 403"),
                "org_policy",
            ),
            (RepoDeleteRefused("not_private", "repo x is not private"), "not_private"),
            (
                RepoDeleteRefused("conflict", "GitHub repo deletion failed with HTTP 409"),
                "github_failed",
            ),
            (DevAgentRepoError("GitHub repo read failed with HTTP 500"), "github_failed"),
        ],
    )
    async def test_when_github_refuses_the_rows_stay_unchanged_and_the_reason_is_given(
        self, make_job: MakeJob, pool: asyncpg.Pool, error: Exception, result: str
    ) -> None:
        """AC-5."""
        owner, repo = uuid4(), _repo()
        a = await _ended(make_job, pool, user=owner, repo=repo)
        b = await _ended(make_job, pool, user=owner, repo=repo)
        before = [dict(await _row(pool, j)) for j in (a, b)]
        github = FakeGitHub()
        github.error = error

        outcome = await _delete(pool, github, a, owner)

        assert outcome.result == result
        assert outcome.deleted_at is None
        assert outcome.detail == str(error)
        assert [dict(await _row(pool, j)) for j in (a, b)] == before

    async def test_a_repo_that_github_no_longer_has_is_marked_and_the_result_says_so(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        owner = uuid4()
        job = await _ended(make_job, pool, user=owner, repo=_repo())
        github = FakeGitHub()
        github.answer = "already_gone"

        outcome = await _delete(pool, github, job, owner)

        assert outcome.result == "already_gone"
        assert (await _row(pool, job))["repo_deleted_at"] == _NOW


class TestAFixOfADeletedRepo:
    """The page stays published after its repo is deleted, so only the repo can refuse the fix."""

    async def _built_page(
        self, make_job: MakeJob, pool: asyncpg.Pool, user: UUID, artifact: UUID
    ) -> UUID:
        return await _ended(make_job, pool, user=user, repo=_repo(), result_artifact_id=artifact)

    async def test_the_store_reports_a_deleted_repo_of_the_page_that_a_job_built(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        user, artifact = uuid4(), uuid4()
        build = await self._built_page(make_job, pool, user, artifact)
        store = JobStore(pool)
        assert await store.fix_source_repo_deleted(artifact, user) is False

        await _delete(pool, FakeGitHub(), build, user)

        assert await store.fix_source_repo_deleted(artifact, user) is True
        assert await store.fix_source_repo_deleted(artifact, uuid4()) is False
        assert await store.fix_source_repo_deleted(uuid4(), user) is False

    async def test_the_pipeline_refuses_the_fix_and_does_not_import_the_page_into_a_new_repo(
        self, make_job: MakeJob, pool: asyncpg.Pool
    ) -> None:
        user, artifact = uuid4(), uuid4()
        build = await self._built_page(make_job, pool, user, artifact)
        await _delete(pool, FakeGitHub(), build, user)
        fix = await make_job(user_id=user, mode="fix", source_artifact_id=artifact)
        host = MagicMock()
        pipeline = GitHubRepoPipeline(pool=pool, launcher=MagicMock(), host=host, pages=None)

        with pytest.raises(DevJobRefusedError) as refused:
            await pipeline._resolve_source(fix)

        assert refused.value.reason == "source_repo_deleted"
        assert host.method_calls == []
