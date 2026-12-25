"""``workspace_publish`` — deliver a build from the session workspace as a download (FRE-1872).

The artifact store, the database and the embedding call are fakes (FRE-375): nothing here
writes to a production substrate. The session workspace is a temporary directory, and its
isolation (``resolve_path``) runs for real.
"""

from __future__ import annotations

import base64
import io
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.telemetry import TraceContext
from personal_agent.tools import artifact_tools
from personal_agent.tools import workspace_publish as wp
from personal_agent.tools.artifact_tools import ArtifactWriteError
from personal_agent.tools.primitives import _child_workspace as child_workspace  # noqa: F401
from personal_agent.tools.primitives import session_workspace as sw
from personal_agent.tools.workspace_publish import (
    WorkspacePublishError,
    workspace_publish_executor,
)

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
USER = uuid4()


def _ctx(session_id: str | None = S1) -> TraceContext:
    return TraceContext(trace_id="a" * 32, session_id=session_id, user_id=USER)


class _FakeStore:
    def __init__(self) -> None:
        self.put_calls: list[dict[str, Any]] = []

    async def put(
        self,
        *,
        r2_key: str,
        content: bytes,
        content_type: str,
        metadata: Any = None,
        trace_id: str | None = None,
        content_disposition: str | None = None,
    ) -> None:
        self.put_calls.append(
            {
                "r2_key": r2_key,
                "content": content,
                "content_type": content_type,
                "content_disposition": content_disposition,
            }
        )

    async def delete(self, r2_key: str, *, trace_id: str | None = None) -> None:
        return None


class _FakeSession:
    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        return MagicMock()

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the sessions root at a temporary directory, as the gateway sees it."""
    sessions = tmp_path / "ws" / "sessions"
    monkeypatch.setattr(settings, "session_workspace_root", str(sessions))
    monkeypatch.setattr(sw, "WORKSPACE_BASE", tmp_path / "ws")
    return sessions


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _FakeStore:
    """Replace the three side-effect doors of ``artifact_write_executor``."""
    fake = _FakeStore()
    monkeypatch.setattr(artifact_tools, "get_artifact_store", lambda: fake)
    monkeypatch.setattr(artifact_tools, "generate_embedding", AsyncMock(return_value=[0.1] * 1024))
    monkeypatch.setattr(artifact_tools, "AsyncSessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(settings, "artifacts_public_base_url", "https://artifacts.test")
    monkeypatch.setattr(settings, "artifact_envelope_probe_enabled", False)
    return fake


def _folder(root: Path, session: str = S1) -> Path:
    folder = root / session
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _zip_of(store: _FakeStore) -> zipfile.ZipFile:
    assert len(store.put_calls) == 1
    assert store.put_calls[0]["content_type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(store.put_calls[0]["content"]))


# ---------------------------------------------------------------------------
# AC-1: a folder is one zip with the same files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_folder_is_one_zip_with_the_same_files_and_bytes(
    root: Path, store: _FakeStore
) -> None:
    """The zip holds the files of the folder, byte for byte, below one top folder."""
    pkg = _folder(root) / "iban-validator"
    (pkg / "tests").mkdir(parents=True)
    (pkg / "iban.py").write_text("def check(x):\n    return True\n")
    (pkg / "tests" / "test_iban.py").write_bytes(b"import unittest\n\xe2\x9c\x93\n")
    (pkg / "data.bin").write_bytes(bytes(range(256)))

    out = await workspace_publish_executor(
        "/workspace/iban-validator", "iban-validator", title="IBAN", ctx=_ctx()
    )

    archive = _zip_of(store)
    assert sorted(archive.namelist()) == [
        "iban-validator/data.bin",
        "iban-validator/iban.py",
        "iban-validator/tests/test_iban.py",
    ]
    for name in archive.namelist():
        assert archive.read(name) == (root / S1 / name).read_bytes()
    assert out["delivered_as"] == "zip"
    assert out["content_type"] == "application/zip"
    assert out["files"] == 3
    assert out["source_path"] == "/workspace/iban-validator"
    # A zip has no public URL: the Worker would serve it as a page (ADR-0089 Addendum B4).
    assert out["public_url"] is None
    assert out["download_url"] == f"/api/v1/artifacts/{out['artifact_id']}/download"
    assert "artifacts.test" not in repr(out)
    # The object carries the download header, for a Worker that passes it on (ADR-0089 B4).
    assert store.put_calls[0]["content_disposition"] == 'attachment; filename="iban-validator.zip"'


@pytest.mark.asyncio
async def test_a_zip_is_not_probed_when_the_probe_is_on(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe GETs the public URL, and a zip has none: no probe call, no URL in the result."""
    monkeypatch.setattr(settings, "artifact_envelope_probe_enabled", True)
    probe = AsyncMock()
    monkeypatch.setattr(artifact_tools, "probe_served_envelope", probe)
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x = 1\n")
    (_folder(root) / "page.html").write_text("<!doctype html><p>hi</p>")

    await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())
    probe.assert_not_called()

    # The probe still runs for a page, so the skip is the zip's alone.
    await workspace_publish_executor("/workspace/page.html", "page", ctx=_ctx())
    probe.assert_awaited_once()


@pytest.mark.asyncio
async def test_pycache_and_links_are_left_out(
    root: Path, store: _FakeStore, tmp_path: Path
) -> None:
    """``__pycache__``, a link to a file outside, and a link to a folder outside are skipped."""
    pkg = _folder(root) / "pkg"
    (pkg / "__pycache__").mkdir(parents=True)
    (pkg / "__pycache__" / "mod.cpython-313.pyc").write_bytes(b"\x00pyc")
    (pkg / "mod.py").write_text("x = 1\n")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("LEAK")
    (pkg / "link.txt").symlink_to(secret)
    (pkg / "linkdir").symlink_to(outside_dir)

    out = await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    archive = _zip_of(store)
    assert archive.namelist() == ["pkg/mod.py"]
    assert b"SECRET" not in store.put_calls[0]["content"]
    assert out["skipped"] == 2


@pytest.mark.asyncio
async def test_names_with_a_backslash_or_a_control_character_are_left_out(
    root: Path, store: _FakeStore
) -> None:
    """The sandbox picks the names: one that is a path separator elsewhere does not go in."""
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    (pkg / "ok.py").write_text("x = 1\n")
    (pkg / "..\\evil.py").write_text("x = 2\n")
    (pkg / "tab\there.py").write_text("x = 3\n")

    out = await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    assert _zip_of(store).namelist() == ["pkg/ok.py"]
    assert out["skipped"] == 2


@pytest.mark.asyncio
async def test_the_top_folder_is_the_slug_never_the_folder_name(
    root: Path, store: _FakeStore
) -> None:
    """A folder named by the sandbox does not reach the archive path."""
    pkg = _folder(root) / "..\\..\\Startup"
    pkg.mkdir()
    (pkg / "run.py").write_text("x = 1\n")

    await workspace_publish_executor("/workspace/..\\..\\Startup", "safe-name", ctx=_ctx())

    assert _zip_of(store).namelist() == ["safe-name/run.py"]


@pytest.mark.asyncio
async def test_a_slug_that_is_not_a_slug_is_refused_before_the_zip_is_built(
    root: Path, store: _FakeStore
) -> None:
    """The slug is the top folder, so it must be a slug."""
    (_folder(root) / "pkg").mkdir()
    (_folder(root) / "pkg" / "a.py").write_text("x = 1\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/pkg", "../../evil", ctx=_ctx())

    assert raised.value.code == "invalid_slug"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_bidi_and_c1_control_names_are_left_out(root: Path, store: _FakeStore) -> None:
    """Bidi controls and C1 controls in a name can spoof it, so such a name is skipped."""
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    (pkg / "ok.py").write_text("x = 1\n")
    (pkg / "evil\u202egpj.py").write_text("x = 2\n")
    (pkg / "iso\u2066late.py").write_text("x = 3\n")
    (pkg / "c1\u0085.py").write_text("x = 4\n")

    out = await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    assert _zip_of(store).namelist() == ["pkg/ok.py"]
    assert out["skipped"] == 3


@pytest.mark.asyncio
async def test_a_name_that_is_not_utf8_is_left_out(root: Path, store: _FakeStore) -> None:
    """A name with bytes that are not UTF-8 cannot be a zip entry name: it is skipped, no crash."""
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    (pkg / "ok.py").write_text("x = 1\n")
    with open(os.fsencode(pkg) + b"/bad\xff.py", "w") as handle:
        handle.write("x = 2\n")

    out = await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    assert _zip_of(store).namelist() == ["pkg/ok.py"]
    assert out["skipped"] == 1


@pytest.mark.asyncio
async def test_file_times_outside_the_zip_range_are_clamped(root: Path, store: _FakeStore) -> None:
    """A time before 1980 or after 2107 does not fail the zip."""
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    old, future = pkg / "old.py", pkg / "future.py"
    old.write_text("x = 1\n")
    future.write_text("x = 2\n")
    os.utime(old, (0, 0))
    os.utime(future, (5_000_000_000, 5_000_000_000))  # the year 2128

    await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    archive = _zip_of(store)
    assert archive.getinfo("pkg/old.py").date_time[:3] == (1980, 1, 1)
    assert archive.getinfo("pkg/future.py").date_time[0] == 2107


@pytest.mark.asyncio
async def test_a_folder_with_no_code_is_still_a_zip(root: Path, store: _FakeStore) -> None:
    """A folder has no native type, so it is a zip also when it holds no code."""
    docs = _folder(root) / "notes"
    docs.mkdir()
    (docs / "a.md").write_text("# A\n")
    (docs / "b.csv").write_text("x,y\n1,2\n")

    out = await workspace_publish_executor("/workspace/notes", "notes", ctx=_ctx())

    assert out["delivered_as"] == "zip"
    assert sorted(_zip_of(store).namelist()) == ["notes/a.md", "notes/b.csv"]


@pytest.mark.asyncio
async def test_the_executable_bit_survives_in_the_zip(root: Path, store: _FakeStore) -> None:
    """A script keeps its executable bit inside the zip."""
    pkg = _folder(root) / "tool"
    pkg.mkdir()
    run = pkg / "run"
    run.write_text("#!/bin/sh\necho hi\n")
    run.chmod(0o755)
    (pkg / "readme.txt").write_text("hi")

    await workspace_publish_executor("/workspace/tool", "tool", ctx=_ctx())

    archive = _zip_of(store)
    assert archive.getinfo("tool/run").external_attr >> 16 & 0o111
    assert not archive.getinfo("tool/readme.txt").external_attr >> 16 & 0o111


# ---------------------------------------------------------------------------
# Owner rules: executable -> zip, non-executable -> its own type
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_py_file_is_delivered_as_a_zip(root: Path, store: _FakeStore) -> None:
    """An executable file is never bare: a .py file is a zip with that one file."""
    (_folder(root) / "calc.py").write_text("print(1)\n")

    out = await workspace_publish_executor("/workspace/calc.py", "calc", ctx=_ctx())

    assert out["delivered_as"] == "zip"
    archive = _zip_of(store)
    assert archive.namelist() == ["calc/calc.py"]
    assert archive.read("calc/calc.py") == b"print(1)\n"


@pytest.mark.asyncio
async def test_a_shebang_script_with_no_extension_is_a_zip(root: Path, store: _FakeStore) -> None:
    """The first bytes decide when the name does not."""
    (_folder(root) / "deploy").write_text("#!/usr/bin/env bash\necho go\n")

    out = await workspace_publish_executor("/workspace/deploy", "deploy", ctx=_ctx())

    assert out["delivered_as"] == "zip"
    assert _zip_of(store).namelist() == ["deploy/deploy"]


@pytest.mark.asyncio
async def test_a_binary_with_an_elf_header_is_a_zip(root: Path, store: _FakeStore) -> None:
    """An ELF header marks an executable, whatever the name says."""
    (_folder(root) / "blob.dat").write_bytes(b"\x7fELF" + b"\x00" * 32)

    out = await workspace_publish_executor("/workspace/blob.dat", "blob", ctx=_ctx())

    assert out["delivered_as"] == "zip"
    assert store.put_calls[0]["content_type"] == "application/zip"


@pytest.mark.asyncio
async def test_a_file_with_the_executable_bit_is_a_zip(root: Path, store: _FakeStore) -> None:
    """The permission bit makes a file executable."""
    run = _folder(root) / "go.data"
    run.write_text("not code by name")
    run.chmod(0o755)

    out = await workspace_publish_executor("/workspace/go.data", "go", ctx=_ctx())

    assert out["delivered_as"] == "zip"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "body", "content_type"),
    [
        ("notes.md", "# Notes\n", "text/markdown; charset=utf-8"),
        ("table.csv", "a,b\n1,2\n", "text/csv; charset=utf-8"),
        ("data.json", '{"a": 1}', "application/json"),
        ("page.html", "<!doctype html><p>hi</p>", "text/html; charset=utf-8"),
        ("pic.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
    ],
)
async def test_a_non_executable_file_is_delivered_as_itself(
    root: Path, store: _FakeStore, name: str, body: str, content_type: str
) -> None:
    """A page or a document is stored in its own type, not zipped."""
    (_folder(root) / name).write_text(body)

    out = await workspace_publish_executor(f"/workspace/{name}", "doc", ctx=_ctx())

    assert out["delivered_as"] == "file"
    assert store.put_calls[0]["content_type"] == content_type
    assert store.put_calls[0]["content"] == body.encode()
    assert store.put_calls[0]["content_disposition"] is None


@pytest.mark.asyncio
async def test_a_png_file_is_delivered_as_a_png(root: Path, store: _FakeStore) -> None:
    """A PNG goes in as bytes, in its own type."""
    raw = b"\x89PNG\r\n\x1a\n" + b"\x01" * 16
    (_folder(root) / "chart.png").write_bytes(raw)

    await workspace_publish_executor("/workspace/chart.png", "chart", ctx=_ctx())

    assert store.put_calls[0]["content_type"] == "image/png"
    assert store.put_calls[0]["content"] == raw


@pytest.mark.asyncio
async def test_another_non_executable_type_is_refused_with_a_reason(
    root: Path, store: _FakeStore
) -> None:
    """A single file with no artifact type of its own is refused, and the message says why."""
    (_folder(root) / "notes.txt").write_text("plain")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/notes.txt", "notes", ctx=_ctx())

    assert raised.value.code == "not_publishable"
    assert "folder" in raised.value.next_action
    assert store.put_calls == []


# ---------------------------------------------------------------------------
# AC-1: a path outside the own session folder is refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_sessions_folder_is_refused(root: Path, store: _FakeStore) -> None:
    """``/workspace/../<other-uuid>/x`` leaves the own folder."""
    _folder(root)
    other = _folder(root, S2)
    (other / "x.py").write_text("print('other')\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor(f"/workspace/../{S2}/x.py", "x", ctx=_ctx())

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_the_real_path_of_another_session_is_refused(root: Path, store: _FakeStore) -> None:
    """The real path of another session's folder is refused too."""
    _folder(root)
    other = _folder(root, S2)
    (other / "x.py").write_text("print('other')\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor(str(other), "x", ctx=_ctx())

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_a_path_that_climbs_to_etc_passwd_is_refused(root: Path, store: _FakeStore) -> None:
    """``/workspace/../../etc/passwd`` leaves /workspace."""
    _folder(root)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/../../etc/passwd", "p", ctx=_ctx())

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_an_absolute_path_outside_the_workspace_is_refused(
    root: Path, store: _FakeStore, tmp_path: Path
) -> None:
    """A real path outside every session folder is not published either."""
    _folder(root)
    outside = tmp_path / "outside.py"
    outside.write_text("print(1)\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor(str(outside), "o", ctx=_ctx())

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_fre1875_a_path_in_the_volume_outside_the_own_folder_is_refused(
    root: Path, store: _FakeStore, tmp_path: Path
) -> None:
    """FRE-1875: a project folder, another session, and the own scratch folder are not published.

    The scratch exception is for read alone: workspace_publish gets none.
    """
    _folder(root)
    paths = [
        tmp_path / "ws" / "click-counter" / "index.html",
        root / "22222222-2222-4222-8222-222222222222" / "x.py",
        tmp_path / "ws" / "sandbox" / _ctx().trace_id / "out.py",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("print(1)\n")
        with pytest.raises(WorkspacePublishError) as raised:
            await workspace_publish_executor(str(path), "p", ctx=_ctx())
        assert raised.value.code == "path_refused"

    assert store.put_calls == []


@pytest.mark.asyncio
async def test_a_symlink_that_points_out_is_refused(
    root: Path, store: _FakeStore, tmp_path: Path
) -> None:
    """A link in the workspace to a file outside it does not publish that file."""
    folder = _folder(root)
    secret = tmp_path / "secret.py"
    secret.write_text("SECRET = 1\n")
    (folder / "link.py").symlink_to(secret)
    outside_dir = tmp_path / "outdir"
    outside_dir.mkdir()
    (outside_dir / "a.py").write_text("a = 1\n")
    (folder / "linkdir").symlink_to(outside_dir)

    for path in ("/workspace/link.py", "/workspace/linkdir"):
        with pytest.raises(WorkspacePublishError) as raised:
            await workspace_publish_executor(path, "x", ctx=_ctx())
        assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "", "not-a-uuid"])
async def test_a_call_with_no_session_is_refused(
    root: Path, store: _FakeStore, session_id: str | None
) -> None:
    """Without a session there is no /workspace."""
    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/x.py", "x", ctx=_ctx(session_id))

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_a_missing_path_is_not_found(root: Path, store: _FakeStore) -> None:
    """A path that does not exist says so."""
    _folder(root)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/nope", "x", ctx=_ctx())

    assert raised.value.code == "not_found"


@pytest.mark.asyncio
async def test_an_empty_folder_has_nothing_to_publish(root: Path, store: _FakeStore) -> None:
    """A folder with no regular file gives no zip."""
    (_folder(root) / "empty").mkdir()

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/empty", "x", ctx=_ctx())

    assert raised.value.code == "nothing_to_publish"
    assert store.put_calls == []


# ---------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_folder_over_the_file_count_cap_is_refused(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More files than the cap: refused, nothing stored."""
    monkeypatch.setattr(wp, "_MAX_ENTRIES", 3)
    pkg = _folder(root) / "many"
    pkg.mkdir()
    for index in range(4):
        (pkg / f"f{index}.py").write_text("x = 1\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/many", "many", ctx=_ctx())

    assert raised.value.code == "too_many_files"
    assert store.put_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlinks", "empty_dirs"])
async def test_entries_that_are_not_files_count_against_the_cap(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A folder of links or empty folders only is refused at the entry cap, before any sort."""
    monkeypatch.setattr(wp, "_MAX_ENTRIES", 5)
    pkg = _folder(root) / "junk"
    pkg.mkdir()
    for index in range(10):
        if kind == "symlinks":
            (pkg / f"l{index}").symlink_to("/nonexistent-target")
        else:
            (pkg / f"d{index}").mkdir()

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/junk", "junk", ctx=_ctx())

    assert raised.value.code == "too_many_files"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_a_folder_over_the_uncompressed_size_cap_is_refused(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More bytes than the cap: refused while reading, nothing stored."""
    monkeypatch.setattr(wp, "_MAX_UNCOMPRESSED_BYTES", 1000)
    pkg = _folder(root) / "big"
    pkg.mkdir()
    (pkg / "a.bin").write_bytes(b"\x00" * 700)
    (pkg / "b.bin").write_bytes(b"\x00" * 700)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/big", "big", ctx=_ctx())

    assert raised.value.code == "too_large"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_the_caps_follow_the_workspace_limits_when_they_are_lower(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace file limit binds the zip when it is lower than the zip cap."""
    monkeypatch.setattr(settings, "session_workspace_max_files", 100)
    assert wp._Budget().max_entries == 100
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)
    assert wp._Budget().max_bytes == 1024 * 1024


@pytest.mark.asyncio
async def test_a_zip_over_the_artifact_cap_is_refused(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zip over the 5 MB artifact cap is refused before it is encoded."""
    monkeypatch.setattr(artifact_tools, "_MAX_CONTENT_BYTES", 100)
    pkg = _folder(root) / "rand"
    pkg.mkdir()
    (pkg / "r.bin").write_bytes(os.urandom(4096))  # does not compress

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/rand", "rand", ctx=_ctx())

    assert raised.value.code == "too_large"
    assert store.put_calls == []


# ---------------------------------------------------------------------------
# artifact_write cannot make a zip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_write_refuses_a_zip(store: _FakeStore) -> None:
    """The model cannot supply the bytes of a zip: only workspace_publish makes one."""
    fake_zip = base64.b64encode(b"PK\x03\x04").decode()

    with pytest.raises(ArtifactWriteError) as raised:
        await artifact_tools.artifact_write_executor(
            slug="x",
            content_type="application/zip",
            content=fake_zip,
            ctx=SimpleNamespace(user_id=USER, session_id=None, trace_id="t"),
        )

    assert raised.value.code == "unsupported_content_type"
    assert "workspace_publish" in raised.value.next_action
    assert store.put_calls == []


def test_application_zip_is_an_allowed_artifact_type() -> None:
    """ADR-0089 Addendum B: the zip is an allowed type, with the extension ``zip``."""
    assert "application/zip" in artifact_tools._ALLOWED_CONTENT_TYPES
    assert artifact_tools._EXT_BY_CONTENT_TYPE["application/zip"] == "zip"


# ---------------------------------------------------------------------------
# Governance: the row mirrors artifact_write, and no worker has the tool
# ---------------------------------------------------------------------------


def test_governance_rows_mirror_artifact_write() -> None:
    """The tool row, the ask rule and the allow rule exist like those of artifact_write."""
    from personal_agent.config import load_governance_config
    from personal_agent.governance.permissions import load_permission_rules

    tools = load_governance_config().tools
    assert tools["workspace_publish"].allowed_in_modes == tools["artifact_write"].allowed_in_modes
    assert tools["workspace_publish"].allowed_paths == tools["artifact_write"].allowed_paths
    rules = load_permission_rules()
    ask = {r.text: r.modes for r in rules.ask}
    assert ask["workspace_publish"] == ask["artifact_write"] == frozenset({"ALERT", "DEGRADED"})
    allow = {r.text: r.modes for r in rules.allow}
    assert allow["workspace_publish"] == allow["artifact_write"]


def test_no_worker_type_lists_the_tool() -> None:
    """Primary-only: no sub-agent grant."""
    from personal_agent.orchestrator.worker_types import WORKER_TYPES

    for worker_type, spec in WORKER_TYPES.items():
        assert "workspace_publish" not in spec.tools, worker_type


# ---------------------------------------------------------------------------
# The live path: the execution layer, the real governance rows and the real permission rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_execution_layer_runs_a_workspace_call_to_the_store(
    root: Path, store: _FakeStore
) -> None:
    """A /workspace path passes governance and permission, gets ctx, and reaches the store."""
    from personal_agent.config import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import ToolExecutionLayer
    from personal_agent.tools.registry import ToolRegistry

    pkg = _folder(root) / "iban-validator"
    pkg.mkdir()
    (pkg / "iban.py").write_text("x = 1\n")
    registry = ToolRegistry()
    registry.register(wp.workspace_publish_tool, wp.workspace_publish_executor)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
    )

    result = await layer.execute_tool(
        "workspace_publish",
        {"path": "/workspace/iban-validator", "slug": "iban-validator", "title": "IBAN"},
        _ctx(),
        session_id=S1,
    )

    assert result.success, result.error
    assert result.output["delivered_as"] == "zip"
    assert _zip_of(store).namelist() == ["iban-validator/iban.py"]


@pytest.mark.asyncio
async def test_the_execution_layer_does_not_widen_the_path(root: Path, store: _FakeStore) -> None:
    """The refusal of another session's folder still holds through the execution layer."""
    from personal_agent.config import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import ToolExecutionLayer
    from personal_agent.tools.registry import ToolRegistry

    _folder(root)
    (_folder(root, S2) / "x.py").write_text("print(1)\n")
    registry = ToolRegistry()
    registry.register(wp.workspace_publish_tool, wp.workspace_publish_executor)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
    )

    result = await layer.execute_tool(
        "workspace_publish",
        {"path": f"/workspace/../{S2}/x.py", "slug": "x"},
        _ctx(),
        session_id=S1,
    )

    assert not result.success
    assert store.put_calls == []


# ---------------------------------------------------------------------------
# Failure paths of a single file and of the read (ADR-0156 AC-1: each failure line runs)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_single_file_with_an_unsafe_name_is_refused(root: Path, store: _FakeStore) -> None:
    """A name with a control character is refused as a single file, as it is skipped in a folder."""
    (_folder(root) / "tab\there.py").write_text("x = 1\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/tab\there.py", "x", ctx=_ctx())

    assert raised.value.code == "not_publishable"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_an_empty_page_has_nothing_to_publish(root: Path, store: _FakeStore) -> None:
    """An empty file of a native type is refused."""
    (_folder(root) / "empty.md").write_text("")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/empty.md", "x", ctx=_ctx())

    assert raised.value.code == "nothing_to_publish"


@pytest.mark.asyncio
async def test_a_page_over_the_artifact_cap_is_refused(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single file in its own type must pass the 5 MB artifact cap."""
    monkeypatch.setattr(artifact_tools, "_MAX_CONTENT_BYTES", 10)
    (_folder(root) / "big.md").write_text("x" * 50)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/big.md", "x", ctx=_ctx())

    assert raised.value.code == "too_large"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_a_text_file_that_is_not_utf8_is_refused(root: Path, store: _FakeStore) -> None:
    """A text type must be UTF-8: the artifact commit takes text."""
    (_folder(root) / "bad.csv").write_bytes(b"a,b\n\xff\xfe,2\n")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/bad.csv", "x", ctx=_ctx())

    assert raised.value.code == "not_publishable"


@pytest.mark.asyncio
async def test_a_fifo_is_not_a_plain_file(root: Path, store: _FakeStore) -> None:
    """A FIFO planted in the workspace is refused, and the read does not block on it."""
    os.mkfifo(_folder(root) / "pipe.py")

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/pipe.py", "x", ctx=_ctx())

    assert raised.value.code == "path_refused"
    assert store.put_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (PermissionError(13, "denied"), "not_publishable"),
        (FileNotFoundError(2, "gone"), "not_found"),
    ],
)
async def test_an_open_failure_is_reported_with_its_cause(
    root: Path,
    store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
    code: str,
) -> None:
    """A file that cannot open (no right, or removed after the check) gives a clear failure."""
    (_folder(root) / "a.py").write_text("x = 1\n")

    def _fail(*_args: Any, **_kwargs: Any) -> int:
        raise error

    monkeypatch.setattr(wp, "open_file_no_symlinks", _fail)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/a.py", "x", ctx=_ctx())

    assert raised.value.code == code


@pytest.mark.asyncio
async def test_a_value_the_zip_cannot_hold_is_the_last_net(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the zip format refuses a name or a time, the failure is typed, not a crash."""
    pkg = _folder(root) / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x = 1\n")

    def _overflow(*_args: Any, **_kwargs: Any) -> None:
        raise OverflowError("date out of range")

    monkeypatch.setattr(wp, "_zip_info", _overflow)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/pkg", "pkg", ctx=_ctx())

    assert raised.value.code == "not_publishable"
    assert store.put_calls == []


@pytest.mark.asyncio
async def test_an_unusable_path_is_refused(
    root: Path, store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that makes the mapping raise (a NUL byte, a link loop) is refused, not a crash."""

    def _raise(*_args: Any, **_kwargs: Any) -> Path:
        raise ValueError("embedded null byte")

    monkeypatch.setattr(wp, "resolve_path", _raise)

    with pytest.raises(WorkspacePublishError) as raised:
        await workspace_publish_executor("/workspace/a\x00b", "x", ctx=_ctx())

    assert raised.value.code == "path_refused"


# ---------------------------------------------------------------------------
# FRE-1999 AC-5: the page of a publish records the model that made it
# ---------------------------------------------------------------------------


class _RecordingSession(_FakeSession):
    """Records the statements, and answers the lookup of an earlier page of the same slug."""

    def __init__(self, earlier: list[str] | None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._earlier = earlier

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = statement.text if hasattr(statement, "text") else str(statement)
        self.calls.append((sql, dict(params or {})))
        if "FROM artifacts" in sql:
            row = None if self._earlier is None else SimpleNamespace(built_by=self._earlier)
            return SimpleNamespace(first=lambda: row)
        return MagicMock()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("earlier", "expected"),
    [
        (None, ["qwen4-35b-a3b"]),
        ([], ["qwen4-35b-a3b"]),
        (["gpt-6.1-sol"], ["gpt-6.1-sol", "qwen4-35b-a3b"]),
    ],
)
async def test_workspace_publish_records_its_model_after_the_one_it_replaced(
    root: Path,
    store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    earlier: list[str] | None,
    expected: list[str],
) -> None:
    """AC-5: a page that ``workspace_publish`` made has a model. A replaced page keeps both, in order."""
    from personal_agent.orchestrator.constraint_options import (
        reset_artifact_answering_model,
        set_artifact_answering_model,
    )

    session = _RecordingSession(earlier)
    monkeypatch.setattr(artifact_tools, "AsyncSessionLocal", lambda: session)
    (_folder(root) / "page.html").write_text("<!doctype html><p>hi</p>")
    token = set_artifact_answering_model("qwen4-35b-a3b")
    try:
        out = await workspace_publish_executor("/workspace/page.html", "page", ctx=_ctx())
    finally:
        reset_artifact_answering_model(token)

    (insert,) = [p for sql, p in session.calls if "INSERT INTO artifacts" in sql]
    assert insert["built_by"] == expected
    assert out["built_by"] == expected
