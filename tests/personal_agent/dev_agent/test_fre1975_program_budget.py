# ruff: noqa: D101, D102, D103, D107
"""The program of a Rust job in the real database (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).

The file name holds ``budget`` so that the CI filter of the integration job (``dev_agent and
budget``) runs it. The tests need the test database (:5433, FRE-375) with migration 0054. The object
store and GitHub are fakes that record each call.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio
from fastapi import HTTPException

from personal_agent.dev_agent.job_card import CardContext, JobCardStore
from personal_agent.dev_agent.jobs import JobState, JobStore
from personal_agent.dev_agent.program_file import program_r2_key
from personal_agent.dev_agent.repo_delete import delete_job_repo
from personal_agent.exceptions import LeaseLostError
from personal_agent.service import dev_jobs_router
from personal_agent.service.auth import RequestUser
from personal_agent.service.database import AsyncSessionLocal, engine
from personal_agent.storage.artifact_store import ArtifactStoreError

from .conftest import MakeJob
from .test_fre1976_repo_delete_budget import FakeGitHub

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_NOW = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)
_LEASE = 30.0
ELF = b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 200
SHA = hashlib.sha256(ELF).hexdigest()
CONTEXT = CardContext(cap_usd=None, repo_base_url="https://github.com/example-org")


@pytest_asyncio.fixture
async def pool(admin_pool: asyncpg.Pool) -> asyncpg.Pool:
    if await admin_pool.fetchval("SELECT to_regclass('public.dev_job_programs')") is None:
        pytest.skip("migration 0054 is not applied to the test stack")
    return admin_pool


@pytest_asyncio.fixture(autouse=True)
async def _fresh_engine_connections():  # type: ignore[no-untyped-def]
    yield
    await engine.dispose()


class Objects:
    """The object store: bytes by key, and a failure to order."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.fail_delete = False

    async def put(self, *, r2_key: str, content: bytes, **_: Any) -> None:
        self.objects[r2_key] = content

    async def get(self, r2_key: str, **_: Any) -> bytes:
        if r2_key not in self.objects:
            raise ArtifactStoreError("missing")
        return self.objects[r2_key]

    async def delete(self, r2_key: str, **_: Any) -> None:
        if self.fail_delete:
            raise ArtifactStoreError("R2 delete failed")
        self.deleted.append(r2_key)
        self.objects.pop(r2_key, None)


async def _program(
    pool: asyncpg.Pool, objects: Objects, job_id: UUID, user: UUID, *, content: bytes = ELF
) -> str:
    """Store one program row and its object, as the pipeline does."""
    key = program_r2_key(user, job_id, "linux-x86_64")
    objects.objects[key] = content
    await pool.execute(
        "INSERT INTO dev_job_programs (job_id, system, file_name, size_bytes, sha256, libc_floor)"
        " VALUES ($1, 'linux-x86_64', 'prog-linux-x86_64', $2, $3, '2.34')",
        job_id,
        len(content),
        hashlib.sha256(content).hexdigest(),
    )
    return key


async def _ended(
    make_job: MakeJob,
    pool: asyncpg.Pool,
    *,
    user: UUID,
    repo: str,
    state: str = "succeeded",
    kind: str = "rust",
) -> UUID:
    job = await make_job(user_id=user, kind=kind)
    await pool.execute(
        "UPDATE dev_jobs SET state = $2, repo = $3, result_commit = 'c1', ended_at = clock_timestamp()"
        " WHERE id = $1",
        job.id,
        state,
        repo,
    )
    return job.id


class TestTheRow:
    async def test_the_row_is_written_under_the_lease_and_replaced_by_a_second_call(
        self, pool: asyncpg.Pool, make_job: MakeJob, store: JobStore
    ) -> None:
        job = await make_job(kind="rust")
        taken = await store.claim_new("sup-a", _LEASE)
        assert taken is not None
        _, lease = taken

        async def write(conn: asyncpg.Connection, sha: str) -> None:
            await JobStore.record_program(
                conn,
                lease,
                system="linux-x86_64",
                file_name="prog-linux-x86_64",
                size_bytes=10,
                sha256=sha,
                libc_floor="2.34",
            )

        await store.fenced(lease, "p1", lambda c: write(c, "a" * 64), lease_seconds=_LEASE)
        await store.fenced(lease, "p2", lambda c: write(c, "b" * 64), lease_seconds=_LEASE)
        rows = await pool.fetch("SELECT * FROM dev_job_programs WHERE job_id = $1", job.id)
        assert len(rows) == 1 and rows[0]["sha256"] == "b" * 64 and rows[0]["libc_floor"] == "2.34"

    async def test_a_lost_lease_writes_no_row(
        self, pool: asyncpg.Pool, make_job: MakeJob, store: JobStore
    ) -> None:
        job = await make_job(kind="rust")
        taken = await store.claim_new("sup-a", _LEASE)
        assert taken is not None
        _, lease = taken
        await store.fenced(
            lease,
            "end",
            lambda c: store.finish(c, lease, JobState.FAILED, "t"),
            lease_seconds=_LEASE,
        )
        async with pool.acquire() as conn:
            with pytest.raises(LeaseLostError):
                await JobStore.record_program(
                    conn,
                    lease,
                    system="linux-x86_64",
                    file_name="p",
                    size_bytes=1,
                    sha256="a" * 64,
                    libc_floor=None,
                )
        assert (
            await pool.fetchval("SELECT count(*) FROM dev_job_programs WHERE job_id = $1", job.id)
            == 0
        )

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("sha256", "XYZ"),
            ("sha256", "A" * 64),
            ("file_name", "../etc/passwd"),
            ("file_name", ".hidden"),
            ("system", "Linux/x86"),
            ("size_bytes", 0),
            ("libc_floor", "two"),
        ],
    )
    async def test_the_table_refuses_a_row_that_the_gateway_would_never_write(
        self, pool: asyncpg.Pool, make_job: MakeJob, column: str, value: object
    ) -> None:
        job = await make_job(kind="rust")
        values: dict[str, object] = {
            "system": "linux-x86_64",
            "file_name": "prog-linux-x86_64",
            "size_bytes": 5,
            "sha256": "a" * 64,
            "libc_floor": "2.34",
        }
        values[column] = value
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "INSERT INTO dev_job_programs (job_id, system, file_name, size_bytes, sha256, libc_floor)"
                " VALUES ($1, $2, $3, $4, $5, $6)",
                job.id,
                *values.values(),
            )

    async def test_the_rows_go_with_the_job_row(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job(kind="rust")
        await _program(pool, Objects(), job.id, job.user_id)
        await pool.execute(
            "UPDATE dev_jobs SET state = 'failed', ended_at = now() WHERE id = $1", job.id
        )
        await pool.execute("DELETE FROM dev_jobs WHERE id = $1", job.id)
        assert (
            await pool.fetchval("SELECT count(*) FROM dev_job_programs WHERE job_id = $1", job.id)
            == 0
        )


class TestTheCardOnTheRealQuery:
    async def _card(self, session_id: UUID) -> dict[str, object]:
        async with AsyncSessionLocal() as db:
            card = await JobCardStore(db, CONTEXT).latest(session_id)
        assert card is not None
        return card

    async def test_a_job_that_succeeded_shows_one_entry_for_its_program(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user = uuid4()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-aaaa1111")
        await _program(pool, Objects(), job_id, user)
        session = await pool.fetchval("SELECT session_id FROM dev_jobs WHERE id = $1", job_id)

        card = await self._card(session)

        assert card["programs"] == [
            {
                "system": "linux-x86_64",
                "file_name": "prog-linux-x86_64",
                "size_bytes": len(ELF),
                "sha256": SHA,
                "libc_floor": "2.34",
            }
        ]

    @pytest.mark.parametrize("state", ["failed", "failed_check", "stopped_by_owner", "cancelled"])
    async def test_a_job_that_did_not_succeed_shows_none_even_with_a_row(
        self, pool: asyncpg.Pool, make_job: MakeJob, state: str
    ) -> None:
        user = uuid4()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb2222", state=state)
        await _program(pool, Objects(), job_id, user)
        session = await pool.fetchval("SELECT session_id FROM dev_jobs WHERE id = $1", job_id)
        assert (await self._card(session))["programs"] == []

    async def test_an_old_job_with_no_row_shows_none_and_the_card_builds(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job_id = await _ended(make_job, pool, user=uuid4(), repo="lib-old-cccc3333")
        session = await pool.fetchval("SELECT session_id FROM dev_jobs WHERE id = $1", job_id)
        card = await self._card(session)
        assert card["programs"] == [] and card["state"] == "succeeded"

    async def test_two_systems_give_two_entries_and_one_card(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user = uuid4()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-dddd4444")
        await _program(pool, Objects(), job_id, user)
        await pool.execute(
            "INSERT INTO dev_job_programs (job_id, system, file_name, size_bytes, sha256)"
            " VALUES ($1, 'macos-arm64', 'prog-macos-arm64', 9, $2)",
            job_id,
            "c" * 64,
        )
        session = await pool.fetchval("SELECT session_id FROM dev_jobs WHERE id = $1", job_id)
        programs: Any = (await self._card(session))["programs"]
        assert [p["system"] for p in programs] == ["linux-x86_64", "macos-arm64"]


class TestTheDownload:
    def _user(self, user: UUID) -> RequestUser:
        return RequestUser(user_id=user, email="owner@example.invalid")

    async def _get(
        self,
        pool: asyncpg.Pool,
        objects: Objects | None,
        job_id: UUID,
        user: UUID,
        system: str = "linux-x86_64",
    ) -> Any:
        from unittest.mock import patch

        with (
            patch.object(dev_jobs_router, "_pool", return_value=pool),
            patch.object(dev_jobs_router, "get_artifact_store", return_value=objects),
        ):
            return await dev_jobs_router.download_dev_job_program(job_id, system, self._user(user))

    async def test_the_owner_gets_the_bytes_as_an_attachment_that_a_browser_never_runs(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, objects = uuid4(), Objects()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-eeee5555")
        await _program(pool, objects, job_id, user)

        response = await self._get(pool, objects, job_id, user)

        assert response.body == ELF
        assert hashlib.sha256(response.body).hexdigest() == SHA
        assert response.media_type == "application/octet-stream"
        assert response.headers["content-disposition"] == 'attachment; filename="prog-linux-x86_64"'
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["x-content-sha256"] == SHA

    async def test_another_user_gets_404_and_the_object_store_is_never_read(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        owner, other, objects = uuid4(), uuid4(), Objects()
        job_id = await _ended(make_job, pool, user=owner, repo="lib-prog-ffff6666")
        await _program(pool, objects, job_id, owner)
        # The other user's key would hold a file too: it must not be reached through the owner's job.
        objects.objects[program_r2_key(other, job_id, "linux-x86_64")] = b"other"
        with pytest.raises(HTTPException) as refused:
            await self._get(pool, objects, job_id, other)
        assert refused.value.status_code == 404

    @pytest.mark.parametrize("state", ["failed", "failed_check", "stopped_by_owner", "running"])
    async def test_a_job_that_did_not_succeed_gives_404(
        self, pool: asyncpg.Pool, make_job: MakeJob, state: str
    ) -> None:
        user, objects = uuid4(), Objects()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-aaab7777", state=state)
        await _program(pool, objects, job_id, user)
        with pytest.raises(HTTPException) as refused:
            await self._get(pool, objects, job_id, user)
        assert refused.value.status_code == 404

    async def test_a_deleted_repo_gives_404(self, pool: asyncpg.Pool, make_job: MakeJob) -> None:
        user, objects = uuid4(), Objects()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-aaac8888")
        await _program(pool, objects, job_id, user)
        await pool.execute("UPDATE dev_jobs SET repo_deleted_at = now() WHERE id = $1", job_id)
        with pytest.raises(HTTPException) as refused:
            await self._get(pool, objects, job_id, user)
        assert refused.value.status_code == 404

    async def test_an_old_job_with_no_row_and_an_unknown_system_give_404(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user = uuid4()
        job_id = await _ended(make_job, pool, user=user, repo="lib-old-aaad9999")
        for system in ("linux-x86_64", "macos-arm64", "../etc"):
            with pytest.raises(HTTPException) as refused:
                await self._get(pool, Objects(), job_id, user, system)
            assert refused.value.status_code == 404

    async def test_a_stored_file_that_changed_is_not_served(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, objects = uuid4(), Objects()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-aaae0000")
        key = await _program(pool, objects, job_id, user)
        objects.objects[key] = ELF + b"tampered"
        with pytest.raises(HTTPException) as refused:
            await self._get(pool, objects, job_id, user)
        assert refused.value.status_code == 502

    async def test_no_object_store_gives_503_and_a_lost_object_gives_502(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user = uuid4()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-aaaf1111")
        await _program(pool, Objects(), job_id, user)
        with pytest.raises(HTTPException) as no_store:
            await self._get(pool, None, job_id, user)
        assert no_store.value.status_code == 503
        with pytest.raises(HTTPException) as lost:
            await self._get(pool, Objects(), job_id, user)
        assert lost.value.status_code == 502


class TestTheDelete:
    async def _delete(
        self,
        pool: asyncpg.Pool,
        host: FakeGitHub,
        job_id: UUID,
        user: UUID,
        objects: Objects | None,
    ) -> Any:
        return await delete_job_repo(
            pool, host, job_id=job_id, user_id=user, now=_NOW, programs=objects
        )

    async def _rows(self, pool: asyncpg.Pool, job_id: UUID) -> int:
        return int(
            await pool.fetchval("SELECT count(*) FROM dev_job_programs WHERE job_id = $1", job_id)
        )

    async def test_the_program_goes_with_the_repo_and_the_mark_comes_after(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, objects, host = uuid4(), Objects(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb0001")
        key = await _program(pool, objects, job_id, user)

        outcome = await self._delete(pool, host, job_id, user, objects)

        assert outcome.result == "deleted"
        assert objects.deleted == [key] and key not in objects.objects
        assert await self._rows(pool, job_id) == 0
        marked = await pool.fetchval("SELECT repo_deleted_at FROM dev_jobs WHERE id = $1", job_id)
        assert marked == _NOW

    async def test_a_failed_object_delete_marks_nothing_and_leaves_the_row(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        """The rows never say "deleted" while the download is left."""
        user, objects, host = uuid4(), Objects(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb0002")
        key = await _program(pool, objects, job_id, user)
        objects.fail_delete = True

        outcome = await self._delete(pool, host, job_id, user, objects)

        assert outcome.result == "program_failed"
        assert key in objects.objects and await self._rows(pool, job_id) == 1
        assert (
            await pool.fetchval("SELECT repo_deleted_at FROM dev_jobs WHERE id = $1", job_id)
            is None
        )

    async def test_the_next_tap_finishes_after_github_has_already_deleted_the_repo(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, objects, host = uuid4(), Objects(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb0003")
        key = await _program(pool, objects, job_id, user)
        objects.fail_delete = True
        await self._delete(pool, host, job_id, user, objects)

        objects.fail_delete = False
        host.answer = "already_gone"
        outcome = await self._delete(pool, host, job_id, user, objects)

        assert outcome.result == "already_gone"
        assert key not in objects.objects and await self._rows(pool, job_id) == 0
        assert (
            await pool.fetchval("SELECT repo_deleted_at FROM dev_jobs WHERE id = $1", job_id)
            == _NOW
        )

    async def test_a_program_with_no_object_store_blocks_the_mark(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, host = uuid4(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb0004")
        await _program(pool, Objects(), job_id, user)
        outcome = await self._delete(pool, host, job_id, user, None)
        assert outcome.result == "program_failed"
        assert await self._rows(pool, job_id) == 1

    async def test_a_repo_with_no_program_needs_no_object_store(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, host = uuid4(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="page-x-bbbb0005", kind="page")
        outcome = await self._delete(pool, host, job_id, user, None)
        assert outcome.result == "deleted"

    async def test_another_owners_program_is_never_touched(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        mine, theirs, objects, host = uuid4(), uuid4(), Objects(), FakeGitHub()
        my_job = await _ended(make_job, pool, user=mine, repo="lib-prog-bbbb0006")
        await _program(pool, objects, my_job, mine)
        their_job = await make_job(user_id=theirs, kind="rust")
        # The same repo name in another owner's row must not reach that owner's program.
        await pool.execute(
            "UPDATE dev_jobs SET state='succeeded', repo='lib-prog-bbbb0006', ended_at=now() WHERE id=$1",
            their_job.id,
        )
        their_key = await _program(pool, objects, their_job.id, theirs)

        await self._delete(pool, host, my_job, mine, objects)

        assert their_key in objects.objects and await self._rows(pool, their_job.id) == 1

    async def test_the_job_row_its_cost_and_its_history_stay(
        self, pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        user, objects, host = uuid4(), Objects(), FakeGitHub()
        job_id = await _ended(make_job, pool, user=user, repo="lib-prog-bbbb0007")
        await pool.execute("UPDATE dev_jobs SET spend_usd = 0.42 WHERE id = $1", job_id)
        await _program(pool, objects, job_id, user)
        await self._delete(pool, host, job_id, user, objects)
        row = await pool.fetchrow("SELECT state, spend_usd FROM dev_jobs WHERE id = $1", job_id)
        assert (
            row is not None and row["state"] == "succeeded" and str(row["spend_usd"]) == "0.420000"
        )
