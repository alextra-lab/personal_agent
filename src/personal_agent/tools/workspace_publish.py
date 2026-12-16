"""``workspace_publish`` — deliver a build from the session workspace as an artifact (FRE-1872).

The model builds inline in ``/workspace`` (``write``, ``edit``, ``run_python``). The files exist
only there, so the owner cannot download them. This tool publishes a file or a folder from the
own session folder. The gateway reads the files itself. The model never copies the bytes.

Rules (ADR-0089 Addendum B, owner rules of 2026-12-16):

* A **folder** is always one zip.
* A **single executable file** (code, script, package, binary) is one zip with that file. An
  executable is never delivered as a bare file.
* Any **other single file** is published as itself in its own artifact type (HTML, Markdown, CSV,
  JSON, PNG, SVG), not zipped. Another type is refused.

Security boundary
-----------------
The gateway reads as root, in a folder that the sandbox user writes. So:

* The path maps through :func:`~personal_agent.tools.primitives.session_workspace.resolve_path`
  and must then lie inside the own session folder. Another session's folder, ``..`` and a link
  that points out are refused.
* Every part of the path opens with ``O_NOFOLLOW``, and each child of a folder opens from the
  descriptor of its parent. A link swapped in after the check cannot lead the read out.
* Only regular files with one name go in. A link, a device, a FIFO, a socket and a file with a
  second name are skipped. ``__pycache__`` is skipped.
* The file count and the uncompressed size are capped before the zip grows, so memory is bound.

Architectural anchors: ADR-0089 Addendum B (the zip type), ADR-0069 (the store), FRE-1862 (the
session workspace).
"""

from __future__ import annotations

import asyncio
import base64
import errno
import io
import os
import stat
import struct
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from personal_agent.storage.artifact_store import _SLUG_RE
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools import artifact_tools
from personal_agent.tools.artifact_tools import (
    WORKSPACE_PUBLISH_COMMIT_PATH,
    ZIP_CONTENT_TYPE,
    ArtifactWriteCode,
    artifact_write_executor,
)
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives._governance import (
    PATH_CHANGED_ERRNOS,
    _expand_path,
    open_file_no_symlinks,
    open_no_symlinks,
)
from personal_agent.tools.primitives.session_workspace import (
    VIRTUAL_ROOT,
    in_session_workspace,
    limit_bytes,
    limit_entries,
    resolve_path,
    session_key,
    to_virtual,
)
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Failure codes (ADR-0156 D6.1)
# ---------------------------------------------------------------------------

WorkspacePublishCode = Literal[
    ArtifactWriteCode,
    "path_refused",
    "not_found",
    "not_publishable",
    "nothing_to_publish",
    "too_many_files",
]


class WorkspacePublishError(ToolError[WorkspacePublishCode]):
    """A ``workspace_publish`` failure. It also carries the ``artifact_write`` codes."""


# ---------------------------------------------------------------------------
# Limits and classification
# ---------------------------------------------------------------------------

#: Most entries (files, folders, links, special files, skipped names) that one read looks at.
#: Bounded further by ``session_workspace_max_files``. Every entry counts, not only the files
#: that go in, so a folder of a million links or empty folders costs a bounded walk.
_MAX_ENTRIES = 2000
#: Most uncompressed bytes in one zip, held in memory. Bounded further by ``session_workspace_max_mb``.
_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_DEPTH = 64
_CHUNK = 1024 * 1024
_SKIPPED_DIRECTORIES = frozenset({"__pycache__"})
_MAX_SAMPLE = 4

#: Extensions of code, scripts, packages and binaries. A file with one of these is executable.
_EXECUTABLE_EXTENSIONS = frozenset(
    {
        ".py", ".pyw", ".pyc", ".sh", ".bash", ".zsh", ".fish", ".js", ".mjs", ".cjs", ".jsx",
        ".ts", ".tsx", ".rb", ".pl", ".php", ".lua", ".r", ".go", ".rs", ".c", ".cc", ".cpp",
        ".h", ".hpp", ".java", ".kt", ".swift", ".cs", ".exe", ".dll", ".so", ".dylib", ".bin",
        ".com", ".msi", ".bat", ".cmd", ".ps1", ".jar", ".war", ".whl", ".egg", ".class",
        ".apk", ".app", ".wasm", ".run", ".appimage",
    }
)  # fmt: skip

#: First bytes of an executable: a shebang line, or an ELF, PE or Mach-O header.
_EXECUTABLE_MAGIC: tuple[bytes, ...] = (
    b"#!",
    b"\x7fELF",
    b"MZ",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)

#: The own types of a non-executable single file, by extension (ADR-0089 Addendum B2).
_NATIVE_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}

# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------

workspace_publish_tool = ToolDefinition(
    name="workspace_publish",
    description=(
        "Deliver a file or folder from /workspace to the user as a download card. "
        "The gateway reads the files itself, so you do not copy content. "
        "After you build something inline in /workspace (code, a package, a set of files), call "
        "this tool in the same turn to publish the result, and do not ask first. "
        "A folder becomes one zip. "
        "A single executable file (code, a script, a package, a binary) is delivered inside a "
        "zip, never bare. "
        "A single page or document (.html, .md, .csv, .json, .png, .svg) is published as itself, "
        "not zipped. Any other single file is refused: publish its folder instead. "
        "A zip is capped at 5 MB, 2000 files and 50 MB before compression. "
        "Do not use it for content that you hold as text (use artifact_write or artifact_draft). "
        "It returns the artifact_id. A zip comes back with a download_url and no public URL: put "
        "download_url in your answer as a markdown link, and the app shows it as a download card. "
        "Any other file comes back with its public_url. "
        'Examples: workspace_publish(path="/workspace/iban-validator", slug="iban-validator", '
        'title="IBAN validator", summary="Python package with 19 tests"), '
        'workspace_publish(path="/workspace/report.csv", slug="report").'
    ),
    category="artifact_write",
    parameters=[
        ToolParameter(
            name="path",
            type="string",
            description="A file or folder inside /workspace, such as '/workspace/my-project'.",
            required=True,
        ),
        ToolParameter(
            name="slug",
            type="string",
            description=(
                "Short kebab-case handle (alnum start, then alnum/./_ /-, max 64 chars). "
                "E.g. 'iban-validator'. A zip downloads as <slug>.zip."
            ),
            required=True,
        ),
        ToolParameter(
            name="title",
            type="string",
            description="Optional human-readable title shown in the card.",
            required=False,
            default=None,
        ),
        ToolParameter(
            name="summary",
            type="string",
            description="One-sentence summary shown in the card. Keep it under ~120 characters.",
            required=False,
            default=None,
        ),
    ],
    risk_level="medium",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=60,
    error_codes=error_codes(WorkspacePublishError),
)

# ---------------------------------------------------------------------------
# Reading the files
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Prepared:
    """What the read produced, ready for the artifact commit.

    Attributes:
        content_type: The artifact type to store.
        body: The ``content`` argument of ``artifact_write_executor``: base64 for a zip or a PNG,
            else text.
        files: The number of files in the result.
        uncompressed_bytes: The bytes read.
        skipped: The number of entries left out (links, special files).
    """

    content_type: str
    body: str
    files: int
    uncompressed_bytes: int
    skipped: int


class _Budget:
    """The counts of one read, checked against the caps as the walk goes."""

    def __init__(self) -> None:
        self.max_entries = min(_MAX_ENTRIES, limit_entries())
        self.entries = 0
        self.max_bytes = min(_MAX_UNCOMPRESSED_BYTES, limit_bytes())
        self.files = 0
        self.bytes = 0
        self.skipped = 0

    def add_entry(self) -> None:
        """Count one more directory entry of any kind, or refuse at the cap."""
        self.entries += 1
        if self.entries > self.max_entries:
            raise WorkspacePublishError(
                "too_many_files",
                f"The folder holds more than {self.max_entries} files and folders.",
                retryable=False,
                next_action=(
                    "Publish a smaller folder. Leave out dependency and build folders such as "
                    "node_modules or .venv."
                ),
            )

    def add_bytes(self, count: int) -> None:
        """Count more bytes, or refuse at the cap."""
        self.bytes += count
        if self.bytes > self.max_bytes:
            raise WorkspacePublishError(
                "too_large",
                f"The files hold more than {self.max_bytes // (1024 * 1024)} MB before compression.",
                retryable=False,
                next_action=(
                    "Publish a smaller folder. Leave out dependency and build folders such as "
                    "node_modules or .venv, and large data files."
                ),
            )


def _read_all(fd: int, budget: _Budget) -> bytes:
    """Read an open file to its end, and count the bytes as they come."""
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, _CHUNK)
        if not chunk:
            return b"".join(chunks)
        budget.add_bytes(len(chunk))
        chunks.append(chunk)


def _open_regular(name: str, dir_fd: int) -> int | None:
    """Open a regular file with one name below a directory descriptor, with no link followed.

    Args:
        name: The entry name.
        dir_fd: The open parent directory.

    Returns:
        The descriptor, or ``None`` when the entry is no such file (a link, a special file, a file
        with a second name, or gone).
    """
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        os.close(fd)
        return None
    return fd


def _is_safe_name(name: str) -> bool:
    """Tell whether an entry name is safe to put in a zip.

    The sandbox chooses the names. A backslash, a control character (C0 or C1), a bidi control
    or a name that does not encode as UTF-8 can turn into a path separator, a hidden part or a
    spoofed name on an extractor or a viewer, so such a name is skipped.
    """
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:  # non-UTF-8 bytes in the name arrive as lone surrogates
        return False
    return not any(
        ch == "\\"
        or ord(ch) < 32
        or 0x7F <= ord(ch) <= 0x9F
        or 0x202A <= ord(ch) <= 0x202E
        or 0x2066 <= ord(ch) <= 0x2069
        for ch in name
    )


_ZIP_MIN_DATE = (1980, 1, 1, 0, 0, 0)
_ZIP_MAX_DATE = (2107, 12, 31, 23, 59, 58)


def _zip_date(mtime: float) -> tuple[int, int, int, int, int, int]:
    """Clamp a file time to the range that a zip entry can hold (1980 to 2107)."""
    try:
        date = time.localtime(mtime)[:6]
    except OverflowError, OSError, ValueError:
        return _ZIP_MIN_DATE
    if date[0] < 1980:
        return _ZIP_MIN_DATE
    if date[0] > 2107:
        return _ZIP_MAX_DATE
    return date


def _zip_info(arcname: str, info: os.stat_result) -> zipfile.ZipInfo:
    """Build the zip entry of one file: its name, its time, and its executable bit."""
    entry = zipfile.ZipInfo(arcname, _zip_date(info.st_mtime))
    entry.compress_type = zipfile.ZIP_DEFLATED
    permission = 0o755 if info.st_mode & 0o111 else 0o644
    entry.external_attr = (stat.S_IFREG | permission) << 16
    return entry


def _add_directory(
    archive: zipfile.ZipFile, dir_fd: int, prefix: str, budget: _Budget, depth: int
) -> None:
    """Add the files below an open directory to the zip, and follow no link.

    Args:
        archive: The zip being built.
        dir_fd: The open directory.
        prefix: The archive path of this directory.
        budget: The counts and caps.
        depth: The nesting level, bounded by ``_MAX_DEPTH``.
    """
    # Count every entry before any sort, and stop at the cap, so a huge folder costs a bounded walk.
    names: list[str] = []
    with os.scandir(dir_fd) as listing:
        for entry in listing:
            budget.add_entry()
            names.append(entry.name)
    for name in sorted(names):
        arcname = f"{prefix}/{name}"
        if not _is_safe_name(name):
            budget.skipped += 1
            continue
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            budget.skipped += 1
            continue
        if stat.S_ISDIR(info.st_mode):
            if name in _SKIPPED_DIRECTORIES:
                continue
            if depth >= _MAX_DEPTH:
                budget.skipped += 1
                continue
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError:
                budget.skipped += 1
                continue
            try:
                _add_directory(archive, child, arcname, budget, depth + 1)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode):
            fd = _open_regular(name, dir_fd)
            if fd is None:
                budget.skipped += 1
                continue
            try:
                budget.files += 1
                data = _read_all(fd, budget)
                archive.writestr(_zip_info(arcname, os.fstat(fd)), data)
            finally:
                os.close(fd)
        else:
            budget.skipped += 1  # a link, a device, a FIFO or a socket


def _zip_prepared(archive_bytes: bytes, budget: _Budget) -> _Prepared:
    """Wrap the finished zip for the artifact commit, or refuse a zip over the artifact cap."""
    if len(archive_bytes) > artifact_tools._MAX_CONTENT_BYTES:
        raise WorkspacePublishError(
            "too_large",
            f"The zip exceeds the 5 MB artifact cap ({len(archive_bytes)} bytes).",
            retryable=False,
            next_action=(
                "Publish a smaller folder. Leave out dependency and build folders such as "
                "node_modules or .venv, and large data files."
            ),
        )
    return _Prepared(
        content_type=ZIP_CONTENT_TYPE,
        body=base64.b64encode(archive_bytes).decode("ascii"),
        files=budget.files,
        uncompressed_bytes=budget.bytes,
        skipped=budget.skipped,
    )


def _zip_folder(resolved: Path, slug: str) -> _Prepared:
    """Zip a folder of the session workspace.

    Args:
        resolved: The resolved folder, inside the own session folder.
        slug: The artifact slug. It is the top folder inside the zip, so unzipping makes one
            folder, and a name chosen in the sandbox never reaches the top of an archive path.

    Returns:
        The zip, ready to commit.

    Raises:
        WorkspacePublishError: The folder holds no file, or passes a cap.
        OSError: A part of the path is a link, or the folder cannot open.
    """
    budget = _Budget()
    buffer = io.BytesIO()
    dir_fd = open_no_symlinks(resolved, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            _add_directory(archive, dir_fd, slug, budget, 0)
    finally:
        os.close(dir_fd)
    if budget.files == 0:
        raise WorkspacePublishError(
            "nothing_to_publish",
            "The folder holds no regular file to publish.",
            retryable=False,
            next_action="Write the files into the folder first, then publish it.",
        )
    return _zip_prepared(buffer.getvalue(), budget)


def _is_executable(name: str, head: bytes, mode: int) -> bool:
    """Tell whether a single file is an executable deliverable (ADR-0089 Addendum B2).

    Args:
        name: The file name.
        head: The first bytes of the file.
        mode: The permission bits of the file.

    Returns:
        True for a code or executable extension, an executable permission bit, or an
        executable header.
    """
    if PurePosixPath(name).suffix.lower() in _EXECUTABLE_EXTENSIONS:
        return True
    if mode & 0o111:
        return True
    return head.startswith(_EXECUTABLE_MAGIC)


def _refuse_type(name: str) -> WorkspacePublishError:
    return WorkspacePublishError(
        "not_publishable",
        f"{name!r} is not an executable file and not an HTML, Markdown, CSV, JSON, PNG or SVG "
        "file, so it has no artifact type of its own.",
        retryable=False,
        next_action=(
            "Put the file in a folder and publish the folder, which is delivered as one zip."
        ),
    )


def _prepare_file(resolved: Path, slug: str) -> _Prepared:
    """Read one file and decide how to deliver it.

    Args:
        resolved: The resolved file, inside the own session folder.
        slug: The artifact slug, used for the name inside a zip.

    Returns:
        An executable file as a zip with that file, another file in its own type.

    Raises:
        WorkspacePublishError: The type is refused, the file is empty or too large, or it
            is not a regular file with one name.
        OSError: A part of the path is a link, or the file cannot open.
    """
    if not _is_safe_name(resolved.name):
        raise _refuse_type(resolved.name)
    budget = _Budget()
    fd = open_file_no_symlinks(resolved, os.O_RDONLY)
    try:
        info = os.fstat(fd)
        data = _read_all(fd, budget)
    finally:
        os.close(fd)
    budget.files = 1
    if _is_executable(resolved.name, data[:_MAX_SAMPLE], info.st_mode):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(_zip_info(f"{slug}/{resolved.name}", info), data)
        return _zip_prepared(buffer.getvalue(), budget)

    content_type = _NATIVE_TYPES.get(resolved.suffix.lower())
    if content_type is None:
        raise _refuse_type(resolved.name)
    if not data:
        raise WorkspacePublishError(
            "nothing_to_publish",
            "The file is empty.",
            retryable=False,
            next_action="Write the content into the file first, then publish it.",
        )
    if len(data) > artifact_tools._MAX_CONTENT_BYTES:
        raise WorkspacePublishError(
            "too_large",
            f"The file exceeds the 5 MB artifact cap ({len(data)} bytes).",
            retryable=False,
            next_action="Publish a smaller file.",
        )
    if content_type == "image/png":
        body = base64.b64encode(data).decode("ascii")
    else:
        try:
            body = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspacePublishError(
                "not_publishable",
                f"{resolved.name!r} is not valid UTF-8 text.",
                retryable=False,
                next_action="Write the file as UTF-8 text, then publish it.",
            ) from exc
    return _Prepared(content_type, body, 1, len(data), 0)


def _prepare(resolved: Path, slug: str) -> _Prepared:
    """Read a file or folder of the session workspace (blocking; run it in a thread).

    Args:
        resolved: The resolved path, inside the own session folder.
        slug: The artifact slug.

    Returns:
        The artifact content to commit.

    Raises:
        WorkspacePublishError: The path is gone, changed, refused by a rule, or passes a cap.
    """
    try:
        if resolved.is_dir():
            return _zip_folder(resolved, slug)
        if not resolved.exists():
            raise WorkspacePublishError(
                "not_found",
                "The path does not exist.",
                retryable=False,
                next_action="Check the path with run_python (os.listdir), then publish it.",
            )
        return _prepare_file(resolved, slug)
    except (ValueError, OverflowError, struct.error, zipfile.LargeZipFile) as exc:
        # A name or a time that the zip format cannot hold. The walk skips such names and clamps
        # the times, so this is the last net.
        raise WorkspacePublishError(
            "not_publishable",
            "A file of the folder cannot be stored in a zip.",
            retryable=False,
            next_action="Rename or remove the file with the unusual name or time, then publish.",
        ) from exc
    except OSError as exc:
        if exc.errno in PATH_CHANGED_ERRNOS:
            raise WorkspacePublishError(
                "path_refused",
                "The path is not a plain file or folder of this session workspace.",
                retryable=False,
                next_action="Publish a regular file or a folder inside /workspace.",
            ) from exc
        raise WorkspacePublishError(
            "not_found" if exc.errno == errno.ENOENT else "not_publishable",
            f"The path could not be read ({errno.errorcode.get(exc.errno or 0, 'error')}).",
            retryable=False,
            next_action="Check the path and its permissions, then publish again.",
        ) from exc


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def workspace_publish_executor(
    path: str,
    slug: str,
    title: str | None = None,
    summary: str | None = None,
    ctx: TraceContext | None = None,
) -> dict[str, Any]:
    """Publish a file or folder of the session workspace as an artifact.

    Args:
        path: A file or folder inside ``/workspace``.
        slug: The artifact slug. A zip downloads as ``<slug>.zip``.
        title: Optional card title.
        summary: Optional card summary.
        ctx: The trace context. Its ``session_id`` names the workspace, and its ``user_id``
            owns the artifact.

    Returns:
        The result of ``artifact_write_executor`` (``artifact_id``, ``public_url``, ``slug``,
        ``content_type``, ``size_bytes``, ``title``, ``summary``), plus ``delivered_as``
        (``"zip"`` or ``"file"``), ``source_path``, ``files``, ``uncompressed_bytes`` and
        ``skipped``.

    Raises:
        WorkspacePublishError: The path leaves the own session folder, is gone, has no artifact
            type, or passes a cap; also every ``artifact_write`` failure (store not configured,
            invalid slug, zip over 5 MB).
        ArtifactError: The context holds no user id.
    """
    session_id = ctx.session_id if ctx is not None else None
    if session_key(session_id) is None:
        raise WorkspacePublishError(
            "path_refused",
            "This call has no chat session, so it has no /workspace.",
            retryable=False,
            next_action="workspace_publish works only inside a chat session.",
        )
    trace_id = ctx.trace_id if ctx is not None else "unknown"
    try:
        resolved = resolve_path(_expand_path(path), session_id)
    except ToolError as exc:
        log.warning(
            "workspace_publish_path_refused",
            reason=exc.code,
            trace_id=trace_id,
            session_id=session_id,
        )
        raise WorkspacePublishError(
            "path_refused", exc.message, retryable=False, next_action=exc.next_action
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspacePublishError(
            "path_refused",
            "The path is not usable.",
            retryable=False,
            next_action="Use a path inside /workspace.",
        ) from exc
    if not in_session_workspace(resolved, session_id):
        log.warning(
            "workspace_publish_path_refused",
            reason="outside_session_workspace",
            trace_id=trace_id,
            session_id=session_id,
        )
        raise WorkspacePublishError(
            "path_refused",
            f"Only a path inside {VIRTUAL_ROOT} can be published.",
            retryable=False,
            next_action=f"Use a path inside {VIRTUAL_ROOT}.",
        )

    if not _SLUG_RE.match(slug):
        # The slug is the top folder of the zip. Check it before it names anything.
        raise WorkspacePublishError(
            "invalid_slug",
            f"slug {slug!r} must match {_SLUG_RE.pattern!r}.",
            retryable=False,
            next_action=(
                "Call again with a slug that starts with a letter or digit and uses only "
                "letters, digits, '.', '_' or '-' (max 64 chars)."
            ),
        )
    prepared = await asyncio.to_thread(_prepare, resolved, slug)

    result = await artifact_write_executor(
        slug=slug,
        content_type=prepared.content_type,
        content=prepared.body,
        title=title,
        summary=summary,
        ctx=ctx,
        _commit_path=WORKSPACE_PUBLISH_COMMIT_PATH,
    )
    result["delivered_as"] = "zip" if prepared.content_type == ZIP_CONTENT_TYPE else "file"
    result["source_path"] = to_virtual(resolved, session_id)
    result["files"] = prepared.files
    result["uncompressed_bytes"] = prepared.uncompressed_bytes
    result["skipped"] = prepared.skipped
    log.info(
        "workspace_publish_committed",
        trace_id=trace_id,
        session_id=session_id,
        artifact_id=result.get("artifact_id"),
        delivered_as=result["delivered_as"],
        files=prepared.files,
        skipped=prepared.skipped,
    )
    return result
