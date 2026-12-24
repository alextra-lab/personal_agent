# ruff: noqa: D101, D102, D103, D105, D107
"""The two scripts that run inside the Go check containers (ADR-0159 Amendment 2, B6; FRE-1967).

``docker/dev-agent/fetch-go.py`` runs ``go mod download`` on ``go.mod`` and ``go.sum``.
``docker/dev-agent/go-check.py`` runs one step of the check. Both use only the standard library. Here they
run on the host against a stub in place of ``go``. No Docker and no Go toolchain are needed. The real run in
containers, with the real ``go``, is in ``test_fre1967_go_check_live.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Protocol

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker" / "dev-agent"
FETCH_GO = DOCKER_DIR / "fetch-go.py"
GO_CHECK = DOCKER_DIR / "go-check.py"

STUB = """\
#!/bin/sh
# A stand-in for go. It logs its arguments, directory and some of its environment, then does what
# the test file says.
echo "$@" >> "$STUB_DIR/args.log"
pwd >> "$STUB_DIR/cwd.log"
echo "CALL=$1 GOSUMDB=$GOSUMDB GOPROXY=$GOPROXY GOFLAGS=$GOFLAGS GOTOOLCHAIN=$GOTOOLCHAIN GOWORK=$GOWORK CGO_ENABLED=$CGO_ENABLED GOOS=$GOOS GOARCH=$GOARCH" >> "$STUB_DIR/env.log"
sub="$1"
if [ "$sub" = "mod" ]; then sub="$2"; fi
if [ "$sub" = "list" ]; then
    cat "$STUB_DIR/list.out" 2>/dev/null
    exit "$(cat "$STUB_DIR/list.code" 2>/dev/null || echo 0)"
fi
# FRE-1968: a call with GOOS set (the cross build) reads its own script and exit status.
if [ -n "$GOOS" ]; then sub="$sub-$GOOS"; fi
if [ -f "$STUB_DIR/$sub.sh" ]; then
    . "$STUB_DIR/$sub.sh"
fi
exit "$(cat "$STUB_DIR/$sub.code" 2>/dev/null || echo 0)"
"""


def load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


go_check = load_module(GO_CHECK, "go_check_under_test")


class SummaryLike(Protocol):
    """What the tests use of ``GoTestSummary`` (the script is loaded by path, so it has no type)."""

    passed: int

    def feed(self, line: str) -> None: ...

    def lines(self) -> list[str]: ...


class Rig:
    """A folder with a stub ``go``, an input folder, an env folder, a repo and a build folder."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.stub_dir = root / "stub"
        self.input = root / "input"
        self.env = root / "env"
        self.repo = root / "repo"
        self.build = root / "build"
        for folder in (self.stub_dir, self.input, self.env, self.repo, self.build):
            folder.mkdir()
        self.go = root / "go"
        self.go.write_text(STUB)
        self.go.chmod(0o755)

    def say(self, sub: str, *, out: str = "", code: int = 0, script: str = "") -> None:
        if out:
            (self.stub_dir / f"{sub}.sh").write_text(f"cat <<'EOF'\n{out}\nEOF\n{script}\n")
        elif script:
            (self.stub_dir / f"{sub}.sh").write_text(script)
        (self.stub_dir / f"{sub}.code").write_text(str(code))

    def calls(self) -> list[str]:
        path = self.stub_dir / "args.log"
        return path.read_text().splitlines() if path.exists() else []

    def build_calls(self) -> list[str]:
        """The ``go build`` calls: ``calls()`` without the ``go list`` that the build step makes first."""
        return [call for call in self.calls() if not call.startswith("list ")]

    def build_envs(self) -> list[str]:
        return [line for line in self.envs() if line.startswith("CALL=build ")]

    def mains(self, *names: str) -> None:
        """Make ``go list`` report these ``main`` packages (the build step builds with ``-o`` for them)."""
        (self.stub_dir / "list.out").write_text("\n".join(f"{self.build}/bin/{n}" for n in names))

    def envs(self) -> list[str]:
        path = self.stub_dir / "env.log"
        return path.read_text().splitlines() if path.exists() else []

    def base_env(self, **env: str) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "STUB_DIR": str(self.stub_dir),
            "SESHAT_FETCH_GO": str(self.go),
            "SESHAT_FETCH_INPUT": str(self.input),
            "SESHAT_FETCH_ENV": str(self.env),
            "SESHAT_FETCH_POLL_SECONDS": "0.2",
            "SESHAT_CHECK_GO": str(self.go),
            "SESHAT_CHECK_REPO": str(self.repo),
            "SESHAT_CHECK_BUILD": str(self.build),
            "SESHAT_CHECK_POLL_SECONDS": "0.2",
            # What the container profile sets. The stub prints some of it.
            "GOPROXY": "off",
            "GOFLAGS": "-mod=readonly",
            "GOTOOLCHAIN": "local",
            "GOWORK": "off",
            "CGO_ENABLED": "0",
            **env,
        }

    def fetch(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(FETCH_GO)],
            env=self.base_env(**env),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def step(self, step: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(GO_CHECK), step],
            env=self.base_env(**env),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def binary(self, name: str, script: str) -> Path:
        path = self.build / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        return path

    def inputs(self, go_mod: str | None = "module x\n\ngo 1.22\n", go_sum: str | None = "") -> None:
        if go_mod is not None:
            (self.input / "go.mod").write_text(go_mod)
        if go_sum is not None:
            (self.input / "go.sum").write_text(go_sum)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    yield Rig(tmp_path)


def fail_line(done: subprocess.CompletedProcess[str]) -> str:
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("FAIL: ")]
    assert lines, done.stdout + done.stderr
    return lines[0]


# ---- fetch-go.py ----------------------------------------------------------------------------------


class TestTheFetch:
    def test_it_runs_go_mod_download_in_the_input_folder_and_nothing_else(self, rig: Rig) -> None:
        rig.inputs()
        done = rig.fetch()
        assert done.returncode == 0, done.stdout + done.stderr
        assert rig.calls() == ["mod download"]
        assert (rig.stub_dir / "cwd.log").read_text().split() == [str(rig.input.resolve())]

    def test_the_checksum_database_is_off_and_the_rest_of_the_environment_is_kept(
        self, rig: Rig
    ) -> None:
        rig.inputs()
        rig.fetch()
        (line,) = rig.envs()
        assert "GOSUMDB=off" in line
        assert "GOTOOLCHAIN=local" in line and "GOWORK=off" in line
        assert "GOFLAGS=-mod=readonly" in line

    def test_a_toolchain_or_work_file_setting_in_the_environment_cannot_open_a_door(
        self, rig: Rig
    ) -> None:
        rig.inputs()
        rig.fetch(GOTOOLCHAIN="auto", GOWORK="/x/go.work", GOFLAGS="-mod=mod")
        (line,) = rig.envs()
        assert "GOTOOLCHAIN=local" in line and "GOWORK=off" in line
        assert "GOFLAGS=-mod=readonly" in line

    def test_the_env_folder_gets_the_module_cache_folder_even_when_nothing_is_downloaded(
        self, rig: Rig
    ) -> None:
        rig.inputs()
        assert rig.fetch().returncode == 0
        assert (rig.env / "gomod").is_dir()

    def test_a_program_with_no_dependency_has_no_go_sum_and_passes(self, rig: Rig) -> None:
        rig.inputs(go_sum=None)
        assert rig.fetch().returncode == 0

    def test_the_step_ends_with_the_peak_memory_of_its_cgroup(self, rig: Rig) -> None:
        rig.inputs()
        last = rig.fetch().stdout.splitlines()[-1]
        assert last.startswith("resources: cgroup peak memory ")

    def test_a_go_that_exits_1_fails_the_step_and_shows_its_tail(self, rig: Rig) -> None:
        rig.inputs()
        rig.say("download", out="go: updating go.sum: read-only file system", code=1)
        done = rig.fetch()
        assert done.returncode == 1
        assert "updating go.sum" in done.stdout
        assert "go mod download exited with 1" in fail_line(done)


class TestEveryRefusalOfB61:
    def test_a_missing_go_mod_is_refused_with_no_call(self, rig: Rig) -> None:
        rig.inputs(go_mod=None)
        done = rig.fetch()
        assert done.returncode == 1 and "go.mod is missing" in fail_line(done)
        assert rig.calls() == []

    @pytest.mark.parametrize("name", ["go.mod", "go.sum"])
    def test_a_file_over_8_mib_is_refused_with_no_call(self, rig: Rig, name: str) -> None:
        rig.inputs()
        (rig.input / name).write_bytes(b"x" * (8 * 1024 * 1024 + 1))
        done = rig.fetch()
        assert done.returncode == 1 and name in fail_line(done)
        assert rig.calls() == []

    def test_a_file_of_exactly_8_mib_is_accepted(self, rig: Rig) -> None:
        rig.inputs()
        (rig.input / "go.sum").write_bytes(b"x" * (8 * 1024 * 1024))
        assert rig.fetch().returncode == 0

    @pytest.mark.parametrize("name", ["go.mod", "go.sum"])
    def test_a_link_is_refused_with_no_call(self, rig: Rig, name: str) -> None:
        rig.inputs()
        target = rig.root / "elsewhere"
        target.write_text("module x\n")
        (rig.input / name).unlink()
        (rig.input / name).symlink_to(target)
        done = rig.fetch()
        assert done.returncode == 1 and name in fail_line(done)
        assert rig.calls() == []

    def test_a_folder_in_place_of_go_sum_is_refused(self, rig: Rig) -> None:
        rig.inputs(go_sum=None)
        (rig.input / "go.sum").mkdir()
        assert rig.fetch().returncode == 1


class TestTheFetchLimits:
    def test_a_slow_go_ends_the_step_at_its_time_limit_with_its_children(self, rig: Rig) -> None:
        rig.inputs()
        marker = rig.root / "child-survived"
        rig.say("download", script=f"(sleep 5; touch {marker}) &\nsleep 30")
        done = rig.fetch(SESHAT_FETCH_TOTAL_SECONDS="1")
        assert done.returncode == 1 and "time limit" in fail_line(done)
        import time

        time.sleep(6)
        assert not marker.exists()

    def test_a_download_that_fills_the_env_folder_is_killed(self, rig: Rig) -> None:
        rig.inputs()
        rig.say(
            "download",
            script=f'head -c 300000 /dev/zero > "{rig.env}/big"\nsleep 30',
        )
        done = rig.fetch(SESHAT_FETCH_MAX_ENV_BYTES="100000")
        assert done.returncode == 1 and "size limit" in fail_line(done)

    def test_a_download_that_writes_too_many_files_is_killed(self, rig: Rig) -> None:
        rig.inputs()
        rig.say(
            "download",
            script=f'for i in 1 2 3 4 5 6; do : > "{rig.env}/f$i"; done\nsleep 30',
        )
        done = rig.fetch(SESHAT_FETCH_MAX_ENV_FILES="3")
        assert done.returncode == 1 and "size limit" in fail_line(done)

    def test_a_download_that_overfills_the_folder_and_exits_at_once_still_fails(
        self, rig: Rig
    ) -> None:
        rig.inputs()
        rig.say("download", script=f'head -c 300000 /dev/zero > "{rig.env}/big"')
        done = rig.fetch(SESHAT_FETCH_MAX_ENV_BYTES="100000", SESHAT_FETCH_POLL_SECONDS="30")
        assert done.returncode == 1 and "size limit" in fail_line(done)


# ---- go-check.py ----------------------------------------------------------------------------------


class TestEveryGoCall:
    @pytest.mark.parametrize(
        ("step", "sub"), [("build", "build"), ("vet", "vet"), ("test", "test")]
    )
    def test_go_runs_in_the_repo_with_the_safety_values_set(
        self, rig: Rig, step: str, sub: str
    ) -> None:
        rig.say("test", out='{"Action":"pass","Package":"p","Test":"T"}')
        assert rig.step(step).returncode == 0
        calls = rig.build_calls()
        # The build step builds twice: for Linux, then for the Mac (FRE-1968).
        assert len(calls) == (2 if step == "build" else 1)
        assert all(call.split()[0] == sub for call in calls)
        assert set((rig.stub_dir / "cwd.log").read_text().split()) == {str(rig.repo.resolve())}
        for line in rig.envs():
            for pair in (
                "GOPROXY=off",
                "GOFLAGS=-mod=readonly",
                "GOTOOLCHAIN=local",
                "GOWORK=off",
                "CGO_ENABLED=0",
            ):
                assert pair in line.split()

    def test_the_safety_values_hold_even_when_the_environment_says_otherwise(
        self, rig: Rig
    ) -> None:
        env = {
            "GOPROXY": "https://proxy.golang.org",
            "GOFLAGS": "-mod=vendor",
            "GOTOOLCHAIN": "auto",
            "GOWORK": "/repo/go.work",
            "CGO_ENABLED": "1",
        }
        assert rig.step("vet", **env).returncode == 0
        (line,) = rig.envs()
        for pair in (
            "GOPROXY=off",
            "GOFLAGS=-mod=readonly",
            "GOTOOLCHAIN=local",
            "GOWORK=off",
            "CGO_ENABLED=0",
        ):
            assert pair in line.split()
        # The same holds for both calls of the build step, and the cross build keeps CGO off.
        assert rig.step("build", **env).returncode == 0
        for line in rig.envs()[1:]:
            for pair in (
                "GOPROXY=off",
                "GOFLAGS=-mod=readonly",
                "GOTOOLCHAIN=local",
                "GOWORK=off",
                "CGO_ENABLED=0",
            ):
                assert pair in line.split()

    @pytest.mark.parametrize("step", ["build", "vet", "run", "test"])
    def test_every_step_ends_with_its_time_the_peak_memory_and_the_build_size(
        self, rig: Rig, step: str
    ) -> None:
        rig.say("test", out='{"Action":"pass","Package":"p","Test":"T"}')
        (rig.build / "x.bin").write_bytes(b"x" * 123)
        done = rig.step(step)
        last = done.stdout.splitlines()[-1]
        assert last.startswith("resources: ")
        assert "cgroup peak memory" in last and "largest process" in last and "/build 123 B" in last

    def test_an_unknown_step_is_a_usage_error(self, rig: Rig) -> None:
        done = rig.step("clippy")
        assert done.returncode == 2 and "usage" in done.stderr

    def test_the_temporary_and_cache_folders_are_made_when_they_are_missing(self, rig: Rig) -> None:
        tmp, cache = rig.build / "tmp", rig.build / "gocache"
        rig.step("build", GOTMPDIR=str(tmp), GOCACHE=str(cache))
        assert tmp.is_dir() and cache.is_dir()


class TestTheBuildStep:
    def test_the_command_builds_every_package_into_the_build_volume(self, rig: Rig) -> None:
        rig.mains("prog")
        done = rig.step("build")
        assert done.returncode == 0
        words = rig.build_calls()[0].split()
        assert words[:1] == ["build"] and words[-1] == "./..."
        assert "-buildvcs=false" in words
        assert words[words.index("-o") + 1] == f"{rig.build}/bin/"

    def test_the_second_call_builds_the_program_for_the_mac_into_its_own_folder(
        self, rig: Rig
    ) -> None:
        rig.mains("prog")
        done = rig.step("build")
        assert done.returncode == 0
        linux, mac = rig.build_calls()
        assert linux.split()[linux.split().index("-o") + 1] == f"{rig.build}/bin/"
        words = mac.split()
        assert words[:1] == ["build"] and words[-1] == "./..." and "-buildvcs=false" in words
        assert words[words.index("-o") + 1] == f"{rig.build}/bin-darwin-arm64/"
        first, second = rig.build_envs()
        assert first.endswith("GOOS= GOARCH=")
        assert second.endswith("GOOS=darwin GOARCH=arm64")
        assert "CGO_ENABLED=0" in second.split()
        assert (rig.build / "bin-darwin-arm64").is_dir()

    def test_the_folder_of_the_mac_program_is_the_folder_that_the_gateway_reads(self) -> None:
        from personal_agent.dev_agent.toolchain_check import GO_SPEC

        assert (
            str(go_check.MAC_BIN_DIR)
            == dict((t.system, t.folder) for t in GO_SPEC.programs)["darwin-arm64"]
        )
        assert (
            str(go_check.BIN_DIR)
            == dict((t.system, t.folder) for t in GO_SPEC.programs)["linux-x86_64"]
        )

    def test_a_failed_first_build_runs_no_build_for_the_mac(self, rig: Rig) -> None:
        rig.say("build", out="./main.go:5:2: undefined: foo", code=1)
        done = rig.step("build")
        assert done.returncode == 1
        assert len(rig.build_calls()) == 1

    def test_a_repo_with_no_main_package_is_built_for_both_systems_with_no_output_folder(
        self, rig: Rig
    ) -> None:
        # Go 1.27 refuses ``-o <folder>/`` for a library ("no main packages to build").
        done = rig.step("build")
        assert done.returncode == 0
        linux, mac = rig.build_calls()
        assert "-o" not in linux.split() and "-o" not in mac.split()
        assert linux.split()[-1] == mac.split()[-1] == "./..."
        assert rig.build_envs()[1].endswith("GOOS=darwin GOARCH=arm64")

    def test_a_failed_go_list_fails_the_build_step(self, rig: Rig) -> None:
        rig.say("list", code=1)
        done = rig.step("build")
        assert done.returncode == 1 and "go list exited with 1" in fail_line(done)
        assert rig.build_calls() == []

    def test_a_program_that_does_not_build_for_the_mac_fails_the_step_and_shows_why(
        self, rig: Rig
    ) -> None:
        rig.say("build-darwin", out="./io.go:3:2: undefined: syscall.EpollWait", code=1)
        done = rig.step("build")
        assert done.returncode == 1
        assert "undefined: syscall.EpollWait" in done.stdout
        assert "macOS arm64 build" in done.stdout
        assert "go build for darwin/arm64 exited with 1" in fail_line(done)

    def test_the_mac_build_shares_the_time_limit_of_the_step(self, rig: Rig) -> None:
        import time

        rig.say("build-darwin", script="sleep 30")
        started = time.monotonic()
        done = rig.step("build", SESHAT_CHECK_BUILD_SECONDS="3", SESHAT_CHECK_MAC_MIN_SECONDS="1")
        assert done.returncode == 1 and "time limit" in fail_line(done)
        assert time.monotonic() - started < 10

    def test_a_first_build_that_uses_the_time_leaves_none_for_the_mac_and_the_step_says_so(
        self, rig: Rig
    ) -> None:
        rig.say("build", script="sleep 2")
        done = rig.step("build", SESHAT_CHECK_BUILD_SECONDS="3", SESHAT_CHECK_MAC_MIN_SECONDS="5")
        assert done.returncode == 1 and "no time is left" in fail_line(done)
        assert len(rig.build_calls()) == 1

    def test_a_program_that_only_the_linux_build_made_fails_the_step(self, rig: Rig) -> None:
        # The first build writes two programs and the Mac build writes one: a package that
        # only builds on Linux is left out of ./... for the Mac with no error.
        rig.say(
            "build",
            script=f'mkdir -p "{rig.build}/bin"\ntouch "{rig.build}/bin/a" "{rig.build}/bin/b"',
        )
        rig.say(
            "build-darwin",
            script=f'mkdir -p "{rig.build}/bin-darwin-arm64"\ntouch "{rig.build}/bin-darwin-arm64/a"',
        )
        done = rig.step("build")
        assert done.returncode == 1
        assert "no macOS arm64 build of b" in fail_line(done)

    def test_a_library_that_makes_no_program_passes_with_both_folders_empty(self, rig: Rig) -> None:
        assert rig.step("build").returncode == 0

    def test_two_programs_with_a_mac_version_each_pass(self, rig: Rig) -> None:
        rig.say(
            "build",
            script=f'mkdir -p "{rig.build}/bin"\ntouch "{rig.build}/bin/a" "{rig.build}/bin/b"',
        )
        rig.say(
            "build-darwin",
            script=f'mkdir -p "{rig.build}/bin-darwin-arm64"\ntouch "{rig.build}/bin-darwin-arm64/a" "{rig.build}/bin-darwin-arm64/b"',
        )
        assert rig.step("build").returncode == 0

    def test_a_mac_build_that_fills_the_build_volume_is_killed(self, rig: Rig) -> None:
        rig.say("build-darwin", script=f'head -c 300000 /dev/zero > "{rig.build}/big"\nsleep 30')
        done = rig.step("build", SESHAT_CHECK_MAX_BUILD_BYTES="100000")
        assert done.returncode == 1 and "size cap" in fail_line(done)

    def test_the_other_steps_never_set_a_target_system(self, rig: Rig) -> None:
        rig.say("test", out='{"Action":"pass","Package":"p","Test":"T"}')
        for step in ("vet", "test", "run"):
            assert rig.step(step).returncode == 0, step
        for line in rig.envs():
            assert "GOOS= GOARCH=" in line, line

    def test_a_build_that_exits_1_fails_and_shows_the_compiler_lines(self, rig: Rig) -> None:
        rig.say("build", out="# x\n./main.go:5:2: undefined: foo", code=1)
        done = rig.step("build")
        assert done.returncode == 1
        assert "./main.go:5:2: undefined: foo" in done.stdout
        assert "go build exited with 1" in fail_line(done)

    def test_a_build_over_its_time_limit_is_killed_with_its_children(self, rig: Rig) -> None:
        marker = rig.root / "child-survived"
        rig.say("build", script=f"(sleep 5; touch {marker}) &\nsleep 30")
        done = rig.step("build", SESHAT_CHECK_BUILD_SECONDS="1")
        assert done.returncode == 1 and "time limit" in fail_line(done)
        import time

        time.sleep(6)
        assert not marker.exists()

    def test_a_build_that_fills_the_build_volume_is_killed(self, rig: Rig) -> None:
        rig.say("build", script=f'head -c 300000 /dev/zero > "{rig.build}/big"\nsleep 30')
        done = rig.step("build", SESHAT_CHECK_MAX_BUILD_BYTES="100000")
        assert done.returncode == 1 and "size cap" in fail_line(done)

    def test_a_build_that_fills_the_volume_and_exits_at_once_still_fails(self, rig: Rig) -> None:
        rig.say("build", script=f'head -c 300000 /dev/zero > "{rig.build}/big"')
        done = rig.step(
            "build", SESHAT_CHECK_MAX_BUILD_BYTES="100000", SESHAT_CHECK_POLL_SECONDS="30"
        )
        assert done.returncode == 1 and "size cap" in fail_line(done)

    def test_the_default_size_cap_is_the_build_cap_of_the_check_profile(self) -> None:
        assert go_check.MAX_BUILD_BYTES == 1024**3


class TestTheVetStep:
    def test_vet_runs_on_every_package(self, rig: Rig) -> None:
        assert rig.step("vet").returncode == 0
        assert rig.calls() == ["vet ./..."]

    def test_a_finding_fails_the_step_and_shows_its_line(self, rig: Rig) -> None:
        rig.say("vet", out='main.go:26:28: fmt.Printf format %d has arg "x" of wrong type', code=1)
        done = rig.step("vet")
        assert done.returncode == 1 and "main.go:26:28" in done.stdout


def event(action: str, test: str | None = None, **more: object) -> str:
    body: dict[str, object] = {"Action": action, "Package": "example.com/p", **more}
    if test is not None:
        body["Test"] = test
    return json.dumps(body)


def lines_of(lines: Sequence[str]) -> str:
    return "\n".join(lines)


class TestTheTestStep:
    def test_the_command_is_go_test_json_with_no_cache(self, rig: Rig) -> None:
        rig.say("test", out=event("pass", "TestA"))
        assert rig.step("test").returncode == 0
        words = rig.calls()[0].split()
        assert words[0] == "test" and "-count=1" in words and "-json" in words
        assert words[-1] == "./..."

    def test_a_passing_test_passes_the_step_with_its_count(self, rig: Rig) -> None:
        rig.say(
            "test", out=lines_of([event("pass", "TestA"), event("pass", "TestB"), event("pass")])
        )
        done = rig.step("test")
        assert done.returncode == 0 and "tests passed: 2, failed: 0" in done.stdout

    def test_a_subtest_counts_as_a_passed_test(self, rig: Rig) -> None:
        rig.say("test", out=lines_of([event("pass", "TestA/sub"), event("pass", "TestA")]))
        assert "tests passed: 2" in rig.step("test").stdout

    def test_no_test_at_all_fails_the_step(self, rig: Rig) -> None:
        rig.say(
            "test",
            out=lines_of([event("skip"), event("output", Output="? p [no test files]\n")]),
        )
        done = rig.step("test")
        assert done.returncode == 1 and "no test ran and passed" in fail_line(done)

    def test_only_skipped_tests_fail_the_step(self, rig: Rig) -> None:
        rig.say("test", out=lines_of([event("skip", "TestA"), event("pass")]))
        assert rig.step("test").returncode == 1

    def test_a_failed_test_fails_the_step_and_shows_its_output(self, rig: Rig) -> None:
        rig.say(
            "test",
            out=lines_of(
                [
                    event("output", "TestA", Output="    a_test.go:7: want 1 got 2\n"),
                    event("fail", "TestA"),
                    event("fail"),
                ]
            ),
            code=1,
        )
        done = rig.step("test")
        assert done.returncode == 1
        assert "--- failed: example.com/p TestA" in done.stdout
        assert "want 1 got 2" in done.stdout
        assert "tests passed: 0, failed: 1" in done.stdout

    def test_a_failed_event_fails_the_step_even_when_go_exits_0(self, rig: Rig) -> None:
        rig.say("test", out=lines_of([event("pass", "TestA"), event("fail", "TestB")]))
        assert rig.step("test").returncode == 1

    def test_a_package_that_fails_with_no_failed_test_fails_the_step(self, rig: Rig) -> None:
        rig.say("test", out=lines_of([event("pass", "TestA"), event("fail")]), code=1)
        done = rig.step("test")
        assert done.returncode == 1 and "packages failed: 1" in done.stdout

    def test_a_package_that_does_not_build_shows_the_compiler_lines(self, rig: Rig) -> None:
        build_output = json.dumps(
            {
                "ImportPath": "example.com/p [example.com/p.test]",
                "Action": "build-output",
                "Output": "./a_test.go:15:12: undefined: nothing\n",
            }
        )
        rig.say("test", out=lines_of([build_output, event("fail")]), code=1)
        done = rig.step("test")
        assert done.returncode == 1 and "./a_test.go:15:12: undefined: nothing" in done.stdout

    def test_a_go_that_exits_1_with_every_event_passing_still_fails(self, rig: Rig) -> None:
        rig.say("test", out=event("pass", "TestA"), code=1)
        assert rig.step("test").returncode == 1

    def test_lines_that_are_not_json_are_kept_for_the_tail(self, rig: Rig) -> None:
        rig.say("test", out="panic: boom\n" + event("pass", "TestA"), code=1)
        done = rig.step("test")
        assert "panic: boom" in done.stdout and done.returncode == 1

    def test_a_cached_result_fails_the_step(self, rig: Rig) -> None:
        cached = event("output", Output="ok  \texample.com/p\t(cached)\n")
        rig.say("test", out=lines_of([event("pass", "TestA"), cached, event("pass")]))
        done = rig.step("test")
        assert done.returncode == 1 and "cached" in fail_line(done)

    def test_a_test_that_prints_the_word_cached_is_not_a_cached_result(self, rig: Rig) -> None:
        said = event("output", "TestA", Output="the (cached) value was used\n")
        rig.say("test", out=lines_of([said, event("pass", "TestA"), event("pass")]))
        assert rig.step("test").returncode == 0

    def test_the_count_comes_from_the_whole_output_not_the_kept_tail(self, rig: Rig) -> None:
        lines = [event("pass", f"Test{i}") for i in range(30)]
        rig.say("test", out=lines_of(lines))
        done = rig.step("test")
        assert "tests passed: 30, failed: 0" in done.stdout

    def test_the_time_limit_fails_the_step(self, rig: Rig) -> None:
        rig.say("test", script="sleep 30")
        done = rig.step("test", SESHAT_CHECK_TEST_SECONDS="1")
        assert done.returncode == 1 and "time limit" in fail_line(done)


class TestTheTestSummary:
    def summary(self, *lines: str) -> SummaryLike:
        summary: SummaryLike = go_check.GoTestSummary()
        for line in lines:
            summary.feed(line)
        return summary

    def test_the_output_of_a_passing_test_is_dropped(self) -> None:
        s = self.summary(event("output", "T", Output="noise\n"), event("pass", "T"))
        assert s.passed == 1 and s.lines()[-1].startswith("tests passed: 1")
        assert not any("noise" in ln for ln in s.lines())

    def test_only_a_few_failing_tests_are_shown(self) -> None:
        events = []
        for i in range(6):
            events += [event("output", f"T{i}", Output=f"bad {i}\n"), event("fail", f"T{i}")]
        s = self.summary(*events)
        shown = [ln for ln in s.lines() if ln.startswith("--- failed:")]
        assert len(shown) == go_check.FAILING_TESTS_SHOWN
        assert s.lines()[-1].startswith("tests passed: 0, failed: 6")

    def test_the_output_of_one_test_is_cut_to_its_last_lines(self) -> None:
        events = [event("output", "T", Output=f"line {i}\n") for i in range(100)]
        s = self.summary(*events, event("fail", "T"))
        text = s.lines()
        assert "line 99" in text and "line 0" not in text
        assert len(text) <= go_check.TEST_OUTPUT_LINES + 3

    def test_a_package_with_a_failed_test_is_shown_once(self) -> None:
        s = self.summary(event("fail", "TestA"), event("fail"))
        shown = [ln for ln in s.lines() if ln.startswith("--- failed:")]
        assert shown == ["--- failed: example.com/p TestA"]


class TestTheRunStep:
    def test_a_repo_with_no_main_package_passes_with_the_message(self, rig: Rig) -> None:
        done = rig.step("run")
        assert done.returncode == 0 and "no binary" in done.stdout

    def test_the_names_come_from_go_list_and_each_binary_is_run_with_help(self, rig: Rig) -> None:
        (rig.stub_dir / "list.out").write_text("/go/bin/hello\n/go/bin/tool\n\n")
        rig.binary("hello", 'echo "hello got $@"')
        rig.binary("tool", 'echo "tool got $@"')
        done = rig.step("run")
        assert done.returncode == 0, done.stdout
        assert "hello --help: exit 0" in done.stdout and "tool --help: exit 0" in done.stdout
        assert rig.calls() == ['list -f {{if eq .Name "main"}}{{.Target}}{{end}} ./...']

    def test_a_binary_that_fails_help_fails_the_step(self, rig: Rig) -> None:
        (rig.stub_dir / "list.out").write_text("/go/bin/hello\n")
        rig.binary("hello", "echo usage; exit 2")
        done = rig.step("run")
        assert done.returncode == 1 and "hello --help: exit 2" in done.stdout

    def test_a_binary_that_the_build_did_not_make_fails_the_step(self, rig: Rig) -> None:
        (rig.stub_dir / "list.out").write_text("/go/bin/hello\n")
        done = rig.step("run")
        assert done.returncode == 1 and "the build did not make" in done.stdout

    def test_a_binary_that_hangs_is_killed_at_its_time_limit(self, rig: Rig) -> None:
        (rig.stub_dir / "list.out").write_text("/go/bin/hello\n")
        rig.binary("hello", "sleep 30")
        done = rig.step("run", SESHAT_CHECK_BIN_SECONDS="1")
        assert done.returncode == 1 and "time limit" in done.stdout

    def test_the_whole_step_has_a_time_budget_for_all_binaries(self, rig: Rig) -> None:
        (rig.stub_dir / "list.out").write_text("/go/bin/a\n/go/bin/b\n/go/bin/c\n")
        for name in "abc":
            rig.binary(name, "sleep 30")
        done = rig.step("run", SESHAT_CHECK_BIN_SECONDS="1", SESHAT_CHECK_RUN_TOTAL_SECONDS="1.5")
        assert done.returncode == 1 and "not run, the step passed its time limit" in done.stdout

    def test_a_failed_go_list_fails_the_step(self, rig: Rig) -> None:
        (rig.stub_dir / "list.code").write_text("1")
        done = rig.step("run")
        assert done.returncode == 1 and "go list exited with 1" in fail_line(done)

    def test_the_default_limits_fit_inside_the_run_limit_of_the_step(self) -> None:
        assert go_check.LIST_SECONDS + go_check.RUN_TOTAL_SECONDS < 30.0
        assert go_check.BIN_SECONDS <= 10.0


class TestTheDefaultsMatchTheGatewayLimits:
    def test_every_script_limit_is_below_the_run_limit_of_its_step(self) -> None:
        from personal_agent.dev_agent.toolchain_check import GO_RUN_SECONDS

        assert go_check.BUILD_SECONDS < GO_RUN_SECONDS["build"]
        assert go_check.VET_SECONDS < GO_RUN_SECONDS["vet"]
        assert go_check.TEST_SECONDS < GO_RUN_SECONDS["test"]
        fetch_source = FETCH_GO.read_text()
        match = re.search(r'"SESHAT_FETCH_TOTAL_SECONDS", "(\d+)"', fetch_source)
        assert match is not None and float(match.group(1)) < GO_RUN_SECONDS["fetch"]

    def test_the_default_caps_are_the_caps_of_the_profiles(self) -> None:
        from personal_agent.dev_agent.container_spec import load_profiles

        profiles = load_profiles()
        assert go_check.MAX_BUILD_BYTES == profiles.go_check.volume_caps_mb["/build"] * 1024**2
        text = FETCH_GO.read_text()
        assert "str(1024 * 1024 * 1024)" in text and '"100000"' in text


def test_the_scripts_import_nothing_outside_the_standard_library() -> None:
    import ast

    stdlib = set(sys.stdlib_module_names)
    for script in (FETCH_GO, GO_CHECK):
        tree = ast.parse(script.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name in stdlib, f"{script.name} imports {name}"


@pytest.mark.parametrize("script", [FETCH_GO, GO_CHECK], ids=lambda p: p.name)
def test_the_scripts_use_the_syntax_of_the_python_of_the_image(script: Path) -> None:
    """The image runs Python 3.13. The formatter writes 3.14 syntax, which a 3.13 parser refuses.

    ``except A, B:`` with no ``as`` is valid in 3.14 only (PEP 758). A tuple in a name avoids it.
    """
    import ast

    source = script.read_text()
    ast.parse(source, feature_version=(3, 13))
    assert not re.search(r"^\s*except [^(\n:]*,[^\n:]*:\s*$", source, re.MULTILINE)
