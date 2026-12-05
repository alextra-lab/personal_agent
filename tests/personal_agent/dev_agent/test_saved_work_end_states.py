# ruff: noqa: D101, D102
"""Every end state keeps the agent's work on its job branch (ADR-0159 Amendment 1 A2; FRE-1822).

The supervisor and the pipeline are real, on the test stack (:5433). GitHub is local bare repos.
The played agent leaves uncommitted files in its workspace, and the save step is the real
``handoff-bundle.sh --save`` (see ``delivery_fakes.py``). Each test checks the repo that the job
leaves, not the calls: the branch, its files, ``main``, and ``save_problem``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest

from personal_agent.delegation.protocols import DelegationOutcome, DelegationPackage
from personal_agent.dev_agent.jobs import JobStore
from personal_agent.dev_agent.repo_pipeline import job_branch
from personal_agent.dev_agent.supervisor import JobSupervisor

from .conftest import MakeJob, expire_lease
from .delivery_fakes import Delivery, FakeChecker, Seed, wait_end
from .supervisor_fakes import ManualClock, adapter_factory, block_forever, succeed, until

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PAGE = "<!doctype html><title>Page</title><button id=add>Add</button>"
Behaviour = Callable[[DelegationPackage, float], Awaitable[DelegationOutcome]]


def _supervisor(
    delivery: Delivery,
    checker: FakeChecker,
    behaviour: Behaviour,
    clock: ManualClock | None = None,
    *,
    owner: str = "sup-a",
    seen: list[float] | None = None,
) -> JobSupervisor:
    sup = JobSupervisor(
        store=JobStore(delivery.pool),
        launcher=delivery.launcher,
        adapter_factory=adapter_factory(behaviour, seen if seen is not None else []),  # type: ignore[arg-type]
        pipeline=delivery.pipeline(checker),
        clock=clock or ManualClock(),
        owner=owner,
    )
    delivery.supervisors.append(sup)
    return sup


async def _branch(delivery: Delivery, job_id: UUID) -> tuple[str, str | None, str | None]:
    """Return the repo, the head of ``job/<id>`` and the head of ``main`` on the local host."""
    row = await delivery.pool.fetchrow("SELECT repo FROM dev_jobs WHERE id = $1", job_id)
    repo = row["repo"]
    return (
        repo,
        delivery.host.ref(repo, f"refs/heads/{job_branch(job_id)}"),
        delivery.host.ref(repo, "refs/heads/main"),
    )


def _files(delivery: Delivery, repo: str, head: str) -> list[str]:
    out = subprocess.run(
        [
            "git",
            "--git-dir",
            str(delivery.host.root / f"{repo}.git"),
            "ls-tree",
            "-r",
            "--name-only",
            head,
        ],
        capture_output=True,
        check=True,
    ).stdout.decode()
    return out.split()


async def _kept(delivery: Delivery, job_id: UUID, expect: dict[str, bytes], *, state: str) -> str:
    """Assert that the job's branch holds ``expect``, that ``main`` did not move, and the state."""
    row = await delivery.row(job_id)
    assert row["state"] == state, (row["state"], row["failure_reason"])
    repo, head, main = await _branch(delivery, job_id)
    base = await delivery.pool.fetchval("SELECT base_commit FROM dev_jobs WHERE id = $1", job_id)
    assert head is not None, "the job branch is missing"
    assert row["result_commit"] == head
    for path, body in expect.items():
        assert delivery.host.blob(repo, f"{head}:{path}") == body
    assert not [f for f in _files(delivery, repo, head) if f.startswith(("node_modules", "lnk"))]
    assert main == base, "main moved for a job that did not pass"
    return head


class TestEveryEndStateKeepsTheWork:
    """AC-12: seeded jobs that end failed, cap_reached, timed_out and failed_check."""

    UNCOMMITTED: dict[str, str | bytes] = {
        "cli.py": "print(1)\n",
        "node_modules/p/i.js": "x\n",
    }

    async def test_failed(self, delivery: Delivery, make_job: MakeJob) -> None:
        async def fails(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            del timeout
            return DelegationOutcome(package.task_id, False, 2, "", "the model refused a call")

        seed = Seed(None, tests=None, commit=False, uncommitted=self.UNCOMMITTED)
        job = await delivery.job(make_job, seed)
        sup = _supervisor(delivery, FakeChecker(), fails)
        await sup.scan_once()
        await wait_end(sup)
        await _kept(delivery, job.id, {"cli.py": b"print(1)\n"}, state="failed")
        row = await delivery.row(job.id)
        assert row["failure_reason"] == "agent: the model refused a call"
        assert await delivery.artifact_rows(job.user_id) == []

    async def test_failed_check(self, delivery: Delivery, make_job: MakeJob) -> None:
        seed = Seed(PAGE, commit=False, uncommitted={"cli.py": "print(1)\n"})
        job = await delivery.job(make_job, seed)
        sup = _supervisor(delivery, FakeChecker(passes=False), succeed)
        await sup.scan_once()
        await wait_end(sup)
        await _kept(
            delivery,
            job.id,
            {"cli.py": b"print(1)\n", "dist/index.html": PAGE.encode()},
            state="failed_check",
        )
        assert await delivery.artifact_rows(job.user_id) == []

    async def test_timed_out(self, delivery: Delivery, make_job: MakeJob) -> None:
        seed = Seed(None, tests=None, commit=False, uncommitted=self.UNCOMMITTED)
        job = await delivery.job(make_job, seed)

        async def runs_past_the_limit(
            package: DelegationPackage, timeout: float
        ) -> DelegationOutcome:
            del timeout
            await delivery.pool.execute(
                "UPDATE dev_jobs SET started_at = clock_timestamp() - interval '31 minutes' "
                "WHERE id = $1",
                job.id,
            )
            return DelegationOutcome(package.task_id, False, 3, "", "timed_out")

        sup = _supervisor(delivery, FakeChecker(), runs_past_the_limit)
        await sup.scan_once()
        await wait_end(sup)
        await _kept(delivery, job.id, {"cli.py": b"print(1)\n"}, state="timed_out")

    async def test_cap_reached(self, delivery: Delivery, make_job: MakeJob) -> None:
        seed = Seed(None, tests=None, commit=False, uncommitted=self.UNCOMMITTED)
        job = await delivery.job(make_job, seed)
        clock, seen = ManualClock(), list[float]()
        sup = _supervisor(delivery, FakeChecker(), block_forever, clock, seen=seen)
        await sup.scan_once()
        await until(lambda: len(seen) == 1)
        await delivery.pool.execute(
            "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cap_reached' "
            "WHERE job_id = $1",
            job.id,
        )
        await clock.advance(30)
        await wait_end(sup)
        await _kept(delivery, job.id, {"cli.py": b"print(1)\n"}, state="cap_reached")

    async def test_a_recovered_job_saves_before_its_cleanup(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        seed = Seed(None, tests=None, commit=False, uncommitted=self.UNCOMMITTED)
        job = await delivery.job(make_job, seed)
        seen: list[float] = []
        a = _supervisor(delivery, FakeChecker(), block_forever, seen=seen)
        await a.scan_once()
        await until(lambda: len(seen) == 1)
        await a.stop()
        await expire_lease(delivery.pool, job.id)
        b = _supervisor(delivery, FakeChecker(), succeed, owner="sup-b")
        await b.scan_once()
        row = await delivery.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("failed", "supervisor_restart")
        await _kept(delivery, job.id, {"cli.py": b"print(1)\n"}, state="failed")


class TestOverTheTotalLimit:
    """AC-12: a workspace over the total limit."""

    async def test_three_commits_are_kept_and_the_job_records_save_too_large(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        seed = Seed(PAGE, extra_commits=2, bulk_mib=(33, 33))
        job = await delivery.job(make_job, seed)
        sup = _supervisor(delivery, FakeChecker(), succeed)
        await sup.scan_once()
        await wait_end(sup)
        repo, head, _ = await _branch(delivery, job.id)
        base = await delivery.pool.fetchval(
            "SELECT base_commit FROM dev_jobs WHERE id = $1", job.id
        )
        assert head is not None
        count = (
            subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(delivery.host.root / f"{repo}.git"),
                    "rev-list",
                    "--count",
                    f"{base}..{head}",
                ],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .strip()
        )
        assert count == "3", "the branch holds the agent's three commits and no save commit"
        assert not [f for f in _files(delivery, repo, head) if f.startswith("bulk-")]
        row = await delivery.pool.fetchrow(
            "SELECT state, save_problem FROM dev_jobs WHERE id = $1", job.id
        )
        assert row["save_problem"] == "save_too_large"
        assert row["state"] == "succeeded", "the committed page still passes its check"

    async def test_a_job_with_no_commit_over_the_limit_has_no_branch_and_says_why(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        seed = Seed(None, tests=None, commit=False, bulk_mib=(33, 33))
        job = await delivery.job(make_job, seed)
        sup = _supervisor(delivery, FakeChecker(), succeed)
        await sup.scan_once()
        await wait_end(sup)
        _, head, _ = await _branch(delivery, job.id)
        assert head is None
        row = await delivery.pool.fetchrow(
            "SELECT state, result_commit, save_problem FROM dev_jobs WHERE id = $1", job.id
        )
        assert (row["state"], row["result_commit"], row["save_problem"]) == (
            "failed",
            None,
            "save_too_large",
        )


class TestSymlinks:
    """AC-12: a link in the workspace, and a link that the agent committed."""

    async def test_an_uncommitted_link_is_not_saved(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        job = await delivery.job(make_job, Seed(PAGE, commit=False, uncommitted={"cli.py": "x\n"}))
        sup = _supervisor(delivery, FakeChecker(passes=False), succeed)

        # The played agent writes the link after its start: it is a plain symlink in the workspace.
        original = delivery.launcher.start

        async def start_with_link(job_id: UUID, **kwargs: object) -> None:
            await original(job_id, **kwargs)  # type: ignore[arg-type]
            (delivery.launcher.workspace_dirs[job_id] / "lnk").symlink_to("cli.py")

        delivery.launcher.start = start_with_link  # type: ignore[method-assign]
        await sup.scan_once()
        await wait_end(sup)
        await _kept(delivery, job.id, {"cli.py": b"x\n"}, state="failed_check")

    async def test_a_committed_link_refuses_the_head_and_nothing_is_pushed(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        original = delivery.launcher.start

        async def start_with_committed_link(job_id: UUID, **kwargs: object) -> None:
            await original(job_id, **kwargs)  # type: ignore[arg-type]
            ws = delivery.launcher.workspace_dirs[job_id]
            (ws / "tests" / "lnk").symlink_to("/etc/passwd")
            subprocess.run(["git", "-C", str(ws), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(ws), "-c", "user.name=a", "-c", "user.email=a@a",
                 "commit", "-qm", "link"],
                check=True,
            )  # fmt: skip
            from .test_repo_pipeline_integration import bundle

            delivery.launcher.bundles[job_id] = bundle(ws, job_branch(job_id))

        delivery.launcher.start = start_with_committed_link  # type: ignore[method-assign]
        job = await delivery.job(make_job, Seed(PAGE, uncommitted={"cli.py": "x\n"}))
        sup = _supervisor(delivery, FakeChecker(), succeed)
        await sup.scan_once()
        await wait_end(sup)
        row = await delivery.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("failed", "tree_has_link")
        _, head, _ = await _branch(delivery, job.id)
        assert head is None
