# ruff: noqa: D101, D102, D103
"""Stage 1 of the Rust and Go jobs: the plumbing (ADR-0159 Amendment 2, B1, B3, B10; FRE-1963).

No new kind can start yet. These tests cover what stage 1 adds: the four kinds in the code and in
the schema, the rule "not a page" in place of "is Python", the two container flags, a longer limit
for one fenced action, the folder ``target`` that the save leaves out, and the OpenCode setting
that turns language servers off. No database and no Docker are needed, except where a test says so.
"""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.dev_agent import jobs, repo_pipeline
from personal_agent.dev_agent.container_spec import (
    ContainerProfile,
    build_create_args,
    load_profiles,
)
from personal_agent.dev_agent.jobs import DevJob, JobState, Lease
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.dev_agent.save_policy import SAVE_EXCLUDE_ROOT, is_excluded_path
from personal_agent.dev_agent.supervisor import Fence, LeaseKeeper, SupervisorPolicy
from personal_agent.exceptions import DevJobRefusedError

from .supervisor_fakes import ManualClock

_MIGRATION = "docker/postgres/migrations/0052_dev_job_toolchain_kinds.sql"
_FILES = [_MIGRATION, "docker/postgres/init.sql"]


def _sql(name: str) -> str:
    text = (repo_root() / name).read_text()
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def _job(kind: str, **overrides: object) -> DevJob:
    values: dict[str, object] = {
        "id": uuid4(),
        "user_id": uuid4(),
        "session_id": uuid4(),
        "trace_id": uuid4(),
        "approval_request_id": "fre1963-test",
        "mode": "build",
        "task_text": "Build a program.",
        "source_artifact_id": None,
        "model_id": "m",
        "state": JobState.RUNNING,
        "lease_epoch": 1,
        "started_at": None,
        "result_commit": "a" * 40,
        "result_artifact_id": None,
        "repo": "lib-x-abc",
        "kind": kind,
    }
    values.update(overrides)
    return DevJob(**values)  # type: ignore[arg-type]


class TestTheKindsInTheCode:
    def test_the_job_kind_names_four_kinds(self) -> None:
        assert set(jobs.JobKind.__args__) == {"page", "python", "rust", "go"}  # type: ignore[attr-defined]

    def test_every_kind_is_live(self) -> None:
        # FRE-1966 made rust live. FRE-1968 made go live.
        assert jobs.LIVE_KINDS == frozenset({"page", "python", "rust", "go"})

    @pytest.mark.parametrize(
        ("kind", "toolchain"),
        [("page", False), ("python", True), ("rust", True), ("go", True)],
    )
    def test_every_kind_but_page_is_a_toolchain_kind(self, kind: str, toolchain: bool) -> None:
        assert jobs.is_toolchain_kind(kind) is toolchain  # type: ignore[arg-type]


class TestTheSchema:
    @pytest.mark.parametrize("name", _FILES)
    def test_the_kind_check_holds_every_kind_of_the_code(self, name: str) -> None:
        match = re.search(r"dev_jobs_kind_check\s+CHECK \(kind IN \((.*?)\)\)", _sql(name), re.S)
        assert match is not None
        assert set(re.findall(r"'([a-z]+)'", match.group(1))) == set(
            jobs.JobKind.__args__  # type: ignore[attr-defined]
        )

    @pytest.mark.parametrize("name", _FILES)
    def test_only_a_page_may_take_mode_fix(self, name: str) -> None:
        text = re.sub(r"\s+", " ", _sql(name))
        match = re.search(r"dev_jobs_python_is_build\s+CHECK \((.*?)\)(,| ;|;)", text)
        assert match is not None
        assert re.sub(r"\s+", "", match.group(1)) == "kind='page'ORmode='build'"

    def test_the_migration_is_one_transaction_and_idempotent_and_names_its_credential(self) -> None:
        text = (repo_root() / _MIGRATION).read_text()
        assert "\nBEGIN;\n" in text
        assert text.rstrip().endswith("COMMIT;")
        assert text.count("DROP CONSTRAINT IF EXISTS") == 2
        assert "AGENT_DATABASE_ADMIN_URL" in text
        assert "DEPLOY ORDER" in text


@pytest.mark.asyncio
class TestNotAPageIsTheRule:
    """The pipeline asks "is it a page?" and not "is it Python?" (B1.3)."""

    def _pipeline(self, *, checker: object | None = object()) -> GitHubRepoPipeline:
        return GitHubRepoPipeline(
            pool=MagicMock(),
            launcher=MagicMock(),
            host=MagicMock(),
            pages=None,
            checker=checker,  # type: ignore[arg-type]
        )

    @pytest.mark.parametrize("kind", ["go"])
    async def test_a_job_of_a_kind_that_is_not_live_is_refused_at_prepare(
        self, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Every kind is live today, so the test takes one out. The guard stays for a kind that a
        # later change adds.
        monkeypatch.setattr(repo_pipeline, "LIVE_KINDS", frozenset({"page", "python", "rust"}))
        fence = MagicMock()
        with pytest.raises(DevJobRefusedError) as refused:
            await self._pipeline().prepare(_job(kind), fence)
        assert refused.value.reason == "kind_not_live"
        fence.run.assert_not_called()

    @pytest.mark.parametrize("kind", ["go"])
    async def test_a_job_of_a_kind_that_is_not_live_is_refused_at_the_check(
        self, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(repo_pipeline, "LIVE_KINDS", frozenset({"page", "python", "rust"}))
        fence = MagicMock()
        with pytest.raises(DevJobRefusedError) as refused:
            await self._pipeline().check(_job(kind), "a" * 40, fence)
        assert refused.value.reason == "kind_not_live"
        fence.run.assert_not_called()

    @pytest.mark.parametrize("kind", ["python", "rust", "go"])
    async def test_a_toolchain_job_publishes_no_artifact(self, kind: str) -> None:
        fence = MagicMock()
        fence.run = AsyncMock(side_effect=AssertionError("a toolchain job publishes nothing"))
        await self._pipeline().deliver(_job(kind), fence)
        fence.run.assert_not_called()


class TestTheContainerFlags:
    def _profile(self, **overrides: object) -> ContainerProfile:
        base = load_profiles().agent.model_dump()
        base.update(overrides)
        return ContainerProfile.model_validate(base)

    def _args(self, profile: ContainerProfile) -> list[str]:
        return build_create_args(
            profile,
            name="job",
            network_name="net",
            labels={"a": "b"},
            volumes={m.target: "vol" for m in profile.mounts},
        )

    def test_the_two_flags_are_rendered(self) -> None:
        args = self._args(self._profile(cpu_shares=128, oom_score_adj=1000))
        assert args[args.index("--cpu-shares") + 1] == "128"
        assert args[args.index("--oom-score-adj") + 1] == "1000"

    def test_a_profile_without_them_renders_neither(self) -> None:
        args = self._args(self._profile())
        assert "--cpu-shares" not in args
        assert "--oom-score-adj" not in args

    def test_the_committed_profiles_do_not_change(self) -> None:
        profiles = load_profiles()
        for profile in (
            profiles.agent,
            profiles.check,
            profiles.python_check,
            profiles.handoff,
            profiles.fetch,
        ):
            assert profile.cpu_shares is None and profile.oom_score_adj is None

    @pytest.mark.parametrize("shares", [1, 1_000_000])
    def test_cpu_shares_outside_the_range_of_docker_is_refused(self, shares: int) -> None:
        with pytest.raises(ValueError):
            self._profile(cpu_shares=shares)

    @pytest.mark.parametrize("score", [-1001, 1001])
    def test_a_score_outside_the_range_of_the_kernel_is_refused(self, score: int) -> None:
        with pytest.raises(ValueError):
            self._profile(oom_score_adj=score)


class _FenceStore:
    """A store whose ``fenced`` runs the operation with no database."""

    async def fenced(self, lease, action, operation, *, lease_seconds, mark_started=False):  # type: ignore[no-untyped-def]
        del lease, action, lease_seconds, mark_started
        return await operation(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
class TestALongerLimitForOneFencedAction:
    def _fence(self, seconds: float) -> Fence:
        lease = Lease(job_id=uuid4(), owner="sup", epoch=1)
        policy = SupervisorPolicy(action_timeout_seconds=seconds)
        return Fence(_FenceStore(), lease, policy, None)  # type: ignore[arg-type]

    async def test_the_default_limit_still_cuts_a_slow_action(self) -> None:
        async def slow(conn: object) -> str:
            await asyncio.sleep(0.2)
            return "late"

        with pytest.raises(TimeoutError):
            await self._fence(0.02).run("slow", slow)

    async def test_a_longer_limit_for_one_call_lets_it_finish(self) -> None:
        async def slow(conn: object) -> str:
            await asyncio.sleep(0.1)
            return "done"

        assert await self._fence(0.02).run("slow", slow, timeout=2.0) == "done"

    async def test_the_longer_limit_is_for_that_call_only(self) -> None:
        fence = self._fence(0.02)

        async def slow(conn: object) -> str:
            await asyncio.sleep(0.1)
            return "done"

        assert await fence.run("slow", slow, timeout=2.0) == "done"
        with pytest.raises(TimeoutError):
            await fence.run("slow", slow)

    @pytest.mark.parametrize("seconds", [0, -1.0])
    async def test_a_limit_that_is_not_positive_is_refused(self, seconds: float) -> None:
        async def quick(conn: object) -> None:
            return None

        with pytest.raises(ValueError):
            await self._fence(1.0).run("quick", quick, timeout=seconds)


class _Store:
    async def renew(self, lease: Lease, lease_seconds: float) -> None:
        raise AssertionError("the keeper must not renew during a fenced action")


@pytest.mark.asyncio
class TestTheKeeperDuringALongAction:
    """B3.2: the row lock protects the job during a long action, not the lease."""

    async def test_a_900_second_action_under_a_120_second_lease_does_not_stop_the_work(
        self,
    ) -> None:
        clock = ManualClock()
        lease = Lease(job_id=uuid4(), owner="sup", epoch=1)
        policy = SupervisorPolicy()
        keeper = LeaseKeeper(_Store(), lease, policy, clock)  # type: ignore[arg-type]
        work = asyncio.create_task(asyncio.Event().wait())
        keeping = asyncio.create_task(keeper.run(work))
        try:
            with keeper.action():
                await asyncio.sleep(0)
                for _ in range(30):
                    await clock.advance(30)
                assert not work.done()
                assert not keeper.lost
        finally:
            work.cancel()
            keeping.cancel()
            await asyncio.gather(work, keeping, return_exceptions=True)


class TestTheSaveLeavesOutTheTargetFolder:
    def test_a_target_folder_at_the_root_is_left_out(self) -> None:
        assert "target" in SAVE_EXCLUDE_ROOT
        assert is_excluded_path("target/debug/app")
        assert is_excluded_path("target/release/deps/x.rlib")

    def test_a_folder_named_target_deeper_down_is_source(self) -> None:
        assert not is_excluded_path("src/target/mod.rs")
        assert not is_excluded_path("target.py")

    def test_the_script_names_it_too(self) -> None:
        text = (repo_root() / "docker" / "dev-agent" / "handoff-bundle.sh").read_text()
        root = re.search(r'^EXCLUDE_ROOT="([^"]*)"$', text, re.MULTILINE)
        assert root is not None
        assert "target" in root.group(1).split()


class TestOpenCodeStartsNoLanguageServer:
    def test_the_config_turns_lsp_off_by_name(self) -> None:
        config = json.loads((repo_root() / "docker" / "dev-agent" / "opencode.json").read_text())
        assert config["lsp"] is False
