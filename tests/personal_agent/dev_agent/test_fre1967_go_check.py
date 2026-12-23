# ruff: noqa: D101, D102, D103, D107
"""Stage 5 of the Rust and Go jobs: the Go check, gateway side (ADR-0159 Amendment 2, B3, B6; FRE-1967).

No database and no Docker are needed. The scripts that run in the containers are in
``test_fre1967_go_scripts.py``. The real containers are in ``test_fre1967_go_check_live.py``. The fakes are
those of the Rust check (``test_fre1965_rust_check.py``): the check of a toolchain kind is one piece of code.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.jobs import LIVE_KINDS, DevJob, JobStore
from personal_agent.dev_agent.launcher import (
    GO_FETCH_COMMAND,
    RUST_FETCH_COMMAND,
    DockerLauncher,
    go_check_command,
    rust_check_command,
    toolchain_check_command,
    toolchain_check_container_name,
    toolchain_fetch_command,
    toolchain_fetch_container_name,
    toolchain_volume_names,
)
from personal_agent.dev_agent.publish_check import CheckStep
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.dev_agent.supervisor import Fence, SupervisorPolicy
from personal_agent.dev_agent.toolchain_check import (
    GO_CHECK_STEPS,
    GO_FENCE_SECONDS,
    GO_RUN_SECONDS,
    GO_SPEC,
    GO_STEPS,
    RUST_SPEC,
    TOOLCHAIN_SPECS,
    go_check_result,
    toolchain_inputs_tar,
)
from personal_agent.exceptions import DevAgentLaunchError, DevJobRefusedError

from .test_fre1965_rust_check import (
    COMMIT,
    SETUP,
    FakeMirror,
    FakeRustChecker,
    RecordingFence,
    _create,
    _job,
    _members,
    _pipeline,
)
from .test_launcher import FakeBytes, ImageIds
from .toolkit_fakes import synthetic_assets

_ROOT = repo_root()
_DOCKER = _ROOT / "docker" / "dev-agent"

GO_MOD = b"module example.com/prog\n\ngo 1.22\n\nrequire github.com/go-chi/chi/v5 v5.2.1\n"
GO_SUM = b"github.com/go-chi/chi/v5 v5.2.1 h1:x=\ngithub.com/go-chi/chi/v5 v5.2.1/go.mod h1:y=\n"
GOOD_FILES: dict[str, bytes] = {
    "go.mod": GO_MOD,
    "go.sum": GO_SUM,
    "main.go": b"package main\n\nfunc main() {}\n",
    # Files that must never reach the fetch container.
    "evil/gen.go": b"package evil\n",
    "vendor/modules.txt": b"# x\n",
    "Cargo.lock": b"version = 4\n",
}


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """The check results that the pipeline stored (``JobStore.record`` has no database here)."""
    saved: list[dict[str, object]] = []

    async def record(conn: object, lease: object, **fields: str) -> None:
        saved.append(json.loads(fields["check_result"]))

    monkeypatch.setattr(JobStore, "record", staticmethod(record))
    return saved


class TestTheSteps:
    def test_the_check_has_five_steps_in_the_order_of_b6_3(self) -> None:
        assert GO_STEPS == ("fetch", "build", "vet", "run", "test")
        assert GO_CHECK_STEPS == ("build", "vet", "run", "test")

    def test_the_run_limits_are_those_of_b3_2(self) -> None:
        assert dict(GO_RUN_SECONDS) == {
            "fetch": 200.0,
            "build": 280.0,
            "vet": 120.0,
            "run": 30.0,
            "test": 280.0,
        }

    def test_no_go_step_asks_the_fence_for_a_longer_action_limit(self) -> None:
        assert dict(GO_FENCE_SECONDS) == {}

    def test_every_run_limit_is_inside_the_limit_of_its_fenced_action(self) -> None:
        default = SupervisorPolicy().action_timeout_seconds
        for name, seconds in GO_RUN_SECONDS.items():
            assert seconds < GO_FENCE_SECONDS.get(name, default), name

    def test_the_slowest_step_matches_the_wall_clock_of_the_check_profile(self) -> None:
        profiles = load_profiles()
        assert profiles.go_check.wall_clock_seconds == max(
            GO_RUN_SECONDS[s] for s in GO_CHECK_STEPS
        )
        assert profiles.go_fetch.wall_clock_seconds == GO_RUN_SECONDS["fetch"]

    def test_the_table_has_the_two_kinds_and_go_steps_do_not_leak_into_rust(self) -> None:
        assert set(TOOLCHAIN_SPECS) == {"rust", "go"}
        assert "vet" not in RUST_SPEC.steps and "clippy" not in GO_SPEC.steps

    def test_a_failed_build_leaves_exactly_the_steps_that_judge_a_built_program_unrun(self) -> None:
        assert GO_SPEC.needs_build == ("vet", "run", "test")
        assert RUST_SPEC.needs_build == ("run", "test", "clippy")


class TestTheFetchInput:
    """B6.1: the fetch container receives only ``go.mod`` and ``go.sum``."""

    def test_the_tar_holds_exactly_the_two_files(self) -> None:
        tar = toolchain_inputs_tar(GO_SPEC, [GO_MOD, GO_SUM])
        assert _members(tar) == {"go.mod": GO_MOD, "go.sum": GO_SUM}

    def test_a_missing_go_sum_is_left_out_and_a_program_with_no_dependency_still_has_go_mod(
        self,
    ) -> None:
        assert _members(toolchain_inputs_tar(GO_SPEC, [GO_MOD, None])) == {"go.mod": GO_MOD}

    def test_a_missing_go_mod_is_left_out_and_the_fetch_says_why(self) -> None:
        assert _members(toolchain_inputs_tar(GO_SPEC, [None, GO_SUM])) == {"go.sum": GO_SUM}

    def test_a_repo_with_neither_file_gives_an_empty_tar(self) -> None:
        assert _members(toolchain_inputs_tar(GO_SPEC, [None, None])) == {}

    def test_the_rust_spec_still_sends_only_the_lock(self) -> None:
        assert _members(toolchain_inputs_tar(RUST_SPEC, [b"version = 4\n"])) == {
            "Cargo.lock": b"version = 4\n"
        }

    def test_the_files_are_named_in_the_spec_and_nowhere_else(self) -> None:
        assert GO_SPEC.fetch_files == ("go.mod", "go.sum")


class TestTheStoredResult:
    def _steps(self, failing: frozenset[str] = frozenset()) -> list[CheckStep]:
        return [CheckStep(n, n not in failing, (f"{n} said",)) for n in GO_STEPS]

    def test_five_passed_steps_and_both_digests_pass(self) -> None:
        result = go_check_result(SETUP, self._steps())
        assert result.passed
        body = result.to_json()
        assert body["kind"] == "go" and body["passed"] is True
        assert [s["name"] for s in body["steps"]] == list(GO_STEPS)  # type: ignore[attr-defined]
        assert body["image_digest"] == SETUP.image_id
        assert body["fetch_image_digest"] == SETUP.fetch_image_id

    @pytest.mark.parametrize("step", GO_STEPS)
    def test_one_failed_step_fails_the_check(self, step: str) -> None:
        assert not go_check_result(SETUP, self._steps(frozenset({step}))).passed

    def test_a_missing_step_fails_the_check(self) -> None:
        assert not go_check_result(SETUP, self._steps()[:-1]).passed

    def test_a_rust_step_list_does_not_pass_a_go_check(self) -> None:
        steps = [CheckStep(n, True, ()) for n in RUST_SPEC.steps]
        assert not go_check_result(SETUP, steps).passed

    def test_a_check_that_did_not_start_has_no_digest_and_fails_every_step(self) -> None:
        result = go_check_result(None, [], problem="the repo has more than 5000 files")
        assert not result.passed
        assert result.image_digest is None and result.fetch_image_digest is None
        assert [s.name for s in result.steps] == list(GO_STEPS)
        assert all(not s.passed for s in result.steps)

    def test_the_json_is_what_the_job_card_reads(self) -> None:
        body = go_check_result(SETUP, self._steps()).to_json()
        json.dumps(body)
        assert set(body) >= {"kind", "passed", "steps", "image_digest", "fetch_image_digest"}


# ---- the launcher ---------------------------------------------------------------------------------


def _go_launcher(fake: ImageIds, raw: FakeBytes) -> DockerLauncher:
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
        go_check_profile=profiles.go_check,
        go_fetch_profile=profiles.go_fetch,
        runner=fake,
        bytes_runner=raw,
    )


class TestTheCommands:
    def test_the_go_commands_name_the_scripts_of_the_image(self) -> None:
        assert GO_FETCH_COMMAND == ("python3", "/opt/fetch/fetch-go.py")
        assert go_check_command("vet") == ("python3", "/opt/check/go-check.py", "vet")

    def test_the_dispatch_gives_each_kind_its_own_scripts(self) -> None:
        assert toolchain_fetch_command("rust") == RUST_FETCH_COMMAND
        assert toolchain_fetch_command("go") == GO_FETCH_COMMAND
        assert toolchain_check_command("rust", "clippy") == rust_check_command("clippy")
        assert toolchain_check_command("go", "vet") == go_check_command("vet")

    @pytest.mark.parametrize(
        ("kind", "step"), [("go", "clippy"), ("rust", "vet"), ("go", "fetch"), ("go", "publish")]
    )
    def test_a_step_that_the_kind_does_not_have_is_refused(self, kind: str, step: str) -> None:
        with pytest.raises(DevAgentLaunchError, match="not a step"):
            toolchain_check_command(kind, step)

    @pytest.mark.parametrize("kind", ["page", "python", "perl"])
    def test_a_kind_with_no_toolchain_check_is_refused(self, kind: str) -> None:
        with pytest.raises(DevAgentLaunchError, match="no toolchain check"):
            toolchain_fetch_command(kind)
        with pytest.raises(DevAgentLaunchError, match="no toolchain check"):
            toolchain_check_command(kind, "build")

    def test_the_commands_name_scripts_that_the_dockerfile_copies(self) -> None:
        dockerfile = (_DOCKER / "Dockerfile.toolchains").read_text()
        copies = {
            m.group(1): m.group(2)
            for m in re.finditer(r"^COPY (\S+) (\S+)$", dockerfile, re.MULTILINE)
        }
        assert copies["fetch-go.py"] == GO_FETCH_COMMAND[1]
        assert copies["go-check.py"] == go_check_command("build")[1]
        for name in ("fetch-go.py", "go-check.py"):
            assert (_DOCKER / name).is_file()

    def test_the_scripts_are_copied_into_the_go_check_image_and_so_into_the_agent_image(
        self,
    ) -> None:
        dockerfile = (_DOCKER / "Dockerfile.toolchains").read_text()
        check = dockerfile.index("AS go-check")
        agent = dockerfile.index("AS go-agent")
        for name in ("fetch-go.py", "go-check.py"):
            assert check < dockerfile.index(f"COPY {name}") < agent

    def test_the_verify_script_checks_the_paths_that_the_launcher_runs(self) -> None:
        from scripts.verify_dev_agent_images import GO_CHECK_SCRIPTS

        assert GO_CHECK_SCRIPTS == (GO_FETCH_COMMAND[1], go_check_command("build")[1])


@pytest.mark.asyncio
class TestTheLauncher:
    async def test_prepare_resolves_the_go_check_image_and_fills_labelled_volumes(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _go_launcher(fake, raw).prepare_toolchain_check(job, "go", b"MOD", b"REPO")
        profiles = load_profiles()
        inspected = [a[-1] for a in fake.argvs() if a[1:3] == ["image", "inspect"]]
        assert set(inspected) == {profiles.go_check.image}
        copies = {c[0][-1]: c[1] for c in raw.calls if c[0][1] == "cp"}
        assert {v for v in copies.values() if v is not None} == {b"MOD", b"REPO"}

    async def test_the_fetch_runs_the_go_script_on_the_fetch_network_with_two_volumes_only(
        self,
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _go_launcher(fake, raw).run_toolchain_fetch(job, "go", SETUP, 200.0)
        create = _create(fake)
        assert create[create.index("--network") + 1] == "seshat_dev-fetch"
        assert create[create.index("--name") + 1] == toolchain_fetch_container_name(job)
        assert tuple(create[-len(GO_FETCH_COMMAND) :]) == GO_FETCH_COMMAND
        assert create[-len(GO_FETCH_COMMAND) - 1] == SETUP.fetch_image_id
        names = toolchain_volume_names(job)
        assert f"{names['/input']}:/input:ro" in create
        assert f"{names['/env']}:/env" in create
        assert len([a for a in create if a.startswith("seshat-dev-tc") and ":/" in a]) == 2
        # The Go fetch environment, and no variable of the Rust toolchain.
        assert "GOPROXY=https://proxy.golang.org" in create
        assert "GOTOOLCHAIN=local" in create
        assert not [a for a in create if a.startswith(("CARGO", "RUST"))]

    @pytest.mark.parametrize("step", GO_CHECK_STEPS)
    async def test_each_step_has_its_own_networkless_container_with_the_mounts_of_b6_3(
        self, step: str
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _go_launcher(fake, raw).run_toolchain_step(job, "go", SETUP, step, 40.0)
        create = _create(fake)
        assert create[create.index("--network") + 1] == "none"
        assert create[create.index("--name") + 1] == toolchain_check_container_name(job, step)
        assert tuple(create[-3:]) == go_check_command(step)
        assert create[-4] == SETUP.image_id
        names = toolchain_volume_names(job)
        assert f"{names['/env']}:/env:ro" in create
        assert f"{names['/repo']}:/repo:ro" in create
        assert f"{names['/build']}:/build" in create
        for pair in ("GOPROXY=off", "GOFLAGS=-mod=readonly", "CGO_ENABLED=0", "GOTOOLCHAIN=local"):
            assert pair in create
        assert "HTTPS_PROXY=http://dev-fetch-proxy:3128" not in create

    @pytest.mark.parametrize("step", ["clippy", "fetch", "publish"])
    async def test_a_step_that_go_does_not_have_is_refused_before_any_docker_call(
        self, step: str
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        with pytest.raises(DevAgentLaunchError, match="not a step"):
            await _go_launcher(fake, raw).run_toolchain_step(uuid4(), "go", SETUP, step, 9.0)
        assert fake.argvs() == []

    async def test_a_rust_step_in_a_rust_launcher_is_not_changed_by_the_go_profiles(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _go_launcher(fake, raw).run_toolchain_step(job, "rust", SETUP, "clippy", 9.0)
        create = _create(fake)
        assert tuple(create[-3:]) == rust_check_command("clippy")
        assert "CARGO_NET_OFFLINE=true" in create

    async def test_remove_removes_every_container_and_volume_of_a_go_check(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _go_launcher(fake, raw).remove_toolchain_check(job, "go")
        removed = [name for a in fake.argvs() for name in a[3:] if a[1] in ("rm", "volume")]
        assert toolchain_fetch_container_name(job) in removed
        for step in GO_CHECK_STEPS:
            assert toolchain_check_container_name(job, step) in removed
        assert set(toolchain_volume_names(job).values()) <= set(removed)

    async def test_a_launcher_without_the_go_profiles_refuses(self) -> None:
        profiles = load_profiles()
        bare = DockerLauncher(
            profiles.agent,
            network_name="n",
            toolkit_volume="t",
            toolkit_assets=synthetic_assets(),
            scope="prod",
            fetch_network_name="f",
            rust_check_profile=profiles.rust_check,
            rust_fetch_profile=profiles.rust_fetch,
            runner=ImageIds(),
        )
        with pytest.raises(DevAgentLaunchError, match="go"):
            await bare.prepare_toolchain_check(uuid4(), "go", b"", b"")

    async def test_a_kind_with_no_toolchain_check_is_still_refused(self) -> None:
        with pytest.raises(DevAgentLaunchError, match="no toolchain check"):
            await _go_launcher(ImageIds(), FakeBytes()).prepare_toolchain_check(
                uuid4(), "python", b"", b""
            )


# ---- the pipeline ---------------------------------------------------------------------------------


async def _check(
    checker: FakeRustChecker, mirror: FakeMirror | None = None, job: DevJob | None = None
) -> tuple[bool, RecordingFence]:
    fence = RecordingFence()
    pipeline = _pipeline(checker, mirror or FakeMirror(GOOD_FILES))
    method: Callable[[DevJob, str, Fence], Awaitable[bool]] = pipeline._toolchain_check("go")
    return await method(job or _job("go"), COMMIT, fence), fence


@pytest.mark.asyncio
class TestTheGoCheckInThePipeline:
    async def test_the_dispatch_gives_the_go_check(self) -> None:
        pipeline = _pipeline(FakeRustChecker(), FakeMirror(GOOD_FILES))
        assert pipeline._toolchain_check("go").__func__ is GitHubRepoPipeline._check_go  # type: ignore[attr-defined]
        assert pipeline._toolchain_check("rust").__func__ is GitHubRepoPipeline._check_rust  # type: ignore[attr-defined]

    async def test_go_is_still_not_live_so_the_tool_and_the_card_still_refuse_it(self) -> None:
        """Stage 6 (FRE-1968) makes the kind live. A check with no template and no tool text is not a job."""
        assert LIVE_KINDS == frozenset({"page", "python", "rust"})

    async def test_a_good_repo_runs_five_steps_and_stores_a_passing_result(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        passed, _ = await _check(checker)
        assert passed is True
        assert checker.ran == ["fetch", "build", "vet", "run", "test"]
        assert checker.kinds == ["go"]
        (body,) = stored
        assert body["passed"] is True and body["kind"] == "go"
        assert [s["name"] for s in body["steps"]] == list(GO_STEPS)  # type: ignore[attr-defined]
        assert body["image_digest"] == SETUP.image_id

    async def test_only_go_mod_and_go_sum_reach_the_fetch_container(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        """AC-21: a repo with source files, a vendor folder and a generator sends two files."""
        checker = FakeRustChecker()
        await _check(checker)
        assert _members(checker.fetch_inputs) == {"go.mod": GO_MOD, "go.sum": GO_SUM}

    async def test_the_check_containers_get_the_whole_committed_tree_including_vendor(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        """The check ignores ``vendor/`` through ``-mod=readonly``, so the folder may be there."""
        checker = FakeRustChecker()
        await _check(checker)
        assert set(_members(checker.repo)) == set(GOOD_FILES)

    async def test_the_containers_and_volumes_are_removed_after_the_check(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        job = _job("go")
        _, fence = await _check(checker, job=job)
        assert checker.removed == [job.id]
        assert fence.actions[-2][0] == "toolchain_check_cleanup"
        assert fence.actions[-1][0] == "record_check"

    @pytest.mark.parametrize("step", ["build", "vet", "run", "test"])
    async def test_a_failed_step_fails_the_check_and_is_named_in_the_result(
        self,
        stored: list[dict[str, object]],
        step: str,
    ) -> None:
        passed, _ = await _check(FakeRustChecker(failing=frozenset({step})))
        assert passed is False
        (body,) = stored
        failed = [s["name"] for s in body["steps"] if not s["passed"]]  # type: ignore[attr-defined]
        assert failed[0] == step

    async def test_a_failed_fetch_runs_no_other_step(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker(failing=frozenset({"fetch"}))
        passed, _ = await _check(checker)
        assert passed is False
        assert checker.ran == ["fetch"]
        (body,) = stored
        later = {s["name"]: s["messages"] for s in body["steps"][1:]}  # type: ignore[index]
        assert all(m == ["not run: the fetch step failed"] for m in later.values())

    async def test_a_failed_build_leaves_vet_run_and_test_unrun(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker(failing=frozenset({"build"}))
        await _check(checker)
        assert checker.ran == ["fetch", "build"]
        (body,) = stored
        assert [s["messages"] for s in body["steps"][2:]] == [  # type: ignore[index]
            ["not run: the build step failed"]
        ] * 3

    @pytest.mark.parametrize("failing", ["vet", "run"])
    async def test_a_failed_vet_or_run_does_not_stop_the_test_step(
        self,
        stored: list[dict[str, object]],
        failing: str,
    ) -> None:
        checker = FakeRustChecker(failing=frozenset({failing}))
        await _check(checker)
        assert checker.ran == ["fetch", "build", "vet", "run", "test"]

    async def test_no_step_asks_the_fence_for_a_longer_limit_and_the_actions_are_named_for_go(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        _, fence = await _check(FakeRustChecker())
        asked = dict(fence.actions)
        for step in GO_STEPS:
            assert asked[f"go_check_{step}"] is None
        assert "go_check_prepare" in asked

    async def test_a_docker_failure_is_check_unavailable_and_still_cleans_up(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker(fail=DevAgentLaunchError("docker is down"))
        with pytest.raises(DevJobRefusedError) as refused:
            await _check(checker)
        assert refused.value.reason == "check_unavailable"
        assert len(checker.removed) == 1
        assert stored == []

    async def test_a_repo_over_a_cap_fails_every_go_step_and_runs_no_container(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        passed, _ = await _check(checker, FakeMirror({}, problem="the tree has too many files"))
        assert passed is False
        assert checker.ran == [] and checker.kinds == []
        (body,) = stored
        assert body["kind"] == "go" and body["image_digest"] is None
        assert [s["name"] for s in body["steps"]] == list(GO_STEPS)  # type: ignore[attr-defined]
        assert all("too many files" in s["messages"][0] for s in body["steps"])  # type: ignore[attr-defined]

    async def test_a_file_name_that_cannot_be_a_tar_path_fails_the_check_not_the_job(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        files = {**GOOD_FILES, "pkg\\evil.go": b""}
        passed, _ = await _check(checker, FakeMirror(files))
        assert passed is False and checker.ran == []
        assert stored and stored[0]["passed"] is False and stored[0]["kind"] == "go"

    async def test_a_moved_branch_refuses_the_job(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        with pytest.raises(DevJobRefusedError) as refused:
            await _check(FakeRustChecker(), FakeMirror(GOOD_FILES, head="d" * 40))
        assert refused.value.reason == "result_moved"

    async def test_a_repo_with_no_go_sum_sends_go_mod_only(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        files = {k: v for k, v in GOOD_FILES.items() if k != "go.sum"}
        await _check(checker, FakeMirror(files))
        assert _members(checker.fetch_inputs) == {"go.mod": GO_MOD}

    async def test_a_repo_with_no_go_mod_sends_no_file_and_the_fetch_says_why(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        files = {k: v for k, v in GOOD_FILES.items() if k not in ("go.mod", "go.sum")}
        await _check(checker, FakeMirror(files))
        assert _members(checker.fetch_inputs) == {}

    async def test_the_rust_check_still_sends_only_its_lock_through_the_same_code(
        self,
        stored: list[dict[str, object]],
    ) -> None:
        checker = FakeRustChecker()
        fence = RecordingFence()
        pipeline = _pipeline(checker, FakeMirror({"Cargo.lock": b"L", "go.mod": GO_MOD}))
        passed = await pipeline._toolchain_check("rust")(_job("rust"), COMMIT, fence)
        assert passed is True
        assert _members(checker.fetch_inputs) == {"Cargo.lock": b"L"}


class TestTheWiring:
    def test_the_gateway_gives_the_launcher_both_go_profiles(self) -> None:
        text = (_ROOT / "src/personal_agent/dev_agent/gateway.py").read_text()
        assert "go_check_profile=profiles.go_check" in text
        assert "go_fetch_profile=profiles.go_fetch" in text

    def test_the_check_image_is_the_image_of_both_profiles(self) -> None:
        profiles = load_profiles()
        assert profiles.go_fetch.image == profiles.go_check.image

    def test_the_fetch_script_limits_fit_the_env_cap(self) -> None:
        fetch = (_DOCKER / "fetch-go.py").read_text()
        assert "str(1024 * 1024 * 1024)" in fetch  # /env 1 GiB (B3.2)
        assert '"100000"' in fetch
