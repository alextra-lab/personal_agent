"""One workspace folder per session, shared by write, edit, read and run_python (FRE-1862).

Most tests run with no Docker and no root. The AC-1 and AC-3 end-to-end tests start the real
sandbox image with a bind mount of a temporary directory, and skip when Docker or the image is
missing. The deployed form of the mount (volume and subpath) is covered by the argument tests.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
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
from personal_agent.tools.primitives import session_workspace as sw
from personal_agent.tools.primitives import write as write_module
from personal_agent.tools.primitives._governance import PathRefusalError
from personal_agent.tools.primitives.edit import EditError, edit_executor, edit_tool
from personal_agent.tools.primitives.read import ReadError, read_executor, read_tool
from personal_agent.tools.primitives.run_python import run_python_executor, run_python_tool
from personal_agent.tools.primitives.sandbox import SandboxResult, run_in_sandbox
from personal_agent.tools.primitives.write import WriteError, write_executor, write_tool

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
    await write_executor(str(root.parent / "outside.txt"), megabyte * 2, ctx=_ctx(S1))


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


def test_a_full_workspace_can_still_shrink(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check refuses growth only, so the model can delete files to make room."""
    monkeypatch.setattr(settings, "session_workspace_max_mb", 1)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "big.bin").write_bytes(b"0" * 2_000_000)  # over the limit already
    target = folder / "big.bin"

    sw.check_room(target, S1, new_bytes=10, replaces=True)  # shrinks
    with pytest.raises(sw.WorkspaceFullError):
        sw.check_room(folder / "new.txt", S1, new_bytes=10, replaces=False)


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

    assert sw.usage_bytes(folder) == 1500


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def test_the_sweep_removes_only_old_session_folders(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep removes only old session folders."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    old = sw.ensure_session_folder(S1)
    fresh = sw.ensure_session_folder(S2)
    assert old is not None and fresh is not None
    (old / "f.txt").write_text("x")
    long_ago = time.time() - 15 * 86400
    os.utime(old, (long_ago, long_ago))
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
    for entry in (keep_file, keep_name):
        os.utime(entry, (long_ago, long_ago))
    os.utime(link, (long_ago, long_ago), follow_symlinks=False)

    assert sw.sweep_expired() == 1

    assert not old.exists()
    assert fresh.exists()
    assert keep_file.exists() and keep_name.exists() and link.is_symlink()
    assert (target / "precious").read_text() == "x"


@pytest.mark.asyncio
async def test_a_use_renews_the_folder(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A use renews the folder."""
    monkeypatch.setattr(settings, "session_workspace_retention_days", 14)
    folder = sw.ensure_session_folder(S1)
    assert folder is not None
    (folder / "f.txt").write_text("x")
    long_ago = time.time() - 20 * 86400
    os.utime(folder, (long_ago, long_ago))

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


def test_startup_leaves_the_sessions_directory_alone(tmp_path: Path) -> None:
    """prepare_workspace gives the tree to the child, and skips sessions, as it skips sandbox."""
    workspace_root = tmp_path / "root"
    (workspace_root / "project").mkdir(parents=True)
    (workspace_root / "sessions" / S1 / "pkg").mkdir(parents=True)
    (workspace_root / "sessions" / S1 / "pkg" / "a.py").write_text("x")
    calls: list[Path] = []

    def spy(path: Path, uid: int, gid: int, *, follow_symlinks: bool) -> None:
        calls.append(Path(path))

    with (
        patch.object(child_workspace, "_child_owns_workspace", return_value=True),
        patch.object(child_workspace.os, "chown", side_effect=spy),
    ):
        child_workspace.prepare_workspace(workspace_root)

    assert workspace_root / "project" in calls
    assert not any(workspace_root / "sessions" in (path, *path.parents) for path in calls)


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
            fields = dict(part.split("=", 1) for part in run_args[index + 1].split(","))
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
    assert "over its size limit" in result["workspace_over_limit"]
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
    assert write_module._is_unattended_path(Path("/app/agent_workspace/sandbox/t/a"))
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
    assert "pytest is not installed" in description
    assert "do not persist" in description  # /sandbox scratch
    assert "use write for a file that must persist" not in description


# ---------------------------------------------------------------------------
# AC-1, AC-2, AC-3 end to end, in the real sandbox image
# ---------------------------------------------------------------------------

_IMAGE = "seshat-sandbox-python:0.1"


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
