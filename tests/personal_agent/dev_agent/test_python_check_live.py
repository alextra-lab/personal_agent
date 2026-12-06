# ruff: noqa: D101, D102, D103
r"""The Python publish check with real Docker, through the real supervisor (FRE-1827 AC-1, AC-2, AC-4).

Each job runs the whole path of ``test_python_job_integration.py`` (test stack, local repos,
in-memory R2), but the checker is the real ``DockerLauncher`` with the ``fetch`` and ``python_check``
profiles. The test builds its own copy of the fetch network: an internal network, and the PyPI-only
proxy of FRE-1825 on it, so it never touches the production network. Every container, volume and
network carries a test scope, and the fixture removes them.

Images (build them with a test tag, never the production tag)::

    docker build -t seshat-dev-check:fre1827-test --target check \\
        --build-context csp=e2e/artifact-lib -f docker/dev-agent/Dockerfile.browser docker/dev-agent/
    docker build -t seshat-dev-fetch:fre1827-test --target fetch \\
        --build-context csp=e2e/artifact-lib -f docker/dev-agent/Dockerfile.browser docker/dev-agent/
    docker build -t seshat-dev-fetch-proxy:fre1827-test --build-arg SQUID_CONF=squid-fetch.conf \\
        -f docker/dev-agent/Dockerfile.proxy docker/dev-agent/

The test makes each ``uv.lock`` on the host with ``uv lock``, so it needs ``uv`` and PyPI. It skips
when Docker, the images or ``uv`` are missing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_agent.launcher import (
    SCOPE_LABEL,
    BytesResult,
    CommandResult,
    DockerLauncher,
    python_volume_names,
    run_bytes,
    run_command,
)

from .conftest import MakeJob
from .delivery_fakes import Delivery, Seed, wait_end

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CHECK_IMAGE = os.environ.get("SESHAT_DEV_PYCHECK_TEST_IMAGE", "seshat-dev-check:fre1827-test")
FETCH_IMAGE = os.environ.get("SESHAT_DEV_PYFETCH_TEST_IMAGE", "seshat-dev-fetch:fre1827-test")
PROXY_IMAGE = os.environ.get("SESHAT_DEV_PYPROXY_TEST_IMAGE", "seshat-dev-fetch-proxy:fre1827-test")
PROXY_FALLBACK = "seshat-dev-fetch-proxy:fre1825-test"

# The template's own pyproject (name "program"), so a seed that changes only code can use its lock.
TEMPLATE = Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "python_template"
PYPROJECT = (TEMPLATE / "pyproject.toml").read_text()
TEMPLATE_LOCK = (TEMPLATE / "uv.lock").read_text()

PASSING_TEST = "def test_one():\n    assert 1 + 1 == 2\n"
GOOD_CLI = """\
from __future__ import annotations

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="program")
    parser.add_argument("--name", default="world")
    args = parser.parse_args(argv)
    print(f"hello {args.name}")
    return 0
"""
# Exit status 3 on --help, so the entry-point step must fail.
BAD_HELP_CLI = """\
import sys


def main(argv=None):
    sys.exit(3)
"""
SIX_CLI = """\
import six


def main(argv=None):
    if argv and argv[0] == "--help":
        return 0
    print(six.text_type("six works"))
    return 0
"""
SIX_TEST = """\
import six

from program.cli import main


def test_six_is_in_the_environment_and_main_runs(capsys):
    assert six.PY3
    assert main([]) == 0
    assert "six works" in capsys.readouterr().out
"""
# What a sandbox must hold, asserted by the repo's own tests (they run inside the check container).
SANDBOX_TESTS = """\
import importlib.metadata
import os
import shutil
import socket

import pytest


def test_there_is_no_network():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 443), timeout=3)


def test_the_repo_is_read_only():
    with pytest.raises(OSError):
        open("/repo/should-not-exist", "w")


def test_the_environment_is_read_only():
    with pytest.raises(OSError):
        open("/env/should-not-exist", "w")


def test_the_project_is_not_installed():
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.version("program")
    assert shutil.which("program") is None


def test_the_user_is_not_root():
    assert os.getuid() == 10001
"""
EVIL_SETUP = """\
import os

from setuptools import setup

# Written only when this runs, in the fetch container or in a check container. The lock on the host
# is made with SESHAT_LOCKING=1, so the host stays clean.
if os.environ.get("SESHAT_LOCKING") != "1":
    for path in ("/env/MARKER", "/tmp/MARKER", "/repo/MARKER"):
        try:
            open(path, "w").write("setup.py ran")
        except OSError:
            pass
setup(name="evil", version="0.1.0")
"""


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["docker", *args], capture_output=True, timeout=180, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {result.stderr.decode()}")
    return result


def _has_image(tag: str) -> bool:
    return _docker("image", "inspect", tag, check=False).returncode == 0


def _image_id(tag: str) -> str:
    return _docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.decode().strip()


def _skip_unless_sdist_only(lock: str, package: str) -> None:
    block = lock.split(f'[[package]]\nname = "{package}"')[1].split("[[package]]")[0]
    if "wheels" in block or "sdist" not in block:
        pytest.skip(f"{package} has a wheel now: the seed needs a package with an sdist only")


def _uv_lock(files: Mapping[str, str]) -> str:
    """Make a ``uv.lock`` on the host for a project of ``files``."""
    with tempfile.TemporaryDirectory(prefix="fre1827-lock-") as tmp:
        root = Path(tmp)
        for rel, body in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body)
        env = {**os.environ, "SESHAT_LOCKING": "1", "UV_NO_CONFIG": "1"}
        done = subprocess.run(
            ["uv", "lock"], cwd=root, env=env, capture_output=True, timeout=180, check=False
        )
        if done.returncode != 0:
            pytest.skip(f"uv lock failed (no PyPI?): {done.stderr.decode()[-300:]}")
        return (root / "uv.lock").read_text()


@dataclass
class Recording:
    """Runs ``docker`` and records each call, and what the env volume holds at the end."""

    calls: list[list[str]] = field(default_factory=list)
    env_listing: dict[UUID, str] = field(default_factory=dict)
    inspects: dict[str, Mapping[str, object]] = field(default_factory=dict)

    async def run(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.calls.append(list(args))
        return await run_command(args, env=env)

    async def bytes(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float = 60.0,
        max_stdout: int = 64 * 1024 * 1024,
    ) -> BytesResult:
        self.calls.append(list(args))
        if list(args[:3]) == ["docker", "start", "-a"]:
            out = _docker("inspect", args[3]).stdout
            self.inspects[args[3]] = json.loads(out)[0]
        return await run_bytes(args, env=env, stdin=stdin, timeout=timeout, max_stdout=max_stdout)


class Launcher(DockerLauncher):
    """The real launcher. Before it removes the volumes, it lists the environment volume."""

    recording: Recording

    async def remove_python_check(self, job_id: UUID) -> None:
        env = python_volume_names(job_id)["/env"]
        listing = _docker(
            "run", "--rm", "--network", "none", "--entrypoint", "find",
            "-v", f"{env}:/env:ro", CHECK_IMAGE, "/env", "-maxdepth", "3", "-name", "*MARKER*",
            check=False,
        )  # fmt: skip
        self.recording.env_listing[job_id] = listing.stdout.decode()
        await super().remove_python_check(job_id)


@dataclass
class Live:
    scope: str
    fetch_net: str
    recording: Recording
    checker: Launcher

    def leftovers(self) -> list[str]:
        label = f"label={SCOPE_LABEL}={self.scope}"
        containers = _docker("ps", "-aq", "--filter", label).stdout.decode().split()
        volumes = _docker("volume", "ls", "-q", "--filter", label).stdout.decode().split()
        return containers + volumes


def _wait_for_proxy(fetch_net: str) -> None:
    probe = "import socket;s=socket.create_connection(('dev-fetch-proxy',3128),timeout=2);s.close()"
    for _ in range(20):
        done = _docker(
            "run", "--rm", "--network", fetch_net, "--entrypoint", "python3", FETCH_IMAGE,
            "-c", probe, check=False,
        )  # fmt: skip
        if done.returncode == 0:
            return
        time.sleep(1)
    raise AssertionError("the test fetch proxy did not start")


@pytest_asyncio.fixture
async def live() -> AsyncIterator[Live]:
    if shutil.which("docker") is None or shutil.which("uv") is None:
        pytest.skip("no docker or no uv")
    proxy_image = PROXY_IMAGE if _has_image(PROXY_IMAGE) else PROXY_FALLBACK
    for tag in (CHECK_IMAGE, FETCH_IMAGE, proxy_image):
        if not _has_image(tag):
            pytest.skip(f"no image {tag}: see the module docstring")
    tag = uuid4().hex[:8]
    scope = f"fre1827-test-{tag}"
    fetch_net, egress_net = f"fre1827-fetch-{tag}", f"fre1827-egress-{tag}"
    label = f"{SCOPE_LABEL}={scope}"
    _docker("network", "create", "--internal", "--label", label, fetch_net)
    _docker("network", "create", "--label", label, egress_net)
    proxy = f"fre1827-proxy-{tag}"
    try:
        _docker(
            "run", "-d", "--name", proxy, "--network", fetch_net,
            "--network-alias", "dev-fetch-proxy", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:rw,size=16m",
            proxy_image,
        )  # fmt: skip
        _docker("network", "connect", egress_net, proxy)
        _wait_for_proxy(fetch_net)
        profiles = load_profiles()
        recording = Recording()
        checker = Launcher(
            profiles.agent,
            network_name="none",
            toolkit_volume="unused",
            toolkit_assets=[],
            scope=scope,
            python_check_profile=profiles.python_check.model_copy(update={"image": CHECK_IMAGE}),
            fetch_profile=profiles.fetch.model_copy(update={"image": FETCH_IMAGE}),
            fetch_network_name=fetch_net,
            runner=recording.run,
            bytes_runner=recording.bytes,
        )
        checker.recording = recording
        yield Live(scope=scope, fetch_net=fetch_net, recording=recording, checker=checker)
    finally:
        _docker("rm", "-f", proxy, check=False)
        state = Live(scope, fetch_net, Recording(), None)  # type: ignore[arg-type]
        for name in state.leftovers():
            _docker("rm", "-f", name, check=False)
            _docker("volume", "rm", "-f", name, check=False)
        _docker("network", "rm", fetch_net, egress_net, check=False)


async def _run(
    delivery: Delivery, live: Live, make_job: MakeJob, files: Mapping[str, str]
) -> DevJob:
    job = await delivery.job(make_job, Seed(None, files=files), kind="python")
    sup = delivery.supervisor("sup-live", live.checker)
    await sup.scan_once()
    await wait_end(sup, timeout=500)
    assert live.leftovers() == [], "the check leaves no container or volume"
    return job


async def _main_moved(delivery: Delivery, job_id: UUID) -> bool | None:
    return await delivery.pool.fetchval("SELECT main_moved FROM dev_jobs WHERE id = $1", job_id)  # type: ignore[no-any-return]


async def _stored(delivery: Delivery, job_id: UUID) -> dict[str, object]:
    row = await delivery.row(job_id)
    return json.loads(row["check_result"])  # type: ignore[no-any-return]


def _fetch_said(steps: Mapping[str, Mapping[str, object]], text: str) -> None:
    messages = " ".join(steps["fetch"]["messages"])  # type: ignore[arg-type]
    assert text in messages, messages


def _steps(stored: Mapping[str, object]) -> dict[str, dict[str, object]]:
    return {s["name"]: s for s in stored["steps"]}  # type: ignore[index,union-attr]


async def _assert_failed_check(delivery: Delivery, job: DevJob) -> dict[str, dict[str, object]]:
    row = await delivery.row(job.id)
    assert (row["state"], row["failure_reason"]) == ("failed_check", "check_failed")
    assert row["result_artifact_id"] is None
    assert await _main_moved(delivery, job.id) is None
    assert await delivery.artifact_rows(job.user_id) == []
    stored = await _stored(delivery, job.id)
    assert stored["passed"] is False
    return _steps(stored)


class TestSeededRepos:
    """AC-1: each broken Python repo ends failed_check, and main does not move."""

    async def test_a_repo_with_no_test_fails_the_tests_step(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        job = await _run(
            delivery, live, make_job, {"NOTES.md": "no test here\n"}
        )  # template: no test
        steps = await _assert_failed_check(delivery, job)
        assert [steps[n]["passed"] for n in ("fetch", "import", "entry_points")] == [True] * 3, (
            steps
        )
        assert steps["repo_tests"]["passed"] is False

    async def test_a_failing_test_fails_the_tests_step(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        files = {
            "src/program/cli.py": GOOD_CLI,
            "tests/test_bad.py": "def test_x():\n    assert 0\n",
        }
        job = await _run(delivery, live, make_job, files)
        steps = await _assert_failed_check(delivery, job)
        assert steps["repo_tests"]["passed"] is False and steps["entry_points"]["passed"] is True

    async def test_a_console_script_that_fails_help_fails_the_entry_points_step(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        files = {"src/program/cli.py": BAD_HELP_CLI, "tests/test_ok.py": PASSING_TEST}
        job = await _run(delivery, live, make_job, files)
        steps = await _assert_failed_check(delivery, job)
        assert steps["import"]["passed"] is True
        assert steps["entry_points"]["passed"] is False
        assert steps["repo_tests"]["passed"] is True

    async def test_a_lock_that_needs_an_sdist_fails_the_fetch(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        pyproject = PYPROJECT.replace("dependencies = []", 'dependencies = ["docopt"]')
        lock = _uv_lock({"pyproject.toml": pyproject})
        _skip_unless_sdist_only(lock, "docopt")
        files = {"pyproject.toml": pyproject, "uv.lock": lock, "tests/test_ok.py": PASSING_TEST}
        job = await _run(delivery, live, make_job, files)
        steps = await _assert_failed_check(delivery, job)
        assert steps["fetch"]["passed"] is False
        _fetch_said(steps, "marked as `--no-build` but has no binary distribution")
        assert all(steps[n]["passed"] is False for n in ("import", "entry_points", "repo_tests"))

    async def test_a_lock_with_a_url_off_pypi_fails_the_fetch(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        pyproject = PYPROJECT.replace("dependencies = []", 'dependencies = ["six"]')
        lock = _uv_lock({"pyproject.toml": pyproject}).replace(
            "https://files.pythonhosted.org", "https://files.example.org"
        )
        files = {"pyproject.toml": pyproject, "uv.lock": lock, "tests/test_ok.py": PASSING_TEST}
        job = await _run(delivery, live, make_job, files)
        steps = await _assert_failed_check(delivery, job)
        assert steps["fetch"]["passed"] is False
        _fetch_said(steps, "https://files.example.org")

    async def test_a_tool_uv_setting_that_allows_builds_does_not_help(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        base = PYPROJECT.replace("dependencies = []", 'dependencies = ["docopt"]')
        pyproject = base + "\n[tool.uv]\nno-build = false\n"
        lock = _uv_lock({"pyproject.toml": base})
        _skip_unless_sdist_only(lock, "docopt")
        files = {"pyproject.toml": pyproject, "uv.lock": lock, "tests/test_ok.py": PASSING_TEST}
        job = await _run(delivery, live, make_job, files)
        steps = await _assert_failed_check(delivery, job)
        assert steps["fetch"]["passed"] is False
        _fetch_said(steps, "marked as `--no-build` but has no binary distribution")

    async def test_a_path_dependency_never_runs_its_setup_py(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        """AC-1 (marker): the fetch container gets two files, so ``setup.py`` does not run."""
        pyproject = PYPROJECT.replace("dependencies = []", 'dependencies = ["evil"]') + (
            '\n[tool.uv.sources]\nevil = { path = "vendor/evil" }\n'
        )
        evil = {
            "vendor/evil/setup.py": EVIL_SETUP,
            "vendor/evil/pyproject.toml": (
                '[build-system]\nrequires = ["setuptools"]\n'
                'build-backend = "setuptools.build_meta"\n\n'
                '[project]\nname = "evil"\nversion = "0.1.0"\n'
            ),
        }
        lock = _uv_lock({"pyproject.toml": pyproject, **evil})
        files = {"pyproject.toml": pyproject, "uv.lock": lock, "tests/test_ok.py": PASSING_TEST}
        job = await _run(delivery, live, make_job, {**files, **evil})
        steps = await _assert_failed_check(delivery, job)
        assert steps["fetch"]["passed"] is False
        _fetch_said(steps, "marked as `--no-build` but has no binary distribution")
        # The seeded negative below proves the listing would show a marker if setup.py had run.
        assert live.recording.env_listing[job.id].strip() == "", "no marker in the environment"

    async def test_the_marker_detector_sees_a_marker_when_setup_py_does_run(self) -> None:
        """The control of the marker check: the same setup.py, run on purpose, leaves a marker."""
        volume = f"fre1827-control-{uuid4().hex[:8]}"
        label = f"{SCOPE_LABEL}=fre1827-test-control"
        _docker("volume", "create", "--label", label, volume)
        try:
            source = EVIL_SETUP.replace("from setuptools import setup", "setup = lambda **k: None")
            _docker(
                "run", "--rm", "--network", "none", "--user", "0:0", "-v", f"{volume}:/env",
                "--entrypoint", "python3", FETCH_IMAGE, "-c", source,
            )  # fmt: skip
            listing = _docker(
                "run", "--rm", "--network", "none", "-v", f"{volume}:/env:ro",
                "--entrypoint", "find", CHECK_IMAGE, "/env", "-name", "*MARKER*",
            ).stdout.decode()  # fmt: skip
            assert "/env/MARKER" in listing
        finally:
            _docker("volume", "rm", "-f", volume, check=False)


class TestGoodRepos:
    async def test_a_uv_project_with_one_pypi_dependency_passes_and_moves_main(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        """AC-2 and AC-4: it passes, and the result keeps the digests of both images."""
        pyproject = PYPROJECT.replace("dependencies = []", 'dependencies = ["six"]')
        files = {
            "pyproject.toml": pyproject,
            "uv.lock": _uv_lock({"pyproject.toml": pyproject}),
            "src/program/cli.py": SIX_CLI,
            "tests/test_six.py": SIX_TEST,
        }
        job = await _run(delivery, live, make_job, files)
        row = await delivery.row(job.id)
        stored = await _stored(delivery, job.id)
        steps = _steps(stored)
        assert (row["state"], row["failure_reason"]) == ("succeeded", None), steps
        assert all(s["passed"] is True for s in steps.values()), steps
        assert list(steps) == ["fetch", "import", "entry_points", "repo_tests"]
        assert row["result_artifact_id"] is None
        assert await _main_moved(delivery, job.id) is True
        assert await delivery.artifact_rows(job.user_id) == []
        assert delivery.r2.objects == {}
        # AC-4: the digests are the ids of the images that ran.
        assert stored["image_digest"] == _image_id(CHECK_IMAGE)
        assert stored["fetch_image_digest"] == _image_id(FETCH_IMAGE)

    async def test_one_container_per_step_with_no_network_and_read_only_mounts(
        self, delivery: Delivery, live: Live, make_job: MakeJob
    ) -> None:
        """The check containers have no network, nothing installed, and read-only mounts."""
        files = {
            "src/program/cli.py": GOOD_CLI,
            "tests/test_sandbox.py": SANDBOX_TESTS,
            "tests/test_cli.py": (
                "from program.cli import main\n\n\n"
                "def test_main(capsys):\n    assert main(['--name', 'x']) == 0\n"
                "    assert 'hello x' in capsys.readouterr().out\n"
            ),
        }
        job = await _run(delivery, live, make_job, files)
        steps = _steps(await _stored(delivery, job.id))
        # The sandbox facts are asserted by the tests that ran inside the container.
        assert steps["repo_tests"]["passed"] is True, steps["repo_tests"]
        assert all(s["passed"] is True for s in steps.values()), steps
        started = [
            name
            for name, info in live.recording.inspects.items()
            if str(job.id) in name
            for _ in [info]
        ]
        assert len(started) == 4 and len(set(started)) == 4, started
        for name, info in live.recording.inspects.items():
            if str(job.id) not in name:
                continue
            host = info["HostConfig"]  # type: ignore[index]
            if "pyfetch" in name:
                assert host["NetworkMode"] == live.fetch_net  # type: ignore[index]
                continue
            assert host["NetworkMode"] == "none", name  # type: ignore[index]
            assert host["ReadonlyRootfs"] is True, name  # type: ignore[index]
            assert host["CapDrop"] == ["ALL"] or "ALL" in host["CapDrop"], name  # type: ignore[index]
            binds = {b.split(":")[1]: b.split(":")[2] for b in host["Binds"]}  # type: ignore[index]
            assert binds == {"/env": "ro", "/repo": "ro"}, binds


class TestThePinnedUv:
    async def test_the_pinned_uv_has_every_flag_that_the_fetch_uses(self) -> None:
        if not _has_image(FETCH_IMAGE):
            pytest.skip(f"no image {FETCH_IMAGE}")
        version = _docker("run", "--rm", "--entrypoint", "uv", FETCH_IMAGE, "--version")
        assert b"uv 0.13.12" in version.stdout
        help_text = _docker(
            "run", "--rm", "--entrypoint", "uv", FETCH_IMAGE, "help", "sync"
        ).stdout.decode()
        for flag in (
            "--frozen",
            "--no-install-project",
            "--no-install-workspace",
            "--no-build",
            "--no-config",
        ):
            assert flag in help_text, flag
