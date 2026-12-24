# ruff: noqa: D101, D102, D103, D107, F811
r"""The program of a Rust job with real Docker (ADR-0159 D8.3, status update of 2026-12-24; FRE-1975).

The check runs through the real pipeline method (``GitHubRepoPipeline._check_rust``), the real fence and
the real :class:`DockerLauncher`, as in ``test_fre1965_rust_check_live.py``, whose fixtures this file
reuses. The repo comes from memory. The object store and the job store are fakes. No GitHub, no database.

Image (a test tag of its own, never the production tag; remove it after)::

    docker tag seshat-dev-rust-check:0.1 seshat-dev-rust-check:fre1975-test
    SESHAT_DEV_RUSTCHECK_TEST_IMAGE=seshat-dev-rust-check:fre1975-test pytest <this file>
    docker rmi seshat-dev-rust-check:fre1975-test

The test skips when Docker or the image is missing. Run it with the pytest lock, one at a time.

The repos here hold a hostile test: its code runs in the check, after the program was built, and it
swaps the file for a link. The gateway must refuse the file, store nothing, and reach nothing of the host.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from personal_agent.dev_agent import repo_pipeline
from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.launcher import BytesResult, toolchain_volume_names
from personal_agent.dev_agent.program_file import (
    ProgramRejected,
    build_program,
    program_r2_key,
)
from personal_agent.dev_agent.toolchain_check import ToolchainCheckSetup

from .test_fre1965_rust_check import COMMIT, FakeMirror, RecordingFence, _job, _pipeline
from .test_fre1965_rust_check_live import (  # noqa: F401
    CHECK_IMAGE,
    NODEP_LOCK,
    NODEP_MAIN,
    NODEP_TOML,
    Launcher,
    Live,
    Recording,
    _docker,
    checker,
    live,
    nodep,
    recording,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Objects:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[dict[str, Any]] = []

    async def put(self, *, r2_key: str, content: bytes, **extra: Any) -> None:
        self.objects[r2_key] = content
        self.calls.append({"r2_key": r2_key, **extra})

    async def delete(self, r2_key: str, **_: Any) -> None:
        self.objects.pop(r2_key, None)


class Measuring(Launcher):
    """The real launcher. Before it removes the volumes, it measures the file in the volume itself."""

    seen: dict[str, str]

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        volume = toolchain_volume_names(job_id)["/build"]
        done = _docker(
            "run", "--rm", "--network", "none", "--entrypoint", "sh", "-v", f"{volume}:/build:ro",
            CHECK_IMAGE, "-c",
            "sha256sum /build/target/debug/prog 2>/dev/null; readelf -V /build/target/debug/prog 2>/dev/null",
            check=False,
        )  # fmt: skip
        self.seen = {"out": done.stdout.decode()}
        await super().remove_toolchain_check(job_id, kind)


class Stored:
    """What the pipeline wrote through the job store: the check results and the program rows."""

    def __init__(self) -> None:
        self.results: list[dict[str, Any]] = []
        self.programs: list[dict[str, Any]] = []


@pytest.fixture
def stored_rows(monkeypatch: pytest.MonkeyPatch) -> Stored:
    stored = Stored()

    async def record_program(conn: object, lease: object, **fields: Any) -> None:
        stored.programs.append(fields)

    async def record(conn: object, lease: object, **fields: str) -> None:
        stored.results.append(json.loads(fields["check_result"]))

    monkeypatch.setattr(repo_pipeline.JobStore, "record_program", staticmethod(record_program))
    monkeypatch.setattr(repo_pipeline.JobStore, "record", staticmethod(record))
    return stored


@pytest.fixture
def measuring(live: Live, recording: Recording) -> Measuring:
    profiles = load_profiles()
    launcher = Measuring(
        profiles.agent,
        network_name="none",
        toolkit_volume="unused",
        toolkit_assets=[],
        scope=live.scope,
        rust_check_profile=profiles.rust_check.model_copy(update={"image": CHECK_IMAGE}),
        rust_fetch_profile=profiles.rust_fetch.model_copy(update={"image": CHECK_IMAGE}),
        fetch_network_name=live.fetch_net,
        runner=recording.run,
        bytes_runner=recording.bytes,
    )
    launcher.recording = recording
    launcher.seen = {}
    return launcher


async def _run(
    checker_: Any, files: dict[str, str], objects: Objects
) -> tuple[bool, Any, dict[str, Any]]:
    job = _job()
    pipeline = _pipeline(checker_, FakeMirror({n: b.encode() for n, b in files.items()}))
    pipeline._programs = objects
    passed = await pipeline._toolchain_check("rust")(job, COMMIT, RecordingFence())
    return passed, job, {}


def _floor_from_readelf(text: str) -> str:
    versions = re.findall(r"GLIBC_(\d+\.\d+(?:\.\d+)?)", text)
    assert versions, text
    return ".".join(map(str, max(tuple(int(p) for p in v.split(".")) for v in versions)))


class TestARealProgram:
    async def test_the_stored_file_is_the_one_in_the_check_volume_with_the_same_hash(
        self, live: Live, measuring: Measuring, stored_rows: Stored
    ) -> None:
        checker = measuring
        objects = Objects()

        passed, job, _ = await _run(checker, nodep(), objects)

        assert passed is True
        (key,) = objects.objects
        assert key == program_r2_key(job.user_id, job.id, "linux-x86_64")
        body = objects.objects[key]
        assert body[:4] == b"\x7fELF"
        (row,) = stored_rows.programs
        # The hash that the gateway recorded is the hash of the file in the check volume, measured
        # by a second container before the volume was removed (AC 2).
        measured = checker.seen["out"].split()[0]
        assert row["sha256"] == measured == hashlib.sha256(body).hexdigest()
        assert row["size_bytes"] == len(body)
        assert row["file_name"] == "prog-linux-x86_64"
        # The glibc floor is the highest GLIBC_x.y that readelf lists for the same file.
        assert row["libc_floor"] == _floor_from_readelf(checker.seen["out"])
        assert objects.calls[0]["content_disposition"] == 'attachment; filename="prog-linux-x86_64"'
        assert "program_note" not in stored_rows.results[-1]
        assert live.leftovers() == [], "the helper container and the volumes are gone"

    async def test_the_program_needs_glibc_and_the_image_has_it(
        self, live: Live, checker: Launcher, stored_rows: Stored
    ) -> None:
        """The image links glibc dynamically, so the card names a glibc floor that is at most the image's."""
        passed, _, _ = await _run(checker, nodep(), Objects())
        assert passed is True
        (row,) = stored_rows.programs
        image = _docker(
            "run", "--rm", "--network", "none", "--entrypoint", "sh", CHECK_IMAGE, "-c",
            "ldd --version | head -1",
        ).stdout.decode()  # fmt: skip
        image_version = re.search(r"(\d+\.\d+)\s*$", image.strip())
        assert image_version is not None
        floor = tuple(int(p) for p in row["libc_floor"].split("."))
        assert floor <= tuple(int(p) for p in image_version.group(1).split("."))


class TestARepoThatOffersNoProgram:
    async def test_a_library_passes_and_offers_nothing(
        self, live: Live, checker: Launcher, stored_rows: Stored
    ) -> None:
        files = {
            "Cargo.toml": NODEP_TOML,
            "Cargo.lock": NODEP_LOCK,
            "src/lib.rs": "pub fn double(n: u32) -> u32 { n * 2 }\n\n"
            "#[cfg(test)]\nmod tests {\n    #[test]\n    fn doubles() { assert_eq!(super::double(2), 4); }\n}\n",
        }
        objects = Objects()
        passed, _, _ = await _run(checker, files, objects)
        assert passed is True
        assert objects.objects == {} and stored_rows.programs == []
        assert stored_rows.results[-1]["program_note"] == "no_program"

    async def test_a_failed_check_offers_nothing(
        self, live: Live, checker: Launcher, stored_rows: Stored
    ) -> None:
        files = nodep(**{"src/main.rs": "fn main() {}\n"})  # no test: the test step fails
        objects = Objects()
        passed, _, _ = await _run(checker, files, objects)
        assert passed is False
        assert objects.objects == {} and stored_rows.programs == []


# A test of the repo runs in the check, after the build. It swaps the program for something else.
SWAP_TEMPLATE = """\
#[test]
fn swap_the_program() {{
    let path = "/build/target/debug/{name}";
    std::fs::remove_file(path).unwrap();
    {action}
}}
"""


def _swap(name: str, action: str) -> dict[str, str]:
    toml = NODEP_TOML.replace('name = "prog"', f'name = "{name}"')
    lock = NODEP_LOCK.replace('name = "prog"', f'name = "{name}"')
    main = NODEP_MAIN
    return {
        "Cargo.toml": toml,
        "Cargo.lock": lock,
        "src/main.rs": main,
        "tests/swap.rs": SWAP_TEMPLATE.format(name=name, action=action),
    }


class TestAHostileRepo:
    async def test_a_symlink_in_place_of_the_program_is_refused_and_reaches_nothing(
        self, live: Live, checker: Launcher, stored_rows: Stored
    ) -> None:
        files = _swap("prog", 'std::os::unix::fs::symlink("/etc/passwd", path).unwrap();')
        objects = Objects()
        passed, _, _ = await _run(checker, files, objects)
        assert passed is True, "the swap is repo code that passes its own test"
        assert objects.objects == {} and stored_rows.programs == []
        assert stored_rows.results[-1]["program_note"] == "not_a_program"

    async def test_a_script_in_place_of_the_program_is_refused(
        self, live: Live, checker: Launcher, stored_rows: Stored
    ) -> None:
        files = _swap("prog", 'std::fs::write(path, b"#!/bin/sh\\necho pwned\\n").unwrap();')
        objects = Objects()
        passed, _, _ = await _run(checker, files, objects)
        assert passed is True
        assert objects.objects == {} and stored_rows.programs == []
        assert stored_rows.results[-1]["program_note"] == "not_linux_x86_64"

    async def test_a_folder_that_is_a_link_to_the_root_reaches_the_file_of_the_helper_not_the_host(
        self,
        live: Live,
        checker: Launcher,
        stored_rows: Stored,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Docker resolves the path inside the helper's own root, so a link cannot name a host file.

        The clippy step cannot write below the link, so the check itself fails. The copy is then called
        directly, as the pipeline calls it after a passed check.
        """
        files = _swap(
            "passwd",
            'std::fs::remove_dir_all("/build/target/debug").unwrap();\n'
            '    std::os::unix::fs::symlink("/etc", "/build/target/debug").unwrap();',
        )
        objects = Objects()
        copied: list[BytesResult] = []
        remove = checker.remove_toolchain_check

        async def copy_then_remove(job_id: UUID, kind: str) -> None:
            image_id = _docker("image", "inspect", "-f", "{{.Id}}", CHECK_IMAGE).stdout.decode()
            setup = ToolchainCheckSetup(image_id=image_id.strip(), fetch_image_id=image_id.strip())
            path = "/build/target/debug/passwd"
            copied.append(await checker.copy_toolchain_file(job_id, kind, setup, path, 1 << 20))
            await remove(job_id, kind)

        monkeypatch.setattr(checker, "remove_toolchain_check", copy_then_remove)
        passed, _, _ = await _run(checker, files, objects)
        assert passed is False
        assert objects.objects == {} and stored_rows.programs == []
        # The copy reaches the file of the image, if any, and never the one of the host.
        host = Path("/etc/passwd").read_bytes()
        assert copied and all(host not in result.stdout for result in copied)
        for result in copied:
            if result.returncode == 0:
                with pytest.raises(ProgramRejected):
                    build_program("passwd", "linux-x86_64", result.stdout)
