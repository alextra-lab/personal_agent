# ruff: noqa: D101, D102, D103
"""The job table takes the kinds ``rust`` and ``go`` (migration 0052; FRE-1963, ADR-0159 Amendment 2).

Runs on the test stack as the gateway's role, like the other job-store tests. The test stack needs
migration 0052: a stack that has not got it skips these tests with the reason. CI builds its
database from ``init.sql``, which holds the same CHECKs.
"""

from __future__ import annotations

from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent.jobs import DevJob

from .conftest import TEST_APPROVAL_PREFIX, MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_INSERT = """
    INSERT INTO dev_jobs (id, user_id, session_id, trace_id, approval_request_id, mode, kind,
                          task_text, source_artifact_id, model_id, state, created_at)
    VALUES ($1, $2, $3, $4, $5, $6, $7, 't', $8, 'm', 'failed', clock_timestamp())
"""


@pytest_asyncio.fixture
async def pool(admin_pool: asyncpg.Pool) -> asyncpg.Pool:
    definition = await admin_pool.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'dev_jobs'::regclass AND conname = 'dev_jobs_kind_check'"
    )
    if definition is None or "rust" not in definition:
        pytest.skip("migration 0052 is not applied to the test stack")
    return admin_pool


async def _insert(pool: asyncpg.Pool, kind: str, mode: str) -> None:
    await pool.execute(
        _INSERT,
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        f"{TEST_APPROVAL_PREFIX}{uuid4()}",
        mode,
        kind,
        uuid4() if mode == "fix" else None,
    )


class TestTheTableTakesTheNewKinds:
    @pytest.mark.parametrize("kind", ["page", "python", "rust", "go"])
    async def test_a_build_of_every_kind_is_taken(self, pool: asyncpg.Pool, kind: str) -> None:
        await _insert(pool, kind, "build")

    async def test_a_fix_of_a_page_is_taken(self, pool: asyncpg.Pool) -> None:
        await _insert(pool, "page", "fix")

    @pytest.mark.parametrize("kind", ["python", "rust", "go"])
    async def test_a_fix_of_any_other_kind_is_refused(self, pool: asyncpg.Pool, kind: str) -> None:
        with pytest.raises(asyncpg.CheckViolationError) as refused:
            await _insert(pool, kind, "fix")
        assert refused.value.constraint_name == "dev_jobs_python_is_build"

    @pytest.mark.parametrize("kind", ["java", "", "Rust"])
    async def test_an_unknown_kind_is_refused(self, pool: asyncpg.Pool, kind: str) -> None:
        with pytest.raises(asyncpg.CheckViolationError) as refused:
            await _insert(pool, kind, "build")
        assert refused.value.constraint_name == "dev_jobs_kind_check"

    @pytest.mark.parametrize("kind", ["rust", "go"])
    async def test_the_store_reads_the_kind_back(
        self, pool: asyncpg.Pool, make_job: MakeJob, kind: str
    ) -> None:
        job: DevJob = await make_job(kind=kind)
        assert job.kind == kind
        assert await pool.fetchval("SELECT kind FROM dev_jobs WHERE id = $1", job.id) == kind
