# ruff: noqa: D101, D102
"""The repo steps of a job against the test stack and local git repos (FRE-1685 AC-3 to AC-6).

The database is the test stack (:5433, FRE-375). ``LocalHost`` stands in for GitHub: each repo is
a local bare repo, and it records every repo creation. The test plays the agent and the handoff
container: it unpacks the workspace tar of ``prepare``, commits, and bundles the job branch.
The handoff container itself, with hostile config, is in ``test_repo_live.py``.

Apply migrations 0039 and 0040 to the test stack first (see ``conftest.py``).
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent.github_app import GitRemote
from personal_agent.dev_agent.jobs import DevJob, JobStore, Lease
from personal_agent.dev_agent.launcher import SaveResult
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline, job_branch
from personal_agent.dev_agent.supervisor import Fence, SupervisorPolicy
from personal_agent.exceptions import DevJobRefusedError

from .conftest import MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_EMAIL_PREFIX = "fre1685-test-"


class LocalHost:
    """Repos as local bare repos. Every created repo is private."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.created: list[str] = []
        self.descriptions: dict[str, str | None] = {}
        self.public: set[str] = set()
        self.fail_remote = False

    async def create_private_repo(self, name: str, description: str | None = None) -> None:
        path = self.root / f"{name}.git"
        self.descriptions.setdefault(name, description)
        if not path.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
            self.created.append(name)

    async def remote(self, name: str) -> GitRemote:
        if self.fail_remote:
            from personal_agent.exceptions import DevAgentRepoError

            raise DevAgentRepoError("seeded: GitHub token mint failed with HTTP 502")
        path = self.root / f"{name}.git"
        assert path.exists(), f"no repo {name}"
        return GitRemote(url=str(path))

    async def is_private(self, name: str) -> bool:
        return name in self.created and name not in self.public

    def ref(self, name: str, ref: str) -> str | None:
        out = subprocess.run(
            [
                "git",
                "--git-dir",
                str(self.root / f"{name}.git"),
                "rev-parse",
                "--verify",
                "-q",
                ref,
            ],
            capture_output=True,
        )
        return out.stdout.decode().strip() or None

    def blob(self, name: str, spec: str) -> bytes:
        return subprocess.run(
            ["git", "--git-dir", str(self.root / f"{name}.git"), "cat-file", "blob", spec],
            capture_output=True,
            check=True,
        ).stdout


class BundleLauncher:
    """Hands the pipeline the bundle that the test prepared, as the handoff container would."""

    def __init__(self) -> None:
        self.bundles: dict[UUID, bytes] = {}
        self.saves: dict[UUID, SaveResult] = {}
        self.save_calls: list[UUID] = []
        self.save_timeout: set[UUID] = set()

    async def save_workspace(self, job_id: UUID, branch: str) -> SaveResult:
        assert branch == job_branch(job_id)
        assert job_id in self.bundles, "the first bundle is out before the save step starts"
        self.save_calls.append(job_id)
        if job_id in self.save_timeout:
            raise TimeoutError("seeded: the save passed the fence's action limit")
        return self.saves.get(job_id, SaveResult(None, None))

    async def bundle_workspace(self, job_id: UUID, branch: str) -> bytes:
        assert branch == job_branch(job_id)
        if self.bundles.get(job_id) is None:
            raise TimeoutError("seeded: the handoff passed the fence's action limit")
        return self.bundles[job_id]


class Pages:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.reads: list[str] = []

    async def get(self, r2_key: str, *, trace_id: str | None = None) -> bytes:
        self.reads.append(r2_key)
        return self.data[r2_key]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=agent", "-c", "user.email=a@a", *args],
        cwd=cwd,
        capture_output=True,
        check=True,
    ).stdout.decode()


def unpack(workspace: bytes, into: Path) -> Path:
    with tarfile.open(fileobj=io.BytesIO(workspace)) as tar:
        tar.extractall(into, filter="data")
    return into


def bundle(ws: Path, branch: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(ws), "bundle", "create", "-", f"refs/heads/{branch}"],
        capture_output=True,
        check=True,
    ).stdout


class Env:
    def __init__(self, pool: asyncpg.Pool, store: JobStore, tmp: Path) -> None:
        self.pool = pool
        self.store = store
        self.tmp = tmp
        self.host = LocalHost(tmp / "github")
        self.host.root.mkdir()
        self.launcher = BundleLauncher()
        self.pages = Pages()
        self.pipeline = GitHubRepoPipeline(
            pool=pool,
            launcher=self.launcher,  # type: ignore[arg-type]
            host=self.host,
            pages=self.pages,
        )
        self.users: list[UUID] = []
        self.artifacts: list[UUID] = []

    async def fence_for(self, job: DevJob) -> Fence:
        taken = await self.store.claim_new("test-owner", 120.0)
        assert taken is not None and taken[0].id == job.id
        return Fence(self.store, taken[1], SupervisorPolicy(), None)

    async def user(self) -> UUID:
        user_id = uuid4()
        await self.pool.execute(
            "INSERT INTO users (user_id, email) VALUES ($1, $2)",
            user_id,
            f"{_EMAIL_PREFIX}{user_id}@test.invalid",
        )
        self.users.append(user_id)
        return user_id

    async def artifact(self, user_id: UUID, html: bytes, slug: str = "big-page") -> UUID:
        artifact_id = uuid4()
        key = f"test/{artifact_id}.html"
        await self.pool.execute(
            """
            INSERT INTO artifacts (id, user_id, type, slug, content_type, size_bytes, r2_key,
                                   created_by)
            VALUES ($1, $2, 'artifact', $3, 'text/html; charset=utf-8', $4, $5, 'agent')
            """,
            artifact_id,
            user_id,
            slug,
            len(html),
            key,
        )
        self.pages.data[key] = html
        self.artifacts.append(artifact_id)
        return artifact_id

    async def succeed(self, job_id: UUID) -> UUID:
        """End a job as succeeded with a result artifact id, as delivery (FRE-1686) will."""
        result_artifact = uuid4()
        await self.pool.execute(
            "UPDATE dev_jobs SET state = 'succeeded', ended_at = clock_timestamp(), "
            "lease_expires_at = NULL, result_artifact_id = $2 WHERE id = $1",
            job_id,
            result_artifact,
        )
        return result_artifact

    async def row(self, job_id: UUID) -> asyncpg.Record:
        return await self.pool.fetchrow(
            "SELECT repo, base_commit, result_commit, main_moved FROM dev_jobs WHERE id = $1",
            job_id,
        )

    async def agent_commit(self, job: DevJob, workspace: bytes, page: str) -> Path:
        ws = unpack(workspace, self.tmp / f"ws-{job.id}")
        (ws / "dist" / "index.html").write_text(page)
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        self.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        return ws


@pytest_asyncio.fixture
async def env(admin_pool: asyncpg.Pool, store: JobStore, tmp_path: Path) -> AsyncIterator[Env]:
    e = Env(admin_pool, store, tmp_path)
    yield e
    await admin_pool.execute("DELETE FROM artifacts WHERE id = ANY($1::uuid[])", e.artifacts)
    await admin_pool.execute("DELETE FROM users WHERE user_id = ANY($1::uuid[])", e.users)


async def build_and_publish(env: Env, make_job: MakeJob, page: str) -> tuple[DevJob, UUID]:
    """Run a build job through prepare, an agent commit, handoff and advance_main."""
    job = await make_job()
    fence = await env.fence_for(job)
    prepared = await env.pipeline.prepare(job, fence)
    await env.agent_commit(prepared.job, prepared.workspace or b"", page)
    result = await env.pipeline.handoff(prepared.job, fence)
    assert result is not None
    done = DevJob(**{**prepared.job.__dict__, "result_commit": result})
    await env.pipeline.advance_main(done, fence)
    return done, await env.succeed(job.id)


async def fix_and_publish(
    env: Env, make_job: MakeJob, user_id: UUID, source: UUID, page: str
) -> DevJob:
    job = await make_job(mode="fix", source_artifact_id=source, user_id=user_id)
    fence = await env.fence_for(job)
    prepared = await env.pipeline.prepare(job, fence)
    await env.agent_commit(prepared.job, prepared.workspace or b"", page)
    result = await env.pipeline.handoff(prepared.job, fence)
    assert result is not None
    done = DevJob(**{**prepared.job.__dict__, "result_commit": result})
    await env.pipeline.advance_main(done, fence)
    await env.succeed(job.id)
    return done


class TestPrepare:
    async def test_build_creates_a_private_repo_and_clones_the_template(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job = await make_job()
        prepared = await env.pipeline.prepare(job, await env.fence_for(job))
        repo = prepared.job.repo
        assert repo == f"page-{job.id.hex[:8]}"
        assert env.host.created == [repo]
        assert await env.host.is_private(repo)
        assert env.host.ref(repo, "refs/heads/main") == prepared.job.base_commit
        row = await env.row(job.id)
        assert (row["repo"], row["base_commit"]) == (repo, prepared.job.base_commit)
        ws = unpack(prepared.workspace or b"", env.tmp / "ws")
        assert git(ws, "rev-parse", "HEAD").strip() == prepared.job.base_commit
        assert git(ws, "symbolic-ref", "HEAD").strip() == f"refs/heads/{job_branch(job.id)}"
        assert (ws / "AGENTS.md").exists()

    async def test_a_build_creates_the_repo_that_the_card_named_with_its_description(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """FRE-1828 AC-1 and AC-3."""
        job_id = uuid4()
        planned = f"script-akamai-threat-scan-{job_id.hex[:8]}"
        job = await make_job(
            job_id=job_id,
            kind="python",
            planned_repo=planned,
            task_text="Write the akamai-threat-scan CLI.\nIt reads a feed.\n\nRequirements: x",
        )
        prepared = await env.pipeline.prepare(job, await env.fence_for(job))

        assert prepared.job.repo == planned
        assert env.host.created == [planned]
        assert (await env.row(job.id))["repo"] == planned
        description = env.host.descriptions[planned] or ""
        assert description.startswith("Write the akamai-threat-scan CLI.")
        assert str(job_id) in description
        assert datetime.now(UTC).date().isoformat() in description
        assert "It reads a feed" not in description

    async def test_a_job_with_no_planned_repo_keeps_the_old_name(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """A job that was queued before migration 0047 has no planned repo."""
        job = await make_job()
        assert job.planned_repo is None
        prepared = await env.pipeline.prepare(job, await env.fence_for(job))
        assert prepared.job.repo == f"page-{job.id.hex[:8]}"

    async def test_large_page_import_hash(self, env: Env, make_job: MakeJob) -> None:
        """AC: a non-agent page over 256 KB imports, with equal SHA-256 at the base commit."""
        user = await env.user()
        html = b"<!doctype html><html><body>" + b"<p>row</p>" * 40_000 + b"</body></html>"
        assert len(html) > 256 * 1024
        source = await env.artifact(user, html, slug="Big Page")
        job_id = uuid4()
        job = await make_job(
            job_id=job_id,
            mode="fix",
            source_artifact_id=source,
            user_id=user,
            planned_repo=f"page-big-page-{job_id.hex[:8]}",
        )
        prepared = await env.pipeline.prepare(job, await env.fence_for(job))
        repo, base = prepared.job.repo, prepared.job.base_commit
        assert repo == f"page-big-page-{job.id.hex[:8]}"
        stored = env.host.blob(repo or "", f"{base}:dist/index.html")
        assert hashlib.sha256(stored).hexdigest() == hashlib.sha256(html).hexdigest()
        assert env.host.ref(repo or "", "refs/heads/main") == base

    async def test_other_users_artifact_creates_no_repo(self, env: Env, make_job: MakeJob) -> None:
        """AC: a fix request with another user's artifact id creates no repo."""
        owner, other = await env.user(), await env.user()
        source = await env.artifact(owner, b"<p>owner's page</p>")
        job = await make_job(mode="fix", source_artifact_id=source, user_id=other)
        with pytest.raises(DevJobRefusedError) as refused:
            await env.pipeline.prepare(job, await env.fence_for(job))
        assert refused.value.reason == "source_not_found"
        assert env.host.created == []
        assert env.pages.reads == [], "the other user's page bytes are never read"
        assert (await env.row(job.id))["repo"] is None

    async def test_unknown_artifact_creates_no_repo(self, env: Env, make_job: MakeJob) -> None:
        job = await make_job(mode="fix", source_artifact_id=uuid4(), user_id=await env.user())
        with pytest.raises(DevJobRefusedError, match="source_not_found"):
            await env.pipeline.prepare(job, await env.fence_for(job))
        assert env.host.created == []

    async def test_a_fix_of_an_agent_page_continues_its_repo(
        self, env: Env, make_job: MakeJob
    ) -> None:
        user = await env.user()
        first, artifact = await build_and_publish(env, make_job, "<p>v1</p>")
        await env.pool.execute("UPDATE dev_jobs SET user_id = $2 WHERE id = $1", first.id, user)
        job = await make_job(mode="fix", source_artifact_id=artifact, user_id=user)
        prepared = await env.pipeline.prepare(job, await env.fence_for(job))
        assert prepared.job.repo == first.repo
        assert prepared.job.base_commit == first.result_commit
        assert env.host.created == [first.repo], "no second repo"
        ws = unpack(prepared.workspace or b"", env.tmp / "ws2")
        assert (ws / "dist" / "index.html").read_text() == "<p>v1</p>"

    async def test_another_users_agent_page_is_not_continued(
        self, env: Env, make_job: MakeJob
    ) -> None:
        _, artifact = await build_and_publish(env, make_job, "<p>v1</p>")
        job = await make_job(mode="fix", source_artifact_id=artifact, user_id=await env.user())
        with pytest.raises(DevJobRefusedError, match="source_not_found"):
            await env.pipeline.prepare(job, await env.fence_for(job))


class TestHandoff:
    async def test_the_result_is_pushed_to_the_job_branch_only(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        ws = await env.agent_commit(prepared.job, prepared.workspace or b"", "<p>page</p>")
        # The agent also rewrites main in its workspace. Only the job branch leaves it.
        git(ws, "checkout", "-q", "--orphan", "evil")
        git(ws, "commit", "-q", "--allow-empty", "-m", "evil")
        git(ws, "branch", "-f", "main", "evil")
        repo = prepared.job.repo or ""
        result = await env.pipeline.handoff(prepared.job, fence)
        assert result == env.host.ref(repo, f"refs/heads/{job_branch(job.id)}")
        assert env.host.ref(repo, "refs/heads/main") == prepared.job.base_commit
        assert (await env.row(job.id))["result_commit"] == result

    async def test_non_descendant_head_is_not_pushed(self, env: Env, make_job: MakeJob) -> None:
        """AC: a head that does not descend from the base is rejected and not pushed."""
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        ws = unpack(prepared.workspace or b"", env.tmp / "ws")
        git(ws, "checkout", "-q", "--orphan", "other")
        (ws / "dist" / "index.html").write_text("<p>page</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "orphan")
        git(ws, "branch", "-f", job_branch(job.id), "HEAD")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        with pytest.raises(DevJobRefusedError) as refused:
            await env.pipeline.handoff(prepared.job, fence)
        assert refused.value.reason == "head_not_descendant"
        repo = prepared.job.repo or ""
        assert env.host.ref(repo, f"refs/heads/{job_branch(job.id)}") is None
        assert (await env.row(job.id))["result_commit"] is None

    async def test_a_handoff_cut_by_the_action_limit_is_handoff_failed(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Code review finding 2: a TimeoutError keeps the stable reason."""
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        with pytest.raises(DevJobRefusedError, match="handoff_failed"):
            await env.pipeline.handoff(prepared.job, fence)

    async def test_no_commit_is_no_result(self, env: Env, make_job: MakeJob) -> None:
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        ws = unpack(prepared.workspace or b"", env.tmp / "ws")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        assert await env.pipeline.handoff(prepared.job, fence) is None

    async def test_a_result_without_the_page_is_refused(self, env: Env, make_job: MakeJob) -> None:
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        ws = unpack(prepared.workspace or b"", env.tmp / "ws")
        (ws / "notes.md").write_text("no page")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "notes")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        with pytest.raises(DevJobRefusedError, match="page_missing"):
            await env.pipeline.handoff(prepared.job, fence)


class TestAdvanceMain:
    async def test_a_build_moves_main(self, env: Env, make_job: MakeJob) -> None:
        job, _ = await build_and_publish(env, make_job, "<p>v1</p>")
        assert env.host.ref(job.repo or "", "refs/heads/main") == job.result_commit
        assert (await env.row(job.id))["main_moved"] is True

    async def test_older_version_fix_leaves_main(self, env: Env, make_job: MakeJob) -> None:
        """AC: a fix from an older version, while main holds a later fix, leaves main unchanged."""
        user = await env.user()
        first, v1 = await build_and_publish(env, make_job, "<p>v1</p>")
        await env.pool.execute("UPDATE dev_jobs SET user_id = $2 WHERE id = $1", first.id, user)
        later = await fix_and_publish(env, make_job, user, v1, "<p>v2</p>")
        repo = first.repo or ""
        assert env.host.ref(repo, "refs/heads/main") == later.result_commit
        older = await fix_and_publish(env, make_job, user, v1, "<p>v1 fixed another way</p>")
        assert env.host.ref(repo, "refs/heads/main") == later.result_commit
        assert (await env.row(older.id))["main_moved"] is False
        assert env.host.ref(repo, f"refs/heads/{job_branch(older.id)}") == older.result_commit


class TestReviewFindings:
    async def test_a_continued_repo_that_is_public_is_refused(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Code review finding 10: D8.2 holds on every write, not only at creation."""
        user = await env.user()
        first, artifact = await build_and_publish(env, make_job, "<p>v1</p>")
        await env.pool.execute("UPDATE dev_jobs SET user_id = $2 WHERE id = $1", first.id, user)
        env.host.public.add(first.repo or "")
        job = await make_job(mode="fix", source_artifact_id=artifact, user_id=user)
        with pytest.raises(DevJobRefusedError, match="repo_not_private"):
            await env.pipeline.prepare(job, await env.fence_for(job))
        assert (await env.row(job.id))["repo"] is None

    async def test_a_github_failure_in_the_push_is_result_push_failed(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Code review finding 4: a stable reason, so a timed-out job still ends timed_out."""
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        await env.agent_commit(prepared.job, prepared.workspace or b"", "<p>page</p>")
        env.host.fail_remote = True
        with pytest.raises(DevJobRefusedError, match="result_push_failed"):
            await env.pipeline.handoff(prepared.job, fence)


_SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "dev-agent" / "handoff-bundle.sh"


def run_save_script(ws: Path, job_id: UUID, scratch: Path) -> SaveResult:
    """Run the real ``handoff-bundle.sh --save`` on ``ws`` and map its exit status as the launcher does."""
    out = scratch / f"out-{uuid4().hex[:6]}"
    out.mkdir(parents=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(scratch),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HANDOFF_WORKSPACE": str(ws),
        "HANDOFF_OUT": str(out),
        "HANDOFF_CLEAN": str(out / "clean.git"),
    }
    done = subprocess.run(
        ["bash", str(_SCRIPT), "--save", job_branch(job_id)], env=env, capture_output=True
    )
    if done.returncode == 10:
        return SaveResult(None, None)
    if done.returncode == 12:
        return SaveResult(None, "save_too_large")
    assert done.returncode == 0, done.stderr.decode()
    return SaveResult((out / "save.bundle").read_bytes(), None)


class TestSavedWork:
    """The handoff keeps the agent's work at every end state (ADR-0159 A2; FRE-1822)."""

    async def _prepared(self, env: Env, make_job: MakeJob) -> tuple[DevJob, Fence, Path]:
        job = await make_job()
        fence = await env.fence_for(job)
        prepared = await env.pipeline.prepare(job, fence)
        ws = unpack(prepared.workspace or b"", env.tmp / f"ws-{job.id}")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        return prepared.job, fence, ws

    async def test_a_job_with_no_commit_keeps_its_uncommitted_files_on_its_branch(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Job 6d94d440: the agent wrote files and made no commit. Nothing was kept before."""
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "cli.py").write_text("print('hi')\n")
        (ws / "node_modules").mkdir()
        (ws / "node_modules" / "x.js").write_text("x\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        with pytest.raises(DevJobRefusedError, match="page_missing"):
            await env.pipeline.handoff(job, fence)
        repo = job.repo or ""
        head = env.host.ref(repo, f"refs/heads/{job_branch(job.id)}")
        assert head is not None, "the work is on the job branch although the page rule failed"
        assert env.host.blob(repo, f"{head}:cli.py") == b"print('hi')\n"
        files = (
            subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(env.host.root / f"{repo}.git"),
                    "ls-tree",
                    "-r",
                    "--name-only",
                    head,
                ],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .split()
        )
        assert not [f for f in files if f.startswith("node_modules")]
        assert env.host.ref(repo, "refs/heads/main") == job.base_commit
        row = await env.row(job.id)
        assert row["result_commit"] == head

    async def test_an_uncommitted_page_is_the_result_and_is_checked(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """A4: the save commit is part of the checked result."""
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>uncommitted</p>")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        result = await env.pipeline.handoff(job, fence)
        assert result is not None and result != job.base_commit
        repo = job.repo or ""
        assert env.host.blob(repo, f"{result}:dist/index.html") == b"<p>uncommitted</p>"
        assert env.host.ref(repo, f"refs/heads/{job_branch(job.id)}") == result
        assert env.host.ref(repo, "refs/heads/main") == job.base_commit

    async def test_commits_and_uncommitted_files_both_arrive(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        (ws / "notes.md").write_text("notes\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        result = await env.pipeline.handoff(job, fence)
        repo = job.repo or ""
        parent = (
            subprocess.run(
                ["git", "--git-dir", str(env.host.root / f"{repo}.git"), "rev-parse", f"{result}^"],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .strip()
        )
        assert parent == committed
        assert env.host.blob(repo, f"{result}:notes.md") == b"notes\n"

    @pytest.mark.parametrize("problem", ["save_too_large", "save_failed"])
    async def test_a_failed_save_keeps_the_commits_and_records_why(
        self, env: Env, make_job: MakeJob, problem: str
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        env.launcher.saves[job.id] = SaveResult(None, problem)
        result = await env.pipeline.handoff(job, fence)
        assert result == committed
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") == committed
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
            == problem
        )

    async def test_a_save_that_passes_the_action_limit_is_save_failed_and_keeps_the_commits(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """A save that reaches the wall-clock limit: the branch holds the agent's commits."""
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        env.launcher.save_timeout.add(job.id)
        assert await env.pipeline.handoff(job, fence) == committed
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") == committed
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_failed"

    async def test_a_job_with_no_commit_over_the_limit_has_no_branch_and_the_reason_is_recorded(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, _ws = await self._prepared(env, make_job)
        env.launcher.saves[job.id] = SaveResult(None, "save_too_large")
        assert await env.pipeline.handoff(job, fence) is None
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") is None
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_too_large"
        assert (await env.row(job.id))["result_commit"] is None

    async def test_a_garbage_save_bundle_is_save_failed(self, env: Env, make_job: MakeJob) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        env.launcher.saves[job.id] = SaveResult(b"not a bundle", None)
        assert await env.pipeline.handoff(job, fence) == committed
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_failed"

    async def test_a_save_commit_with_a_link_is_not_taken(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """The gateway checks the save commit again: a link in it is refused, not pushed."""
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        (ws / "evil").symlink_to("/etc/passwd")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "save with a link")
        env.launcher.saves[job.id] = SaveResult(bundle(ws, job_branch(job.id)), None)
        assert await env.pipeline.handoff(job, fence) == committed
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_failed"
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") == committed

    async def test_a_committed_link_still_refuses_the_whole_head(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        (ws / "tests" / "link").symlink_to("/etc/passwd")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "link")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        (ws / "more.py").write_text("m\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        with pytest.raises(DevJobRefusedError, match="tree_has_link"):
            await env.pipeline.handoff(job, fence)
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") is None

    async def test_two_saves_of_the_same_work_give_the_same_commit_id(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        (ws / "dist" / "index.html").write_text("<p>x</p>")
        (ws / "cli.py").write_text("print(1)\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        first = await env.pipeline.handoff(job, fence)
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        second = await env.pipeline.handoff(job, fence)
        assert first is not None and first == second

    async def _commit_page(self, env: Env, job: DevJob, ws: Path) -> str:
        (ws / "dist" / "index.html").write_text("<p>committed</p>")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "page")
        committed = git(ws, "rev-parse", "HEAD").strip()
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        return committed

    @staticmethod
    def _refuse_workflow_files(env: Env, repo: str) -> None:
        """GitHub refuses a push with a workflow file when the app has no workflows permission."""
        hook = env.host.root / f"{repo}.git" / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(
            "#!/bin/sh\n"
            "while read old new ref; do\n"
            "  if git ls-tree -r --name-only \"$new\" | grep -q '^[.]github/workflows/'; then\n"
            "    echo 'refusing: no workflows permission' >&2; exit 1\n"
            "  fi\n"
            "done\n"
        )
        hook.chmod(0o755)

    async def test_a_refused_push_of_the_save_commit_still_pushes_the_agents_commits(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Review B2: a workflow file in the save made GitHub refuse it, and nothing was pushed."""
        job, fence, ws = await self._prepared(env, make_job)
        repo = job.repo or ""
        self._refuse_workflow_files(env, repo)
        committed = await self._commit_page(env, job, ws)
        (ws / ".github" / "workflows").mkdir(parents=True)
        (ws / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        assert env.launcher.saves[job.id].bundle is not None

        assert await env.pipeline.handoff(job, fence) == committed

        assert env.host.ref(repo, f"refs/heads/{job_branch(job.id)}") == committed
        assert env.host.ref(repo, "refs/heads/main") == job.base_commit
        row = await env.pool.fetchrow(
            "SELECT result_commit, save_problem FROM dev_jobs WHERE id = $1", job.id
        )
        assert (row["result_commit"], row["save_problem"]) == (committed, "save_failed")

    async def test_a_refused_save_push_with_no_commit_records_save_failed(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        repo = job.repo or ""
        self._refuse_workflow_files(env, repo)
        (ws / ".github" / "workflows").mkdir(parents=True)
        (ws / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        assert await env.pipeline.handoff(job, fence) is None
        assert env.host.ref(repo, f"refs/heads/{job_branch(job.id)}") is None
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_failed"

    async def test_a_push_that_fails_for_every_head_is_result_push_failed(
        self, env: Env, make_job: MakeJob
    ) -> None:
        job, fence, ws = await self._prepared(env, make_job)
        self._refuse_workflow_files(env, job.repo or "")
        (ws / ".github" / "workflows").mkdir(parents=True)
        (ws / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "workflow")
        env.launcher.bundles[job.id] = bundle(ws, job_branch(job.id))
        with pytest.raises(DevJobRefusedError, match="result_push_failed"):
            await env.pipeline.handoff(job, fence)

    async def test_a_note_that_cannot_be_stored_does_not_stop_the_push(
        self, env: Env, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review N2: an error while the problem was recorded stopped the handoff before the push."""
        job, fence, ws = await self._prepared(env, make_job)
        committed = await self._commit_page(env, job, ws)
        env.launcher.saves[job.id] = SaveResult(None, "save_too_large")
        real = JobStore.record

        async def record(conn: asyncpg.Connection, lease: Lease, **kwargs: object) -> None:
            if kwargs.get("save_problem") is not None and kwargs.get("result_commit") is None:
                raise RuntimeError("seeded: the note cannot be stored")
            await real(conn, lease, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(JobStore, "record", staticmethod(record))
        assert await env.pipeline.handoff(job, fence) == committed
        assert env.host.ref(job.repo or "", f"refs/heads/{job_branch(job.id)}") == committed
        assert (
            await env.pool.fetchval("SELECT save_problem FROM dev_jobs WHERE id = $1", job.id)
        ) == "save_too_large", "the note went in with the push"

    async def test_a_lost_note_does_not_stop_a_job_that_changed_nothing(
        self, env: Env, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        job, fence, _ws = await self._prepared(env, make_job)
        env.launcher.saves[job.id] = SaveResult(None, "save_too_large")

        async def record(conn: asyncpg.Connection, lease: Lease, **kwargs: object) -> None:
            raise RuntimeError("seeded: the note cannot be stored")

        monkeypatch.setattr(JobStore, "record", staticmethod(record))
        assert await env.pipeline.handoff(job, fence) is None

    async def test_a_later_save_that_works_clears_the_old_problem(
        self, env: Env, make_job: MakeJob
    ) -> None:
        """Review N4: ``save_problem`` never cleared, so a recovered job kept a stale note."""
        job, fence, ws = await self._prepared(env, make_job)
        await self._commit_page(env, job, ws)
        env.launcher.saves[job.id] = SaveResult(None, "save_too_large")
        await env.pipeline.handoff(job, fence)
        sql = "SELECT save_problem FROM dev_jobs WHERE id = $1"
        assert await env.pool.fetchval(sql, job.id) == "save_too_large"

        (ws / "cli.py").write_text("print(1)\n")
        env.launcher.saves[job.id] = run_save_script(ws, job.id, env.tmp)
        second = await env.pipeline.handoff(job, fence)
        assert second is not None
        assert await env.pool.fetchval(sql, job.id) is None
