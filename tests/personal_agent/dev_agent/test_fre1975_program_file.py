# ruff: noqa: D101, D102, D103
"""The program file of a Rust job: what the gateway accepts from the check container (FRE-1975).

No Docker and no database are needed. The tar is what ``docker cp`` prints for one path of the check
volume. Its content is untrusted: the tests feed it links, devices, second members, wrong names, wrong
sizes and a file that is no program, and each one must be refused.
"""

from __future__ import annotations

import hashlib
import io
import struct
import tarfile
from uuid import uuid4

import pytest

from personal_agent.dev_agent.program_file import (
    MAX_PROGRAM_BYTES,
    SYSTEM_LINUX_X86_64,
    ProgramRejected,
    build_program,
    download_file_name,
    libc_floor,
    program_name,
    program_r2_key,
    read_single_file,
)

SHT_NULL, SHT_STRTAB, SHT_GNU_VERNEED = 0, 3, 0x6FFFFFFE


def _elf(
    *, machine: int = 62, klass: int = 2, data: int = 1, kind: int = 3, needs: tuple[str, ...] = ()
) -> bytes:
    """Return a small ELF64 file with a ``.gnu.version_r`` section that names ``needs``."""
    strtab = b"\x00" + b"".join(n.encode() + b"\x00" for n in ("libc.so.6", *needs))
    offsets, pos = {}, 1
    for name in ("libc.so.6", *needs):
        offsets[name] = pos
        pos += len(name) + 1
    aux = b""
    for index, name in enumerate(needs):
        last = index == len(needs) - 1
        aux += struct.pack("<IHHII", 0, 0, 2, offsets[name], 0 if last else 16)
    verneed = struct.pack("<HHIII", 1, len(needs), offsets["libc.so.6"], 16, 0) + aux
    body_offset = 64
    verneed_offset = body_offset
    strtab_offset = verneed_offset + len(verneed)
    shoff = strtab_offset + len(strtab)
    shoff += -shoff % 8

    def section(kind_: int, offset: int, size: int, link: int, info: int) -> bytes:
        return struct.pack("<IIQQQQIIQQ", 0, kind_, 0, 0, offset, size, link, info, 8, 0)

    sections = (
        section(SHT_NULL, 0, 0, 0, 0)
        + section(SHT_GNU_VERNEED, verneed_offset, len(verneed), 2, 1)
        + section(SHT_STRTAB, strtab_offset, len(strtab), 0, 0)
    )
    ident = b"\x7fELF" + bytes([klass, data, 1]) + b"\x00" * 9
    header = ident + struct.pack(
        "<HHIQQQIHHHHHH", kind, machine, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 3, 0
    )
    assert len(header) == 64
    image = header + verneed + strtab
    return image + b"\x00" * (shoff - len(image)) + sections


def _tar(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return out.getvalue()


def _file(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o755
    return info, data


def _special(name: str, kind: bytes, target: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info, None


class TestTheFileName:
    @pytest.mark.parametrize("name", ["prog", "my-tool", "tool_2", "A1"])
    def test_a_package_name_is_taken(self, name: str) -> None:
        text = f'[package]\nname = "{name}"\nversion = "0.1.0"\n'.encode()
        assert program_name(text) == name

    @pytest.mark.parametrize(
        "text",
        [
            b"",
            b"not toml [",
            b'[workspace]\nmembers = ["a"]\n',
            b'[package]\nname = "../etc/passwd"\n',
            b'[package]\nname = "a b"\n',
            b'[package]\nname = "x;rm"\n',
            b'[package]\nname = "-lead"\n',
            b'[package]\nname = ""\n',
            b"[package]\nname = 7\n",
            b'[package]\nname = "' + b"a" * 65 + b'"\n',
        ],
    )
    def test_anything_else_gives_no_name(self, text: bytes) -> None:
        assert program_name(text) is None

    def test_no_file_gives_no_name(self) -> None:
        assert program_name(None) is None

    def test_the_download_name_carries_the_system(self) -> None:
        assert download_file_name("prog", SYSTEM_LINUX_X86_64) == "prog-linux-x86_64"


class TestTheStorageKey:
    def test_the_key_is_built_from_ids_and_a_system_and_nothing_else(self) -> None:
        user, job = uuid4(), uuid4()
        assert program_r2_key(user, job, SYSTEM_LINUX_X86_64) == (
            f"dev-programs/{user}/{job}/linux-x86_64"
        )

    def test_a_system_with_a_slash_is_refused(self) -> None:
        with pytest.raises(ValueError):
            program_r2_key(uuid4(), uuid4(), "../x")

    def test_the_key_is_outside_every_layout_of_the_artifact_store(self) -> None:
        # Those keys start with note/, artifact/, upload/ or capture/ (ADR-0069 D5).
        key = program_r2_key(uuid4(), uuid4(), SYSTEM_LINUX_X86_64)
        assert key.split("/")[0] not in {"note", "artifact", "upload", "capture"}


class TestTheTar:
    def test_one_regular_file_with_the_expected_name_is_read(self) -> None:
        assert read_single_file(_tar(_file("prog", b"abc")), "prog") == b"abc"

    @pytest.mark.parametrize(
        "member",
        [
            _special("prog", tarfile.SYMTYPE, "/etc/shadow"),
            _special("prog", tarfile.LNKTYPE, "other"),
            _special("prog", tarfile.CHRTYPE),
            _special("prog", tarfile.BLKTYPE),
            _special("prog", tarfile.FIFOTYPE),
            _special("prog", tarfile.DIRTYPE),
        ],
        ids=["symlink", "hardlink", "chardev", "blockdev", "fifo", "directory"],
    )
    def test_a_member_that_is_no_regular_file_is_refused(
        self, member: tuple[tarfile.TarInfo, None]
    ) -> None:
        with pytest.raises(ProgramRejected) as raised:
            read_single_file(_tar(member), "prog")
        assert raised.value.code == "not_a_program"

    @pytest.mark.parametrize("name", ["other", "../prog", "/prog", "dir/prog", "prog2"])
    def test_a_member_with_another_name_is_refused(self, name: str) -> None:
        with pytest.raises(ProgramRejected) as raised:
            read_single_file(_tar(_file(name, b"abc")), "prog")
        assert raised.value.code == "not_a_program"

    def test_a_second_member_is_refused(self) -> None:
        both = _tar(_file("prog", b"abc"), _file("prog", b"def"))
        with pytest.raises(ProgramRejected) as raised:
            read_single_file(both, "prog")
        assert raised.value.code == "not_a_program"

    def test_an_empty_tar_and_garbage_are_refused(self) -> None:
        for data in (b"", b"\x00" * 1024, b"this is not a tar" * 100):
            with pytest.raises(ProgramRejected):
                read_single_file(data, "prog")

    def test_a_file_over_the_size_limit_is_refused_before_it_is_read(self) -> None:
        info = tarfile.TarInfo("prog")
        info.size = MAX_PROGRAM_BYTES + 1
        header = info.tobuf()  # a header that promises more than the limit, with no data behind it
        with pytest.raises(ProgramRejected) as raised:
            read_single_file(header, "prog")
        assert raised.value.code == "too_large"

    def test_an_empty_file_is_refused(self) -> None:
        with pytest.raises(ProgramRejected) as raised:
            read_single_file(_tar(_file("prog", b"")), "prog")
        assert raised.value.code == "not_a_program"


class TestTheSystem:
    def test_a_linux_x86_64_elf_is_accepted_and_its_glibc_floor_is_the_highest_need(self) -> None:
        elf = _elf(needs=("GLIBC_2.2.5", "GLIBC_2.34", "GLIBC_2.18", "GLIBC_PRIVATE"))
        assert libc_floor(elf) == "2.34"

    def test_a_three_part_version_is_read_whole(self) -> None:
        assert libc_floor(_elf(needs=("GLIBC_2.2.5",))) == "2.2.5"

    def test_an_elf_with_no_glibc_need_has_no_floor(self) -> None:
        assert libc_floor(_elf(needs=())) is None

    def test_a_need_that_is_not_glibc_is_ignored(self) -> None:
        assert libc_floor(_elf(needs=("GCC_3.0", "GLIBC_2.28"))) == "2.28"

    @pytest.mark.parametrize(
        "elf",
        [
            _elf(machine=183),  # arm64
            _elf(machine=3),  # x86 32-bit machine id
            _elf(klass=1),  # 32-bit
            _elf(data=2),  # big endian
            _elf(kind=1),  # a relocatable object
            b"\xcf\xfa\xed\xfe" + b"\x00" * 100,  # Mach-O
            b"MZ" + b"\x00" * 100,  # PE
            b"#!/bin/sh\nrm -rf /\n",
            b"",
        ],
        ids=["arm64", "x86", "32bit", "bigendian", "object", "macho", "pe", "script", "empty"],
    )
    def test_a_file_that_is_no_linux_x86_64_program_is_refused(self, elf: bytes) -> None:
        with pytest.raises(ProgramRejected) as raised:
            libc_floor(elf)
        assert raised.value.code == "not_linux_x86_64"

    def test_a_damaged_section_table_gives_no_floor_and_no_crash(self) -> None:
        elf = bytearray(_elf(needs=("GLIBC_2.34",)))
        elf[40:48] = struct.pack("<Q", 10**12)  # e_shoff past the end
        assert libc_floor(bytes(elf)) is None
        short = _elf(needs=("GLIBC_2.34",))[:100]
        assert libc_floor(short) is None


class TestTheWholeProgram:
    def test_it_records_the_hash_of_the_bytes_that_came_out_of_the_tar(self) -> None:
        elf = _elf(needs=("GLIBC_2.34",))
        program = build_program("prog", SYSTEM_LINUX_X86_64, _tar(_file("prog", elf)))
        assert program.sha256 == hashlib.sha256(elf).hexdigest()
        assert program.content == elf
        assert program.file_name == "prog-linux-x86_64"
        assert program.system == SYSTEM_LINUX_X86_64
        assert program.libc_floor == "2.34"
        assert program.size_bytes == len(elf)

    def test_the_content_stays_out_of_the_repr(self) -> None:
        elf = _elf()
        program = build_program("prog", SYSTEM_LINUX_X86_64, _tar(_file("prog", elf)))
        assert "ELF" not in repr(program)

    def test_a_system_that_the_gateway_cannot_read_is_refused(self) -> None:
        with pytest.raises(ValueError):
            build_program("prog", "macos-arm64", _tar(_file("prog", _elf())))
