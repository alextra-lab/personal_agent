# ruff: noqa: D101, D102, D103, D107, F811
"""A passed Rust check stores the program for download (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).

No database and no Docker are needed. The checker, the object store and the job store are fakes.
The tests drive the real pipeline method ``_check_toolchain``, the real fence and the real parser of
the tar. What the fake checker prints for ``docker cp`` is treated as untrusted, as in production.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import tarfile
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import pytest

from personal_agent.dev_agent import repo_pipeline
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_agent.launcher import BytesResult
from personal_agent.dev_agent.program_file import (
    MAX_PROGRAM_BYTES,
    TAR_OVERHEAD_BYTES,
    program_r2_key,
)
from personal_agent.dev_agent.toolchain_check import (
    GO_SPEC,
    RUST_SPEC,
    TOOLCHAIN_SPECS,
    ToolchainCheckSetup,
    rust_check_result,
)
from personal_agent.exceptions import DevAgentLaunchError, LeaseLostError
from personal_agent.storage.artifact_store import ArtifactStoreError

from .delivery_fakes import FakePythonChecker
from .test_fre1965_rust_check import (  # noqa: F401
    COMMIT,
    GOOD_FILES,
    SETUP,
    FakeMirror,
    FakeRustChecker,
    RecordingFence,
    _job,
    _pipeline,
    stored,
)

pytestmark = pytest.mark.asyncio

NOT_FOUND = BytesResult(
    1,
    b"",
    "Error response from daemon: Could not find the file /build/target/debug/prog in container x",
)


def _elf(*, machine: int = 62, glibc: str | None = "GLIBC_2.34") -> bytes:
    """A small ELF64 file with a version-needs table that names ``glibc``."""
    names = ["libc.so.6"] + ([glibc] if glibc else [])
    strtab = b"\x00" + b"".join(n.encode() + b"\x00" for n in names)
    offsets, pos = {}, 1
    for name in names:
        offsets[name] = pos
        pos += len(name) + 1
    aux = struct.pack("<IHHII", 0, 0, 2, offsets[glibc], 0) if glibc else b""
    verneed = struct.pack("<HHIII", 1, 1 if glibc else 0, offsets["libc.so.6"], 16, 0) + aux
    verneed_offset = 64
    strtab_offset = verneed_offset + len(verneed)
    shoff = (strtab_offset + len(strtab) + 7) & ~7

    def section(kind: int, offset: int, size: int, link: int, info: int) -> bytes:
        return struct.pack("<IIQQQQIIQQ", 0, kind, 0, 0, offset, size, link, info, 8, 0)

    sections = (
        section(0, 0, 0, 0, 0)
        + section(0x6FFFFFFE, verneed_offset, len(verneed), 2, 1)
        + section(3, strtab_offset, len(strtab), 0, 0)
    )
    ident = b"\x7fELF" + bytes([2, 1, 1]) + b"\x00" * 9
    header = ident + struct.pack(
        "<HHIQQQIHHHHHH", 3, machine, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 3, 0
    )
    image = header + verneed + strtab
    return image + b"\x00" * (shoff - len(image)) + sections


def _tar(name: str, data: bytes, kind: bytes = tarfile.REGTYPE, link: str = "") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.linkname = link
        if kind == tarfile.REGTYPE:
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        else:
            tar.addfile(info)
    return out.getvalue()


class ProgramChecker(FakeRustChecker):
    """The Rust fake, plus the read of the check volume. ``copied`` is what ``docker cp`` prints."""

    def __init__(self, copied: BytesResult | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.copied = copied if copied is not None else BytesResult(0, _tar("prog", _elf()), "")
        self.copies: list[tuple[str, str, int]] = []
        self.order: list[str] = []

    async def run_toolchain_step(  # type: ignore[no-untyped-def]
        self, job_id, kind, setup, step, timeout
    ) -> BytesResult:
        self.order.append(step)
        return await super().run_toolchain_step(job_id, kind, setup, step, timeout)

    async def copy_toolchain_file(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, path: str, max_stdout: int
    ) -> BytesResult:
        self.order.append("copy")
        self.copies.append((kind, path, max_stdout))
        return self.copied

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        self.order.append("remove")
        await super().remove_toolchain_check(job_id, kind)


class FakeObjects:
    """The object store: it records puts and deletes, and can be made to fail."""

    def __init__(self, *, put_error: Exception | None = None) -> None:
        self.put_error = put_error
        self.objects: dict[str, bytes] = {}
        self.calls: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    async def put(self, *, r2_key: str, content: bytes, content_type: str, **extra: Any) -> None:
        if self.put_error is not None:
            raise self.put_error
        self.objects[r2_key] = content
        self.calls.append({"r2_key": r2_key, "content_type": content_type, **extra})

    async def delete(self, r2_key: str, *, trace_id: str | None = None) -> None:
        self.deleted.append(r2_key)
        self.objects.pop(r2_key, None)


class Rows:
    """What ``JobStore.record_program`` was asked to store."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.error: Exception | None = None


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> Rows:
    seen = Rows()

    async def record_program(conn: object, lease: object, **fields: Any) -> None:
        if seen.error is not None:
            raise seen.error
        seen.rows.append(fields)

    monkeypatch.setattr(repo_pipeline.JobStore, "record_program", staticmethod(record_program))
    return seen


async def _run(
    checker: ProgramChecker,
    objects: FakeObjects | None,
    *,
    kind: str = "rust",
    files: Mapping[str, bytes] = GOOD_FILES,
    job: DevJob | None = None,
) -> tuple[bool, RecordingFence]:
    pipeline = _pipeline(checker, FakeMirror(files))
    pipeline._programs = objects
    fence = RecordingFence()
    passed = await pipeline._toolchain_check(kind)(job or _job(kind), COMMIT, fence)  # type: ignore[arg-type]
    return passed, fence


class TestAPassedCheckStoresTheProgram:
    async def test_the_program_is_read_from_the_check_volume_and_stored_with_its_hash(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        elf = _elf(glibc="GLIBC_2.34")
        checker = ProgramChecker(BytesResult(0, _tar("prog", elf), ""))
        objects, job = FakeObjects(), _job()

        passed, _ = await _run(checker, objects, job=job)

        assert passed is True
        # The file is read from the build folder of the check, by the name of the package.
        assert checker.copies == [
            ("rust", "/build/target/debug/prog", MAX_PROGRAM_BYTES + TAR_OVERHEAD_BYTES)
        ]
        key = program_r2_key(job.user_id, job.id, "linux-x86_64")
        assert objects.objects == {key: elf}
        (put,) = objects.calls
        assert put["content_type"] == "application/octet-stream"
        assert put["content_disposition"] == 'attachment; filename="prog-linux-x86_64"'
        (row,) = rows.rows
        assert row == {
            "system": "linux-x86_64",
            "file_name": "prog-linux-x86_64",
            "size_bytes": len(elf),
            "sha256": hashlib.sha256(elf).hexdigest(),
            "libc_floor": "2.34",
        }
        (body,) = stored
        assert body["passed"] is True and "program_note" not in body

    async def test_the_stored_bytes_have_the_hash_of_the_bytes_that_the_check_made(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        """AC 2: the object, the row and the check output agree on one hash."""
        elf = _elf()
        checker = ProgramChecker(BytesResult(0, _tar("prog", elf), ""))
        objects, job = FakeObjects(), _job()
        await _run(checker, objects, job=job)
        (stored_bytes,) = objects.objects.values()
        assert hashlib.sha256(stored_bytes).hexdigest() == rows.rows[0]["sha256"]
        assert stored_bytes == elf

    async def test_the_read_happens_after_every_step_and_before_the_volume_is_removed(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        checker = ProgramChecker()
        await _run(checker, FakeObjects())
        assert checker.order == ["build", "run", "test", "clippy", "copy", "remove"]

    async def test_the_read_and_the_store_are_fenced_actions(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        _, fence = await _run(ProgramChecker(), FakeObjects())
        names = [a for a, _ in fence.actions]
        assert names[-4:] == [
            "rust_program_read",
            "rust_program_store",
            "toolchain_check_cleanup",
            "record_check",
        ]

    async def test_a_repo_with_more_than_one_binary_offers_the_one_named_like_the_package(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        files = {
            **GOOD_FILES,
            "Cargo.toml": b'[package]\nname = "tool"\nversion = "0.1.0"\n\n'
            b'[[bin]]\nname = "a-helper"\npath = "src/bin/a.rs"\n',
        }
        checker = ProgramChecker(BytesResult(0, _tar("tool", _elf()), ""))
        await _run(checker, FakeObjects(), files=files)
        assert checker.copies[0][1] == "/build/target/debug/tool"
        assert rows.rows[0]["file_name"] == "tool-linux-x86_64"


class TestNoDownloadAndTheJobStillPasses:
    @pytest.mark.parametrize("step", ["fetch", "build", "run", "test", "clippy"])
    async def test_a_failed_check_reads_and_stores_nothing(
        self, stored: list[dict[str, object]], rows: Rows, step: str
    ) -> None:
        checker, objects = ProgramChecker(failing=frozenset({step})), FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is False
        assert checker.copies == [] and objects.calls == [] and rows.rows == []

    async def test_a_library_has_no_program_and_the_check_still_passes(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        checker, objects = ProgramChecker(NOT_FOUND), FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is True
        assert objects.calls == [] and rows.rows == []
        assert stored[0]["passed"] is True and stored[0]["program_note"] == "no_program"

    @pytest.mark.parametrize(
        "toml",
        [b'[workspace]\nmembers = ["a"]\n', b"not toml [", b'[package]\nname = "../x"\n'],
    )
    async def test_a_manifest_with_no_usable_package_name_reads_nothing(
        self, stored: list[dict[str, object]], rows: Rows, toml: bytes
    ) -> None:
        checker, objects = ProgramChecker(), FakeObjects()
        passed, _ = await _run(checker, objects, files={**GOOD_FILES, "Cargo.toml": toml})
        assert passed is True
        assert checker.copies == [] and objects.calls == []
        assert stored[0]["program_note"] == "no_program"

    @pytest.mark.parametrize(
        ("copied", "note"),
        [
            (BytesResult(0, _tar("prog", b"x", tarfile.SYMTYPE, "/etc/shadow"), ""), "not_a_program"),
            (BytesResult(0, _tar("prog", b"x", tarfile.LNKTYPE, "other"), ""), "not_a_program"),
            (BytesResult(0, _tar("prog", b"x", tarfile.CHRTYPE), ""), "not_a_program"),
            (BytesResult(0, _tar("other", _elf()), ""), "not_a_program"),
            (BytesResult(0, b"not a tar at all", ""), "not_a_program"),
            (BytesResult(0, _tar("prog", b"#!/bin/sh\nexit 0\n"), ""), "not_linux_x86_64"),
            (BytesResult(0, _tar("prog", _elf(machine=183)), ""), "not_linux_x86_64"),
            (BytesResult(125, b"", "output passed 67174400 bytes"), "too_large"),
            (BytesResult(2, b"", "daemon error"), "unavailable"),
            (BytesResult(1, b"", "No such container: x"), "unavailable"),
        ],
        ids=[
            "symlink", "hardlink", "device", "wrong-name", "garbage", "script", "arm64",
            "too-large", "docker-error", "no-container",
        ],
    )  # fmt: skip
    async def test_an_untrusted_output_that_is_not_a_program_is_never_stored(
        self, stored: list[dict[str, object]], rows: Rows, copied: BytesResult, note: str
    ) -> None:
        checker, objects = ProgramChecker(copied), FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is True, "a program that cannot be offered never fails the job"
        assert objects.calls == [] and rows.rows == []
        assert stored[0]["program_note"] == note

    async def test_a_docker_failure_on_the_read_is_no_download_not_a_failed_job(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        class Down(ProgramChecker):
            async def copy_toolchain_file(self, *args: Any, **kwargs: Any) -> BytesResult:
                raise DevAgentLaunchError("docker is down")

        passed, _ = await _run(Down(), FakeObjects())
        assert passed is True
        assert stored[0]["program_note"] == "unavailable"

    async def test_an_object_store_failure_is_no_download_and_no_row(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        objects = FakeObjects(put_error=ArtifactStoreError("R2 put failed"))
        passed, _ = await _run(ProgramChecker(), objects)
        assert passed is True
        assert rows.rows == [] and stored[0]["program_note"] == "unavailable"

    async def test_no_object_store_is_no_download(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        passed, _ = await _run(ProgramChecker(), None)
        assert passed is True
        assert rows.rows == [] and stored[0]["program_note"] == "unavailable"

    async def test_a_row_that_fails_to_write_takes_its_object_back(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        rows.error = asyncpg.PostgresError("seeded")
        objects, job = FakeObjects(), _job()
        passed, _ = await _run(ProgramChecker(), objects, job=job)
        assert passed is True
        assert objects.objects == {}, "no object is left that no row names"
        assert objects.deleted == [program_r2_key(job.user_id, job.id, "linux-x86_64")]
        assert stored[0]["program_note"] == "unavailable"

    async def test_a_lost_lease_is_not_swallowed(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        rows.error = LeaseLostError("lost")
        objects = FakeObjects()
        with pytest.raises(LeaseLostError):
            await _run(ProgramChecker(), objects)
        assert objects.objects == {}


class TestOtherKindsDoNotChange:
    async def test_only_rust_has_a_program_system_today(self) -> None:
        assert RUST_SPEC.program_system == "linux-x86_64"
        assert RUST_SPEC.program_dir == "/build/target/debug"
        assert GO_SPEC.program_system is None and GO_SPEC.program_dir is None
        assert set(TOOLCHAIN_SPECS) == {"rust", "go"}

    async def test_a_passed_go_check_reads_nothing(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        checker, objects = ProgramChecker(), FakeObjects()
        files = {"go.mod": b"module x\n", "go.sum": b"", "main.go": b"package main\n"}
        passed, _ = await _run(checker, objects, kind="go", files=files)
        assert passed is True
        assert checker.copies == [] and objects.calls == [] and rows.rows == []
        assert "program_note" not in stored[0]

    async def test_a_python_check_never_touches_the_program_path(
        self, rows: Rows, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Python(FakePythonChecker):
            copy_toolchain_file = AsyncMock(
                side_effect=AssertionError("a Python job reads no file")
            )

        async def record(conn: object, lease: object, **fields: str) -> None:
            return None

        monkeypatch.setattr(repo_pipeline.JobStore, "record", staticmethod(record))
        objects = FakeObjects()
        checker = Python()
        pipeline = _pipeline(checker, FakeMirror({"pyproject.toml": b"P", "uv.lock": b"L"}))
        pipeline._programs = objects
        passed = await pipeline._toolchain_check("python")(_job("python"), COMMIT, RecordingFence())  # type: ignore[arg-type]
        assert passed is True
        Python.copy_toolchain_file.assert_not_called()
        assert objects.calls == [] and rows.rows == []


class TestTheStoredResult:
    def test_the_note_is_in_the_json_only_when_there_is_one(self) -> None:
        none = rust_check_result(SETUP, []).to_json()
        assert "program_note" not in none
        from personal_agent.dev_agent.toolchain_check import toolchain_check_result

        noted = toolchain_check_result(RUST_SPEC, SETUP, [], program_note="too_large").to_json()
        assert noted["program_note"] == "too_large"
        json.dumps(noted)
