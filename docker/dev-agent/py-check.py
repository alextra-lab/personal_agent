"""One step of the Python publish check (ADR-0159 A3.4; FRE-1827).

The gateway runs this script once for each step, each in its own container, as::

    python3 /opt/check/py-check.py import | entry_points | repo_tests

The container has no network. The environment that the fetch step built is at ``/env`` and the
exported repo is at ``/repo``, both read-only. Nothing is installed. The exit status decides the
step: 0 passes, anything else fails. The script prints a short account of what it did, and the
gateway keeps the tail of it as the step's messages.

The three steps:

``import``
    Read ``[project.scripts]`` with ``tomllib``, put the source folder on ``PYTHONPATH``, and import
    every package of the source folder and the module of every entry point, with the environment's
    Python. The source folder is ``src/`` when the repo has one, else the repo root. A package is a
    folder with an ``__init__.py`` directly in the source folder, other than ``tests``.
``entry_points``
    Call each entry point with ``--help``, each in its own process, as a console script does
    (``sys.exit(main())``). Each must exit with code 0.
``repo_tests``
    Run ``pytest`` of the environment on the repo. At least one test must run and pass, and none may
    fail. The result is read from the JUnit report that pytest writes, so a test that ends the
    process with exit code 0 and no report does not pass. This does not stop a repo that forges
    the report itself (a ``conftest.py`` that writes it and exits, or a ``pytest.py`` in the repo):
    the repo code runs in the same process as pytest, and the container is the limit.

The repo's code runs only in child processes of this script. This file uses only the standard
library, because it runs with the image's own Python, not the environment's.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(os.environ.get("SESHAT_CHECK_REPO", "/repo"))
ENV_PYTHON = os.environ.get("SESHAT_CHECK_PYTHON", "/env/venv/bin/python")
SCRATCH = Path(os.environ.get("SESHAT_CHECK_SCRATCH", "/tmp"))
#: Time limits, in seconds. The gateway's run limit of each step is above these.
IMPORT_SECONDS = float(os.environ.get("SESHAT_CHECK_IMPORT_SECONDS", "30"))
ENTRY_SECONDS = float(os.environ.get("SESHAT_CHECK_ENTRY_SECONDS", "15"))
ENTRY_TOTAL_SECONDS = float(os.environ.get("SESHAT_CHECK_ENTRY_TOTAL_SECONDS", "50"))
TESTS_SECONDS = float(os.environ.get("SESHAT_CHECK_TESTS_SECONDS", "130"))
TAIL_LINES = 40
#: Folders of the source folder that are never a package of the program.
NOT_PACKAGES = frozenset({"tests", "test"})

CHILD_IMPORT = """
import importlib
import sys

names = [n for n in sys.argv[1].split(",") if n]
refs = [r for r in sys.argv[2].split(",") if r]
for name in names:
    try:
        importlib.import_module(name)
    except BaseException as exc:  # SystemExit at import is a failure, not a pass
        print(f"import {name} failed: {type(exc).__name__}: {exc}")
        sys.exit(1)
    print(f"imported {name}")
for ref in refs:
    module, _, attr = ref.partition(":")
    try:
        obj = importlib.import_module(module)
        for part in attr.split("."):
            obj = getattr(obj, part)
        if not callable(obj):
            raise TypeError("it is not callable")
    except BaseException as exc:
        print(f"entry point {ref} failed: {type(exc).__name__}: {exc}")
        sys.exit(1)
    print(f"entry point {ref} is callable")
"""

CHILD_RUN = """
import importlib
import sys

module, _, attr = sys.argv[1].partition(":")
obj = importlib.import_module(module)
for part in attr.split("."):
    obj = getattr(obj, part)
sys.argv = [sys.argv[2], "--help"]
sys.exit(obj())
"""


def fail(message: str) -> int:
    """Print why a step failed and return the exit status."""
    print(f"FAIL: {message}")
    return 1


def source_folder() -> Path:
    """Return ``src/`` when the repo has it, else the repo root."""
    src = REPO / "src"
    return src if src.is_dir() else REPO


def read_scripts() -> dict[str, str]:
    """Return ``[project.scripts]`` of the repo's ``pyproject.toml``.

    Raises:
        ValueError: If the file is missing or is not valid TOML.
    """
    try:
        data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"pyproject.toml cannot be read: {type(exc).__name__}: {exc}") from None
    scripts = data.get("project", {}).get("scripts", {})
    if not isinstance(scripts, dict):
        raise ValueError("[project.scripts] is not a table")
    return {str(name): str(target) for name, target in scripts.items()}


def entry_ref(target: str) -> str:
    """Return ``module:attr`` of an entry point value, without its extras."""
    ref = target.split("[", 1)[0].strip()
    module, sep, attr = ref.partition(":")
    if not sep or not module or not attr:
        raise ValueError(f"the entry point {target!r} is not module:attr")
    return ref


def packages_of(source: Path) -> list[str]:
    """Return the package folders directly in ``source``."""
    return sorted(
        child.name
        for child in source.iterdir()
        if child.is_dir()
        and (child / "__init__.py").is_file()
        and child.name not in NOT_PACKAGES
        and not child.name.startswith((".", "_"))
    )


def child_env(source: Path) -> dict[str, str]:
    """Return the environment of a child: the source folder on ``PYTHONPATH``, no byte-code files."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(source)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def tail(text: str) -> str:
    """Return the last lines of ``text``."""
    return "\n".join(text.strip().splitlines()[-TAIL_LINES:])


def run_child(
    args: list[str], source: Path, seconds: float, cwd: Path = SCRATCH
) -> subprocess.CompletedProcess[str] | None:
    """Run a child of the repo's code. ``None`` means that it passed its time limit."""
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            env=child_env(source),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None


def step_import() -> int:
    """Import the packages and the entry-point modules."""
    try:
        scripts = read_scripts()
        refs = [entry_ref(target) for target in scripts.values()]
    except ValueError as exc:
        return fail(str(exc))
    source = source_folder()
    names = sorted({*packages_of(source), *(ref.split(":", 1)[0].split(".")[0] for ref in refs)})
    if not names:
        return fail(f"no package found: no folder with an __init__.py in {source.name}/")
    print(f"source folder: {source.name}/ ; packages: {', '.join(names)}")
    done = run_child(
        [ENV_PYTHON, "-P", "-c", CHILD_IMPORT, ",".join(names), ",".join(refs)],
        source,
        IMPORT_SECONDS,
    )
    if done is None:
        return fail(f"the import passed its time limit of {IMPORT_SECONDS:.0f} s")
    print(tail(done.stdout + done.stderr))
    if done.returncode != 0 or not any(
        line.startswith("imported ") for line in done.stdout.splitlines()
    ):
        return fail(f"the import exited with {done.returncode}")
    return 0


def step_entry_points() -> int:
    """Call each entry point with ``--help``."""
    try:
        scripts = read_scripts()
        refs = {name: entry_ref(target) for name, target in scripts.items()}
    except ValueError as exc:
        return fail(str(exc))
    if not refs:
        print("no [project.scripts]: there is no entry point to call")
        return 0
    source = source_folder()
    deadline = time.monotonic() + ENTRY_TOTAL_SECONDS
    failed = False
    for name, ref in sorted(refs.items()):
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"{name}: not run, the step passed its time limit")
            failed = True
            continue
        done = run_child(
            [ENV_PYTHON, "-P", "-c", CHILD_RUN, ref, name], source, min(ENTRY_SECONDS, left)
        )
        if done is None:
            print(f"{name} --help: passed its time limit")
            failed = True
        elif done.returncode != 0:
            print(f"{name} --help: exit {done.returncode}\n{tail(done.stdout + done.stderr)}")
            failed = True
        else:
            print(f"{name} --help: exit 0")
    return 1 if failed else 0


def junit_totals(report: Path) -> tuple[int, int, int, int]:
    """Return tests, failures, errors and skipped of a JUnit report."""
    root = ET.parse(report).getroot()  # noqa: S314 — written by pytest in this container
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    total = [0, 0, 0, 0]
    for suite in suites:
        for index, key in enumerate(("tests", "failures", "errors", "skipped")):
            total[index] += int(suite.get(key, "0"))
    return total[0], total[1], total[2], total[3]


def step_repo_tests() -> int:
    """Run ``pytest`` of the environment, and read its report."""
    source = source_folder()
    report_dir = Path(tempfile.mkdtemp(prefix="check-", dir=SCRATCH))
    report = report_dir / "report.xml"
    done = run_child(
        [ENV_PYTHON, "-m", "pytest", "-p", "no:cacheprovider", "-q", f"--junitxml={report}"],
        source,
        TESTS_SECONDS,
        cwd=REPO,
    )
    if done is None:
        return fail(f"the tests passed their time limit of {TESTS_SECONDS:.0f} s")
    print(tail(done.stdout + done.stderr))
    try:
        tests, failures, errors, skipped = junit_totals(report)
    except Exception:  # an unreadable report fails the step; the ruff formatter strips a tuple here
        return fail(f"pytest wrote no valid report (exit {done.returncode})")
    print(f"tests: {tests}, failures: {failures}, errors: {errors}, skipped: {skipped}")
    if done.returncode != 0 or failures or errors:
        return fail(f"pytest exited with {done.returncode}")
    if tests - skipped < 1:
        return fail("no test ran and passed: the repo needs at least one test")
    return 0


STEPS = {"import": step_import, "entry_points": step_entry_points, "repo_tests": step_repo_tests}


def main(argv: list[str]) -> int:
    """Run the step that ``argv`` names."""
    if len(argv) != 2 or argv[1] not in STEPS:
        print(f"usage: py-check.py {' | '.join(STEPS)}", file=sys.stderr)
        return 2
    return STEPS[argv[1]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
