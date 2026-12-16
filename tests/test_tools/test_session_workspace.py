"""One workspace folder per session, shared by write, edit, read and run_python (FRE-1862).

Most tests run with no Docker and no root. The AC-1 and AC-3 end-to-end tests start the real
sandbox image with a bind mount of a temporary directory, and skip when Docker or the image is
missing. The deployed form of the mount (volume and subpath) is covered by the argument tests.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import settings
from personal_agent.governance.permissions import evaluate_permission, load_permission_rules
from personal_agent.telemetry import TraceContext
from personal_agent.tools.primitives import _child_workspace as child_workspace
from personal_agent.tools.primitives import edit as edit_module
from personal_agent.tools.primitives import read as read_module
from personal_agent.tools.primitives import run_python as run_python_module
from personal_agent.tools.primitives import sandbox as sandbox_module
from personal_agent.tools.primitives import session_workspace as sw
from personal_agent.tools.primitives import write as write_module
from personal_agent.tools.primitives._governance import PathRefusalError
from personal_agent.tools.primitives.edit import EditError, edit_executor, edit_tool
from personal_agent.tools.primitives.read import ReadError, read_executor, read_tool
from personal_agent.tools.primitives.run_python import run_python_executor, run_python_tool
from personal_agent.tools.primitives.sandbox import SandboxResult, run_in_sandbox
from personal_agent.tools.primitives.write import WriteError, write_executor, write_tool
from tests._helpers.permissions import use_rules

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
_VOLUME = "seshat_seshat_workspace_cloud"


def _ctx(session_id: str | None) -> TraceContext:
    return TraceContext(trace_id="a" * 32, session_id=session_id)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the sessions root at a temporary directory, as the gateway sees it."""
    sessions = tmp_path / "ws" / "sessions"
    monkeypatch.setattr(settings, "session_workspace_root", str(sessions))
    monkeypatch.setattr(sw, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(settings, "sandbox_scratch_root", str(tmp_path / "ws" / "sandbox"))
    monkeypatch.setattr(settings, "sandbox_scratch_volume", "")
    return sessions


@pytest.fixture(autouse=True)
def _path_rules_allow_the_temporary_directory() -> Iterator[None]:
    """The path rules and the mount check are not the subject here (they have their own tests).

    The session isolation runs for real in every test.
    """
    with (
        patch.object(write_module, "_check_path_governance"),
        patch.object(write_module, "_check_durability"),
        patch.object(edit_module, "_check_path_governance"),
        patch.object(edit_module, "_check_durability"),
        patch.object(read_module, "_check_path_governance"),
    ):
        yield


# ---------------------------------------------------------------------------
# The folder name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    [S1, S1.upper(), "{" + S1 + "}", S1.replace("-", ""), "urn:uuid:" + S1],
)
def test_every_spelling_of_one_uuid_is_one_folder(spelling: str, root: Path) -> None:
    """Every spelling of one uuid is one folder."""
    assert sw.session_folder(spelling) == root / S1


@pytest.mark.parametrize(
    "bad",
    [None, "", "../../etc", "/workspace", "a/b", S1 + "/..", "not-a-uuid", "..", "unknown"],
)
def test_a_session_id_that_is_no_uuid_gives_no_folder(bad: str | None, root: Path) -> None:
    """A session id that is no uuid gives no folder."""
    assert sw.session_folder(bad) is None
    assert sw.ensure_session_folder(bad) is None
    assert not root.exists()


# ---------------------------------------------------------------------------
# AC-1, AC-2: write, then read and edit, in the same folder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_edit_read_share_the_session_folder(root: Path) -> None:
    """/workspace maps to the session folder, and the tools name files as /workspace/..."""
    written = await write_executor(
        "/workspace/pkg/calc.py", "def add(a, b):\n    return a\n", ctx=_ctx(S1)
    )
    assert written["path"] == "/workspace/pkg/calc.py"
    assert (root / S1 / "pkg" / "calc.py").read_text().startswith("def add")

    edited = await edit_executor(
        "/workspace/pkg/calc.py", "return a\n", "return a + b\n", ctx=_ctx(S1)
    )
    assert edited["path"] == "/workspace/pkg/calc.py"

    # The next turn of the session is a new context with the same session id (AC-2).
    read = await read_executor("/workspace/pkg/calc.py", ctx=_ctx(S1))
    assert read["path"] == "/workspace/pkg/calc.py"
    assert "return a + b" in read["content"]

    # The real path of the own folder works as well, and is named /workspace/... again.
    real = await read_executor(str(root / S1 / "pkg" / "calc.py"), ctx=_ctx(S1))
    assert real["path"] == "/workspace/pkg/calc.py"


@pytest.mark.asyncio
async def test_a_workspace_path_in_a_call_with_no_session_is_refused(root: Path) -> None:
    """A workspace path in a call with no session is refused."""
    for session in (None, "unknown", "../x"):
        with pytest.raises(PathRefusalError) as refused:
            await write_executor("/workspace/a.txt", "x", ctx=_ctx(session))
        assert refused.value.code == "path_not_allowed"
    assert not root.exists()


@pytest.mark.asyncio
async def test_a_call_with_no_session_still_writes_elsewhere(tmp_path: Path, root: Path) -> None:
    """The workspace is added to a session, and nothing else changes."""
    target = tmp_path / "scratch" / "a.txt"
    result = await write_executor(str(target), "x", ctx=_ctx(None))
    assert result["path"] == str(target.resolve())
    assert target.read_text() == "x"


# ---------------------------------------------------------------------------
# AC-3: another session cannot read, write or list it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_session_has_its_own_empty_folder(root: Path) -> None:
    """Another session has its own empty folder."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S1))

    with pytest.raises(ReadError) as missing:
        await read_executor("/workspace/secret.txt", ctx=_ctx(S2))
    assert missing.value.code == "not_a_file"  # S2 has no such file in its own folder
    assert list((root / S2).iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route",
    [
        "real_path",
        "dot_dot_from_workspace",
        "dot_dot_deep",
        "folder_itself",
        "sessions_root",
        "encoded_variant",
    ],
)
async def test_a_session_cannot_reach_the_folder_of_another(route: str, root: Path) -> None:
    """Path traversal and a direct path: read, write and edit refuse every route."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S1))
    victim = root / S1 / "secret.txt"
    path = {
        "real_path": str(victim),
        "dot_dot_from_workspace": f"/workspace/../{S1}/secret.txt",
        "dot_dot_deep": f"/workspace/a/b/../../../{S1}/secret.txt",
        "folder_itself": str(root / S1),
        "sessions_root": str(root),
        "encoded_variant": str(root / S1.upper() / ".." / S1 / "secret.txt"),
    }[route]
    attacker = _ctx(S2)

    with pytest.raises(PathRefusalError) as refused:
        await read_executor(path, ctx=attacker)
    assert refused.value.code == "forbidden_path"
    with pytest.raises(PathRefusalError):
        await write_executor(path, "overwritten", ctx=attacker)
    with pytest.raises(PathRefusalError):
        await edit_executor(path, "mine", "taken", ctx=attacker)

    assert victim.read_text() == "mine"


@pytest.mark.asyncio
async def test_a_call_with_no_session_cannot_reach_a_session_folder(root: Path) -> None:
    """A call with no session cannot reach a session folder."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S1))
    for session in (None, "unknown"):
        with pytest.raises(PathRefusalError):
            await read_executor(str(root / S1 / "secret.txt"), ctx=_ctx(session))


@pytest.mark.asyncio
async def test_a_link_to_another_session_is_refused(root: Path) -> None:
    """The sandbox can create a link in its folder. The tools resolve it, and refuse the target."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S1))
    await write_executor("/workspace/keep.txt", "x", ctx=_ctx(S2))
    (root / S2 / "link").symlink_to(root / S1 / "secret.txt")
    (root / S2 / "dirlink").symlink_to(root / S1)

    for path in ("/workspace/link", "/workspace/dirlink/secret.txt"):
        with pytest.raises(PathRefusalError):
            await read_executor(path, ctx=_ctx(S2))
        with pytest.raises(PathRefusalError):
            await write_executor(path, "overwritten", ctx=_ctx(S2))
    assert (root / S1 / "secret.txt").read_text() == "mine"


@pytest.mark.asyncio
async def test_a_workspace_link_that_leaves_the_folder_is_refused(
    tmp_path: Path, root: Path
) -> None:
    """A /workspace path must stay inside the folder, or write would land somewhere else."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("outside")
    await write_executor("/workspace/keep.txt", "x", ctx=_ctx(S1))
    (root / S1 / "out").symlink_to(outside)
    (root / S1 / "file_out").symlink_to(outside / "f.txt")

    for path in ("/workspace/out/new.txt", "/workspace/file_out", "/workspace/../../outside/f.txt"):
        with pytest.raises(PathRefusalError) as refused:
            await write_executor(path, "x", ctx=_ctx(S1))
        assert refused.value.code == "forbidden_path"
    assert (outside / "f.txt").read_text() == "outside"
    assert not (outside / "new.txt").exists()


# ---------------------------------------------------------------------------
# AC-4: size limit and retention are settings
# ---------------------------------------------------------------------------


def test_the_limit_and_the_retention_are_settings() -> None:
    """The limit and the retention are settings."""
    assert settings.session_workspace_max_mb == 200
    assert settings.session_workspace_retention_days == 14
    assert settings.session_workspace_root == "/app/agent_workspace/sessions"


@pytest.mark.asyncio
async def test_write_refuses_a_change_that_passes_the_limit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write refuses a change that passes the limit."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)
    megabyte = "x" * (1024 * 1024)
    await write_executor("/workspace/a.txt", megabyte[:700_000], ctx=_ctx(S1))

    with pytest.raises(WriteError) as full:
        await write_executor("/workspace/b.txt", megabyte[:700_000], ctx=_ctx(S1))
    assert full.value.code == "workspace_full"
    assert not (root / S1 / "b.txt").exists()

    with pytest.raises(WriteError):  # an append counts as growth
        await write_executor("/workspace/a.txt", megabyte[:400_000], mode="append", ctx=_ctx(S1))

    # An overwrite that does not grow the folder passes, and so does a smaller file.
    await write_executor("/workspace/a.txt", megabyte[:700_000], ctx=_ctx(S1))
    await write_executor("/workspace/b.txt", "small", ctx=_ctx(S1))
    # The limit is per session, and a path outside the folders is not counted.
    await write_executor("/workspace/a.txt", megabyte[:700_000], ctx=_ctx(S2))
    await write_executor(str(root.parent.parent / "outside.txt"), megabyte * 2, ctx=_ctx(S1))


@pytest.mark.asyncio
async def test_edit_refuses_a_change_that_passes_the_limit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edit refuses a change that passes the limit."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)
    original = "MARK" + "x" * 999_996
    await write_executor("/workspace/a.txt", original, ctx=_ctx(S1))

    with pytest.raises(EditError) as full:
        await edit_executor("/workspace/a.txt", "MARK", "y" * 100_000, ctx=_ctx(S1))
    assert full.value.code == "workspace_full"
    assert (root / S1 / "a.txt").read_text() == original

    shrunk = await edit_executor("/workspace/a.txt", "MARK" + "x" * 96, "z", ctx=_ctx(S1))
    assert shrunk["bytes_written"] < 1_000_000


@pytest.mark.asyncio
async def test_a_full_workspace_can_still_shrink(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check refuses growth only, so the model can delete files to make room."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "big.bin").write_bytes(b"0" * 2_000_000)  # over the limit already
    target = folder / "big.bin"

    await sw.check_room(target, S1, growth=-10, new_file=False)  # shrinks
    with pytest.raises(sw.WorkspaceFullError):
        await sw.check_room(folder / "new.txt", S1, growth=10, new_file=True)


@pytest.mark.asyncio
async def test_the_file_count_limit_refuses_a_new_file_and_bounds_the_walk(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 6: many empty files cannot fill the inodes, and the walk stops at the limit."""
    monkeypatch.setattr(settings, "session_workspace_max_files", 100)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    for index in range(150):
        (folder / f"f{index}").write_text("")

    used = sw.measure(folder)
    assert used.capped and used.entries == 100  # the walk stopped at the limit
    with pytest.raises(WriteError) as full:
        await write_executor("/workspace/new.txt", "x", ctx=_ctx(S1))
    assert full.value.code == "workspace_full"
    await write_executor("/workspace/f0", "", ctx=_ctx(S1))  # no new entry, no growth


@pytest.mark.asyncio
async def test_a_capped_walk_counts_as_full_for_append_and_edit(root: Path) -> None:
    """The walk stops at 20,000 entries with a small byte count: growth must still be refused."""
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "log.txt").write_text("MARK start\n")
    for index in range(settings.session_workspace_max_files + 5):
        (folder / f"f{index}").write_text("")

    used = sw.measure(folder)
    assert used.capped and used.bytes < sw.limit_bytes()
    with pytest.raises(WriteError) as appended:
        await write_executor("/workspace/log.txt", "more", mode="append", ctx=_ctx(S1))
    assert appended.value.code == "workspace_full"
    with pytest.raises(EditError) as edited:
        await edit_executor("/workspace/log.txt", "MARK", "MARK grown", ctx=_ctx(S1))
    assert edited.value.code == "workspace_full"
    assert (folder / "log.txt").read_text() == "MARK start\n"  # nothing was written
    # A change that adds nothing still passes, so the model can clean up.
    await edit_executor("/workspace/log.txt", "MARK start", "MARK stop!", ctx=_ctx(S1))


@pytest.mark.asyncio
async def test_the_size_check_runs_off_the_event_loop(root: Path) -> None:
    """Item 6: the walk is a thread call, as run_python's is."""
    with patch.object(sw.asyncio, "to_thread", wraps=sw.asyncio.to_thread) as threaded:
        await write_executor("/workspace/a.txt", "x", ctx=_ctx(S1))
        await edit_executor("/workspace/a.txt", "x", "yy", ctx=_ctx(S1))

    assert threaded.call_count == 2
    assert all(call.args[0] is sw.measure for call in threaded.call_args_list)


def test_usage_follows_no_link(root: Path, tmp_path: Path) -> None:
    """Usage follows no link."""
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "a.bin").write_bytes(b"0" * 1000)
    big = tmp_path / "big.bin"
    big.write_bytes(b"0" * 5000)
    (folder / "link").symlink_to(big)
    (folder / "dir").mkdir()
    (folder / "dir" / "b.bin").write_bytes(b"0" * 500)

    used = sw.measure(folder)
    assert used.bytes == 1500
    assert used.entries == 4  # a.bin, link, dir, dir/b.bin


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def _age(root: Path, key: str, days: float) -> None:
    """Set the time of the marker that records the last use of a session."""
    long_ago = time.time() - days * 86400
    os.utime(root / ".used" / key, (long_ago, long_ago))


def test_the_sweep_removes_only_old_session_folders(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep removes the folders whose marker is old, and nothing else."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    old = sw.ensure_session_folder(S1)
    fresh = sw.ensure_session_folder(S2)
    assert old is not None and fresh is not None
    (old / "f.txt").write_text("x")
    _age(root, S1, 15)
    _age(root, S2, 13)
    # Things that are no session folder stay, whatever their age.
    keep_file = root / "11111111-1111-4111-8111-111111111112"
    keep_file.write_text("a file")
    keep_name = root / "not-a-session"
    keep_name.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "precious").write_text("x")
    link = root / "33333333-3333-4333-8333-333333333333"
    link.symlink_to(target)
    long_ago = time.time() - 30 * 86400
    for entry in (keep_file, keep_name):
        os.utime(entry, (long_ago, long_ago))

    assert sw.sweep_expired() == 1

    assert not old.exists()
    assert not (root / ".used" / S1).exists()  # the marker goes with its folder
    assert fresh.exists()
    assert keep_file.exists() and keep_name.exists() and link.is_symlink()
    assert (target / "precious").read_text() == "x"


def test_the_sandbox_cannot_keep_a_folder_alive_by_setting_its_time(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 9: the sandbox user owns the folder and can set its times. The sweep reads a marker."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    _age(root, S1, 20)
    future = time.time() + 100 * 365 * 86400
    os.utime(folder, (future, future))  # what a run in the sandbox can do to its own folder

    assert sw.sweep_expired() == 1

    assert not folder.exists()


def test_a_folder_with_no_marker_gets_one_and_stays_for_now(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing marker delays the removal. It never hastens it."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (root / ".used" / S1).unlink()

    assert sw.sweep_expired() == 0

    assert folder.exists() and (root / ".used" / S1).exists()


def test_a_sessions_root_that_is_a_link_is_not_swept(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 2: with a link in the place of the root, the sweep removes nothing in the target."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    victims = tmp_path / "victims"
    (victims / S1).mkdir(parents=True)
    (victims / S1 / "precious").write_text("x")
    (victims / ".used").mkdir()
    (victims / ".used" / S1).write_text("")
    _age(victims, S1, 99)
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(victims)

    assert sw.sweep_expired() == 0

    assert (victims / S1 / "precious").read_text() == "x"


def test_a_session_folder_that_is_a_link_is_not_followed_by_the_sweep(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 2: a link named like a session, with an old marker, is left alone."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    sw.ensure_session_folder(S2)
    target = tmp_path / "target"
    target.mkdir()
    (target / "precious").write_text("x")
    (root / S1).symlink_to(target)
    (root / ".used" / S1).write_text("")
    _age(root, S1, 99)

    assert sw.sweep_expired() == 0

    assert (target / "precious").read_text() == "x"


@pytest.mark.asyncio
async def test_a_use_renews_the_folder(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A use renews the marker, so the sweep keeps the folder."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "f.txt").write_text("x")
    _age(root, S1, 20)

    await read_executor("/workspace/f.txt", ctx=_ctx(S1))

    assert sw.sweep_expired() == 0
    assert folder.exists()


def test_a_sweep_of_a_missing_root_does_nothing(root: Path) -> None:
    """A sweep of a missing root does nothing."""
    assert sw.sweep_expired() == 0


# ---------------------------------------------------------------------------
# Owner and mode on a deployed gateway (root)
# ---------------------------------------------------------------------------


@pytest.fixture
def as_root(root: Path) -> Iterator[list[tuple[str, int, int]]]:
    """Run as root, and record each ``fchown`` by the path of the file it acts on."""
    calls: list[tuple[str, int, int]] = []

    def spy(fd: int, uid: int, gid: int) -> None:
        calls.append((os.readlink(f"/proc/self/fd/{fd}"), uid, gid))

    with (
        patch.object(sw.os, "geteuid", return_value=0),
        patch.object(sw.os, "fchown", side_effect=spy),
        patch.object(child_workspace, "_child_owns_workspace", return_value=True),
        patch.object(child_workspace.os, "fchown", side_effect=spy),
    ):
        yield calls


@pytest.mark.asyncio
async def test_what_write_creates_in_a_session_goes_to_the_sandbox_user(
    root: Path, as_root: list[tuple[str, int, int]]
) -> None:
    """Not to nobody: the sandbox runs as uid 1000 and must add files next to the package."""
    await write_executor("/workspace/pkg/calc.py", "x", ctx=_ctx(S1))

    given = {Path(path).relative_to(root.resolve()): ids for path, *ids in as_root}
    assert given[Path()] == [0, 0]  # the sessions root is root's
    assert given[Path(S1)] == [1000, 1000]
    assert given[Path(S1, "pkg")] == [1000, 1000]
    assert given[Path(S1, "pkg", "calc.py")] == [1000, 1000]
    assert all(ids != [65534, 65534] for ids in given.values())
    assert (root / S1).stat().st_mode & 0o777 == 0o700
    assert root.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_outside_a_session_write_still_gives_to_the_bash_child(
    tmp_path: Path, root: Path, as_root: list[tuple[str, int, int]]
) -> None:
    """Outside a session write still gives to the bash child."""
    with patch.object(child_workspace, "CHILD_ROOTS", (tmp_path,)):
        await write_executor(str(tmp_path / "x" / "a.txt"), "x", ctx=_ctx(S1))

    ids = {Path(path).name: (uid, gid) for path, uid, gid in as_root}
    assert ids["a.txt"] == (65534, 65534)


def _prepare(workspace_root: Path) -> tuple[list[tuple[Path, int, int]], list[tuple[Path, int]]]:
    """Run ``prepare_workspace`` as the cloud root, and return its chown and chmod calls."""
    chowns: list[tuple[Path, int, int]] = []
    chmods: list[tuple[Path, int]] = []

    def chown(path: Path, uid: int, gid: int, *, follow_symlinks: bool) -> None:
        chowns.append((Path(path), uid, gid))

    def chmod(path: Path, mode: int) -> None:
        chmods.append((Path(path), mode))

    with (
        patch.object(child_workspace, "_child_owns_workspace", return_value=True),
        patch.object(child_workspace.os, "chown", side_effect=chown),
        patch.object(child_workspace.os, "chmod", side_effect=chmod),
    ):
        child_workspace.prepare_workspace(workspace_root)
    return chowns, chmods


def test_startup_leaves_the_sessions_directory_alone(root: Path, tmp_path: Path) -> None:
    """prepare_workspace gives the tree to the child, and skips sessions, as it skips sandbox."""
    workspace_root = tmp_path / "ws"
    (workspace_root / "project").mkdir(parents=True)
    (workspace_root / "sessions" / S1 / "pkg").mkdir(parents=True)
    (workspace_root / "sessions" / S1 / "pkg" / "a.py").write_text("x")

    chowns, _ = _prepare(workspace_root)

    given = {path: (uid, gid) for path, uid, gid in chowns}
    assert given[workspace_root / "project"] == (65534, 65534)
    sessions = workspace_root / "sessions"
    assert not any(sessions in path.parents for path in given)  # nothing below it
    assert given.get(sessions, (0, 0)) == (0, 0)  # the directory itself is root's


def test_startup_skips_the_sessions_directory_that_the_setting_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 3: a different name in the setting must not hand every session to nobody."""
    workspace_root = tmp_path / "ws"
    other = workspace_root / "my_sessions"
    (other / S1 / "pkg").mkdir(parents=True)
    (workspace_root / "project").mkdir()
    monkeypatch.setattr(settings, "session_workspace_root", str(other))

    chowns, _ = _prepare(workspace_root)

    given = {path: (uid, gid) for path, uid, gid in chowns}
    assert given[workspace_root / "project"] == (65534, 65534)
    assert not any(other in path.parents for path in given)
    assert given.get(other, (0, 0)) == (0, 0)


def test_startup_makes_the_workspace_root_s_and_sticky_and_creates_sessions(
    tmp_path: Path,
) -> None:
    """Item 1, the cause: nobody cannot rename or replace an entry that root owns in the workspace."""
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()

    chowns, chmods = _prepare(workspace_root)

    # The directory is made root's. A test run as non-root finds it at the test user's ids, so a
    # chown call shows; a run as root finds (0, 0) already and needs none.
    assert {(p, u, g) for p, u, g in chowns if p == workspace_root} <= {(workspace_root, 0, 0)}
    assert (workspace_root, 0o1777) in chmods  # sticky, like /tmp
    assert (workspace_root / "sessions").is_dir()  # not left for the child to create
    assert (workspace_root / "sandbox").is_dir()


# ---------------------------------------------------------------------------
# The mount of the sandbox
# ---------------------------------------------------------------------------


async def _docker_run_args(
    tmp_path: Path, *, volume: str, workspace: Path | None, limit: int | None = 1000
) -> list[str]:
    """Run ``run_in_sandbox`` on mocks, and return the ``docker run`` arguments."""
    ws_root = tmp_path / "ws"
    ws_root.mkdir(exist_ok=True)
    run_proc = MagicMock(returncode=0)
    run_proc.communicate = AsyncMock(return_value=(b"", b""))
    rm_proc = MagicMock(returncode=0)
    rm_proc.communicate = AsyncMock(return_value=(b"", b""))
    captured: list[list[str]] = []

    async def _capture(*args: str, **_kwargs: Any) -> MagicMock:
        captured.append(list(args))
        return run_proc if args[1] == "run" else rm_proc

    from personal_agent.tools.primitives import sandbox

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_capture)),
        patch.object(sandbox, "settings") as mock_settings,
        patch.object(sandbox, "WORKSPACE_ROOT", ws_root),
    ):
        mock_settings.sandbox_network = "net"
        mock_settings.sandbox_scratch_volume = volume
        result = await run_in_sandbox(
            image="img",
            script="print(1)",
            timeout_seconds=10,
            scratch_host_path=ws_root / "sandbox" / "trace-a",
            workspace_host_path=workspace,
            workspace_limit_bytes=limit,
        )
    assert result.started
    return [args for args in captured if args[1] == "run"][0]


def _mounts(run_args: list[str]) -> dict[str, str]:
    """Where the daemon takes each destination from: ``volume:subpath`` or ``host:path``."""
    found: dict[str, str] = {}
    for index, arg in enumerate(run_args):
        if arg == "-v":
            source, destination, _mode = run_args[index + 1].rsplit(":", 2)
            found[destination] = f"host:{source}"
        if arg == "--mount":
            fields = dict(part.partition("=")[::2] for part in run_args[index + 1].split(","))
            found[fields["dst"]] = f"{fields['src']}:{fields['volume-subpath']}"
    return found


@pytest.mark.asyncio
async def test_the_sandbox_mounts_the_session_folder_by_volume_subpath(tmp_path: Path) -> None:
    """The sandbox mounts the session folder by volume subpath."""
    folder = tmp_path / "ws" / "sessions" / S1
    args = await _docker_run_args(tmp_path, volume=_VOLUME, workspace=folder)

    assert _mounts(args) == {
        "/sandbox": f"{_VOLUME}:sandbox/trace-a",
        "/workspace": f"{_VOLUME}:sessions/{S1}",
    }
    assert args[args.index("--workdir") + 1] == "/workspace"
    assert args[args.index("--ulimit") + 1] == "fsize=1000"


@pytest.mark.asyncio
async def test_two_sessions_mount_two_subpaths(tmp_path: Path) -> None:
    """Two sessions mount two subpaths."""
    one = await _docker_run_args(
        tmp_path, volume=_VOLUME, workspace=tmp_path / "ws" / "sessions" / S1
    )
    two = await _docker_run_args(
        tmp_path, volume=_VOLUME, workspace=tmp_path / "ws" / "sessions" / S2
    )

    assert _mounts(one)["/workspace"].endswith(f"sessions/{S1}")
    assert _mounts(two)["/workspace"].endswith(f"sessions/{S2}")


@pytest.mark.asyncio
async def test_without_a_volume_the_session_folder_is_a_bind_mount(tmp_path: Path) -> None:
    """Without a volume the session folder is a bind mount."""
    folder = tmp_path / "ws" / "sessions" / S1
    args = await _docker_run_args(tmp_path, volume="", workspace=folder)

    assert _mounts(args)["/workspace"] == f"host:{folder}"


@pytest.mark.asyncio
async def test_with_no_workspace_the_run_is_as_before(tmp_path: Path) -> None:
    """With no workspace the run is as before."""
    args = await _docker_run_args(tmp_path, volume=_VOLUME, workspace=None)

    assert list(_mounts(args)) == ["/sandbox"]
    assert "--workdir" not in args
    assert "--ulimit" not in args


@pytest.mark.asyncio
async def test_the_hardening_flags_hold_with_a_workspace(tmp_path: Path) -> None:
    """The hardening flags hold with a workspace."""
    args = await _docker_run_args(
        tmp_path, volume=_VOLUME, workspace=tmp_path / "ws" / "sessions" / S1
    )

    assert "--read-only" in args
    assert "--network=none" in args
    assert args[args.index("-u") + 1] == "1000:1000"
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"
    assert "--privileged" not in args


@pytest.mark.asyncio
async def test_a_workspace_outside_the_volume_is_not_mounted(tmp_path: Path) -> None:
    """A workspace outside the volume is not mounted."""
    from personal_agent.tools.primitives import sandbox

    with patch.object(sandbox, "WORKSPACE_ROOT", tmp_path / "ws"):
        with pytest.raises(ValueError):
            sandbox._mount_args(tmp_path / "elsewhere" / S1, "/workspace", _VOLUME)
        with pytest.raises(ValueError):  # a part that is no plain name
            sandbox._mount_args(tmp_path / "ws" / "sessions" / "a,b", "/workspace", _VOLUME)


# ---------------------------------------------------------------------------
# run_python: the executor
# ---------------------------------------------------------------------------


def _ok(stdout: str = "") -> SandboxResult:
    return SandboxResult(exit_code=0, stdout=stdout, stderr="", oom=False, timed_out=False)


@pytest.mark.asyncio
async def test_run_python_passes_the_session_folder_to_the_sandbox(root: Path) -> None:
    """Run python passes the session folder to the sandbox."""
    run = AsyncMock(return_value=_ok("hi"))
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", run),
    ):
        result = await run_python_executor("print(1)", ctx=_ctx(S1))

    kwargs = run.call_args.kwargs
    assert kwargs["workspace_host_path"] == root / S1
    assert kwargs["workspace_limit_bytes"] == 200 * 1024 * 1024
    assert (root / S1).is_dir()
    assert result["workspace"] == "/workspace"
    assert result["workspace_limit_bytes"] == 200 * 1024 * 1024
    assert "workspace_over_limit" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [None, "unknown", "../etc"])
async def test_run_python_with_no_session_runs_as_before(root: Path, session: str | None) -> None:
    """Run python with no session runs as before."""
    run = AsyncMock(return_value=_ok())
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", run),
    ):
        result = await run_python_executor("print(1)", ctx=_ctx(session))

    assert run.call_args.kwargs["workspace_host_path"] is None
    assert run.call_args.kwargs["workspace_limit_bytes"] is None
    assert not any(key.startswith("workspace") for key in result)
    assert not root.exists()


@pytest.mark.asyncio
async def test_run_python_reports_a_workspace_over_its_limit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run can add files, so the result says when the folder is over, and write refuses."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)

    async def fill(**kwargs: Any) -> SandboxResult:
        (kwargs["workspace_host_path"] / "big.bin").write_bytes(b"0" * 2_000_000)
        return _ok()

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", side_effect=fill),
    ):
        result = await run_python_executor("print(1)", ctx=_ctx(S1))

    assert result["workspace_bytes"] == 2_000_000
    assert "over its size or file limit" in result["workspace_over_limit"]
    with pytest.raises(WriteError):
        await write_executor("/workspace/more.txt", "x", ctx=_ctx(S1))


@pytest.mark.asyncio
async def test_run_python_says_when_the_workspace_could_not_be_prepared(root: Path) -> None:
    """Run python says when the workspace could not be prepared."""
    run = AsyncMock(return_value=_ok())
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", run),
        patch.object(run_python_module, "ensure_session_folder", side_effect=OSError("denied")),
    ):
        result = await run_python_executor("print(1)", ctx=_ctx(S1))

    assert run.call_args.kwargs["workspace_host_path"] is None
    assert "not mounted" in result["workspace_error"]


# ---------------------------------------------------------------------------
# AC-5: the approval rules do not change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["NORMAL"])
def test_no_card_with_the_network_off_and_a_card_with_it_on(mode: str) -> None:
    """The production rules: run_python asks only for network=true, as before."""
    rules = load_permission_rules()

    off = evaluate_permission("run_python", {"script": "1"}, mode, rules)
    explicit_off = evaluate_permission("run_python", {"script": "1", "network": False}, mode, rules)
    on = evaluate_permission("run_python", {"script": "1", "network": True}, mode, rules)

    assert off.decision == "allow"
    assert explicit_off.decision == "allow"
    assert on.decision == "ask"


def test_write_edit_read_in_the_workspace_need_no_card() -> None:
    """Write edit read in the workspace need no card."""
    rules = load_permission_rules()
    for tool, args in (
        ("write", {"path": "/workspace/a.py", "content": "x"}),
        ("edit", {"path": "/workspace/a.py", "old_string": "a", "new_string": "b"}),
        ("read", {"path": "/workspace/a.py"}),
    ):
        assert evaluate_permission(tool, args, "NORMAL", rules).decision == "allow"


def test_the_session_folder_is_an_unattended_write_path() -> None:
    """FRE-1862 names this as a change to tools.yaml: write adds no approval advisory there."""
    assert write_module._is_unattended_path(Path(f"/app/agent_workspace/sessions/{S1}/a.py"))
    # FRE-1875: write never reaches the run_python scratch folder, so it is no unattended path.
    assert not write_module._is_unattended_path(Path("/app/agent_workspace/sandbox/t/a"))
    assert not write_module._is_unattended_path(Path("/app/agent_workspace/notes/a.md"))


def test_the_real_path_rules_allow_the_session_folder_and_keep_the_code_forbidden() -> None:
    """The real path rules allow the session folder and keep the code forbidden."""
    from personal_agent.tools.primitives._governance import _check_path_governance

    for tool in ("read", "write", "edit"):
        _check_path_governance(Path(f"/app/agent_workspace/sessions/{S1}/a.py"), tool_name=tool)
    with pytest.raises(PathRefusalError):
        _check_path_governance(Path("/app/src/personal_agent/x.py"), tool_name="write")


# ---------------------------------------------------------------------------
# AC-6: the descriptions say what persists and where
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", [write_tool, edit_tool, read_tool, run_python_tool])
def test_each_description_names_the_workspace(tool: Any) -> None:
    """Each description names the workspace."""
    description = tool.description
    assert "/workspace" in description
    assert "session" in description


def test_the_run_python_description_says_what_persists_and_how_to_run_tests() -> None:
    """The run python description says what persists and how to run tests."""
    description = run_python_tool.description
    assert "stays for the next call and the next turn" in description
    assert "No other session" in description
    assert "unittest" in description
    assert "pytest is not installed" not in description  # FRE-1867
    assert "do not persist" in description  # /sandbox scratch
    assert "use write for a file that must persist" not in description


@pytest.mark.parametrize("tool", [write_tool, run_python_tool])
def test_the_privacy_claim_names_its_condition(tool: Any) -> None:
    """On a local gateway bash shares the gateway account, so the claim carries that condition."""
    description = " ".join(tool.description.split())
    assert (
        "No other session can see it" in description
        or "no other session can see them" in description
    )
    assert "on a local gateway the bash tool shares the gateway account" in description


# ---------------------------------------------------------------------------
# AC-1, AC-2, AC-3 end to end, in the real sandbox image
# ---------------------------------------------------------------------------

_IMAGE = "seshat-sandbox-python:0.3"


def _sandbox_image_present() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", _IMAGE],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0


_RUN_TESTS = (
    "import subprocess, sys; "
    "subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-v'], cwd='/workspace')"
)


@pytest.mark.skipif(not _sandbox_image_present(), reason="Docker or the sandbox image is missing")
@pytest.mark.asyncio
async def test_ac1_ac2_ac3_a_package_written_then_run_in_the_real_sandbox(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: write a package and a test, run the test in the sandbox, and it passes.

    AC-2: the files are there on the next call, and in a new context of the same session.
    AC-3: another session sees an empty /workspace, and cannot read the files with the tools.
    """
    monkeypatch.setattr(settings, "sandbox_image", _IMAGE)
    one = _ctx(S1)
    await write_executor("/workspace/calc/__init__.py", "", ctx=one)
    await write_executor("/workspace/calc/ops.py", "def add(a, b):\n    return a + b\n", ctx=one)
    await write_executor(
        "/workspace/test_ops.py",
        "import unittest\nfrom calc.ops import add\n\n\n"
        "class AddTest(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\n"
        "if __name__ == '__main__':\n    unittest.main()\n",
        ctx=one,
    )

    first = await run_python_executor(_RUN_TESTS, ctx=one)
    assert first["exit_code"] == 0
    assert "test_add" in first["stderr"] and first["stderr"].rstrip().endswith("OK")

    # AC-2: the next call of a new turn lists the files, and a file that the script made.
    second = await run_python_executor(
        "import os; open('/workspace/made_by_script.txt', 'w').write('from the sandbox'); "
        "print(sorted(os.listdir('/workspace')))",
        ctx=_ctx(S1),
    )
    assert "calc" in second["stdout"] and "test_ops.py" in second["stdout"]
    read = await read_executor("/workspace/made_by_script.txt", ctx=_ctx(S1))
    assert read["content"].strip() == "from the sandbox"
    await edit_executor("/workspace/calc/ops.py", "a + b", "a + b + 0", ctx=_ctx(S1))
    third = await run_python_executor(_RUN_TESTS, ctx=_ctx(S1))
    assert third["exit_code"] == 0

    # AC-3: the other session sees nothing of it.
    other = await run_python_executor("import os; print(os.listdir('/workspace'))", ctx=_ctx(S2))
    assert other["stdout"].strip() == "[]"
    with pytest.raises(PathRefusalError):
        await read_executor(str(root / S1 / "calc" / "ops.py"), ctx=_ctx(S2))


# ---------------------------------------------------------------------------
# Review fixes (FRE-1862)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item1_a_renamed_sessions_root_gives_no_cross_session_read(
    root: Path, tmp_path: Path
) -> None:
    """Item 1: the bash child renames the sessions root. The tools still refuse the victim."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S1))
    moved = tmp_path / "ws" / "old"
    root.rename(moved)  # what `bash mv /app/agent_workspace/sessions /app/agent_workspace/old` does
    victim = moved / S1 / "secret.txt"

    for call in (
        read_executor(str(victim), ctx=_ctx(S2)),
        write_executor(str(victim), "overwritten", ctx=_ctx(S2)),
        edit_executor(str(victim), "mine", "taken", ctx=_ctx(S2)),
        read_executor(str(moved / S1), ctx=_ctx(S2)),
    ):
        with pytest.raises(PathRefusalError) as refused:
            await call
        assert refused.value.code == "forbidden_path"

    assert victim.read_text() == "mine"


@pytest.mark.asyncio
async def test_item1_a_path_below_the_workspace_with_no_session_name_is_refused(
    tmp_path: Path, root: Path
) -> None:
    """FRE-1875 reverses the narrow barrier: any path of the volume outside the own folder fails."""
    notes = tmp_path / "ws" / "notes" / "plan.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("plan")

    with pytest.raises(PathRefusalError):
        await read_executor(str(notes), ctx=_ctx(S1))


def test_item1_the_workspace_root_is_sticky_so_nobody_cannot_rename_the_sessions_root(
    tmp_path: Path,
) -> None:
    """Item 1: the kernel rule. In a sticky directory only the owner of an entry can rename it."""
    # The mode is what startup sets. A sticky directory (like /tmp) refuses a rename of an entry
    # that another account owns, and nobody owns neither the workspace nor ``sessions``.
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    _, chmods = _prepare(workspace_root)

    assert (workspace_root, 0o1777) in chmods
    assert 0o1777 & stat.S_ISVTX


@pytest.mark.asyncio
async def test_item4_a_network_run_gets_no_workspace(root: Path) -> None:
    """Item 4: a planted module cannot run on the network under a card for another script."""
    run = AsyncMock(return_value=_ok("hi"))
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", run),
        patch.object(run_python_module, "ensure_session_folder") as ensure,
    ):
        result = await run_python_executor("print(1)", network=True, ctx=_ctx(S1))

    ensure.assert_not_called()
    assert run.call_args.kwargs["workspace_host_path"] is None
    assert run.call_args.kwargs["workspace_limit_bytes"] is None
    assert run.call_args.kwargs["network"] is True
    assert not any(key.startswith("workspace") for key in result)


def test_item4_the_description_says_that_a_network_call_has_no_workspace() -> None:
    """Item 4 and item 10: the description states both."""
    description = run_python_tool.description
    assert "network=true gets no /workspace" in description
    assert "caps every single file" in description


@pytest.mark.asyncio
async def test_item4_seeded_a_planted_module_would_run_first_with_the_workspace_mounted(
    tmp_path: Path,
) -> None:
    """Seeded negative: with the mount and the working directory, ``import httpx`` finds the plant."""
    folder = tmp_path / "ws" / "sessions" / S1
    args = await _docker_run_args(tmp_path, volume=_VOLUME, workspace=folder)

    assert args[args.index("--workdir") + 1] == "/workspace"  # python -c puts it first on sys.path


@pytest.mark.parametrize(
    ("euid", "profile", "available"),
    [(0, "cloud", True), (0, "eval", True), (1000, "local", True), (1000, "cloud", False)],
)
def test_item5_a_gateway_that_cannot_keep_folders_private_gives_no_workspace(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    euid: int,
    profile: str,
    available: bool,
) -> None:
    """Item 5: not root, and not the local profile: no workspace at all."""
    monkeypatch.setattr(settings, "deployment_profile", profile)
    with patch.object(sw.os, "geteuid", return_value=euid):
        assert (sw.session_folder(S1) is not None) is available
        assert (sw.workspace_available()) is available


@pytest.mark.asyncio
async def test_item5_a_gateway_that_is_not_root_makes_the_folders_private(root: Path) -> None:
    """Item 5: the mode is set by the owner, so a non-root gateway keeps 0700, not 0755."""
    await write_executor("/workspace/a.txt", "x", ctx=_ctx(S1))

    assert (root / S1).stat().st_mode & 0o777 == 0o700
    assert root.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_item5_with_no_workspace_run_python_runs_as_before(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 5: no workspace is not an error for run_python, and /workspace is refused."""
    monkeypatch.setattr(settings, "deployment_profile", "cloud")
    run = AsyncMock(return_value=_ok())
    with (
        patch.object(sw.os, "geteuid", return_value=1000),
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", run),
    ):
        result = await run_python_executor("print(1)", ctx=_ctx(S1))
        with pytest.raises(PathRefusalError):
            await write_executor("/workspace/a.txt", "x", ctx=_ctx(S1))

    assert run.call_args.kwargs["workspace_host_path"] is None
    assert not any(key.startswith("workspace") for key in result)
    assert not root.exists()


@pytest.mark.asyncio
async def test_item3_a_sessions_root_outside_the_workspace_gives_no_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 3: the root must be a direct child of the workspace directory."""
    monkeypatch.setattr(settings, "session_workspace_root", str(tmp_path / "elsewhere" / "s"))
    monkeypatch.setattr(sw, "WORKSPACE_BASE", tmp_path / "ws")

    assert sw.session_folder(S1) is None
    with pytest.raises(PathRefusalError):
        await write_executor("/workspace/a.txt", "x", ctx=_ctx(S1))


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "oom"])
async def test_item7_a_timeout_or_oom_carries_the_workspace_note(
    root: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Item 7: the error of a stopped run says that the workspace is over its limit."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)

    async def fill(**kwargs: Any) -> SandboxResult:
        (kwargs["workspace_host_path"] / "big.bin").write_bytes(b"0" * 2_000_000)
        return SandboxResult(
            exit_code=137 if outcome == "oom" else 1,
            stdout="",
            stderr="",
            oom=outcome == "oom",
            timed_out=outcome == "timeout",
        )

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch.object(run_python_module, "run_in_sandbox", side_effect=fill),
        pytest.raises(run_python_module.RunPythonError) as error,
    ):
        await run_python_executor("print(1)", ctx=_ctx(S1))

    assert error.value.code == ("timeout" if outcome == "timeout" else "out_of_memory")
    assert "over its size or file limit" in error.value.message


@pytest.mark.asyncio
async def test_item8_a_worker_grant_maps_a_workspace_path_to_the_session_folder(
    root: Path,
) -> None:
    """Item 8: a HYBRID worker in the same session reads the file that the primary wrote."""
    from personal_agent.governance.worker_read_grant import ReadGrant

    await write_executor("/workspace/report.md", "the report", ctx=_ctx(S1))

    grant = ReadGrant.for_task(["/workspace/report.md"], trace_id="t", session_id=S1)
    assert [f.real_path for f in grant.files] == [str((root / S1 / "report.md").resolve())]

    result = await read_executor("/workspace/report.md", ctx=_ctx(S1), read_grant=grant)
    assert result["content"] == "the report"
    # The path that the task message shows is the real path, and it reads too.
    real = await read_executor(grant.files[0].real_path, ctx=_ctx(S1), read_grant=grant)
    assert real["content"] == "the report"


@pytest.mark.asyncio
async def test_item8_a_grant_for_another_session_or_none_drops_the_workspace_path(
    root: Path,
) -> None:
    """Item 8: no session, or another session, grants nothing."""
    from personal_agent.governance.worker_read_grant import ReadGrant

    await write_executor("/workspace/report.md", "the report", ctx=_ctx(S1))

    assert ReadGrant.for_task(["/workspace/report.md"], trace_id="t").files == ()
    assert ReadGrant.for_task(["/workspace/report.md"], trace_id="t", session_id=S2).files == ()
    # The real path of another session's file is not granted through a session id either.
    other = str(root / S1 / "report.md")
    grant = ReadGrant.for_task([other], trace_id="t", session_id=S2)
    with pytest.raises(PathRefusalError):
        await read_executor(other, ctx=_ctx(S2), read_grant=grant)


# ---------------------------------------------------------------------------
# The live check of FRE-1862 (AC-7): two faults that no earlier test could see
# ---------------------------------------------------------------------------


def _mount_value(run_args: list[str], destination: str) -> str:
    """Return the exact ``--mount`` value of one destination."""
    values = [
        run_args[index + 1]
        for index, arg in enumerate(run_args)
        if arg == "--mount" and f"dst={destination}," in run_args[index + 1] + ","
    ]
    assert len(values) == 1, run_args
    return values[0]


@pytest.mark.asyncio
async def test_fault1_the_workspace_volume_mount_does_not_copy_up(tmp_path: Path) -> None:
    """Fault 1: the daemon copies the image's mount point (root, 0755) onto an empty subpath.

    The sandbox image has no ``/workspace``, so the daemon makes the mount point as root 0755 and,
    with copy-up, writes that owner and mode onto the session folder. ``volume-nocopy`` stops it.
    """
    folder = tmp_path / "ws" / "sessions" / S1
    args = await _docker_run_args(tmp_path, volume=_VOLUME, workspace=folder)

    assert _mount_value(args, "/workspace") == (
        f"type=volume,src={_VOLUME},dst=/workspace,volume-subpath=sessions/{S1},volume-nocopy"
    )


@pytest.mark.asyncio
async def test_fault1_the_scratch_mount_is_unchanged(tmp_path: Path) -> None:
    """The image has ``/sandbox`` (uid 1000), so copy-up copies the owner that the run needs."""
    folder = tmp_path / "ws" / "sessions" / S1
    args = await _docker_run_args(tmp_path, volume=_VOLUME, workspace=folder)

    assert _mount_value(args, "/sandbox") == (
        f"type=volume,src={_VOLUME},dst=/sandbox,volume-subpath=sandbox/trace-a"
    )


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=120, check=False
    )


@pytest.mark.skipif(not _sandbox_image_present(), reason="Docker or the sandbox image is missing")
@pytest.mark.asyncio
async def test_fault1_a_real_run_keeps_the_session_folder_owner_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault 1, live form: a run with the workspace mount and workdir keeps 1000 and 0700.

    A throwaway volume holds an EMPTY session folder (uid 1000, mode 0700): a folder with a file
    in it hides the fault. The volume is new and is removed at the end. No production volume is
    touched.
    """
    volume = f"fre1862_probe_{uuid.uuid4().hex[:12]}"
    created = _docker("volume", "create", volume)
    assert created.returncode == 0, created.stderr
    try:

        def folder_state() -> str:
            seen = _docker(
                "run", "--rm", "--network=none", "-u", "0", "--entrypoint", "stat",
                "-v", f"{volume}:/v:ro", _IMAGE, "-c", "%u %a", f"/v/sessions/{S1}",
            )  # fmt: skip
            assert seen.returncode == 0, seen.stderr
            return seen.stdout.strip()

        prepared = _docker(
            "run", "--rm", "--network=none", "-u", "0", "--entrypoint", "sh",
            "-v", f"{volume}:/v", _IMAGE, "-c",
            f"mkdir -p /v/sessions/{S1} /v/sandbox/trace-a"
            f" && chown 1000:1000 /v/sessions/{S1} /v/sandbox/trace-a"
            f" && chmod 0700 /v/sessions/{S1}",
        )  # fmt: skip
        assert prepared.returncode == 0, prepared.stderr
        assert folder_state() == "1000 700"

        ws_root = tmp_path / "ws"
        (ws_root / "sessions" / S1).mkdir(parents=True)
        monkeypatch.setattr(sandbox_module, "WORKSPACE_ROOT", ws_root)
        monkeypatch.setattr(settings, "sandbox_scratch_volume", volume)
        result = await run_in_sandbox(
            image=_IMAGE,
            script="open('/workspace/x.txt', 'w').write('from uid 1000')",
            timeout_seconds=60,
            scratch_host_path=ws_root / "sandbox" / "trace-a",
            workspace_host_path=ws_root / "sessions" / S1,
        )

        assert result.exit_code == 0, result.stderr
        assert folder_state() == "1000 700"
    finally:
        _docker("volume", "rm", "-f", volume)


# Fault 2: the path check of the executor sees /workspace paths of the own session only.


def _policy_ctx() -> tuple[Any, Any]:
    from personal_agent.config.governance_loader import load_governance_config
    from personal_agent.tools.executor import _validate_tool_arguments

    return _validate_tool_arguments, load_governance_config()


@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
def test_fault2_a_workspace_path_of_the_own_session_passes_the_policy_check(
    tool_name: str, root: Path
) -> None:
    """Fault 2: ``/workspace/a.py`` is a path of the session folder, and ``/app/**`` allows that."""
    validate, governance = _policy_ctx()

    result = validate(tool_name, {"path": "/workspace/a.py"}, governance, S1)

    assert result.allowed is True


def test_fault2_the_policy_check_applies_its_rules_to_the_real_path(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rules see ``/app/.../sessions/<id>/a.py``: an allow list that omits it refuses."""
    validate, governance = _policy_ctx()
    monkeypatch.setattr(governance.tools["write"], "allowed_paths", ["/nowhere/**"])
    refused = validate("write", {"path": "/workspace/a.py"}, governance, S1)

    assert refused.allowed is False
    assert str(root / S1 / "a.py") in refused.reason

    monkeypatch.setattr(governance.tools["write"], "allowed_paths", [str(root / S1) + "/**"])
    assert validate("write", {"path": "/workspace/a.py"}, governance, S1).allowed is True
    # The raw name is not what the rule sees: a rule for /workspace/** alone matches nothing.
    monkeypatch.setattr(governance.tools["write"], "allowed_paths", ["/workspace/**"])
    assert validate("write", {"path": "/workspace/a.py"}, governance, S1).allowed is False


@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
@pytest.mark.parametrize(
    "path",
    [
        "/workspace/../../etc/passwd",
        "/workspace/../a.py",
        "/workspace/pkg/../../../x",
        "/workspace/../" + S2 + "/a.py",
    ],
)
def test_fault2_a_traversal_out_of_the_session_folder_is_refused(
    tool_name: str, path: str, root: Path
) -> None:
    """A ``/workspace/..`` path that leaves the own folder is refused with ``path_refused``."""
    validate, governance = _policy_ctx()

    result = validate(tool_name, {"path": path}, governance, S1)

    assert result.allowed is False
    assert result.error.code == "path_refused"
    # FRE-1678: a refused ``read`` path still points at artifact_read.
    assert ("artifact_read" in result.error.next_action) is (tool_name == "read")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
async def test_fault2_the_folder_of_another_session_stays_refused_by_the_tool(
    tool_name: str, root: Path
) -> None:
    """The real path of another session's folder is still refused by ``resolve_path`` in the tool.

    The policy check maps only ``/workspace``. The tool keeps the other-session rule.
    """
    await write_executor("/workspace/a.py", "x = 1\n", ctx=_ctx(S2))
    other = str(root / S2 / "a.py")

    with pytest.raises(PathRefusalError):
        if tool_name == "read":
            await read_executor(other, ctx=_ctx(S1))
        elif tool_name == "write":
            await write_executor(other, "y", ctx=_ctx(S1))
        else:
            await edit_executor(other, "x", "y", ctx=_ctx(S1))


@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
@pytest.mark.parametrize("path", ["/workspace/a\u0000b", "/workspace/a\ud800b"])
def test_fault2_a_path_that_cannot_resolve_is_refused_not_raised(
    tool_name: str, path: str, root: Path
) -> None:
    """A NUL byte or a lone surrogate in a ``/workspace`` path is a refusal, never an exception."""
    validate, governance = _policy_ctx()

    result = validate(tool_name, {"path": path}, governance, S1)

    assert result.allowed is False
    assert result.error.code == "path_refused"
    assert ("artifact_read" in result.error.next_action) is (tool_name == "read")


def test_fault2_a_link_out_of_the_folder_is_refused(root: Path, tmp_path: Path) -> None:
    """A link in the session folder to a file outside it does not pass."""
    validate, governance = _policy_ctx()
    sw.ensure_session_folder(S1)
    (root / S1 / "out").symlink_to("/etc")

    result = validate("write", {"path": "/workspace/out/cron.d/x"}, governance, S1)

    assert result.allowed is False


@pytest.mark.parametrize("session_id", [None, "not-a-uuid"])
def test_fault2_a_workspace_path_without_a_session_is_refused(
    session_id: str | None, root: Path
) -> None:
    """With no session there is no ``/workspace``: the call is refused, and nothing is made."""
    validate, governance = _policy_ctx()

    result = validate("write", {"path": "/workspace/a.py"}, governance, session_id)

    assert result.allowed is False
    assert not root.exists()


def test_fault2_other_paths_keep_their_rules(root: Path) -> None:
    """Paths outside /workspace are checked as before, with the raw name."""
    validate, governance = _policy_ctx()

    assert validate("write", {"path": "/tmp/x.py"}, governance, S1).allowed is True
    assert validate("write", {"path": "/etc/hosts"}, governance, S1).allowed is False
    assert validate("write", {"path": "/workspacefoo/a.py"}, governance, S1).allowed is False
    assert validate("read", {"path": "/etc/passwd"}, governance, S1).allowed is False


@pytest.mark.asyncio
async def test_fault2_the_permission_check_passes_the_session_id_on(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through ``_check_permissions``: write to ``/workspace/a.py`` is allowed in a session."""
    from personal_agent.config.governance_loader import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import _check_permissions

    use_rules(monkeypatch, allow=["write"])
    governance = load_governance_config()

    async def check(path: str, session_id: str) -> Any:
        return await _check_permissions(
            tool_name="write",
            tool_def=write_tool,
            arguments={"path": path, "content": "x"},
            current_mode=Mode.NORMAL,
            governance_config=governance,
            session_id=session_id,
            trace_ctx=_ctx(session_id),  # the tool reads the session from this context
        )

    assert (await check("/workspace/a.py", S1)).allowed is True
    assert (await check("/workspace/../../etc/passwd", S1)).allowed is False
    assert (await check("/workspace/../" + S2 + "/a.py", S1)).allowed is False


@pytest.mark.asyncio
async def test_fault2_the_permission_check_reads_the_session_from_the_trace_context(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool maps ``/workspace`` with ``ctx.session_id``, so the check must use that id too.

    The two ids differ here. The file is in the folder of the trace context's session, and the
    ``session_id`` argument names another session that must not decide.
    """
    from personal_agent.config.governance_loader import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import _check_permissions

    use_rules(monkeypatch, allow=["write"])
    governance = load_governance_config()
    recorded: list[str | None] = []
    real_resolve = sw.resolve_path

    def spy(raw_path: str, session_id: str | None, **kwargs: Any) -> Path:
        recorded.append(session_id)
        return real_resolve(raw_path, session_id, **kwargs)

    monkeypatch.setattr(sw, "resolve_path", spy)

    result = await _check_permissions(
        tool_name="write",
        tool_def=write_tool,
        arguments={"path": "/workspace/a.py", "content": "x"},
        current_mode=Mode.NORMAL,
        governance_config=governance,
        session_id=S2,
        trace_ctx=_ctx(S1),
    )

    assert result.allowed is True
    assert recorded == [S1]
    assert (root / S1).is_dir() and not (root / S2).exists()


# ---------------------------------------------------------------------------
# FRE-1875: no path in the workspace volume outside the own session folder
# ---------------------------------------------------------------------------


def _outside_paths(root: Path) -> list[str]:
    """The three shapes of the incident: a project folder, another session, the volume root."""
    base = root.parent
    return [
        str(base / "click-counter" / "x"),
        str(root / S2 / "x"),
        str(base / "x"),
    ]


async def _call(tool_name: str, path: str, session_id: str | None) -> Any:
    ctx = _ctx(session_id)
    if tool_name == "read":
        return await read_executor(path, ctx=ctx)
    if tool_name == "write":
        return await write_executor(path, "y", ctx=ctx)
    return await edit_executor(path, "x", "y", ctx=ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
@pytest.mark.parametrize("which", [0, 1, 2])
async def test_fre1875_a_path_in_the_volume_outside_the_own_folder_is_refused(
    tool_name: str, which: int, root: Path
) -> None:
    """AC-2: write, edit and read refuse the project folder, another session and the volume root.

    The refusal tells the model to use /workspace, and nothing is created.
    """
    path = _outside_paths(root)[which]
    victim = Path(path)
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_text("x")

    with pytest.raises(PathRefusalError) as refused:
        await _call(tool_name, path, S1)

    assert "/workspace" in refused.value.next_action
    assert victim.read_text() == "x"  # not read into a result, not changed


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
async def test_fre1875_a_new_file_in_a_new_project_folder_is_not_created(
    tool_name: str, root: Path
) -> None:
    """The incident: write made /app/agent_workspace/click-counter/index.html. It must not."""
    path = str(root.parent / "click-counter" / "index.html")

    with pytest.raises(PathRefusalError):
        await _call(tool_name, path, S1)

    assert not (root.parent / "click-counter").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
@pytest.mark.parametrize("session_id", [None, "", "not-a-uuid"])
async def test_fre1875_a_call_with_no_session_gets_no_path_in_the_volume(
    tool_name: str, session_id: str | None, root: Path
) -> None:
    """With no session there is no own folder: every path in the volume is refused."""
    target = root.parent / "notes.md"
    root.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x")

    with pytest.raises(PathRefusalError) as refused:
        await _call(tool_name, str(target), session_id)

    assert "/workspace" in refused.value.next_action


@pytest.mark.asyncio
async def test_fre1875_a_link_to_the_volume_does_not_get_around_the_rule(
    tmp_path: Path, root: Path
) -> None:
    """A link outside the volume that points into it resolves first, and is refused."""
    (root.parent / "project").mkdir(parents=True)
    (root.parent / "project" / "a.txt").write_text("x")
    link = tmp_path / "elsewhere"
    link.symlink_to(root.parent / "project")

    with pytest.raises(PathRefusalError):
        await read_executor(str(link / "a.txt"), ctx=_ctx(S1))


@pytest.mark.asyncio
async def test_fre1875_the_own_folder_and_other_paths_still_work(
    tmp_path: Path, root: Path
) -> None:
    """/workspace, the own real path and a path outside the volume are unchanged."""
    await write_executor("/workspace/a.txt", "one", ctx=_ctx(S1))
    own_real = root / S1 / "b.txt"
    await write_executor(str(own_real), "two", ctx=_ctx(S1))
    await edit_executor("/workspace/a.txt", "one", "uno", ctx=_ctx(S1))
    elsewhere = tmp_path / "elsewhere" / "c.txt"
    await write_executor(str(elsewhere), "three", ctx=_ctx(S1))

    assert (await read_executor("/workspace/a.txt", ctx=_ctx(S1)))["content"] == "uno"
    assert (await read_executor(str(own_real), ctx=_ctx(S1)))["content"] == "two"
    assert (await read_executor(str(elsewhere), ctx=_ctx(S1)))["content"] == "three"


_OWN_TRACE = "a" * 32  # the trace id that ``_ctx`` gives


def _scratch(root: Path, trace_id: str) -> Path:
    folder = root.parent / "sandbox" / trace_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@pytest.mark.asyncio
async def test_fre1875_read_opens_the_scratch_folder_of_the_current_trace(root: Path) -> None:
    """scratch_files names host paths in this turn's scratch folder, and read opens them."""
    (_scratch(root, _OWN_TRACE) / "out.txt").write_text("result")

    read = await read_executor(str(root.parent / "sandbox" / _OWN_TRACE / "out.txt"), ctx=_ctx(S1))

    assert read["content"] == "result"


@pytest.mark.asyncio
async def test_fre1875_read_refuses_another_trace_and_the_scratch_root(root: Path) -> None:
    """Another trace's folder, a file in the scratch root, and the root itself stay refused."""
    (_scratch(root, "b" * 32) / "out.txt").write_text("other")
    (root.parent / "sandbox" / "loose.txt").write_text("loose")

    for path in (
        root.parent / "sandbox" / ("b" * 32) / "out.txt",
        root.parent / "sandbox" / "loose.txt",
        root.parent / "sandbox",
        root.parent / "sandbox" / ("b" * 32),
    ):
        with pytest.raises(PathRefusalError) as refused:
            await read_executor(str(path), ctx=_ctx(S1))
        assert "/workspace" in refused.value.next_action


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["write", "edit"])
async def test_fre1875_write_and_edit_never_reach_the_scratch_folder(
    tool_name: str, root: Path
) -> None:
    """The scratch exception is for read alone, also for the own trace's folder."""
    target = _scratch(root, _OWN_TRACE) / "out.txt"
    target.write_text("x")

    with pytest.raises(PathRefusalError):
        await _call(tool_name, str(target), S1)
    with pytest.raises(PathRefusalError):
        await _call(tool_name, str(target.parent / "new.txt"), S1)

    assert target.read_text() == "x" and not (target.parent / "new.txt").exists()


@pytest.mark.parametrize("trace_id", [None, "", ".", "..", "x/y", "../sandbox/" + "b" * 32])
def test_fre1875_a_call_with_no_usable_trace_id_has_no_scratch_folder(
    trace_id: str | None, root: Path
) -> None:
    """No trace id (or one that is no plain path part) means no scratch folder: refused."""
    (_scratch(root, "b" * 32) / "out.txt").write_text("other")
    paths = [
        root.parent / "sandbox" / ("b" * 32) / "out.txt",
        root.parent / "sandbox" / _OWN_TRACE / "out.txt",
    ]

    for path in paths:
        with pytest.raises(PathRefusalError):
            sw.resolve_path(str(path), S1, trace_id=trace_id, allow_own_scratch=True)


@pytest.mark.asyncio
async def test_fre1875_a_link_in_the_own_scratch_folder_does_not_lead_out_of_it(
    root: Path,
) -> None:
    """The sandbox user owns the folder and can plant a link: it resolves, then is refused."""
    await write_executor("/workspace/secret.txt", "mine", ctx=_ctx(S2))
    (_scratch(root, "b" * 32) / "out.txt").write_text("other")
    scratch = _scratch(root, _OWN_TRACE)
    (scratch / "to_other_session").symlink_to(root / S2 / "secret.txt")
    (scratch / "to_other_trace").symlink_to(root.parent / "sandbox" / ("b" * 32) / "out.txt")
    (scratch / "to_project").symlink_to(root.parent)

    for name in ("to_other_session", "to_other_trace", "to_project"):
        with pytest.raises(PathRefusalError):
            await read_executor(str(scratch / name), ctx=_ctx(S1))


def test_fre1875_the_policy_check_gives_read_the_own_scratch_folder_only(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the permission step: read of own scratch passes the volume rule; the rest does not."""
    validate, governance = _policy_ctx()
    own = str(_scratch(root, _OWN_TRACE) / "out.txt")
    other = str(_scratch(root, "b" * 32) / "out.txt")
    monkeypatch.setattr(governance.tools["read"], "allowed_paths", [str(root.parent) + "/**"])
    monkeypatch.setattr(governance.tools["write"], "allowed_paths", [str(root.parent) + "/**"])

    assert validate("read", {"path": own}, governance, S1, _OWN_TRACE).allowed is True
    assert validate("read", {"path": other}, governance, S1, _OWN_TRACE).allowed is False
    assert validate("read", {"path": own}, governance, S1).allowed is False  # no trace id
    refused = validate("write", {"path": own}, governance, S1, _OWN_TRACE)
    assert refused.allowed is False and "/workspace" in refused.error.next_action


def test_fre1875_the_run_python_description_says_that_scratch_does_not_persist() -> None:
    """Durable files belong in /workspace, and scratch_files are readable in the same turn only."""
    description = " ".join(run_python_tool.description.split())

    assert "read opens them only in the same turn" in description
    assert "files that you need later belong in /workspace" in description


@pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
@pytest.mark.parametrize("which", [0, 1, 2])
def test_fre1875_the_policy_check_refuses_before_an_approval_card(
    tool_name: str, which: int, root: Path
) -> None:
    """The check in front of the permission step refuses the same paths, so no card is shown."""
    validate, governance = _policy_ctx()

    result = validate(tool_name, {"path": _outside_paths(root)[which]}, governance, S1)

    assert result.allowed is False
    assert result.error.code == "path_refused"
    assert "/workspace" in result.error.next_action


def test_fre1875_the_policy_check_still_passes_a_path_outside_the_volume(root: Path) -> None:
    """A path that is not in the volume keeps the old result (here: /tmp is allowed)."""
    validate, governance = _policy_ctx()

    assert validate("write", {"path": "/tmp/fre1875.txt"}, governance, S1).allowed is True
    assert validate("write", {"path": "/workspace/a.py"}, governance, S1).allowed is True


# ---------------------------------------------------------------------------
# FRE-1875: the descriptions say where JavaScript and builds run
# ---------------------------------------------------------------------------


def test_fre1875_the_run_python_description_says_that_node_runs_in_the_sandbox() -> None:
    """The sandbox holds Python and Node.js, and a JavaScript test runs there with subprocess."""
    description = " ".join(run_python_tool.description.split())

    assert "Python and Node.js" in description
    assert "write the files to /workspace" in description
    assert "subprocess" in description and "'node'" in description


def test_fre1875_the_run_python_description_puts_programs_on_workspace_in_scope() -> None:
    """Running node or a test runner on /workspace is in scope; only gateway work goes to bash."""
    description = " ".join(run_python_tool.description.split())

    assert "Running node, a test runner or another program on files in /workspace" in description
    assert "through subprocess is in scope" in description
    assert "shell commands that need the gateway itself" in description
    assert "Do not use it for shell commands (use bash)" not in description


@pytest.mark.asyncio
async def test_fre1875_a_missing_workspace_file_points_to_run_python_not_bash(root: Path) -> None:
    """The bash tool has no /workspace, so the hint for a /workspace path names run_python and os.listdir."""
    with pytest.raises(ReadError) as missing:
        await read_executor("/workspace/nope.js", ctx=_ctx(S1))

    assert missing.value.code == "not_a_file"
    assert "run_python" in missing.value.next_action
    assert "os.listdir" in missing.value.next_action
    assert "bash ls" not in missing.value.next_action


@pytest.mark.asyncio
async def test_fre1875_a_missing_file_elsewhere_keeps_the_bash_hint(
    tmp_path: Path, root: Path
) -> None:
    """A path outside /workspace keeps the old hint."""
    with pytest.raises(ReadError) as missing:
        await read_executor(str(tmp_path / "nope.txt"), ctx=_ctx(S1))

    assert "bash ls or find" in missing.value.next_action


def test_fre1875_the_bash_description_says_that_it_is_not_for_build_or_test_work() -> None:
    """The bash tool runs in the gateway, has no /workspace, and sends build work to run_python."""
    from personal_agent.tools.primitives.bash import bash_tool

    description = " ".join(bash_tool.description.split())

    assert "runs in the gateway" in description
    assert "has no /workspace" in description
    assert "not for build or test work" in description
    assert "use run_python" in description


@pytest.mark.parametrize("tool", [write_tool, edit_tool])
def test_fre1875_write_and_edit_do_not_offer_the_volume_root_as_a_durable_path(tool: Any) -> None:
    """The text no longer says that /app/agent_workspace/** is a durable place to write."""
    description = " ".join(tool.description.split())

    assert "/app/agent_workspace/**" not in description
    assert "outside /workspace" in description


# ---------------------------------------------------------------------------
# FRE-1875: Node.js in the real sandbox image
# ---------------------------------------------------------------------------

_NODE_TEST = """\
const test = require('node:test');
const assert = require('node:assert');
function add(a, b) { return a + b; }
test('add', () => { assert.strictEqual(add(2, 3), 5); });
"""

_RUN_NODE = (
    "import subprocess; "
    "print(subprocess.run(['node', '--version'], capture_output=True, text=True).stdout.strip()); "
    "subprocess.run(['node', 'add.test.js'], cwd='/workspace')"
)


def test_fre1875_the_default_sandbox_image_is_the_one_with_node() -> None:
    """The tag moved from 0.1, so a stale image without Node.js cannot be used by default."""
    assert settings.sandbox_image == "seshat-sandbox-python:0.3"
    assert _IMAGE == settings.sandbox_image


@pytest.mark.skipif(not _sandbox_image_present(), reason="Docker or the sandbox image is missing")
@pytest.mark.asyncio
async def test_fre1875_run_python_runs_node_and_a_node_test_from_workspace(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: run_python runs node --version, and a Node.js test that write put in /workspace."""
    monkeypatch.setattr(settings, "sandbox_image", _IMAGE)
    await write_executor("/workspace/add.test.js", _NODE_TEST, ctx=_ctx(S1))

    result = await run_python_executor(_RUN_NODE, ctx=_ctx(S1))

    assert result["exit_code"] == 0
    assert "v26." in result["stdout"], result["stdout"]
    assert "pass 1" in result["stdout"] and "fail 0" in result["stdout"], result["stdout"]
    # The sandbox still runs as the unprivileged user, with the network off.
    check = await run_python_executor(
        "import os, subprocess; print(os.getuid()); "
        "print(subprocess.run(['node', '-e', \"fetch('http://1.1.1.1').then("
        "()=>console.log('net'),()=>console.log('nonet'))\"], capture_output=True, "
        "text=True).stdout.strip())",
        ctx=_ctx(S1),
    )
    assert check["stdout"].split() == ["1000", "nonet"]
