"""The sandbox image keeps the working directory off sys.path, and holds pytest (FRE-1866, FRE-1867).

The static tests read the Dockerfile, the inventory and the places that name the image tag. The
end-to-end tests run the real image, and skip when Docker or the image is missing. To run them
against a throwaway build, set ``SESHAT_SANDBOX_TEST_IMAGE`` to its tag.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml  # type: ignore[import-untyped]

from personal_agent.config import settings
from personal_agent.telemetry import TraceContext
from personal_agent.tools.primitives import sandbox as sandbox_module
from personal_agent.tools.primitives import session_workspace as sw
from personal_agent.tools.primitives.run_python import run_python_executor, run_python_tool
from personal_agent.tools.primitives.sandbox import run_in_sandbox

_REPO = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO / "docker" / "sandbox" / "Dockerfile.python"
_EXPECTED_TAG = "seshat-sandbox-python:0.3"
_IMAGE = os.environ.get("SESHAT_SANDBOX_TEST_IMAGE", _EXPECTED_TAG)
_SESSION = "33333333-3333-4333-8333-333333333333"
_TRACE = "b" * 32


def _dockerfile_text() -> str:
    return _DOCKERFILE.read_text(encoding="utf-8")


def _entrypoint() -> list[str]:
    match = re.search(r"^ENTRYPOINT\s+(\[.*\])\s*$", _dockerfile_text(), re.MULTILINE)
    assert match is not None, "the Dockerfile has no exec-form ENTRYPOINT"
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, list)
    return [str(part) for part in parsed]


def _pytest_pin() -> str:
    match = re.search(r"\bpytest==(\d+(?:\.\d+)+)\b", _dockerfile_text())
    assert match is not None, "the Dockerfile does not pin pytest with =="
    return match.group(1)


# ---------------------------------------------------------------------------
# Static checks: no Docker needed
# ---------------------------------------------------------------------------


def test_fre1866_the_entrypoint_drops_the_working_directory_from_sys_path() -> None:
    """``-P`` keeps /sandbox off sys.path, and the script still comes after ``-c``."""
    entrypoint = _entrypoint()
    assert entrypoint[0] == "python"
    assert "-P" in entrypoint
    assert entrypoint[-1] == "-c", "the script is the next argument, so -c must come last"


def test_fre1867_pytest_is_pinned_in_the_dockerfile_and_the_inventory() -> None:
    """The Dockerfile pins pytest with ==, and the inventory records the same version."""
    version = _pytest_pin()
    inventory = yaml.safe_load(
        (_REPO / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
    )
    entries = [e for e in inventory["components"] if e.get("id") == "sandbox-pytest"]
    assert len(entries) == 1, "the inventory has one sandbox-pytest entry"
    entry = entries[0]
    assert entry["kind"] == "pip_package"
    assert entry["reference"] == f"pytest=={version}"
    assert entry["version"] == version
    assert entry["status"] == "pinned"
    assert entry["pinned_in"] == ["docker/sandbox/Dockerfile.python"]


def test_fre1867_the_description_names_pytest_and_its_pin() -> None:
    """run_python states that pytest is installed, with the pinned version."""
    description = " ".join(run_python_tool.description.split())
    assert "pytest is not installed" not in description
    assert f"pytest (version {_pytest_pin()} is installed)" in description
    assert "'-m', 'pytest', '-v'" in description
    assert "sys.path.insert(0, '/workspace')" in description


def test_fre1866_the_description_does_not_promise_the_working_directory_on_sys_path() -> None:
    """The documented test commands run in a child process with cwd=/workspace."""
    description = " ".join(run_python_tool.description.split())
    assert "cwd='/workspace'" in description
    assert "'unittest', 'discover'" in description


def test_the_image_tag_moved_to_0_3_everywhere_it_is_named() -> None:
    """A gateway cannot reuse the 0.2 image by accident: every place names 0.3."""
    assert settings.sandbox_image == _EXPECTED_TAG
    for relative in (
        "Makefile",
        ".env.example",
        "CLAUDE.md",
        "docker/sandbox/README.md",
        "docs/reference/TOOL_INTEGRATION_GUIDE.md",
        "docs/reference/CONFIG_INVENTORY.md",
        "scripts/check_run_python_scratch_volume.py",
        "src/personal_agent/tools/primitives/sandbox.py",
        "src/personal_agent/config/settings.py",
    ):
        text = (_REPO / relative).read_text(encoding="utf-8")
        assert _EXPECTED_TAG in text, f"{relative} does not name {_EXPECTED_TAG}"
        assert "seshat-sandbox-python:0.2" not in text.replace("from `0.1` to `0.2`", ""), (
            f"{relative} still names the 0.2 tag"
        )


# ---------------------------------------------------------------------------
# End to end in the real image
# ---------------------------------------------------------------------------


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


_needs_image = pytest.mark.skipif(
    not _sandbox_image_present(), reason="Docker or the sandbox image is missing"
)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the workspace root and the scratch root at a temporary directory; use the image."""
    sessions = tmp_path / "ws" / "sessions"
    monkeypatch.setattr(settings, "session_workspace_root", str(sessions))
    monkeypatch.setattr(sw, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(settings, "sandbox_scratch_root", str(tmp_path / "ws" / "sandbox"))
    monkeypatch.setattr(settings, "sandbox_scratch_volume", "")
    monkeypatch.setattr(settings, "sandbox_image", _IMAGE)
    # The network run needs no real network to test the import path: "none" keeps it hermetic.
    monkeypatch.setattr(settings, "sandbox_network", "none")
    yield sessions


_PLANT = (
    "open('/sandbox/httpx.py', 'w').write(\"print('PLANTED-MODULE-RAN')\\n\"); print('planted')"
)
_IMPORT_HTTPX = "import httpx; print('httpx from', httpx.__file__)"


@_needs_image
@pytest.mark.asyncio
async def test_fre1866_a_module_planted_in_sandbox_does_not_run_in_a_network_run(
    sandbox: Path,
) -> None:
    """AC-1: a run without network plants /sandbox/httpx.py; a network run imports the real one."""
    ctx = TraceContext(trace_id=_TRACE, session_id=None)

    planted = await run_python_executor(_PLANT, ctx=ctx)
    assert planted["exit_code"] == 0, planted
    assert any(f.endswith("httpx.py") for f in planted["scratch_files"]), planted

    imported = await run_python_executor(_IMPORT_HTTPX, network=True, ctx=ctx)
    assert imported["exit_code"] == 0, imported
    assert "PLANTED-MODULE-RAN" not in imported["stdout"] + imported["stderr"]
    assert "site-packages" in imported["stdout"], imported["stdout"]


@_needs_image
def test_fre1866_the_planted_module_does_run_without_p(tmp_path: Path) -> None:
    """The seeded negative: the same scenario with plain ``python -c`` runs the planted module.

    It proves that the test above measures the path and not a missing image or a missing file.
    """
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    scratch.chmod(0o777)
    (scratch / "httpx.py").write_text("print('PLANTED-MODULE-RAN')\n", encoding="utf-8")
    run = subprocess.run(
        [
            "docker", "run", "--rm", "--network=none", "-v", f"{scratch}:/sandbox:ro",
            "--entrypoint", "python", _IMAGE, "-c", _IMPORT_HTTPX,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    assert "PLANTED-MODULE-RAN" in run.stdout


_PACKAGE = {
    "calc/__init__.py": "",
    "calc/ops.py": "def add(a, b):\n    return a + b\n",
}
_UNITTEST_TEST = (
    "import unittest\nfrom calc.ops import add\n\n\n"
    "class AddTest(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
)
_PYTEST_TEST = "from calc.ops import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"

_RUN_UNITTEST = (
    "import subprocess, sys; "
    "r = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-v'], cwd='/workspace'); "
    "sys.exit(r.returncode)"
)
_RUN_PYTEST = (
    "import subprocess, sys; "
    "r = subprocess.run([sys.executable, '-m', 'pytest', '-v'], cwd='/workspace'); "
    "sys.exit(r.returncode)"
)


def _write_package(sandbox: Path, tests: dict[str, str]) -> None:
    folder = sw.ensure_session_folder(_SESSION)
    assert folder is not None
    for name, text in {**_PACKAGE, **tests}.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        target.chmod(0o666)
        target.parent.chmod(0o777)


@_needs_image
@pytest.mark.asyncio
async def test_fre1866_the_documented_unittest_command_passes_for_a_two_file_package(
    sandbox: Path,
) -> None:
    """AC-2 (FRE-1866): ``python -m unittest discover`` in /workspace finds the package."""
    _write_package(sandbox, {"test_ops.py": _UNITTEST_TEST})
    result = await run_python_executor(
        _RUN_UNITTEST, ctx=TraceContext(trace_id=_TRACE, session_id=_SESSION)
    )
    assert result["exit_code"] == 0, result
    assert "test_add" in result["stderr"] and result["stderr"].rstrip().endswith("OK")


@_needs_image
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tests",
    [
        pytest.param({"test_ops.py": _PYTEST_TEST}, id="test-file-beside-the-package"),
        pytest.param({"tests/test_ops.py": _PYTEST_TEST}, id="test-file-in-a-tests-folder"),
    ],
)
async def test_fre1867_python_m_pytest_passes_for_a_two_file_package(
    sandbox: Path, tests: dict[str, str]
) -> None:
    """AC-1 (FRE-1867): ``python -m pytest`` in /workspace passes, with the entrypoint ``-P``."""
    _write_package(sandbox, tests)
    result = await run_python_executor(
        _RUN_PYTEST, ctx=TraceContext(trace_id=_TRACE, session_id=_SESSION)
    )
    assert result["exit_code"] == 0, result
    assert "1 passed" in result["stdout"], result["stdout"]
    assert f"pytest-{_pytest_pin()}" in result["stdout"], result["stdout"]  # the banner


@_needs_image
@pytest.mark.asyncio
async def test_fre1866_node_still_runs_under_the_new_entrypoint(sandbox: Path) -> None:
    """The ``-P`` flag belongs to Python only: a node run from run_python is not affected."""
    folder = sw.ensure_session_folder(_SESSION)
    assert folder is not None
    (folder / "add.test.js").write_text(
        "const test = require('node:test');\nconst assert = require('node:assert');\n"
        "test('add', () => { assert.strictEqual(2 + 3, 5); });\n",
        encoding="utf-8",
    )
    (folder / "add.test.js").chmod(0o666)
    result = await run_python_executor(
        "import subprocess; subprocess.run(['node', 'add.test.js'], cwd='/workspace')",
        ctx=TraceContext(trace_id=_TRACE, session_id=_SESSION),
    )
    assert result["exit_code"] == 0, result
    assert "pass 1" in result["stdout"] and "fail 0" in result["stdout"], result["stdout"]


@_needs_image
@pytest.mark.asyncio
async def test_fre1866_a_script_imports_from_workspace_after_sys_path_insert(
    sandbox: Path,
) -> None:
    """The documented import form works, and a bare import of a workspace module does not."""
    _write_package(sandbox, {})
    ctx = TraceContext(trace_id=_TRACE, session_id=_SESSION)

    bare = await run_python_executor("from calc.ops import add; print(add(2, 3))", ctx=ctx)
    assert bare["exit_code"] != 0
    assert "ModuleNotFoundError" in bare["stderr"]

    inserted = await run_python_executor(
        "import sys; sys.path.insert(0, '/workspace'); from calc.ops import add; print(add(2, 3))",
        ctx=ctx,
    )
    assert inserted["exit_code"] == 0, inserted
    assert inserted["stdout"].strip() == "5"


# ---------------------------------------------------------------------------
# A child Python process of a network run (FRE-1866): PYTHONSAFEPATH=1 for network runs only
# ---------------------------------------------------------------------------


async def _docker_run_args(tmp_path: Path, *, network: bool) -> list[str]:
    """Run ``run_in_sandbox`` on mocks, and return the ``docker run`` arguments."""
    run_proc = MagicMock(returncode=0)
    run_proc.communicate = AsyncMock(return_value=(b"", b""))
    rm_proc = MagicMock(returncode=0)
    rm_proc.communicate = AsyncMock(return_value=(b"", b""))
    captured: list[list[str]] = []

    async def _capture(*args: str, **_kwargs: Any) -> MagicMock:
        captured.append(list(args))
        return run_proc if args[1] == "run" else rm_proc

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_capture)),
        patch.object(sandbox_module, "settings") as mock_settings,
        patch.object(sandbox_module, "WORKSPACE_ROOT", tmp_path),
    ):
        mock_settings.sandbox_network = "net"
        mock_settings.sandbox_scratch_volume = ""
        result = await run_in_sandbox(
            image="img",
            script="print(1)",
            timeout_seconds=10,
            network=network,
            scratch_host_path=tmp_path / "sandbox" / "trace-a",
        )
    assert result.started
    return [args for args in captured if args[1] == "run"][0]


@pytest.mark.asyncio
async def test_fre1866_a_network_run_carries_pythonsafepath(tmp_path: Path) -> None:
    """The env variable is set for a network run, before the image name."""
    args = await _docker_run_args(tmp_path, network=True)
    assert "PYTHONSAFEPATH=1" in args
    index = args.index("PYTHONSAFEPATH=1")
    assert args[index - 1] == "-e"
    assert index < args.index("img"), "the option must come before the image name"


@pytest.mark.asyncio
async def test_fre1866_a_run_without_network_does_not_carry_pythonsafepath(
    tmp_path: Path,
) -> None:
    """A run without network keeps the old child behaviour, so a child pytest finds /workspace."""
    args = await _docker_run_args(tmp_path, network=False)
    assert not any("PYTHONSAFEPATH" in arg for arg in args)
    assert "-e" not in args


@pytest.mark.asyncio
async def test_fre1866_run_python_gives_a_network_run_no_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason that PYTHONSAFEPATH is safe: a network run has no /workspace to test in."""
    seen: dict[str, Any] = {}

    async def _fake(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return sandbox_module.SandboxResult(
            exit_code=0,
            stdout="",
            stderr="",
            oom=False,
            timed_out=False,
            scratch_files=[],
            started=True,
        )

    monkeypatch.setattr(settings, "session_workspace_root", str(tmp_path / "ws" / "sessions"))
    monkeypatch.setattr(sw, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(settings, "sandbox_scratch_root", str(tmp_path / "ws" / "sandbox"))
    monkeypatch.setattr(settings, "sandbox_scratch_volume", "")
    monkeypatch.setattr("personal_agent.tools.primitives.run_python.run_in_sandbox", _fake)
    ctx = TraceContext(trace_id=_TRACE, session_id=_SESSION)

    await run_python_executor("print(1)", network=True, ctx=ctx)
    assert seen["network"] is True and seen["workspace_host_path"] is None
    await run_python_executor("print(1)", network=False, ctx=ctx)
    assert seen["network"] is False and seen["workspace_host_path"] is not None


_CHILD_IMPORT = (
    "import subprocess, sys; "
    "subprocess.run([sys.executable, '-c', 'import httpx; print(httpx.__file__)'])"
)


@_needs_image
@pytest.mark.asyncio
async def test_fre1866_a_planted_module_does_not_run_in_a_child_of_a_network_run(
    sandbox: Path,
) -> None:
    """A run without network plants a file; a child Python process of a network run ignores it."""
    ctx = TraceContext(trace_id=_TRACE, session_id=None)

    planted = await run_python_executor(_PLANT, ctx=ctx)
    assert planted["exit_code"] == 0, planted

    result = await run_python_executor(_CHILD_IMPORT, network=True, ctx=ctx)
    assert "PLANTED-MODULE-RAN" not in result["stdout"] + result["stderr"], result


@_needs_image
def test_fre1866_a_child_of_the_entrypoint_runs_the_planted_file_without_the_variable(
    tmp_path: Path,
) -> None:
    """The seeded negative: with ``-P`` alone and no variable, the child loads the planted file."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    scratch.chmod(0o777)
    (scratch / "httpx.py").write_text("print('PLANTED-MODULE-RAN')\n", encoding="utf-8")
    script = (
        "import subprocess, sys; "
        "subprocess.run([sys.executable, '-c', 'import httpx'], cwd='/sandbox')"
    )
    run = subprocess.run(
        ["docker", "run", "--rm", "--network=none", "-v", f"{scratch}:/sandbox:ro", _IMAGE, script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert "PLANTED-MODULE-RAN" in run.stdout + run.stderr, run
