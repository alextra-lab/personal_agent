# ruff: noqa: D101, D102, D103, D107, F811
r"""The two programs of a Go job with real Docker (ADR-0159 Amendment 2, B8; FRE-1968).

The check runs through the real pipeline method (``GitHubRepoPipeline._check_go``), the real fence and
the real :class:`DockerLauncher`, as in ``test_fre1967_go_check_live.py``, whose fixtures this file
reuses. The repo comes from memory. The object store and the job store are fakes. No GitHub, no database.

Images (test tags of their own, never the production tags; remove them after)::

    docker build -t seshat-dev-go-check:fre1968-test --target go-check \\
        -f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/
    docker build -t seshat-dev-fetch-proxy:fre1968-test --build-arg SQUID_CONF=squid-fetch.conf \\
        -f docker/dev-agent/Dockerfile.proxy docker/dev-agent/
    SESHAT_DEV_GOCHECK_TEST_IMAGE=seshat-dev-go-check:fre1968-test \\
    SESHAT_DEV_GOPROXY_TEST_IMAGE=seshat-dev-fetch-proxy:fre1968-test \\
        pytest <this file>
    docker rmi seshat-dev-go-check:fre1968-test seshat-dev-fetch-proxy:fre1968-test

The test skips when Docker or an image is missing. Run it with the pytest lock, one at a time. The
template has no dependency, so these tests need no network. The numbers of the template run are
printed (``GOJOB-REPORT``) and written to the file in ``SESHAT_LIVE_REPORT`` when that is set.

The repos here hold a hostile test: its code runs in the check, after the programs were built, and it
swaps a file of ``/build``. The gateway must refuse the file, store nothing for it, and reach nothing of
the host.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from personal_agent.dev_agent import repo_pipeline
from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.launcher import toolchain_volume_names
from personal_agent.dev_agent.program_file import program_r2_key
from personal_agent.dev_agent.repo_pipeline import DEFAULT_GO_TEMPLATE_DIR

from .test_fre1965_rust_check import COMMIT, FakeMirror, RecordingFence, _job, _pipeline
from .test_fre1967_go_check_live import (  # noqa: F401
    CHECK_IMAGE,
    GO_MOD,
    MAIN,
    MAIN_TEST,
    Launcher,
    Live,
    Recording,
    _docker,
    _resources,
    checker,
    live,
    prog,
    recording,
    stored,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MAC_FOLDER = "/build/bin-darwin-arm64"


class Objects:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[dict[str, Any]] = []

    async def put(self, *, r2_key: str, content: bytes, **extra: Any) -> None:
        self.objects[r2_key] = content
        self.calls.append({"r2_key": r2_key, **extra})

    async def delete(self, r2_key: str, **_: Any) -> None:
        self.objects.pop(r2_key, None)


class Stored:
    def __init__(self) -> None:
        self.programs: list[dict[str, Any]] = []


@pytest.fixture
def program_rows(monkeypatch: pytest.MonkeyPatch) -> Stored:
    seen = Stored()

    async def record_program(conn: object, lease: object, **fields: Any) -> None:
        seen.programs.append(fields)

    monkeypatch.setattr(repo_pipeline.JobStore, "record_program", staticmethod(record_program))
    return seen


class Measuring(Launcher):
    """The real launcher. Before it removes the volumes, it measures the files in the volume itself."""

    seen: dict[str, str]
    name = "program"

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        volume = toolchain_volume_names(job_id)["/build"]
        done = _docker(
            "run", "--rm", "--network", "none", "--entrypoint", "sh", "-v", f"{volume}:/build:ro",
            CHECK_IMAGE, "-c",
            f"sha256sum /build/bin/{self.name} {_MAC_FOLDER}/{self.name} 2>/dev/null; ls /build | sort",
            check=False,
        )  # fmt: skip
        self.seen = {"out": done.stdout.decode()}
        await super().remove_toolchain_check(job_id, kind)


@pytest.fixture
def measuring(live: Live, recording: Recording) -> Measuring:
    profiles = load_profiles()
    launcher = Measuring(
        profiles.agent,
        network_name="none",
        toolkit_volume="unused",
        toolkit_assets=[],
        scope=live.scope,
        go_check_profile=profiles.go_check.model_copy(update={"image": CHECK_IMAGE}),
        go_fetch_profile=profiles.go_fetch.model_copy(update={"image": CHECK_IMAGE}),
        fetch_network_name=live.fetch_net,
        runner=recording.run,
        bytes_runner=recording.bytes,
    )
    launcher.recording = recording
    launcher.seen = {}
    return launcher


def template_files() -> dict[str, bytes]:
    return {
        path.relative_to(DEFAULT_GO_TEMPLATE_DIR).as_posix(): path.read_bytes()
        for path in sorted(DEFAULT_GO_TEMPLATE_DIR.rglob("*"))
        if path.is_file()
    }


async def _run(
    checker_: Any, files: dict[str, bytes], objects: Objects
) -> tuple[bool, Any, dict[str, Any], float]:
    job = _job("go")
    pipeline = _pipeline(checker_, FakeMirror(files))
    pipeline._programs = objects
    started = time.monotonic()
    passed = await pipeline._toolchain_check("go")(job, COMMIT, RecordingFence())
    return passed, job, {}, time.monotonic() - started


def _macho_facts(data: bytes) -> dict[str, int]:
    """The header and the ad hoc signature of a Mach-O file, read here with no help of the gateway."""
    magic, cpu, sub, filetype, ncmds, _size, flags, _reserved = struct.unpack_from(
        "<IIIIIIII", data
    )
    offset, signature = 32, None
    for _ in range(ncmds):
        command, size = struct.unpack_from("<II", data, offset)
        if command == 0x1D:
            signature = struct.unpack_from("<II", data, offset + 8)
        offset += size
    assert signature is not None, "no LC_CODE_SIGNATURE"
    blob = data[signature[0] : signature[0] + signature[1]]
    assert struct.unpack_from(">I", blob)[0] == 0xFADE0CC0  # an embedded signature
    (count,) = struct.unpack_from(">I", blob, 8)
    directory = None
    for index in range(count):
        _kind, where = struct.unpack_from(">II", blob, 12 + 8 * index)
        if struct.unpack_from(">I", blob, where)[0] == 0xFADE0C02:  # the code directory
            directory = where
    assert directory is not None
    code_flags, hash_offset, _ident, _special, slots, limit = struct.unpack_from(
        ">IIIIII", blob, directory + 12
    )
    hash_size, hash_type, _platform, page_shift = struct.unpack_from(">BBBB", blob, directory + 36)
    assert (hash_size, hash_type) == (32, 2)  # SHA-256
    page = 1 << page_shift
    for slot in range(slots):
        chunk = data[slot * page : min((slot + 1) * page, limit)]
        want = blob[directory + hash_offset + slot * 32 : directory + hash_offset + (slot + 1) * 32]
        assert hashlib.sha256(chunk).digest() == want, f"page {slot} does not match its hash"
    return {
        "magic": magic,
        "cpu": cpu,
        "subtype": sub,
        "filetype": filetype,
        "flags": flags,
        "adhoc": code_flags & 0x2,
        "pages": slots,
    }


class TestTheTemplateGivesTwoRealPrograms:
    async def test_it_passes_its_own_check_and_the_two_stored_files_are_the_ones_in_the_volume(
        self,
        live: Live,
        measuring: Measuring,
        stored: list[dict[str, object]],
        program_rows: Stored,
    ) -> None:
        objects = Objects()
        passed, job, _, seconds = await _run(measuring, template_files(), objects)

        assert passed is True, stored[-1]
        assert live.leftovers() == [], "the check leaves no container or volume"
        assert "program_note" not in stored[-1]
        linux_key = program_r2_key(job.user_id, job.id, "linux-x86_64")
        mac_key = program_r2_key(job.user_id, job.id, "darwin-arm64")
        assert set(objects.objects) == {linux_key, mac_key}
        linux, mac = objects.objects[linux_key], objects.objects[mac_key]

        # What the gateway stored is what the volume held, byte for byte.
        hashes = [
            line.split()[0] for line in measuring.seen["out"].splitlines() if "/build/" in line
        ]
        assert hashes == [hashlib.sha256(linux).hexdigest(), hashlib.sha256(mac).hexdigest()]
        by_system = {row["system"]: row for row in program_rows.programs}
        assert set(by_system) == {"linux-x86_64", "darwin-arm64"}
        assert by_system["linux-x86_64"]["file_name"] == "program-linux-x86_64"
        assert by_system["darwin-arm64"]["file_name"] == "program-darwin-arm64"
        assert by_system["darwin-arm64"]["sha256"] == hashlib.sha256(mac).hexdigest()
        assert by_system["linux-x86_64"]["libc_floor"] is None  # a static program names no glibc
        assert by_system["darwin-arm64"]["libc_floor"] is None

        # The Linux file is a static ELF for x86-64. The Mac file is a Mach-O executable for arm64 with
        # an ad hoc signature whose page hashes match the file.
        assert linux[:4] == b"\x7fELF" and struct.unpack_from("<H", linux, 18)[0] == 62
        facts = _macho_facts(mac)
        assert facts["magic"] == 0xFEEDFACF and facts["cpu"] == 0x0100000C
        assert facts["filetype"] == 2 and facts["adhoc"] == 2

        report = {
            "total_seconds": round(seconds, 1),
            "linux_bytes": len(linux),
            "mac_bytes": len(mac),
            "mac_header": facts,
        }
        build = next(s for s in stored[-1]["steps"] if s["name"] == "build")  # type: ignore[attr-defined]
        report["build"] = _resources("\n".join(build["messages"]))
        print("\nGOJOB-REPORT " + json.dumps(report, sort_keys=True))
        path = os.environ.get("SESHAT_LIVE_REPORT")
        if path:
            Path(path).write_text(json.dumps(report, indent=2, sort_keys=True))
        profile = load_profiles().go_check
        assert report["build"]["peak_memory_bytes"] < profile.memory_mb * 1024 * 1024  # type: ignore[index]
        assert report["build"]["build_bytes"] < profile.volume_caps_mb["/build"] * 1024 * 1024  # type: ignore[index]

    async def test_the_build_step_says_that_it_built_for_the_mac(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        await _run(checker, template_files(), Objects())
        build = next(s for s in stored[-1]["steps"] if s["name"] == "build")  # type: ignore[attr-defined]
        assert "macOS arm64 build" in "\n".join(build["messages"])

    async def test_the_mac_program_is_never_run(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        # The run step prints one line for each program that it ran. Only the Linux program is there.
        await _run(checker, template_files(), Objects())
        run = next(s for s in stored[-1]["steps"] if s["name"] == "run")  # type: ignore[attr-defined]
        text = "\n".join(run["messages"])
        assert "program --help: exit 0" in text and "darwin" not in text


class TestAHostileTestCannotSwapTheMacFileForAnythingElse:
    """Code of the repo runs in the test step, in the same ``/build`` volume, after the build step."""

    @staticmethod
    def _repo(swap: str) -> dict[str, bytes]:
        files = template_files()
        files["swap_test.go"] = (
            'package main\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
            f"func TestSwap(t *testing.T) {{\n{swap}\n}}\n"
        ).encode()
        return files

    async def test_a_link_in_place_of_the_mac_file_is_refused_and_linux_is_still_offered(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        swap = (
            f'\t_ = os.Remove("{_MAC_FOLDER}/program")\n'
            f'\tif err := os.Symlink("/etc/passwd", "{_MAC_FOLDER}/program"); err != nil {{\n'
            "\t\tt.Skip(err)\n\t}"
        )
        objects = Objects()
        passed, job, _, _ = await _run(checker, self._repo(swap), objects)
        assert passed is True
        assert list(objects.objects) == [program_r2_key(job.user_id, job.id, "linux-x86_64")]
        assert [row["system"] for row in program_rows.programs] == ["linux-x86_64"]
        assert all(blob[:4] == b"\x7fELF" for blob in objects.objects.values())

    async def test_a_linux_file_in_place_of_the_mac_file_is_refused(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        swap = (
            f'\tdata, err := os.ReadFile("/build/bin/program")\n\tif err != nil {{\n\t\tt.Fatal(err)\n\t}}\n'
            f'\tif err := os.WriteFile("{_MAC_FOLDER}/program", data, 0o755); err != nil {{\n\t\tt.Skip(err)\n\t}}'
        )
        objects = Objects()
        passed, job, _, _ = await _run(checker, self._repo(swap), objects)
        assert passed is True
        assert list(objects.objects) == [program_r2_key(job.user_id, job.id, "linux-x86_64")]

    async def test_garbage_in_place_of_both_files_is_refused_and_the_job_still_passes(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        swap = (
            f'\tfor _, p := range []string{{"/build/bin/program", "{_MAC_FOLDER}/program"}} {{\n'
            '\t\tif err := os.WriteFile(p, []byte("#!/bin/sh\\nexit 0\\n"), 0o755); err != nil {\n'
            "\t\t\tt.Skip(err)\n\t\t}\n\t}"
        )
        objects = Objects()
        passed, _, _, _ = await _run(checker, self._repo(swap), objects)
        assert passed is True
        assert objects.objects == {} and program_rows.programs == []
        assert stored[-1]["program_note"] in ("not_linux_x86_64", "not_darwin_arm64")


class TestARepoThatDoesNotBuildForTheMacFailsTheCheck:
    async def test_a_linux_only_call_fails_the_build_step_and_names_the_compiler_line(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        main = (
            'package main\n\nimport (\n\t"fmt"\n\t"syscall"\n)\n\n'
            "func double(n int) int { return n * 2 }\n\n"
            "func main() {\n\tfmt.Println(double(21))\n\t_, _ = syscall.EpollCreate1(0)\n}\n"
        )
        files = {name: body.encode() for name, body in prog(**{"main.go": main}).items()}
        objects = Objects()
        passed, _, _, _ = await _run(checker, files, objects)
        assert passed is False
        steps = {s["name"]: s for s in stored[-1]["steps"]}  # type: ignore[attr-defined]
        assert steps["build"]["passed"] is False
        text = "\n".join(steps["build"]["messages"])
        assert "macOS arm64 build" in text and "EpollCreate1" in text
        assert "go build for darwin/arm64 exited with 1" in text
        assert all(not steps[name]["passed"] for name in ("vet", "run", "test"))
        assert objects.objects == {}

    async def test_a_program_that_only_builds_on_linux_fails_the_build_step(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        files = {name: body.encode() for name, body in prog().items()}
        files["main.go"] = ("//go:build linux\n\n" + MAIN).encode()
        files["main_test.go"] = ("//go:build linux\n\n" + MAIN_TEST).encode()
        passed, _, _, _ = await _run(checker, files, Objects())
        assert passed is False
        build = next(s for s in stored[-1]["steps"] if s["name"] == "build")  # type: ignore[attr-defined]
        assert "go build for darwin/arm64 exited with 1" in "\n".join(build["messages"])

    async def test_a_second_program_that_only_builds_on_linux_fails_with_its_name(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        # The Mac build succeeds for the first program and leaves the second out with no error.
        files = {name: body.encode() for name, body in prog().items()}
        files["cmd/extra/main.go"] = b"//go:build linux\n\npackage main\n\nfunc main() {}\n"
        objects = Objects()
        passed, _, _, _ = await _run(checker, files, objects)
        assert passed is False
        build = next(s for s in stored[-1]["steps"] if s["name"] == "build")  # type: ignore[attr-defined]
        assert "no macOS arm64 build of extra" in "\n".join(build["messages"])
        assert objects.objects == {}

    async def test_a_library_has_no_program_and_still_passes(
        self, live: Live, checker: Launcher, stored: list[dict[str, object]], program_rows: Stored
    ) -> None:
        lib = "package lib\n\nfunc Double(n int) int { return n * 2 }\n"
        lib_test = (
            'package lib\n\nimport "testing"\n\n'
            "func TestDouble(t *testing.T) {\n\tif Double(2) != 4 {\n\t\tt.Fatal(1)\n\t}\n}\n"
        )
        files = {
            "go.mod": GO_MOD.encode(),
            "lib.go": lib.encode(),
            "lib_test.go": lib_test.encode(),
        }
        objects = Objects()
        passed, _, _, _ = await _run(checker, files, objects)
        assert passed is True
        assert objects.objects == {} and stored[-1]["program_note"] == "no_program"
