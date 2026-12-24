"""The program that a finished Rust or Go job offers for download (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975, FRE-1968).

The check container builds the program, and its output is untrusted. This module holds the pure
rules that the gateway applies to what ``docker cp`` prints for one path of the check volume:

* :func:`program_name` (Rust) and :func:`go_program_name` (Go) pick the program: the binary that has
  the name of the root package, or of the last element of the module path.
* :func:`read_single_file` takes one regular file with the expected name and a size under the
  limit. A link, a device, a second member or a wrong name is refused.
* :func:`libc_floor` checks that the file is a Linux x86-64 ELF program and reads the glibc version
  that it needs.
* :func:`macho_arm64_check` checks that the file is a signed macOS arm64 executable (Go only).
* :func:`build_program` ties these together and records the SHA-256 of the bytes that the gateway
  received.

Nothing here runs the file. The bytes are only read and hashed, and they go to the object store. A
program for another system than the check image's is never run at all: the gateway only parses its
header.
"""

from __future__ import annotations

import hashlib
import io
import re
import struct
import tarfile
import tomllib
from dataclasses import dataclass, field
from typing import Final
from uuid import UUID

#: The system of the check image (Debian, glibc, x86-64).
SYSTEM_LINUX_X86_64: Final = "linux-x86_64"
#: The owner's Mac (Apple silicon). A Go job cross-compiles it in the check (``GOOS=darwin GOARCH=arm64``).
SYSTEM_DARWIN_ARM64: Final = "darwin-arm64"
#: The systems that this gateway can read and describe. A new system adds one reader here.
KNOWN_SYSTEMS: Final = frozenset({SYSTEM_LINUX_X86_64, SYSTEM_DARWIN_ARM64})
#: The most bytes of one program. The gateway holds the file in memory, and an object is one put.
MAX_PROGRAM_BYTES: Final = 64 * 1024 * 1024
#: What a tar adds around one file: the header, the padding and the end blocks.
TAR_OVERHEAD_BYTES: Final = 64 * 1024

#: A package name that is safe in a path, a header and a shell word. Cargo allows these characters.
_NAME: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SYSTEM: Final = re.compile(r"^[a-z0-9]+-[a-z0-9_]+$")
_GLIBC: Final = re.compile(r"^GLIBC_(\d+(?:\.\d+){1,2})$")
#: The module line of ``go.mod``: ``module path``, ``module "path"``, and an optional ``//`` comment.
_GO_MODULE: Final = re.compile(r'^module[ \t]+"?([^\s"]+)"?[ \t]*(?://.*)?$')
#: A major-version element of a module path (``v2`` and up). Go names no binary after it.
_GO_MAJOR: Final = re.compile(r"^v[2-9]\d*$|^v1\d+$")

_ELF_MAGIC: Final = b"\x7fELF"
_ELFCLASS64: Final = 2
_ELFDATA2LSB: Final = 1
_ET_EXEC, _ET_DYN = 2, 3
_EM_X86_64: Final = 62
_SHT_GNU_VERNEED: Final = 0x6FFFFFFE
_MAX_VERNEED: Final = 4096

_MH_MAGIC_64: Final = b"\xcf\xfa\xed\xfe"  # 0xFEEDFACF, little-endian
_CPU_TYPE_ARM64: Final = 0x0100000C
#: ``CPU_SUBTYPE_ARM64_ALL`` and ``CPU_SUBTYPE_ARM64_V8``. Go writes 0. A subtype with capability bits
#: (arm64e, pointer authentication) is another ABI and is refused.
_MACHO_ARM64_SUBTYPES: Final = (0, 1)
_MH_EXECUTE: Final = 2
_LC_CODE_SIGNATURE: Final = 0x1D
_MACHO_HEADER_BYTES: Final = 32
#: The most load commands that the check reads. A Go program has about 20.
_MAX_MACHO_COMMANDS: Final = 1024


class ProgramRejected(Exception):
    """The file is not offered. ``code`` is a short reason that the card turns into text.

    Attributes:
        code: ``no_program``, ``too_large``, ``not_a_program``, ``not_linux_x86_64`` or
            ``not_darwin_arm64``.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        """Create the refusal.

        Args:
            code: The reason code.
            detail: A text for the log. It never reaches the card.
        """
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class ProgramFile:
    """One program, as the gateway holds it before it goes to the object store.

    Attributes:
        system: The system that the program runs on, for example ``linux-x86_64``.
        file_name: The name of the download.
        content: The bytes that the gateway read from the check volume.
        sha256: The hex SHA-256 of ``content``.
        libc_floor: The lowest glibc version that the program needs, or ``None`` when it names none.
    """

    system: str
    file_name: str
    content: bytes = field(repr=False)
    sha256: str
    libc_floor: str | None

    @property
    def size_bytes(self) -> int:
        """The size of the program in bytes."""
        return len(self.content)


def program_name(cargo_toml: bytes | None) -> str | None:
    """Return the name of the program that a repo offers: the name of its root package.

    The rule is the same for every repo. A repo with more than one binary offers the one that has
    the name of the package. A repo that is only a workspace, or whose name is not a plain Cargo
    name, offers none.

    Args:
        cargo_toml: The bytes of ``Cargo.toml`` at the result commit, or ``None``.

    Returns:
        The name, or ``None``.
    """
    if not cargo_toml:
        return None
    try:
        package = tomllib.loads(cargo_toml.decode("utf-8")).get("package")
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    if not isinstance(package, dict):
        return None
    name = package.get("name")
    return name if isinstance(name, str) and _NAME.fullmatch(name) else None


def go_program_name(go_mod: bytes | None) -> str | None:
    """Return the name of the program that a Go repo offers: the last element of its module path.

    ``go build -o <folder>/ ./...`` names each binary after the last element of the import path of
    its ``main`` package, without a major-version element (``/v2``). So the binary of a ``main``
    package at the module root, or of ``cmd/<name>`` when ``<name>`` is that last element, has the
    name that this function returns. The rule is the same for every repo, and the same as for Rust:
    a repo with more than one ``main`` package offers the one that has the name of the module. A
    library, a module whose path has no plain last element, and a ``module ( ... )`` block offer none.

    Args:
        go_mod: The bytes of ``go.mod`` at the result commit, or ``None``.

    Returns:
        The name, or ``None``.
    """
    if not go_mod:
        return None
    try:
        lines = go_mod.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    for line in lines:
        found = _GO_MODULE.match(line.strip())
        if found is None:
            continue
        elements = found.group(1).split("/")
        if len(elements) > 1 and _GO_MAJOR.fullmatch(elements[-1]):
            elements.pop()
        name = elements[-1]
        return name if _NAME.fullmatch(name) else None
    return None


def download_file_name(name: str, system: str) -> str:
    """Return the name of the download: the program name and its system.

    Args:
        name: A name that :func:`program_name` or :func:`go_program_name` returned.
        system: A system in :data:`KNOWN_SYSTEMS`.

    Returns:
        For example ``prog-linux-x86_64`` or ``prog-darwin-arm64``. The system keeps two files of one
        job apart.
    """
    return f"{name}-{system}"


def program_r2_key(user_id: UUID, job_id: UUID, system: str) -> str:
    """Return the object key of one program.

    The key is built from ids and a checked system, never from a name that the repo chose. It does
    not use a layout of the artifact store, so no artifact row, link or tool can reach it.

    Args:
        user_id: The owner of the job.
        job_id: The job.
        system: The system of the program.

    Returns:
        The key.

    Raises:
        ValueError: If ``system`` is not a plain system name.
    """
    if not _SYSTEM.fullmatch(system):
        raise ValueError(f"bad system name: {system!r}")
    return f"dev-programs/{user_id}/{job_id}/{system}"


def read_single_file(tar_bytes: bytes, expected_name: str) -> bytes:
    """Return the bytes of the one regular file in a tar, after the checks of an untrusted source.

    Args:
        tar_bytes: What ``docker cp <container>:<path> -`` printed.
        expected_name: The only member name that is accepted (the last part of the path).

    Returns:
        The file content.

    Raises:
        ProgramRejected: ``not_a_program`` for a bad tar, a second member, a name other than
            ``expected_name``, an empty file, or a member that is no plain regular file (a link, a
            device, a directory, a sparse file). ``too_large`` over :data:`MAX_PROGRAM_BYTES`.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            member = tar.next()
            if member is None:
                raise ProgramRejected("not_a_program", "the tar is empty")
            if not member.isreg() or member.issparse():
                raise ProgramRejected("not_a_program", f"member type {member.type!r}")
            if member.name != expected_name:
                raise ProgramRejected("not_a_program", "the member has another name")
            if member.size > MAX_PROGRAM_BYTES:
                raise ProgramRejected("too_large", f"{member.size} bytes")
            if member.size == 0:
                raise ProgramRejected("not_a_program", "the file is empty")
            if tar.next() is not None:
                raise ProgramRejected("not_a_program", "the tar has a second member")
            handle = tar.extractfile(member)
            if handle is None:
                raise ProgramRejected("not_a_program", "the member has no data")
            data = handle.read(member.size + 1)
    except tarfile.TarError as exc:
        raise ProgramRejected("not_a_program", f"tar error: {type(exc).__name__}") from exc
    if len(data) != member.size:
        raise ProgramRejected("not_a_program", "the data is shorter than its header says")
    return data


def libc_floor(elf: bytes) -> str | None:
    """Check that the file is a Linux x86-64 ELF program, and return the glibc version it needs.

    The version comes from the version-needs table of the file (``.gnu.version_r``): the highest
    ``GLIBC_x.y`` name in it. A file with no such table, or one that cannot be read, gives ``None``.
    A damaged table never raises: only the header decides whether the file is accepted.

    Args:
        elf: The file content.

    Returns:
        The highest glibc version, for example ``2.34``, or ``None`` when the file names none.

    Raises:
        ProgramRejected: ``not_linux_x86_64`` when the header is not a 64-bit little-endian x86-64
            executable or shared object.
    """
    if len(elf) < 64 or elf[:4] != _ELF_MAGIC:
        raise ProgramRejected("not_linux_x86_64", "no ELF header")
    if elf[4] != _ELFCLASS64 or elf[5] != _ELFDATA2LSB:
        raise ProgramRejected("not_linux_x86_64", "not 64-bit little-endian")
    kind, machine = struct.unpack_from("<HH", elf, 16)
    if machine != _EM_X86_64 or kind not in (_ET_EXEC, _ET_DYN):
        raise ProgramRejected("not_linux_x86_64", f"type {kind}, machine {machine}")
    try:
        return _highest_glibc(elf)
    except struct.error, ValueError, IndexError:
        return None


def macho_arm64_check(macho: bytes) -> None:
    """Check that the file is a signed 64-bit macOS arm64 executable. Nothing is run.

    The check reads the header (magic, CPU type, CPU subtype, file type) and the load commands, as
    :func:`libc_floor` reads the ELF header. It also requires a code-signature command (``LC_CODE_SIGNATURE``)
    whose data lies inside the file: Apple silicon does not run an arm64 program with no signature, and the
    Go linker signs every arm64 program ad hoc. A universal (fat) file, a library, an object file, a file
    for another CPU, and any damaged command table are refused.

    Args:
        macho: The file content.

    Raises:
        ProgramRejected: ``not_darwin_arm64`` for each of the above.
    """
    if len(macho) < _MACHO_HEADER_BYTES or macho[:4] != _MH_MAGIC_64:
        raise ProgramRejected("not_darwin_arm64", "no 64-bit little-endian Mach-O header")
    cpu, subtype, filetype, ncmds, sizeofcmds = struct.unpack_from("<iiIII", macho, 4)
    if cpu != _CPU_TYPE_ARM64 or subtype not in _MACHO_ARM64_SUBTYPES or filetype != _MH_EXECUTE:
        raise ProgramRejected(
            "not_darwin_arm64", f"cpu {cpu:#x}, subtype {subtype:#x}, type {filetype}"
        )
    end = _MACHO_HEADER_BYTES + sizeofcmds
    if ncmds == 0 or ncmds > _MAX_MACHO_COMMANDS or end > len(macho):
        raise ProgramRejected("not_darwin_arm64", "the load commands do not fit the file")
    offset = _MACHO_HEADER_BYTES
    signed = False
    for _ in range(ncmds):
        if offset + 8 > end:
            raise ProgramRejected("not_darwin_arm64", "a load command runs past the table")
        command, size = struct.unpack_from("<II", macho, offset)
        if size < 8 or size % 8 or offset + size > end:
            raise ProgramRejected("not_darwin_arm64", "a load command has a bad size")
        if command == _LC_CODE_SIGNATURE:
            if size != 16:
                raise ProgramRejected("not_darwin_arm64", "the signature command has a bad size")
            data_offset, data_size = struct.unpack_from("<II", macho, offset + 8)
            if data_size == 0 or data_offset < end or data_offset + data_size > len(macho):
                raise ProgramRejected("not_darwin_arm64", "the signature is not inside the file")
            signed = True
        offset += size
    if not signed:
        raise ProgramRejected("not_darwin_arm64", "no code signature")


def _highest_glibc(elf: bytes) -> str | None:
    """Walk the sections for the version-needs table and return the highest glibc version."""
    (shoff,) = struct.unpack_from("<Q", elf, 40)
    shentsize, shnum = struct.unpack_from("<HH", elf, 58)
    if shentsize != 64 or shnum == 0 or shoff + shnum * 64 > len(elf):
        return None
    best: tuple[int, ...] | None = None
    for index in range(shnum):
        _name, kind, _flags, _addr, offset, size, link, info = struct.unpack_from(
            "<IIQQQQII", elf, shoff + index * 64
        )
        if kind != _SHT_GNU_VERNEED or link >= shnum or offset + size > len(elf):
            continue
        str_offset, str_size = struct.unpack_from("<QQ", elf, shoff + link * 64 + 24)
        if str_offset + str_size > len(elf):
            continue
        strings = elf[str_offset : str_offset + str_size]
        entry = offset
        for _ in range(min(info, _MAX_VERNEED)):
            _version, count, _file, aux, nxt = struct.unpack_from("<HHIII", elf, entry)
            slot = entry + aux
            for _ in range(min(count, _MAX_VERNEED)):
                _hash, _flags2, _other, name_offset, aux_next = struct.unpack_from(
                    "<IHHII", elf, slot
                )
                end = strings.index(b"\x00", name_offset)
                found = _GLIBC.match(strings[name_offset:end].decode("ascii", "replace"))
                if found:
                    version = tuple(int(part) for part in found.group(1).split("."))
                    best = version if best is None or version > best else best
                if aux_next == 0:
                    break
                slot += aux_next
            if nxt == 0:
                break
            entry += nxt
    return ".".join(str(part) for part in best) if best else None


def build_program(name: str, system: str, tar_bytes: bytes) -> ProgramFile:
    """Turn the output of ``docker cp`` into a program, or refuse it.

    Args:
        name: The program name from :func:`program_name`. It is also the expected tar member name.
        system: A system in :data:`KNOWN_SYSTEMS`. Each one has its own reader.
        tar_bytes: What ``docker cp`` printed for the program of the check volume.

    Returns:
        The program with its SHA-256, taken over the bytes that were read from the tar.

    Raises:
        ValueError: If ``system`` has no reader. This is a fault of the caller.
        ProgramRejected: See :func:`read_single_file` and :func:`libc_floor`.
    """
    if system not in KNOWN_SYSTEMS:
        raise ValueError(f"no reader for the system {system!r}")
    content = read_single_file(tar_bytes, name)
    if system == SYSTEM_DARWIN_ARM64:
        macho_arm64_check(content)
        floor = None
    else:
        floor = libc_floor(content)
    return ProgramFile(
        system=system,
        file_name=download_file_name(name, system),
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
        libc_floor=floor,
    )
