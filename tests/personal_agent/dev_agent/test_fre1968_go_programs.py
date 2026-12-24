# ruff: noqa: D101, D102, D103, D107, F401, F811
"""A passed Go check offers two programs: Linux x86-64 and macOS arm64 (ADR-0159 Amendment 2, B8; FRE-1968).

No Docker and no database are needed. The rules for the file are the pure functions of
``program_file.py``. The pipeline tests use the real method ``_check_toolchain`` with fake checker,
object store and job store, as ``test_fre1975_program_pipeline.py`` does. What the fake checker prints
for ``docker cp`` is untrusted, as in production. The real containers are in
``test_fre1968_go_job_live.py``.
"""

from __future__ import annotations

import hashlib
import struct
import tarfile
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import pytest

from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_agent.launcher import BytesResult
from personal_agent.dev_agent.program_file import (
    KNOWN_SYSTEMS,
    SYSTEM_DARWIN_ARM64,
    SYSTEM_LINUX_X86_64,
    ProgramRejected,
    build_program,
    download_file_name,
    go_program_name,
    macho_arm64_check,
    program_r2_key,
)
from personal_agent.dev_agent.toolchain_check import GO_SPEC, RUST_SPEC, ToolchainCheckSetup

from .test_fre1965_rust_check import COMMIT, FakeMirror, RecordingFence, _job, _pipeline, stored
from .test_fre1975_program_file import _file, _tar
from .test_fre1975_program_pipeline import (
    NOT_FOUND,
    FakeObjects,
    ProgramChecker,
    Rows,
    _elf,
    rows,
)
from .test_fre1975_program_pipeline import _tar as _one_tar

pytestmark = pytest.mark.asyncio

GO_MOD = b"module example.com/hello\n\ngo 1.22\n"
GO_FILES: dict[str, bytes] = {"go.mod": GO_MOD, "go.sum": b"", "main.go": b"package main\n"}

_MH_MAGIC_64 = 0xFEEDFACF
_CPU_TYPE_ARM64 = 0x0100000C
_CPU_TYPE_X86_64 = 0x01000007
_MH_EXECUTE, _MH_DYLIB = 2, 6
_LC_SEGMENT_64, _LC_CODE_SIGNATURE = 0x19, 0x1D


def _macho(
    *,
    magic: int = _MH_MAGIC_64,
    cpu: int = _CPU_TYPE_ARM64,
    sub: int = 0,
    filetype: int = _MH_EXECUTE,
    signature: bool = True,
    sig_offset: int | None = None,
    sig_size: int = 64,
    ncmds: int | None = None,
    pad: int = 256,
) -> bytes:
    """Return a small Mach-O 64 file: one segment command, and a code-signature command if asked."""
    segment = struct.pack("<II", _LC_SEGMENT_64, 72) + b"\x00" * 64
    commands = segment
    count = 1
    body_end = 32 + 72 + 16 + pad
    if signature:
        offset = body_end if sig_offset is None else sig_offset
        commands += struct.pack("<IIII", _LC_CODE_SIGNATURE, 16, offset, sig_size)
        count += 1
    header = struct.pack(
        "<IIIIIIII",
        magic,
        cpu,
        sub,
        filetype,
        count if ncmds is None else ncmds,
        len(commands),
        0x200004,
        0,
    )
    image = header + commands
    image += b"\x00" * (body_end - len(image))
    return image + b"\xfa\xde\x0c\xc0" + b"\x00" * (sig_size - 4)


class TestTheRuleForTheNameOfAGoProgram:
    @pytest.mark.parametrize(
        ("go_mod", "name"),
        [
            (b"module example.com/hello\n\ngo 1.22\n", "hello"),
            (b"module example.com/team/word-count\n", "word-count"),
            (b"module example.com/hello/v2\n", "hello"),
            (b"module example.com/hello/v12\n", "hello"),
            (b'module "example.com/hello"\n', "hello"),
            (b"module example.com/hello // the program\n", "hello"),
            (b"// a comment first\n\nmodule   example.com/tool_2\r\n", "tool_2"),
            (b"module hello\n", "hello"),
        ],
    )
    def test_the_name_is_the_last_element_of_the_module_path(
        self, go_mod: bytes, name: str
    ) -> None:
        assert go_program_name(go_mod) == name

    @pytest.mark.parametrize(
        "go_mod",
        [
            None,
            b"",
            b"go 1.22\n",
            b"module (\n\texample.com/hello\n)\n",
            b"module example.com/hello world\n",
            b"module example.com/.hidden\n",
            b"module example.com/v2\n",
            b"module example.com/h$llo\n",
            b"module example.com/" + b"a" * 65 + b"\n",
            b"\xff\xfe module x\n",
            b"module gopkg.in/yaml.v3\n",
        ],
    )
    def test_a_module_with_no_plain_name_offers_no_program(self, go_mod: bytes | None) -> None:
        assert go_program_name(go_mod) is None

    def test_the_download_names_keep_the_two_systems_apart(self) -> None:
        assert download_file_name("hello", SYSTEM_LINUX_X86_64) == "hello-linux-x86_64"
        assert download_file_name("hello", SYSTEM_DARWIN_ARM64) == "hello-darwin-arm64"

    def test_the_object_keys_of_the_two_systems_differ_and_are_built_from_ids(self) -> None:
        user, job = UUID(int=1), UUID(int=2)
        a = program_r2_key(user, job, SYSTEM_LINUX_X86_64)
        b = program_r2_key(user, job, SYSTEM_DARWIN_ARM64)
        assert a != b and b.endswith("/darwin-arm64")


class TestTheMachOCheck:
    def test_a_signed_arm64_executable_is_accepted(self) -> None:
        macho_arm64_check(_macho())

    @pytest.mark.parametrize("sub", [0, 1])
    def test_the_two_plain_arm64_subtypes_are_accepted(self, sub: int) -> None:
        macho_arm64_check(_macho(sub=sub))

    def test_the_known_systems_hold_the_mac(self) -> None:
        assert SYSTEM_DARWIN_ARM64 == "darwin-arm64"
        assert KNOWN_SYSTEMS == {SYSTEM_LINUX_X86_64, SYSTEM_DARWIN_ARM64}

    @pytest.mark.parametrize(
        ("data", "why"),
        [
            (b"", "empty"),
            (b"\xcf\xfa\xed\xfe" + b"\x00" * 10, "short header"),
            (_macho(magic=0xFEEDFACE), "32-bit"),
            (_macho(magic=0xCAFEBABE), "universal (fat) file"),
            (_macho(magic=0xBEBAFECA), "universal (fat) file, other order"),
            (_macho(cpu=_CPU_TYPE_X86_64), "x86-64 Mach-O"),
            (_macho(cpu=0x0100000C | 0x00000000, sub=2), "arm64e"),
            (_macho(sub=0x80000000), "pointer-auth capability bits"),
            (_macho(filetype=_MH_DYLIB), "a library"),
            (_macho(filetype=1), "an object file"),
            (_macho(signature=False), "no signature: Apple silicon kills it"),
            (_macho(sig_size=0), "empty signature"),
            (_macho(sig_offset=10**6), "signature beyond the file"),
            (_macho(ncmds=5000), "more commands than the cap"),
            (_macho(ncmds=3), "a command count beyond the data"),
            (b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 100, "an ELF file"),
            (b"#!/bin/sh\nexit 0\n" * 10, "a script"),
        ],
    )
    def test_everything_else_is_refused(self, data: bytes, why: str) -> None:
        with pytest.raises(ProgramRejected) as refused:
            macho_arm64_check(data)
        assert refused.value.code == "not_darwin_arm64", why

    def test_a_command_size_that_runs_past_the_commands_is_refused_not_raised(self) -> None:
        data = bytearray(_macho())
        struct.pack_into("<I", data, 32 + 4, 10**6)  # the size of the first command
        with pytest.raises(ProgramRejected) as refused:
            macho_arm64_check(bytes(data))
        assert refused.value.code == "not_darwin_arm64"

    def test_a_command_with_size_zero_cannot_loop_forever(self) -> None:
        data = bytearray(_macho())
        struct.pack_into("<I", data, 32 + 4, 0)
        with pytest.raises(ProgramRejected):
            macho_arm64_check(bytes(data))


class TestTheWholeMacProgram:
    def test_the_bytes_that_come_out_of_the_tar_are_hashed_and_named_for_the_mac(self) -> None:
        mach = _macho()
        program = build_program("hello", SYSTEM_DARWIN_ARM64, _tar(_file("hello", mach)))
        assert program.system == "darwin-arm64"
        assert program.file_name == "hello-darwin-arm64"
        assert program.content == mach
        assert program.sha256 == hashlib.sha256(mach).hexdigest()
        assert program.libc_floor is None

    def test_an_elf_file_is_not_a_mac_program(self) -> None:
        with pytest.raises(ProgramRejected) as refused:
            build_program("hello", SYSTEM_DARWIN_ARM64, _tar(_file("hello", _elf())))
        assert refused.value.code == "not_darwin_arm64"

    def test_a_mach_o_file_is_not_a_linux_program(self) -> None:
        with pytest.raises(ProgramRejected) as refused:
            build_program("hello", SYSTEM_LINUX_X86_64, _tar(_file("hello", _macho())))
        assert refused.value.code == "not_linux_x86_64"

    def test_the_tar_rules_hold_for_the_mac_too(self) -> None:
        info = tarfile.TarInfo("hello")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        with pytest.raises(ProgramRejected) as refused:
            build_program("hello", SYSTEM_DARWIN_ARM64, _tar((info, None)))
        assert refused.value.code == "not_a_program"


class GoProgramChecker(ProgramChecker):
    """A checker that gives each path its own ``docker cp`` result."""

    def __init__(self, by_path: Mapping[str, BytesResult] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.by_path = dict(by_path or {})

    async def run_toolchain_step(  # type: ignore[no-untyped-def]
        self, job_id, kind, setup, step, timeout
    ) -> BytesResult:
        return await super().run_toolchain_step(job_id, kind, setup, step, timeout)

    async def copy_toolchain_file(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, path: str, max_stdout: int
    ) -> BytesResult:
        self.order.append("copy")
        self.copies.append((kind, path, max_stdout))
        return self.by_path.get(path, NOT_FOUND)


def _both(
    name: str = "hello", *, linux: bytes | None = None, mac: bytes | None = None
) -> dict[str, BytesResult]:
    return {
        f"/build/bin/{name}": BytesResult(0, _one_tar(name, linux or _elf(glibc=None)), ""),
        f"/build/bin-darwin-arm64/{name}": BytesResult(0, _one_tar(name, mac or _macho()), ""),
    }


async def _run(
    checker: ProgramChecker,
    objects: FakeObjects | None,
    *,
    files: Mapping[str, bytes] = GO_FILES,
    job: DevJob | None = None,
) -> tuple[bool, RecordingFence]:
    pipeline = _pipeline(checker, FakeMirror(files))
    pipeline._programs = objects
    fence = RecordingFence()
    passed = await pipeline._toolchain_check("go")(job or _job("go"), COMMIT, fence)  # type: ignore[arg-type]
    return passed, fence


class TestTheSpecOfTheGoCheck:
    def test_go_offers_linux_and_the_mac_from_two_folders_of_the_check_volume(self) -> None:
        assert [(t.system, t.folder) for t in GO_SPEC.programs] == [
            ("linux-x86_64", "/build/bin"),
            ("darwin-arm64", "/build/bin-darwin-arm64"),
        ]
        assert GO_SPEC.manifest == "go.mod"

    def test_rust_still_offers_one_program_from_its_own_folder(self) -> None:
        assert [(t.system, t.folder) for t in RUST_SPEC.programs] == [
            ("linux-x86_64", "/build/target/debug")
        ]
        assert RUST_SPEC.manifest == "Cargo.toml"

    def test_every_offered_system_has_a_reader(self) -> None:
        for spec in (RUST_SPEC, GO_SPEC):
            assert {t.system for t in spec.programs} <= KNOWN_SYSTEMS


class TestAPassedGoCheckStoresTwoPrograms:
    async def test_both_programs_are_read_from_the_check_volume_and_stored_with_their_hashes(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        linux, mac = _elf(glibc=None), _macho()
        checker = GoProgramChecker(_both(linux=linux, mac=mac))
        objects, job = FakeObjects(), _job("go")

        passed, _ = await _run(checker, objects, job=job)

        assert passed is True
        assert [(k, p) for k, p, _ in checker.copies] == [
            ("go", "/build/bin/hello"),
            ("go", "/build/bin-darwin-arm64/hello"),
        ]
        assert objects.objects == {
            program_r2_key(job.user_id, job.id, "linux-x86_64"): linux,
            program_r2_key(job.user_id, job.id, "darwin-arm64"): mac,
        }
        by_system = {row["system"]: row for row in rows.rows}
        assert set(by_system) == {"linux-x86_64", "darwin-arm64"}
        assert by_system["linux-x86_64"] == {
            "system": "linux-x86_64",
            "file_name": "hello-linux-x86_64",
            "size_bytes": len(linux),
            "sha256": hashlib.sha256(linux).hexdigest(),
            "libc_floor": None,
        }
        assert by_system["darwin-arm64"] == {
            "system": "darwin-arm64",
            "file_name": "hello-darwin-arm64",
            "size_bytes": len(mac),
            "sha256": hashlib.sha256(mac).hexdigest(),
            "libc_floor": None,
        }
        (body,) = stored
        assert body["passed"] is True and "program_note" not in body

    async def test_each_object_is_an_attachment_with_the_name_of_its_system(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        objects = FakeObjects()
        await _run(GoProgramChecker(_both()), objects)
        names = sorted(call["content_disposition"] for call in objects.calls)
        assert names == [
            'attachment; filename="hello-darwin-arm64"',
            'attachment; filename="hello-linux-x86_64"',
        ]
        assert {call["content_type"] for call in objects.calls} == {"application/octet-stream"}

    async def test_the_read_happens_after_every_step_and_before_the_volume_is_removed(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        checker = GoProgramChecker(_both())
        await _run(checker, FakeObjects())
        assert checker.order == ["build", "vet", "run", "test", "copy", "copy", "remove"]

    async def test_a_module_with_a_major_version_gets_the_name_without_it(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        files = {**GO_FILES, "go.mod": b"module example.com/team/tool/v3\n"}
        checker = GoProgramChecker(_both("tool"))
        await _run(checker, FakeObjects(), files=files)
        assert [p for _, p, _ in checker.copies] == [
            "/build/bin/tool",
            "/build/bin-darwin-arm64/tool",
        ]

    async def test_a_repo_with_more_than_one_main_package_offers_the_one_named_like_the_module(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        files = {**GO_FILES, "cmd/helper/main.go": b"package main\n", "cmd/hello/main.go": b"x"}
        checker = GoProgramChecker(_both())
        await _run(checker, FakeObjects(), files=files)
        assert [p for _, p, _ in checker.copies] == [
            "/build/bin/hello",
            "/build/bin-darwin-arm64/hello",
        ]
        assert {row["file_name"] for row in rows.rows} == {
            "hello-linux-x86_64",
            "hello-darwin-arm64",
        }


class TestNoDownloadAndTheJobStillPasses:
    @pytest.mark.parametrize("step", ["fetch", "build", "vet", "run", "test"])
    async def test_a_failed_check_reads_and_stores_nothing(
        self, stored: list[dict[str, object]], rows: Rows, step: str
    ) -> None:
        checker, objects = GoProgramChecker(_both(), failing=frozenset({step})), FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is False
        assert checker.copies == [] and objects.calls == [] and rows.rows == []

    async def test_a_library_has_no_program_and_the_check_still_passes(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        checker, objects = GoProgramChecker({}), FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is True
        assert objects.calls == [] and rows.rows == []
        assert stored[0]["passed"] is True and stored[0]["program_note"] == "no_program"

    @pytest.mark.parametrize(
        "go_mod", [b"", b"module (\n\texample.com/x\n)\n", b"module example.com/a$b\n"]
    )
    async def test_a_manifest_with_no_usable_module_name_reads_nothing(
        self, stored: list[dict[str, object]], rows: Rows, go_mod: bytes
    ) -> None:
        checker, objects = GoProgramChecker(_both()), FakeObjects()
        passed, _ = await _run(checker, objects, files={**GO_FILES, "go.mod": go_mod})
        assert passed is True
        assert checker.copies == [] and objects.calls == []
        assert stored[0]["program_note"] == "no_program"

    async def test_a_mac_file_that_is_not_a_mac_program_is_never_stored_and_linux_still_is(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        # The check volume holds an ELF file in the Mac folder, as a repo that tricks the check could make.
        checker = GoProgramChecker(_both(mac=_elf(glibc=None)))
        objects = FakeObjects()
        passed, _ = await _run(checker, objects)
        assert passed is True
        assert [row["system"] for row in rows.rows] == ["linux-x86_64"]
        assert len(objects.objects) == 1
        assert "program_note" not in stored[0]

    async def test_when_no_program_can_be_offered_the_note_names_the_first_reason(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        both = _both(linux=b"#!/bin/sh\n", mac=b"#!/bin/sh\n")
        passed, _ = await _run(GoProgramChecker(both), FakeObjects())
        assert passed is True
        assert rows.rows == [] and stored[0]["program_note"] == "not_linux_x86_64"

    @pytest.mark.parametrize(
        ("copied", "note"),
        [
            (BytesResult(0, _one_tar("hello", b"x", tarfile.SYMTYPE, "/etc/shadow"), ""), "not_a_program"),
            (BytesResult(0, b"not a tar at all", ""), "not_a_program"),
            (BytesResult(125, b"", "output passed 67174400 bytes"), "too_large"),
            (BytesResult(2, b"", "daemon error"), "unavailable"),
        ],
    )  # fmt: skip
    async def test_an_untrusted_output_is_never_stored(
        self, stored: list[dict[str, object]], rows: Rows, copied: BytesResult, note: str
    ) -> None:
        by_path = {
            "/build/bin/hello": copied,
            "/build/bin-darwin-arm64/hello": copied,
        }
        objects = FakeObjects()
        passed, _ = await _run(GoProgramChecker(by_path), objects)
        assert passed is True
        assert objects.calls == [] and rows.rows == []
        assert stored[0]["program_note"] == note

    async def test_an_object_that_a_failed_row_leaves_is_taken_back_for_each_system(
        self, stored: list[dict[str, object]], rows: Rows
    ) -> None:
        import asyncpg  # type: ignore[import-untyped]

        rows.error = asyncpg.PostgresError("seeded")
        objects, job = FakeObjects(), _job("go")
        passed, _ = await _run(GoProgramChecker(_both()), objects, job=job)
        assert passed is True
        assert objects.objects == {}
        assert sorted(objects.deleted) == sorted(
            [
                program_r2_key(job.user_id, job.id, "linux-x86_64"),
                program_r2_key(job.user_id, job.id, "darwin-arm64"),
            ]
        )
        assert stored[0]["program_note"] == "unavailable"
