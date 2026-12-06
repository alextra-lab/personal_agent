# ruff: noqa: D101, D102, D103
"""The two scripts that run inside the Python check containers (ADR-0159 A3.4; FRE-1827).

``docker/dev-agent/py-check.py`` runs one step of the check. ``docker/dev-agent/fetch-env.py`` runs
the locked install. Both use only the standard library. Here they run on the host, with the test
interpreter standing in for the environment's Python (``SESHAT_CHECK_PYTHON``), so these tests need
no Docker. The live run in a real container is in ``test_python_check_live.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker" / "dev-agent"
PY_CHECK = DOCKER_DIR / "py-check.py"
FETCH_ENV = DOCKER_DIR / "fetch-env.py"

PYPROJECT = """\
[project]
name = "prog"
version = "0.1.0"

[project.scripts]
prog = "prog.cli:main"
"""
INIT = ""
CLI_OK = """\
import argparse


def main(argv=None):
    argparse.ArgumentParser(prog="prog").parse_args(argv)
"""
TEST_OK = """\
from prog.cli import main


def test_main():
    main([])
"""


def write_repo(root: Path, files: Mapping[str, str]) -> Path:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return root


def good_repo(root: Path, **overrides: str) -> Path:
    files = {
        "pyproject.toml": PYPROJECT,
        "src/prog/__init__.py": INIT,
        "src/prog/cli.py": CLI_OK,
        "tests/test_cli.py": TEST_OK,
    }
    files.update(overrides)
    return write_repo(root, files)


def run_step(step: str, repo: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin"),
        "SESHAT_CHECK_REPO": str(repo),
        "SESHAT_CHECK_PYTHON": sys.executable,
        "SESHAT_CHECK_SCRATCH": str(repo.parent / "scratch"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    (repo.parent / "scratch").mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, "-I", str(PY_CHECK), step],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


class TestImportStep:
    def test_a_good_repo_passes(self, tmp_path: Path) -> None:
        assert run_step("import", good_repo(tmp_path / "repo")).returncode == 0

    def test_a_flat_layout_uses_the_repo_root_as_the_source_folder(self, tmp_path: Path) -> None:
        repo = write_repo(
            tmp_path / "repo",
            {
                "pyproject.toml": PYPROJECT.replace("prog.cli:main", "flat.cli:main"),
                "flat/__init__.py": "",
                "flat/cli.py": CLI_OK,
            },
        )
        assert run_step("import", repo).returncode == 0

    def test_a_package_that_does_not_import_fails(self, tmp_path: Path) -> None:
        repo = good_repo(tmp_path / "repo", **{"src/prog/__init__.py": "import not_a_module_xyz\n"})
        run = run_step("import", repo)
        assert run.returncode != 0
        assert "not_a_module_xyz" in run.stdout + run.stderr

    def test_a_module_that_exits_zero_at_import_does_not_pass(self, tmp_path: Path) -> None:
        repo = good_repo(tmp_path / "repo", **{"src/prog/__init__.py": "import sys\nsys.exit(0)\n"})
        assert run_step("import", repo).returncode != 0

    def test_an_entry_point_that_names_a_missing_function_fails(self, tmp_path: Path) -> None:
        repo = good_repo(
            tmp_path / "repo", **{"pyproject.toml": PYPROJECT.replace("cli:main", "cli:nope")}
        )
        assert run_step("import", repo).returncode != 0

    def test_no_importable_package_fails(self, tmp_path: Path) -> None:
        repo = write_repo(tmp_path / "repo", {"pyproject.toml": "[project]\nname = 'x'\n"})
        run = run_step("import", repo)
        assert run.returncode != 0
        assert "no package" in (run.stdout + run.stderr).lower()

    def test_no_pyproject_fails(self, tmp_path: Path) -> None:
        repo = write_repo(tmp_path / "repo", {"src/prog/__init__.py": ""})
        assert run_step("import", repo).returncode != 0

    def test_the_source_folder_is_on_the_path_and_the_repo_root_is_not(
        self, tmp_path: Path
    ) -> None:
        """A module of ``tests/`` or of the root must not import through the repo root."""
        repo = good_repo(
            tmp_path / "repo",
            **{
                "src/prog/__init__.py": "import helper_at_root\n",
                "helper_at_root.py": "",
            },
        )
        assert run_step("import", repo).returncode != 0


class TestEntryPointsStep:
    def test_a_script_that_exits_zero_on_help_passes(self, tmp_path: Path) -> None:
        assert run_step("entry_points", good_repo(tmp_path / "repo")).returncode == 0

    def test_a_script_that_fails_on_help_fails(self, tmp_path: Path) -> None:
        cli = "import sys\n\n\ndef main():\n    print('boom', file=sys.stderr)\n    sys.exit(2)\n"
        run = run_step("entry_points", good_repo(tmp_path / "repo", **{"src/prog/cli.py": cli}))
        assert run.returncode != 0
        assert "prog" in run.stdout + run.stderr

    def test_the_script_is_called_with_help(self, tmp_path: Path) -> None:
        cli = textwrap.dedent(
            """\
            import sys


            def main():
                sys.exit(0 if sys.argv[1:] == ["--help"] else 3)
            """
        )
        assert (
            run_step(
                "entry_points", good_repo(tmp_path / "repo", **{"src/prog/cli.py": cli})
            ).returncode
            == 0
        )

    def test_a_return_value_is_the_exit_status(self, tmp_path: Path) -> None:
        cli = "def main():\n    return 1\n"
        assert (
            run_step(
                "entry_points", good_repo(tmp_path / "repo", **{"src/prog/cli.py": cli})
            ).returncode
            != 0
        )

    def test_a_script_that_hangs_fails_within_the_limit(self, tmp_path: Path) -> None:
        cli = "import time\n\n\ndef main():\n    time.sleep(600)\n"
        repo = good_repo(tmp_path / "repo", **{"src/prog/cli.py": cli})
        env_limit = {"SESHAT_CHECK_ENTRY_SECONDS": "2"}
        run = subprocess.run(
            [sys.executable, "-I", str(PY_CHECK), "entry_points"],
            env={
                "PATH": os.environ.get("PATH", ""),
                "SESHAT_CHECK_REPO": str(repo),
                "SESHAT_CHECK_PYTHON": sys.executable,
                **env_limit,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert run.returncode != 0
        assert "time" in (run.stdout + run.stderr).lower()

    def test_a_program_with_no_scripts_passes_with_a_note(self, tmp_path: Path) -> None:
        repo = good_repo(
            tmp_path / "repo", **{"pyproject.toml": "[project]\nname = 'prog'\nversion = '0'\n"}
        )
        run = run_step("entry_points", repo)
        assert run.returncode == 0
        assert "no [project.scripts]" in run.stdout


class TestRepoTestsStep:
    def test_a_passing_test_passes(self, tmp_path: Path) -> None:
        run = run_step("repo_tests", good_repo(tmp_path / "repo"))
        assert run.returncode == 0, run.stdout + run.stderr

    def test_no_test_fails(self, tmp_path: Path) -> None:
        repo = good_repo(tmp_path / "repo")
        (repo / "tests" / "test_cli.py").unlink()
        run = run_step("repo_tests", repo)
        assert run.returncode != 0

    def test_a_failing_test_fails(self, tmp_path: Path) -> None:
        repo = good_repo(
            tmp_path / "repo", **{"tests/test_cli.py": "def test_x():\n    assert 1 == 2\n"}
        )
        assert run_step("repo_tests", repo).returncode != 0

    def test_only_skipped_tests_fail(self, tmp_path: Path) -> None:
        skipped = "import pytest\n\n\n@pytest.mark.skip\ndef test_x():\n    pass\n"
        repo = good_repo(tmp_path / "repo", **{"tests/test_cli.py": skipped})
        assert run_step("repo_tests", repo).returncode != 0

    def test_a_test_that_exits_zero_does_not_pass(self, tmp_path: Path) -> None:
        """``os._exit(0)`` in a test must not read as a pass: the step reads the report."""
        cheat = "import os\n\n\ndef test_x():\n    os._exit(0)\n"
        repo = good_repo(tmp_path / "repo", **{"tests/test_cli.py": cheat})
        assert run_step("repo_tests", repo).returncode != 0

    def test_the_source_folder_is_on_the_path(self, tmp_path: Path) -> None:
        # TEST_OK imports `prog` and nothing installs it: it passes only through PYTHONPATH.
        assert run_step("repo_tests", good_repo(tmp_path / "repo")).returncode == 0

    def test_the_repo_is_not_written(self, tmp_path: Path) -> None:
        repo = good_repo(tmp_path / "repo")
        run_step("repo_tests", repo)
        assert not (repo / ".pytest_cache").exists()
        assert not list(repo.rglob("__pycache__"))


FAKE_UV = """\
#!/bin/sh
echo "fake uv $@"
mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
case "$FAKE_UV_MODE" in
  big) i=0; while [ $i -lt 64 ]; do
         dd if=/dev/zero bs=1048576 count=1 2>/dev/null >> "$UV_PROJECT_ENVIRONMENT/big"
         i=$((i+1)); sleep 0.2
       done;;
  hang) sleep 60;;
  burst) dd if=/dev/zero bs=1048576 count=3 2>/dev/null > "$UV_PROJECT_ENVIRONMENT/big";;
  many) i=0; while [ $i -lt 20 ]; do : > "$UV_PROJECT_ENVIRONMENT/f$i"; i=$((i+1)); done;;
  fail) echo "error: no wheel" >&2; exit 2;;
  *) echo ok > "$UV_PROJECT_ENVIRONMENT/bin/python";;
esac
"""


class TestFetchScript:
    def _run(
        self, tmp_path: Path, mode: str, **extra: str
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        uv = tmp_path / "uv"
        uv.write_text(FAKE_UV)
        uv.chmod(0o755)
        inputs = tmp_path / "input"
        inputs.mkdir()
        (inputs / "pyproject.toml").write_text("[project]\nname='x'\n")
        (inputs / "uv.lock").write_text("version = 1\n")
        env_dir = tmp_path / "env"
        env_dir.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SESHAT_FETCH_UV": str(uv),
            "SESHAT_FETCH_INPUT": str(inputs),
            "SESHAT_FETCH_ENV": str(env_dir),
            "UV_PROJECT_ENVIRONMENT": str(env_dir / "venv"),
            "FAKE_UV_MODE": mode,
            **extra,
        }
        run = subprocess.run(
            [sys.executable, "-I", str(FETCH_ENV)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return run, env_dir

    def test_it_runs_the_documented_flags_and_nothing_else(self, tmp_path: Path) -> None:
        run, _ = self._run(tmp_path, "ok")
        assert run.returncode == 0, run.stderr
        assert "fake uv --project " in run.stdout  # the fake ran, with these arguments
        running = next(ln for ln in run.stdout.splitlines() if ln.startswith("running:"))
        assert running.split(" sync ", 1)[1].split() == [
            "--frozen",
            "--no-install-project",
            "--no-install-workspace",
            "--no-build",
            "--no-config",
        ]

    def test_a_failing_uv_fails_the_step_and_shows_its_error(self, tmp_path: Path) -> None:
        run, _ = self._run(tmp_path, "fail")
        assert run.returncode != 0
        assert "no wheel" in run.stdout + run.stderr

    def test_an_environment_over_the_size_limit_is_killed(self, tmp_path: Path) -> None:
        run, env_dir = self._run(tmp_path, "big", SESHAT_FETCH_MAX_ENV_BYTES=str(8 * 1024 * 1024))
        assert run.returncode != 0
        assert "size limit" in run.stdout + run.stderr
        total = sum(f.stat().st_size for f in env_dir.rglob("*") if f.is_file())
        assert total < 64 * 1024 * 1024  # killed before uv wrote all of it

    def test_an_environment_over_the_byte_limit_after_uv_exits_fails(self, tmp_path: Path) -> None:
        """Review NOTE 3: uv writes 3 MB and exits before the first poll. The limit still holds."""
        run, _ = self._run(tmp_path, "burst", SESHAT_FETCH_MAX_ENV_BYTES=str(1024 * 1024))
        assert run.returncode != 0
        assert "size limit" in run.stdout + run.stderr

    def test_an_environment_over_the_file_limit_after_uv_exits_fails(self, tmp_path: Path) -> None:
        run, _ = self._run(tmp_path, "many", SESHAT_FETCH_MAX_ENV_FILES="5")
        assert run.returncode != 0
        assert "size limit" in run.stdout + run.stderr

    def test_an_environment_within_the_limits_still_passes(self, tmp_path: Path) -> None:
        run, _ = self._run(
            tmp_path,
            "burst",
            SESHAT_FETCH_MAX_ENV_BYTES=str(8 * 1024 * 1024),
            SESHAT_FETCH_MAX_ENV_FILES="50",
        )
        assert run.returncode == 0, run.stdout + run.stderr

    def test_a_uv_that_hangs_is_killed_at_the_time_limit(self, tmp_path: Path) -> None:
        run, _ = self._run(tmp_path, "hang", SESHAT_FETCH_UV_SECONDS="2")
        assert run.returncode != 0
        assert "time limit" in run.stdout + run.stderr

    def test_a_missing_lock_fails_without_running_uv(self, tmp_path: Path) -> None:
        uv = tmp_path / "uv"
        uv.write_text(FAKE_UV)
        uv.chmod(0o755)
        inputs = tmp_path / "input"
        inputs.mkdir()
        (inputs / "pyproject.toml").write_text("[project]\nname='x'\n")
        run = subprocess.run(
            [sys.executable, "-I", str(FETCH_ENV)],
            env={
                "PATH": os.environ.get("PATH", ""),
                "SESHAT_FETCH_UV": str(uv),
                "SESHAT_FETCH_INPUT": str(inputs),
                "SESHAT_FETCH_ENV": str(tmp_path),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert run.returncode != 0
        assert "uv.lock" in run.stdout + run.stderr
        assert "fake uv" not in run.stdout


@pytest.mark.parametrize("script", [PY_CHECK, FETCH_ENV])
def test_the_scripts_use_only_the_standard_library(script: Path) -> None:
    import ast

    stdlib = set(sys.stdlib_module_names)
    tree = ast.parse(script.read_text())
    imported = {
        (node.module or "").split(".")[0]
        if isinstance(node, ast.ImportFrom)
        else alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])  # type: ignore[list-item]
    }
    assert imported <= stdlib, imported - stdlib


@pytest.mark.parametrize("script", [PY_CHECK, FETCH_ENV], ids=lambda p: p.name)
def test_the_scripts_parse_as_python_3_12(script: Path) -> None:
    """The images run Python 3.12, and the repo targets 3.14 (``except A, B:`` is 3.14 only)."""
    import ast

    ast.parse(script.read_text(), feature_version=(3, 12))
