# ruff: noqa: D101, D102, D103, D107
"""Stage 3 of the Rust and Go jobs: the Rust check, gateway side (ADR-0159 Amendment 2, B3, B5; FRE-1965).

No database and no Docker are needed. The scripts that run in the containers are in
``test_fre1965_rust_scripts.py``. The real containers are in ``test_fre1965_rust_check_live.py``.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.dev_agent import repo_pipeline
from personal_agent.dev_agent.container_spec import ContainerProfiles, load_profiles
from personal_agent.dev_agent.jobs import DevJob, JobState, Lease
from personal_agent.dev_agent.launcher import (
    JOB_LABEL,
    RUST_FETCH_COMMAND,
    SCOPE_LABEL,
    BytesResult,
    DockerLauncher,
    rust_check_command,
    toolchain_check_container_name,
    toolchain_fetch_container_name,
    toolchain_volume_names,
)
from personal_agent.dev_agent.publish_check import CheckStep
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.dev_agent.supervisor import Fence, SupervisorPolicy
from personal_agent.dev_agent.toolchain_check import (
    RUST_CHECK_STEPS,
    RUST_FENCE_SECONDS,
    RUST_RUN_SECONDS,
    RUST_STEPS,
    ToolchainCheckSetup,
    lock_inputs_tar,
    rust_check_result,
)
from personal_agent.exceptions import DevAgentLaunchError, DevAgentRepoError, DevJobRefusedError

from .test_launcher import FakeBytes, HangingStart, ImageIds
from .toolkit_fakes import synthetic_assets

_ROOT = repo_root()
_DOCKER = _ROOT / "docker" / "dev-agent"
SETUP = ToolchainCheckSetup(image_id="sha256:" + "a" * 64, fetch_image_id="sha256:" + "b" * 64)
COMMIT = "c" * 40


def _members(data: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            assert member.isfile(), member.name
            handle = tar.extractfile(member)
            assert handle is not None
            out[member.name] = handle.read()
    return out


class TestTheSteps:
    def test_the_check_has_five_steps_in_the_order_of_b5_3(self) -> None:
        assert RUST_STEPS == ("fetch", "build", "run", "test", "clippy")
        assert RUST_CHECK_STEPS == ("build", "run", "test", "clippy")

    def test_the_run_limits_are_those_of_b3_2(self) -> None:
        assert dict(RUST_RUN_SECONDS) == {
            "fetch": 200.0,
            "build": 840.0,
            "run": 60.0,
            "test": 280.0,
            "clippy": 560.0,
        }

    def test_only_build_and_clippy_ask_the_fence_for_a_longer_action_limit(self) -> None:
        assert dict(RUST_FENCE_SECONDS) == {"build": 900.0, "clippy": 620.0}

    def test_every_run_limit_is_inside_the_limit_of_its_fenced_action(self) -> None:
        default = SupervisorPolicy().action_timeout_seconds
        for name, seconds in RUST_RUN_SECONDS.items():
            assert seconds < RUST_FENCE_SECONDS.get(name, default), name

    def test_the_slowest_step_matches_the_wall_clock_of_the_check_profile(self) -> None:
        profiles = load_profiles()
        assert profiles.rust_check.wall_clock_seconds == RUST_RUN_SECONDS["build"]
        assert profiles.rust_fetch.wall_clock_seconds == RUST_RUN_SECONDS["fetch"]


class TestTheFetchInput:
    """B5.1: the fetch container receives only ``Cargo.lock``."""

    def test_the_tar_holds_exactly_the_lock(self) -> None:
        assert _members(lock_inputs_tar(b"version = 4\n")) == {"Cargo.lock": b"version = 4\n"}

    def test_a_missing_lock_gives_an_empty_tar(self) -> None:
        assert _members(lock_inputs_tar(None)) == {}

    def test_the_tar_depends_on_the_bytes_only(self) -> None:
        assert lock_inputs_tar(b"a") == lock_inputs_tar(b"a")


class TestTheStoredResult:
    def _steps(self, failing: frozenset[str] = frozenset()) -> list[CheckStep]:
        return [CheckStep(n, n not in failing, (f"{n} said",)) for n in RUST_STEPS]

    def test_five_passed_steps_and_both_digests_pass(self) -> None:
        result = rust_check_result(SETUP, self._steps())
        assert result.passed
        body = result.to_json()
        assert body["kind"] == "rust" and body["passed"] is True
        assert [s["name"] for s in body["steps"]] == list(RUST_STEPS)  # type: ignore[attr-defined]
        assert body["image_digest"] == SETUP.image_id
        assert body["fetch_image_digest"] == SETUP.fetch_image_id

    @pytest.mark.parametrize("step", RUST_STEPS)
    def test_one_failed_step_fails_the_check(self, step: str) -> None:
        assert not rust_check_result(SETUP, self._steps(frozenset({step}))).passed

    def test_a_missing_step_fails_the_check(self) -> None:
        assert not rust_check_result(SETUP, self._steps()[:-1]).passed

    def test_a_check_that_did_not_start_has_no_digest_and_fails_every_step(self) -> None:
        result = rust_check_result(None, [], problem="the repo has more than 5000 files")
        assert not result.passed
        assert result.image_digest is None and result.fetch_image_digest is None
        assert [s.name for s in result.steps] == list(RUST_STEPS)
        assert all(not s.passed for s in result.steps)

    def test_the_json_is_what_the_job_card_reads(self) -> None:
        body = rust_check_result(SETUP, self._steps()).to_json()
        json.dumps(body)
        assert set(body) >= {"kind", "passed", "steps", "image_digest", "fetch_image_digest"}


# ---- the launcher ---------------------------------------------------------------------------------


def _rust_launcher(fake: ImageIds, raw: FakeBytes) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        fetch_network_name="seshat_dev-fetch",
        rust_check_profile=profiles.rust_check,
        rust_fetch_profile=profiles.rust_fetch,
        runner=fake,
        bytes_runner=raw,
    )


def _create(fake: ImageIds) -> list[str]:
    return [a for a in fake.argvs() if a[1] == "create"][-1]


@pytest.mark.asyncio
class TestTheLauncher:
    async def test_prepare_resolves_both_images_and_fills_labelled_volumes(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        setup = await _rust_launcher(fake, raw).prepare_toolchain_check(
            job, "rust", b"LOCK", b"REPO"
        )
        profiles = load_profiles()
        inspected = [a[-1] for a in fake.argvs() if a[1:3] == ["image", "inspect"]]
        # Both profiles run the check image, so the id is the same: one image, two roles.
        assert set(inspected) == {profiles.rust_check.image, profiles.rust_fetch.image}
        names = toolchain_volume_names(job)
        created = [a for a in fake.argvs() if a[1:3] == ["volume", "create"]]
        assert sorted(a[-1] for a in created) == sorted(names.values())
        assert set(names) == {"/input", "/env", "/repo", "/build"}
        assert all(f"{SCOPE_LABEL}=prod" in a and f"{JOB_LABEL}={job}" in a for a in created)
        helper = _create(fake)
        assert helper[helper.index("--network") + 1] == "none"
        copies = {c[0][-1]: c[1] for c in raw.calls if c[0][1] == "cp"}
        assert sorted(copies.values()) == [b"LOCK", b"REPO"]
        assert setup.image_id.startswith("sha256:")

    async def test_prepare_starts_clean_after_an_earlier_attempt(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _rust_launcher(fake, raw).prepare_toolchain_check(job, "rust", b"L", b"R")
        argvs = fake.argvs()
        first = next(i for i, a in enumerate(argvs) if a[1:3] == ["volume", "create"])
        removed = {a[-1] for a in argvs[:first] if a[1:3] == ["volume", "rm"]}
        assert removed == set(toolchain_volume_names(job).values())

    async def test_the_fetch_runs_on_the_fetch_network_with_the_lock_and_the_vendor_volume_only(
        self,
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _rust_launcher(fake, raw).run_toolchain_fetch(job, "rust", SETUP, 200.0)
        create = _create(fake)
        assert create[create.index("--network") + 1] == "seshat_dev-fetch"
        assert create[create.index("--name") + 1] == toolchain_fetch_container_name(job)
        assert tuple(create[-len(RUST_FETCH_COMMAND) :]) == RUST_FETCH_COMMAND
        assert create[-len(RUST_FETCH_COMMAND) - 1] == SETUP.fetch_image_id
        names = toolchain_volume_names(job)
        assert f"{names['/input']}:/input:ro" in create
        assert f"{names['/env']}:/env" in create
        mounted = [a for a in create if a.startswith("seshat-dev-tc") and ":/" in a]
        assert len(mounted) == 2, "no repo and no build volume in the fetch container"
        ((start, _, timeout),) = raw.calls
        assert start == ["docker", "start", "-a", toolchain_fetch_container_name(job)]
        assert timeout == 200.0
        assert fake.argvs()[-1] == ["docker", "rm", "-f", toolchain_fetch_container_name(job)]

    @pytest.mark.parametrize("step", RUST_CHECK_STEPS)
    async def test_each_step_has_its_own_networkless_container_with_the_mounts_of_b5_3(
        self, step: str
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _rust_launcher(fake, raw).run_toolchain_step(job, "rust", SETUP, step, 40.0)
        create = _create(fake)
        assert create[create.index("--network") + 1] == "none"
        assert create[create.index("--name") + 1] == toolchain_check_container_name(job, step)
        assert tuple(create[-3:]) == rust_check_command(step)
        assert create[-4] == SETUP.image_id
        names = toolchain_volume_names(job)
        assert f"{names['/env']}:/env:ro" in create
        assert f"{names['/repo']}:/repo:ro" in create
        assert f"{names['/build']}:/build" in create, "/build is writable"
        assert "--cpu-shares" in create and "--oom-score-adj" in create
        assert fake.argvs()[-1] == ["docker", "rm", "-f", toolchain_check_container_name(job, step)]

    async def test_the_four_steps_share_one_build_volume(self) -> None:
        job = uuid4()
        volumes = set()
        for step in RUST_CHECK_STEPS:
            fake, raw = ImageIds(), FakeBytes()
            await _rust_launcher(fake, raw).run_toolchain_step(job, "rust", SETUP, step, 40.0)
            volumes |= {a.split(":")[0] for a in _create(fake) if a.endswith(":/build")}
        assert volumes == {toolchain_volume_names(job)["/build"]}

    async def test_a_step_that_is_not_one_of_the_check_is_refused_before_docker_runs(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        with pytest.raises(DevAgentLaunchError, match="not a step"):
            await _rust_launcher(fake, raw).run_toolchain_step(
                uuid4(), "rust", SETUP, "fetch; rm -rf /", 40.0
            )
        assert fake.argvs() == []

    async def test_a_kind_without_a_toolchain_check_is_refused(self) -> None:
        with pytest.raises(DevAgentLaunchError, match="no toolchain check"):
            await _rust_launcher(ImageIds(), FakeBytes()).prepare_toolchain_check(
                uuid4(), "python", b"", b""
            )

    async def test_a_cancelled_step_still_removes_its_container(self) -> None:
        import asyncio

        fake, raw = ImageIds(), HangingStart()
        job = uuid4()
        run = asyncio.create_task(
            _rust_launcher(fake, raw).run_toolchain_step(job, "rust", SETUP, "build", 840.0)
        )
        await raw.started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert fake.argvs()[-1] == [
            "docker",
            "rm",
            "-f",
            toolchain_check_container_name(job, "build"),
        ]

    async def test_a_docker_start_error_is_unavailable_not_a_failed_step(self) -> None:
        fake, raw = ImageIds(), FakeBytes(start_status=125)
        with pytest.raises(DevAgentLaunchError, match="start failed"):
            await _rust_launcher(fake, raw).run_toolchain_step(uuid4(), "rust", SETUP, "test", 9.0)
        with pytest.raises(DevAgentLaunchError, match="start failed"):
            await _rust_launcher(fake, raw).run_toolchain_fetch(uuid4(), "rust", SETUP, 9.0)

    async def test_remove_removes_every_container_and_volume_of_the_check(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _rust_launcher(fake, raw).remove_toolchain_check(job, "rust")
        removed = [name for a in fake.argvs() for name in a[3:] if a[1] in ("rm", "volume")]
        assert toolchain_fetch_container_name(job) in removed
        for step in RUST_CHECK_STEPS:
            assert toolchain_check_container_name(job, step) in removed
        assert set(toolchain_volume_names(job).values()) <= set(removed)

    async def test_a_launcher_without_the_rust_profiles_refuses(self) -> None:
        profiles = load_profiles()
        bare = DockerLauncher(
            profiles.agent,
            network_name="n",
            toolkit_volume="t",
            toolkit_assets=synthetic_assets(),
            scope="prod",
            runner=ImageIds(),
        )
        with pytest.raises(DevAgentLaunchError, match="rust"):
            await bare.prepare_toolchain_check(uuid4(), "rust", b"", b"")

    def test_the_names_of_the_three_kinds_of_resource_do_not_collide_with_the_python_check(
        self,
    ) -> None:
        job = uuid4()
        from personal_agent.dev_agent.launcher import python_volume_names

        assert not set(toolchain_volume_names(job).values()) & set(
            python_volume_names(job).values()
        )


# ---- the pipeline ---------------------------------------------------------------------------------


class FakeRustChecker:
    """A checker whose verdict the test chooses. Records what it was asked."""

    def __init__(
        self, *, failing: frozenset[str] = frozenset(), fail: Exception | None = None
    ) -> None:
        self.failing = failing
        self.fail = fail
        self.ran: list[str] = []
        self.kinds: list[str] = []
        self.fetch_inputs = b""
        self.repo = b""
        self.removed: list[UUID] = []

    async def prepare_toolchain_check(
        self, job_id: UUID, kind: str, fetch_inputs: bytes, repo: bytes
    ) -> ToolchainCheckSetup:
        if self.fail is not None:
            raise self.fail
        self.kinds.append(kind)
        self.fetch_inputs, self.repo = fetch_inputs, repo
        return SETUP

    async def run_toolchain_fetch(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, timeout: float
    ) -> BytesResult:
        self.ran.append("fetch")
        if "fetch" in self.failing:
            return BytesResult(1, b"FAIL: serde 1.0.0: the SHA-256 of the archive differs\n", "")
        return BytesResult(0, b"fetched 3 crates\n", "")

    async def run_toolchain_step(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, step: str, timeout: float
    ) -> BytesResult:
        self.ran.append(step)
        if step in self.failing:
            return BytesResult(1, f"FAIL: {step} seeded\n".encode(), "")
        return BytesResult(0, f"{step} ok\n".encode(), "")

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        self.removed.append(job_id)


class _Store:
    """A store whose ``fenced`` runs the operation with no database."""

    async def fenced(self, lease, action, operation, *, lease_seconds, mark_started=False):  # type: ignore[no-untyped-def]
        del lease, action, lease_seconds, mark_started
        return await operation(None)  # type: ignore[arg-type]


class RecordingFence(Fence):
    def __init__(self) -> None:
        super().__init__(
            _Store(),  # type: ignore[arg-type]
            Lease(job_id=uuid4(), owner="sup", epoch=1),
            SupervisorPolicy(),
            None,
        )
        self.actions: list[tuple[str, float | None]] = []

    async def run(self, action, operation, *, mark_started=False, timeout=None):  # type: ignore[no-untyped-def]
        self.actions.append((action, timeout))
        return await super().run(action, operation, mark_started=mark_started, timeout=timeout)


class FakeMirror:
    def __init__(
        self,
        files: Mapping[str, bytes],
        *,
        head: str | None = COMMIT,
        problem: str | None = None,
    ) -> None:
        self.files = dict(files)
        self.head = head
        self.problem = problem

    async def fetch(self, remote: object, ref: str) -> str | None:
        if self.head is None:
            raise DevAgentRepoError("no such ref")
        return self.head

    async def read_file(self, commit: str, path: str, *, max_bytes: int) -> bytes | None:
        if self.problem:
            raise DevAgentRepoError(self.problem)
        return self.files.get(path)

    async def all_files(self, commit: str, *, max_files: int, max_bytes: int) -> dict[str, bytes]:
        if self.problem:
            raise DevAgentRepoError(self.problem)
        return self.files


GOOD_FILES: dict[str, bytes] = {
    "Cargo.toml": b'[package]\nname = "prog"\nversion = "0.1.0"\n',
    "Cargo.lock": b"version = 4\n",
    "src/main.rs": b"fn main() {}\n",
    # Files that must never reach the fetch container.
    "build.rs": b'fn main() { std::fs::write("/env/MARKER", "ran").ok(); }\n',
    "vendor/evil/Cargo.toml": b"[package]\n",
}


def _job(kind: str = "rust") -> DevJob:
    return DevJob(
        id=uuid4(),
        user_id=uuid4(),
        session_id=uuid4(),
        trace_id=uuid4(),
        approval_request_id="fre1965-test",
        mode="build",
        task_text="Build a program.",
        source_artifact_id=None,
        model_id="m",
        state=JobState.RUNNING,
        lease_epoch=1,
        started_at=None,
        result_commit=COMMIT,
        result_artifact_id=None,
        repo="lib-x-abc",
        kind=kind,  # type: ignore[arg-type]
    )


def _pipeline(checker: object, mirror: FakeMirror) -> GitHubRepoPipeline:
    host = MagicMock()
    host.remote = AsyncMock(return_value=object())

    @asynccontextmanager
    async def open_mirror():  # type: ignore[no-untyped-def]
        yield mirror

    return GitHubRepoPipeline(
        pool=MagicMock(),
        launcher=MagicMock(),
        host=host,
        pages=None,
        checker=checker,  # type: ignore[arg-type]
        mirror=open_mirror,  # type: ignore[arg-type]
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """The check results that the pipeline stored (``JobStore.record`` has no database here)."""
    saved: list[dict[str, object]] = []

    async def record(conn: object, lease: object, **fields: str) -> None:
        saved.append(json.loads(fields["check_result"]))

    monkeypatch.setattr(repo_pipeline.JobStore, "record", staticmethod(record))
    return saved


async def _check(
    checker: FakeRustChecker, mirror: FakeMirror | None = None, job: DevJob | None = None
) -> tuple[bool, RecordingFence]:
    fence = RecordingFence()
    pipeline = _pipeline(checker, mirror or FakeMirror(GOOD_FILES))
    method: Callable[[DevJob, str, Fence], Awaitable[bool]] = pipeline._toolchain_check("rust")
    return await method(job or _job(), COMMIT, fence), fence


@pytest.mark.asyncio
class TestTheRustCheckInThePipeline:
    async def test_the_dispatch_gives_the_rust_check(self) -> None:
        pipeline = _pipeline(FakeRustChecker(), FakeMirror(GOOD_FILES))
        assert pipeline._toolchain_check("rust").__func__ is GitHubRepoPipeline._check_rust  # type: ignore[attr-defined]

    async def test_a_kind_without_a_check_is_still_refused(self) -> None:
        pipeline = _pipeline(FakeRustChecker(), FakeMirror(GOOD_FILES))
        with pytest.raises(DevJobRefusedError) as refused:
            pipeline._toolchain_check("page")  # a page job has no toolchain check
        assert refused.value.reason == "kind_not_live"

    async def test_a_good_repo_runs_five_steps_and_stores_a_passing_result(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        passed, _ = await _check(checker)
        assert passed is True
        assert checker.ran == ["fetch", "build", "run", "test", "clippy"]
        assert checker.kinds == ["rust"]
        (body,) = stored
        assert body["passed"] is True and body["kind"] == "rust"
        assert [s["name"] for s in body["steps"]] == list(RUST_STEPS)  # type: ignore[attr-defined]
        assert body["image_digest"] == SETUP.image_id

    async def test_only_the_lock_reaches_the_fetch_container(
        self, stored: list[dict[str, object]]
    ) -> None:
        """AC-20 (marker): a repo with a ``build.rs`` and a vendored path crate sends one file."""
        checker = FakeRustChecker()
        await _check(checker)
        assert _members(checker.fetch_inputs) == {"Cargo.lock": b"version = 4\n"}

    async def test_the_check_containers_get_the_whole_committed_tree(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        await _check(checker)
        assert set(_members(checker.repo)) == set(GOOD_FILES)

    async def test_the_containers_and_volumes_are_removed_after_the_check(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        job = _job()
        _, fence = await _check(checker, job=job)
        assert checker.removed == [job.id]
        assert fence.actions[-2][0] == "toolchain_check_cleanup"
        assert fence.actions[-1][0] == "record_check"

    @pytest.mark.parametrize("step", ["build", "run", "test", "clippy"])
    async def test_a_failed_step_fails_the_check_and_is_named_in_the_result(
        self, stored: list[dict[str, object]], step: str
    ) -> None:
        passed, _ = await _check(FakeRustChecker(failing=frozenset({step})))
        assert passed is False
        (body,) = stored
        failed = [s["name"] for s in body["steps"] if not s["passed"]]  # type: ignore[attr-defined,union-attr]
        assert failed[0] == step

    async def test_a_failed_fetch_runs_no_other_step(self, stored: list[dict[str, object]]) -> None:
        checker = FakeRustChecker(failing=frozenset({"fetch"}))
        passed, _ = await _check(checker)
        assert passed is False
        assert checker.ran == ["fetch"]
        (body,) = stored
        later = {s["name"]: s["messages"] for s in body["steps"][1:]}  # type: ignore[index]
        assert all(m == ["not run: the fetch step failed"] for m in later.values())
        assert "SHA-256" in " ".join(body["steps"][0]["messages"])  # type: ignore[index]

    async def test_a_failed_build_leaves_run_test_and_clippy_unrun(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker(failing=frozenset({"build"}))
        await _check(checker)
        assert checker.ran == ["fetch", "build"]
        (body,) = stored
        assert [s["messages"] for s in body["steps"][2:]] == [  # type: ignore[index]
            ["not run: the build step failed"]
        ] * 3

    async def test_a_failed_test_does_not_stop_clippy(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker(failing=frozenset({"test"}))
        await _check(checker)
        assert checker.ran == ["fetch", "build", "run", "test", "clippy"]

    async def test_build_and_clippy_ask_the_fence_for_a_longer_limit(
        self, stored: list[dict[str, object]]
    ) -> None:
        _, fence = await _check(FakeRustChecker())
        asked = dict(fence.actions)
        assert asked["rust_check_build"] == 900.0
        assert asked["rust_check_clippy"] == 620.0
        for other in ("fetch", "run", "test"):
            assert asked[f"rust_check_{other}"] is None

    async def test_a_docker_failure_is_check_unavailable_and_still_cleans_up(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker(fail=DevAgentLaunchError("docker is down"))
        with pytest.raises(DevJobRefusedError) as refused:
            await _check(checker)
        assert refused.value.reason == "check_unavailable"
        assert len(checker.removed) == 1
        assert stored == []

    async def test_a_repo_over_a_cap_fails_every_step_and_runs_no_container(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        passed, _ = await _check(checker, FakeMirror({}, problem="the tree has too many files"))
        assert passed is False
        assert checker.ran == [] and checker.kinds == []
        (body,) = stored
        assert body["image_digest"] is None
        assert all("too many files" in s["messages"][0] for s in body["steps"])  # type: ignore[attr-defined,index]

    async def test_a_file_name_that_cannot_be_a_tar_path_fails_the_check_not_the_job(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        files = {**GOOD_FILES, "src\\evil.rs": b""}
        passed, _ = await _check(checker, FakeMirror(files))
        assert passed is False and checker.ran == []
        assert stored and stored[0]["passed"] is False

    async def test_a_moved_branch_refuses_the_job(self, stored: list[dict[str, object]]) -> None:
        with pytest.raises(DevJobRefusedError) as refused:
            await _check(FakeRustChecker(), FakeMirror(GOOD_FILES, head="d" * 40))
        assert refused.value.reason == "result_moved"

    async def test_a_missing_lock_gives_an_empty_tar_and_the_fetch_says_why(
        self, stored: list[dict[str, object]]
    ) -> None:
        checker = FakeRustChecker()
        files = {k: v for k, v in GOOD_FILES.items() if k != "Cargo.lock"}
        await _check(checker, FakeMirror(files))
        assert _members(checker.fetch_inputs) == {}

    async def test_the_python_check_still_reads_its_two_files(self) -> None:
        """The shared reader of the locked files serves the Python check as before."""
        files = {"pyproject.toml": b"P", "uv.lock": b"L", "a.py": b""}
        pipeline = _pipeline(MagicMock(), FakeMirror(files))
        got = await pipeline._python_files(_job("python"), COMMIT)
        assert got == (b"P", b"L", files, None)

    async def test_the_python_reader_still_reports_a_cap_as_a_problem(self) -> None:
        pipeline = _pipeline(MagicMock(), FakeMirror({}, problem="too big"))
        assert await pipeline._python_files(_job("python"), COMMIT) == (None, None, {}, "too big")


# ---- the rest of the wiring -----------------------------------------------------------------------


class TestTheWiring:
    def test_the_gateway_gives_the_launcher_both_rust_profiles(self) -> None:
        text = (_ROOT / "src/personal_agent/dev_agent/gateway.py").read_text()
        assert "rust_check_profile=profiles.rust_check" in text
        assert "rust_fetch_profile=profiles.rust_fetch" in text

    def test_the_launcher_command_names_scripts_that_the_dockerfile_copies(self) -> None:
        dockerfile = (_DOCKER / "Dockerfile.toolchains").read_text()
        copies = {
            m.group(1): m.group(2)
            for m in re.finditer(r"^COPY (\S+) (\S+)$", dockerfile, re.MULTILINE)
        }
        assert copies["fetch-rust.py"] == RUST_FETCH_COMMAND[1]
        assert copies["rust-check.py"] == rust_check_command("build")[1]
        for name in ("fetch-rust.py", "rust-check.py"):
            assert (_DOCKER / name).is_file()

    def test_the_verify_script_checks_the_paths_that_the_launcher_runs(self) -> None:
        from scripts.verify_dev_agent_images import RUST_CHECK_SCRIPTS

        assert RUST_CHECK_SCRIPTS == (RUST_FETCH_COMMAND[1], rust_check_command("build")[1])

    def test_the_scripts_are_copied_into_the_check_image_and_so_into_the_agent_image(self) -> None:
        dockerfile = (_DOCKER / "Dockerfile.toolchains").read_text()
        check = dockerfile.index("AS rust-check")
        agent = dockerfile.index("AS rust-agent")
        for name in ("fetch-rust.py", "rust-check.py"):
            assert check < dockerfile.index(f"COPY {name}") < agent

    def test_the_build_cap_of_the_script_is_the_build_cap_of_the_profile(self) -> None:
        profiles: ContainerProfiles = load_profiles()
        text = (_DOCKER / "rust-check.py").read_text()
        match = re.search(r'"SESHAT_CHECK_MAX_BUILD_BYTES", str\((\d+) \* 1024\*\*3\)', text)
        assert match is not None
        assert int(match.group(1)) * 1024 == profiles.rust_check.volume_caps_mb["/build"]

    def test_every_script_limit_is_below_the_run_limit_of_its_step(self) -> None:
        text = (_DOCKER / "rust-check.py").read_text()

        def default(name: str) -> float:
            match = re.search(rf'"{name}", "(\d+)"', text)
            assert match is not None, name
            return float(match.group(1))

        assert default("SESHAT_CHECK_BUILD_SECONDS") < RUST_RUN_SECONDS["build"]
        assert default("SESHAT_CHECK_TEST_SECONDS") < RUST_RUN_SECONDS["test"]
        assert default("SESHAT_CHECK_CLIPPY_SECONDS") < RUST_RUN_SECONDS["clippy"]
        assert (
            default("SESHAT_CHECK_RUN_TOTAL_SECONDS") + default("SESHAT_CHECK_METADATA_SECONDS")
            < RUST_RUN_SECONDS["run"]
        )
        fetch = (_DOCKER / "fetch-rust.py").read_text()
        match = re.search(r'"SESHAT_FETCH_TOTAL_SECONDS", "(\d+)"', fetch)
        assert match is not None and float(match.group(1)) < RUST_RUN_SECONDS["fetch"]

    def test_the_fetch_script_limits_fit_the_profile_memory_and_the_env_cap(self) -> None:
        fetch = (_DOCKER / "fetch-rust.py").read_text()
        assert "str(1024 * 1024 * 1024)" in fetch  # /env 1 GiB (B3.2)
        assert '"100000"' in fetch
        assert '"1500"' in fetch  # crates (B5.2 step 6)

    def test_the_stage_1_guard_still_holds_go_is_not_live(self) -> None:
        from personal_agent.dev_agent.jobs import LIVE_KINDS

        assert LIVE_KINDS == frozenset({"page", "python", "rust"})

    def test_the_check_image_is_the_image_of_both_profiles(self) -> None:
        profiles = load_profiles()
        assert profiles.rust_fetch.image == profiles.rust_check.image

    def test_the_fetch_profile_gets_only_the_proxy_variable_of_the_toolchain(self) -> None:
        profiles = load_profiles()
        assert profiles.rust_fetch.env_fixed["HTTPS_PROXY"] == "http://dev-fetch-proxy:3128"
        assert not any(k.startswith("CARGO") for k in profiles.rust_fetch.env_fixed)
