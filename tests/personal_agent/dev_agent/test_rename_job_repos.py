# ruff: noqa: D101, D102, D107
"""The one-time rename of the first job repos (FRE-1828, decision 3, AC-5).

GitHub is a fake that records each call, and the database is the test stack (:5433, FRE-375). No
call reaches GitHub. Apply migration 0047 to the test stack first.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
from scripts.migrate_fre1828_rename_job_repos import (
    PROPOSED,
    Rename,
    RenameError,
    apply_rename,
    check_rename,
    parse_pairs,
    review,
    run,
)

from personal_agent.dev_agent.jobs import JobStore
from personal_agent.exceptions import DevAgentRepoError

from .conftest import MakeJob


class FakeGitHub:
    """Records the renames. ``outcome`` is what GitHub answers, ``fail`` makes it refuse."""

    def __init__(self, outcome: Literal["renamed", "already_renamed"] = "renamed") -> None:
        self.calls: list[tuple[str, str]] = []
        self.descriptions: list[str | None] = []
        self.outcome = outcome
        self.fail = False
        self.fail_for: set[str] = set()

    async def rename_repo(
        self, old: str, new: str, description: str | None = None
    ) -> Literal["renamed", "already_renamed"]:
        self.calls.append((old, new))
        self.descriptions.append(description)
        if self.fail or old in self.fail_for:
            raise DevAgentRepoError("GitHub repo rename failed with HTTP 403")
        return self.outcome


def _hex8() -> str:
    return uuid4().hex[:8]


def _id(hex8: str) -> UUID:
    return UUID(f"{hex8}-0000-4000-8000-{uuid4().hex[:12]}")


class TestThePairs:
    """No database: the pairs are checked before any call."""

    def test_the_proposed_names_follow_the_convention(self) -> None:
        for rename in PROPOSED:
            check_rename(rename)
        assert [r.new for r in PROPOSED[:2]] == [
            "page-click-counter-35bf5246",
            "script-akamai-threat-scan-6d94d440",
        ]
        assert len(PROPOSED) == 3

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("page-35bf5246", "page-35bf5246"),  # the same name
            ("page-35bf5246", "click-counter-35bf5246"),  # no type
            ("page-35bf5246", "python-click-counter-35bf5246"),  # a language, not a type
            ("page-35bf5246", "page-counter-35bf5246"),  # one word
            ("page-35bf5246", "page-click-counter-6d94d440"),  # another job's id
            ("page-35bf5246", "page-Click-Counter-35bf5246"),
            ("../x", "page-click-counter-35bf5246"),
        ],
    )
    def test_a_bad_pair_is_refused(self, old: str, new: str) -> None:
        with pytest.raises(RenameError):
            check_rename(Rename(old, new))

    def test_the_third_name_is_the_akamai_appsec_one(self) -> None:
        assert PROPOSED[2] == Rename("page-deb61752", "script-akamai-appsec-configs-deb61752")

    def test_a_pair_with_a_final_newline_is_refused(self) -> None:
        with pytest.raises(RenameError):
            check_rename(Rename("page-35bf5246", "page-click-counter-35bf5246\n"))
        with pytest.raises(RenameError):
            check_rename(Rename("page-35bf5246\n", "page-click-counter-35bf5246"))

    def test_pairs_parse(self) -> None:
        assert parse_pairs(["a-12345678=b-c-12345678"]) == (Rename("a-12345678", "b-c-12345678"),)
        with pytest.raises(RenameError):
            parse_pairs(["no-equals-sign"])


@pytest.mark.asyncio
@pytest.mark.integration
class TestOnTheTestStack:
    async def _repo_jobs(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool, hex8: str, *, task: str = "Make it."
    ) -> tuple[UUID, UUID]:
        """A succeeded build job and a succeeded fix job on the repo ``page-<hex8>``."""
        user, artifact = uuid4(), uuid4()
        build = await make_job(job_id=_id(hex8), user_id=user, task_text=task)
        await admin_pool.execute(
            "UPDATE dev_jobs SET state = 'succeeded', repo = $2, result_commit = 'c', "
            "result_artifact_id = $3, ended_at = now() WHERE id = $1",
            build.id,
            f"page-{hex8}",
            artifact,
        )
        fix = await make_job(mode="fix", source_artifact_id=artifact, user_id=user)
        await admin_pool.execute(
            "UPDATE dev_jobs SET state = 'succeeded', repo = $2, result_commit = 'c2', "
            "ended_at = now() WHERE id = $1",
            fix.id,
            f"page-{hex8}",
        )
        return build.id, artifact

    async def _repos(self, admin_pool: asyncpg.Pool, hex8: str) -> list[str]:
        rows = await admin_pool.fetch(
            "SELECT repo FROM dev_jobs WHERE repo LIKE $1 ORDER BY created_at", f"%{hex8}"
        )
        return [r["repo"] for r in rows]

    async def test_the_dry_run_writes_nothing_and_calls_nothing(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        hex8 = _hex8()
        await self._repo_jobs(make_job, admin_pool, hex8, task="Count the clicks.\nMore.")
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")
        github = FakeGitHub()

        lines, ok = await run(admin_pool, github, [rename], apply=False)

        assert ok is True
        text = "\n".join(lines)
        assert f"{rename.old} -> {rename.new}" in text
        assert "task: Count the clicks." in text
        assert "More." not in text
        assert "jobs on the old name: 2" in text
        assert github.calls == []
        assert await self._repos(admin_pool, hex8) == [rename.old, rename.old]

    async def test_the_dry_run_flags_a_pair_with_no_job(self, admin_pool: asyncpg.Pool) -> None:
        hex8 = _hex8()
        lines = await review(admin_pool, [Rename(f"page-{hex8}", f"page-click-counter-{hex8}")])
        assert any("PROBLEM" in line for line in lines)

    async def test_apply_renames_on_github_and_in_every_job_row(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        """AC-5: the new name is on GitHub, and every ``dev_jobs.repo`` holds it."""
        hex8 = _hex8()
        build_id, artifact = await self._repo_jobs(
            make_job, admin_pool, hex8, task="Count the clicks.\nMore."
        )
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")
        github = FakeGitHub()

        lines, ok = await run(admin_pool, github, [rename], apply=True)

        assert ok is True, lines
        assert github.calls == [(rename.old, rename.new)]
        # AC-3: the renamed repo gets the description of the convention.
        (description,) = github.descriptions
        assert description is not None
        assert description.startswith("Count the clicks.")
        assert str(build_id) in description
        assert "More." not in description
        assert await self._repos(admin_pool, hex8) == [rename.new, rename.new]
        # A fix of the existing artifact still finds its repo, now under the new name.
        built = await admin_pool.fetchrow(
            "SELECT user_id FROM dev_jobs WHERE result_artifact_id = $1", artifact
        )
        found = await JobStore(admin_pool).fix_source_repo(artifact, built["user_id"])
        assert found == rename.new

    async def test_a_refused_rename_leaves_the_database_as_it_was(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        hex8 = _hex8()
        await self._repo_jobs(make_job, admin_pool, hex8)
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")
        github = FakeGitHub()
        github.fail = True

        lines, ok = await run(admin_pool, github, [rename], apply=True)

        assert ok is False
        assert "FAILED" in lines[0] and "403" in lines[0]
        assert await self._repos(admin_pool, hex8) == [rename.old, rename.old]

    async def test_a_rerun_after_a_lost_commit_only_updates_the_database(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        """GitHub holds the new name, the rows hold the old one: the update runs, no 2nd rename."""
        hex8 = _hex8()
        await self._repo_jobs(make_job, admin_pool, hex8)
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")

        outcome = await apply_rename(admin_pool, FakeGitHub("already_renamed"), rename)

        assert outcome == "already_renamed"
        assert await self._repos(admin_pool, hex8) == [rename.new, rename.new]

    async def test_a_second_run_does_nothing(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        hex8 = _hex8()
        await self._repo_jobs(make_job, admin_pool, hex8)
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")
        await apply_rename(admin_pool, FakeGitHub(), rename)
        github = FakeGitHub()

        assert await apply_rename(admin_pool, github, rename) == "already_done"
        assert github.calls == []

    async def test_apply_stops_on_any_problem_line_and_renames_nothing(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        """The dry run's checks bind ``--apply``: one bad pair stops all pairs."""
        good, missing = _hex8(), _hex8()
        await self._repo_jobs(make_job, admin_pool, good)
        renames = [
            Rename(f"page-{good}", f"page-click-counter-{good}"),
            Rename(f"page-{missing}", f"page-a-b-{missing}"),  # no job holds it
        ]
        github = FakeGitHub()

        lines, ok = await run(admin_pool, github, renames, apply=True)

        assert ok is False
        assert any("PROBLEM" in line for line in lines)
        assert github.calls == []
        assert await self._repos(admin_pool, good) == [f"page-{good}"] * 2

    async def test_apply_refuses_while_any_job_is_active(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        """A job on another repo can hold the one-job slot: wait for it to end."""
        hex8 = _hex8()
        await self._repo_jobs(make_job, admin_pool, hex8)
        await make_job()  # a queued job on no repo at all
        rename = Rename(f"page-{hex8}", f"page-click-counter-{hex8}")
        github = FakeGitHub()

        lines, ok = await run(admin_pool, github, [rename], apply=True)

        assert ok is False
        assert any("PROBLEM" in line and "active" in line for line in lines)
        assert github.calls == []
        assert await self._repos(admin_pool, hex8) == [rename.old, rename.old]
        dry, dry_ok = await run(admin_pool, None, [rename], apply=False)
        assert dry_ok is False and any("active" in line for line in dry)

    async def test_a_repo_with_an_active_job_is_not_renamed(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        hex8 = _hex8()
        job = await make_job(job_id=_id(hex8))
        await admin_pool.execute(
            "UPDATE dev_jobs SET repo = $2 WHERE id = $1", job.id, f"page-{hex8}"
        )
        github = FakeGitHub()

        with pytest.raises(RenameError, match="active"):
            await apply_rename(admin_pool, github, Rename(f"page-{hex8}", f"page-a-b-{hex8}"))

        assert github.calls == []
        assert await self._repos(admin_pool, hex8) == [f"page-{hex8}"]

    async def test_an_unknown_repo_is_refused_before_any_call(
        self, admin_pool: asyncpg.Pool
    ) -> None:
        hex8 = _hex8()
        github = FakeGitHub()
        with pytest.raises(RenameError, match="no job holds"):
            await apply_rename(admin_pool, github, Rename(f"page-{hex8}", f"page-a-b-{hex8}"))
        assert github.calls == []

    async def test_one_github_failure_does_not_stop_the_other_renames(
        self, make_job: MakeJob, admin_pool: asyncpg.Pool
    ) -> None:
        first, second = _hex8(), _hex8()
        await self._repo_jobs(make_job, admin_pool, first)
        await self._repo_jobs(make_job, admin_pool, second)
        renames = [
            Rename(f"page-{first}", f"page-click-counter-{first}"),
            Rename(f"page-{second}", f"page-other-thing-{second}"),
        ]
        github = FakeGitHub()
        github.fail_for = {f"page-{first}"}

        lines, ok = await run(admin_pool, github, renames, apply=True)

        assert ok is False
        assert "FAILED" in lines[0] and lines[1].endswith(": renamed")
        assert await self._repos(admin_pool, first) == [f"page-{first}"] * 2
        assert await self._repos(admin_pool, second) == [f"page-other-thing-{second}"] * 2
