"""One step of the Go publish check (ADR-0159 Amendment 2, B6.3; FRE-1967).

The gateway runs this script once for each step, each in its own container, as::

    python3 /opt/check/go-check.py build | vet | run | test

The container has no network. The module cache that the fetch step built is at ``/env/gomod`` and the
exported repo is at ``/repo``, both read-only. ``/build`` is a volume that the four steps share: it holds
the Go build cache, the temporary files and the binaries, so the later steps do not compile the
dependencies again. The exit status decides the step: 0 passes, anything else fails. The script prints a
short account, and the gateway keeps the tail of it as the messages of the step.

The environment is the one of the ``go_check`` profile: ``GOPROXY=off``, ``GOFLAGS=-mod=readonly``,
``GOTOOLCHAIN=local``, ``GOWORK=off``, ``CGO_ENABLED=0``, ``GOMODCACHE=/env/gomod``,
``GOCACHE=/build/gocache`` and ``GOTMPDIR=/build/tmp``. The script sets the five that matter for safety
again, so a change of the profile cannot open one of them without a change here.

* ``-mod=readonly`` makes Go ignore a ``vendor/`` folder of the repo, so the check always builds from the
  module cache that the fetch step checked against ``go.sum``. It also stops Go from writing ``go.mod``
  and ``go.sum``, and a missing line of ``go.sum`` fails the build.
* ``GOTOOLCHAIN=local`` means that no toolchain is downloaded, and a ``go`` line above the image's Go
  fails with "go.mod requires go >= ...".
* ``CGO_ENABLED=0``: the image holds no C compiler. Go leaves out a file that imports ``"C"``, so a
  program that needs it fails with "undefined" or "matched no packages". ``go generate`` is never run.
* The repo has no configuration that Go reads: ``GOFLAGS`` and the other settings come from the
  environment, ``go.work`` is off, and the file of ``go env -w`` is in ``HOME``, a ``tmpfs`` of the step.

The steps:

``build``
    ``go build -buildvcs=false -o /build/bin/ ./...`` (with no ``-o`` for a repo with no ``main`` package,
    which Go 1.27 refuses with ``-o``). A compile error prints the lines of the compiler.
    Then the same with ``GOOS=darwin GOARCH=arm64`` into ``/build/bin-darwin-arm64/`` (FRE-1968): the
    program for the owner's Mac. It has the same limits as the first build (the two share the time limit
    and the size cap of ``/build``), and both must succeed. No other step touches it, and nothing runs it:
    it is a Mach-O file that this container cannot run. The Go linker signs an arm64 program ad hoc by
    itself, and the gateway checks the header and the signature command of the file it takes.
``vet``
    ``go vet ./...``.
``run``
    Each ``main`` package (from ``go list``) answers ``--help`` with exit status 0 in 10 seconds. The
    standard ``flag`` package does this. A repo with no ``main`` package passes with "no binary".
``test``
    ``go test -count=1 -json ./...``. ``-count=1`` stops a cached result: ``GOCACHE`` is shared by the
    steps of one check, and a test must run. At least one test must pass, and none may fail.

This file uses only the standard library, because it runs with the image's own Python.
"""

from __future__ import annotations

import json
import os
import resource
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

REPO = Path(os.environ.get("SESHAT_CHECK_REPO", "/repo"))
BUILD = Path(os.environ.get("SESHAT_CHECK_BUILD", "/build"))
GO = os.environ.get("SESHAT_CHECK_GO", "go")
BIN_DIR = BUILD / "bin"
#: The programs for macOS on Apple silicon (cross-compiled in the build step, never run).
MAC_BIN_DIR = BUILD / "bin-darwin-arm64"
#: Time limits in seconds. The gateway's run limit of each step is above these.
BUILD_SECONDS = float(os.environ.get("SESHAT_CHECK_BUILD_SECONDS", "250"))
#: The least time that the macOS build needs. Under it the build step fails and says so, and does not
#: start a build that cannot end.
MAC_MIN_SECONDS = float(os.environ.get("SESHAT_CHECK_MAC_MIN_SECONDS", "5"))
VET_SECONDS = float(os.environ.get("SESHAT_CHECK_VET_SECONDS", "100"))
TEST_SECONDS = float(os.environ.get("SESHAT_CHECK_TEST_SECONDS", "250"))
LIST_SECONDS = float(os.environ.get("SESHAT_CHECK_LIST_SECONDS", "8"))
BIN_SECONDS = float(os.environ.get("SESHAT_CHECK_BIN_SECONDS", "10"))
RUN_TOTAL_SECONDS = float(os.environ.get("SESHAT_CHECK_RUN_TOTAL_SECONDS", "18"))
#: The size cap of ``/build`` (the ``/build`` cap of the ``go_check`` profile: 1 GiB, B3.2).
MAX_BUILD_BYTES = int(os.environ.get("SESHAT_CHECK_MAX_BUILD_BYTES", str(1024**3)))
POLL_SECONDS = float(os.environ.get("SESHAT_CHECK_POLL_SECONDS", "2"))
TAIL_LINES = 40
#: The most lines that a step keeps in memory. A build prints far fewer.
KEEP_LINES = 2000
#: The most lines of one test, and the most failing tests, that the summary of ``test`` prints.
TEST_OUTPUT_LINES = 15
FAILING_TESTS_SHOWN = 3

#: Tuples in names, because the formatter of this repo (Python 3.14 syntax) would write
#: ``except OSError, ValueError:``, and the image runs Python 3.13.
UNREADABLE = (OSError, ValueError)


class StepError(Exception):
    """A reason to fail the step. The message is printed on the line that starts with ``FAIL``."""


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return the environment of ``go``: the fixed one of the container, and five safety values.

    Args:
        extra: Values for one call, for example the target system of a cross build. They are set
            before the safety values, so a call cannot open one of them.
    """
    env = dict(os.environ)
    env.update(extra or {})
    env["GOPROXY"] = "off"
    env["GOFLAGS"] = "-mod=readonly"
    env["GOTOOLCHAIN"] = "local"
    env["GOWORK"] = "off"
    env["CGO_ENABLED"] = "0"
    env["NO_COLOR"] = "1"
    return env


def tree_size(root: Path) -> int:
    """Return the bytes under ``root``. Links count as one entry and are not followed."""
    total = 0
    for folder, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                continue
    return total


class Run:
    """What :func:`run_limited` saw of one command.

    Attributes:
        code: The exit status.
        lines: The last ``KEEP_LINES`` lines of the merged output.
        killed: The reason of a kill, or ``None`` when the command ended on its own.
    """

    def __init__(self) -> None:
        """Start empty."""
        self.code = 0
        self.lines: list[str] = []
        self.killed: str | None = None


class GoTestSummary:
    """The tests of one ``go test -json`` run, read as the lines arrive.

    Attributes:
        passed: The number of tests (and subtests) that passed.
        failed: The names of the tests that failed.
        failed_packages: The packages that failed with no failed test (a build failure, a panic or a
            time limit).
        raw: Lines that are not JSON, and the compiler output of a package that did not build.
        cached: The number of lines that report a cached result.
    """

    def __init__(self) -> None:
        """Start empty."""
        self.passed = 0
        self.failed: list[str] = []
        self.failed_packages: list[str] = []
        self.raw: list[str] = []
        self.cached = 0
        self._output: dict[tuple[str, str], list[str]] = defaultdict(list)
        self._shown: dict[str, list[str]] = {}

    def feed(self, line: str) -> None:
        """Read one line of ``go test -json``."""
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            self.raw.append(line)
            del self.raw[:-KEEP_LINES]
            return
        action = event.get("Action")
        package = str(event.get("Package") or event.get("ImportPath") or "")
        test = str(event.get("Test") or "")
        text = event.get("Output")
        if isinstance(text, str):
            if text.startswith("ok") and "(cached)" in text:
                self.cached += 1
            if action == "build-output":
                self.raw.append(text.rstrip("\n"))
                del self.raw[:-KEEP_LINES]
            else:
                kept = self._output[(package, test)]
                kept.append(text.rstrip("\n"))
                del kept[:-TEST_OUTPUT_LINES]
        if action in ("pass", "skip") and test:
            if action == "pass":
                self.passed += 1
            self._output.pop((package, test), None)
        elif action == "fail":
            if test:
                self.failed.append(f"{package} {test}".strip())
                self._shown[f"{package} {test}".strip()] = self._output.pop((package, test), [])
            else:
                self.failed_packages.append(package)
                self._shown[package] = self._output.pop((package, ""), [])

    def lines(self) -> list[str]:
        """Return the account of the run: compiler lines, the failing tests' output, the counts."""
        out = list(self.raw[-TAIL_LINES:])
        # A package whose test failed is shown by that test. A package with no failed test (a build
        # failure, a panic outside a test, a time limit) is shown by its own output.
        alone = [
            pkg
            for pkg in self.failed_packages
            if not any(t.startswith(f"{pkg} ") for t in self.failed)
        ]
        for name in (self.failed + alone)[:FAILING_TESTS_SHOWN]:
            out.append(f"--- failed: {name}")
            out += self._shown.get(name, [])[-TEST_OUTPUT_LINES:]
        out.append(
            f"tests passed: {self.passed}, failed: {len(self.failed)}, "
            f"packages failed: {len(self.failed_packages)}"
        )
        return out


def run_limited(
    args: list[str],
    seconds: float,
    *,
    watch_build: bool = True,
    summary: GoTestSummary | None = None,
    extra_env: dict[str, str] | None = None,
) -> Run:
    """Run a command in its own process group, under a time limit and the size cap of ``/build``.

    Args:
        args: The command.
        seconds: The time limit.
        watch_build: Whether to kill the command when ``/build`` passes its cap.
        summary: When given, every line of output is fed to it as a ``go test -json`` line.
        extra_env: Values that this one command adds to the environment (see :func:`child_env`).

    Returns:
        What the command did.
    """
    proc = subprocess.Popen(  # noqa: S603 — a fixed command, no shell
        args,
        cwd=REPO,
        env=child_env(extra_env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    reason: list[str] = []
    finished = threading.Event()

    def kill(why: str) -> None:
        reason.append(why)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def watch() -> None:
        started = time.monotonic()
        while not finished.wait(POLL_SECONDS if watch_build else 0.5):
            if time.monotonic() - started > seconds:
                kill(f"the step passed its time limit of {seconds:.0f} s")
                return
            if watch_build:
                size = tree_size(BUILD)
                if size > MAX_BUILD_BYTES:
                    kill(f"/build passed its size cap ({size} B of {MAX_BUILD_BYTES} B)")
                    return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    run = Run()
    lines = run.lines
    for line in proc.stdout or ():
        text = line.rstrip("\n")
        if summary is not None:
            summary.feed(text)
            continue
        lines.append(text)
        if len(lines) > 2 * KEEP_LINES:
            del lines[:-KEEP_LINES]
    run.code = proc.wait()
    finished.set()
    watcher.join(timeout=5)
    if not reason and watch_build and tree_size(BUILD) > MAX_BUILD_BYTES:
        reason.append(f"/build passed its size cap (more than {MAX_BUILD_BYTES} B)")
    # A go that was killed leaves its children in the group. Kill the whole group once more.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    del lines[:-KEEP_LINES]
    run.killed = reason[0] if reason else None
    return run


def fail(message: str) -> int:
    """Print why a step failed and return the exit status."""
    print(f"FAIL: {message}")
    return 1


def tail(lines: list[str]) -> str:
    """Return the last lines of an output."""
    return "\n".join(lines[-TAIL_LINES:])


def go_step(
    args: list[str], seconds: float, what: str, extra_env: dict[str, str] | None = None
) -> Run | None:
    """Run one go call and print its tail. Return the run, or ``None`` when the step failed."""
    run = run_limited(args, seconds, extra_env=extra_env)
    if run.lines:
        print(tail(run.lines))
    if run.killed is not None:
        print(f"FAIL: {run.killed}")
        return None
    if run.code != 0:
        print(f"FAIL: {what} exited with {run.code}")
        return None
    return run


def build_command(out_dir: Path, *, has_main: bool) -> list[str]:
    """Return the ``go build`` command for every package.

    ``-o <folder>/`` writes the binary of each ``main`` package into the folder, and Go 1.27 refuses it
    for a repo with no ``main`` package ("no main packages to build"). So a library is built with no
    ``-o``: the compiler still checks every package, and no file is written (FRE-1968).
    """
    out = ["-o", f"{out_dir}/"] if has_main else []
    return [GO, "build", "-buildvcs=false", *out, "./..."]


def step_build() -> int:
    """Run ``go build`` for every package, then again for the Mac, into ``/build``.

    The two builds share the time limit of the step (``BUILD_SECONDS``): the Mac build gets what the
    first one left. Both must succeed, because a program that does not build for the Mac is a program
    that the owner cannot use. A repo with no ``main`` package is a library: it is built for both
    systems and writes no file.
    """
    started = time.monotonic()
    try:
        has_main = bool(main_binaries())
    except StepError as exc:
        return fail(str(exc))
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    run = go_step(build_command(BIN_DIR, has_main=has_main), BUILD_SECONDS, "go build")
    if run is None:
        return 1
    left = BUILD_SECONDS - (time.monotonic() - started)
    if left < MAC_MIN_SECONDS:
        return fail(f"no time is left for the macOS arm64 build ({left:.0f} s)")
    print("macOS arm64 build (GOOS=darwin GOARCH=arm64):")
    MAC_BIN_DIR.mkdir(parents=True, exist_ok=True)
    mac = go_step(
        build_command(MAC_BIN_DIR, has_main=has_main),
        left,
        "go build for darwin/arm64",
        {"GOOS": "darwin", "GOARCH": "arm64"},
    )
    if mac is None:
        return 1
    # A package that only builds on Linux is left out of ``./...`` for the Mac with no error when
    # another package still builds. The two folders must hold the same names, so that every program of
    # the repo has a Mac version.
    missing = sorted(
        entry.name for entry in BIN_DIR.iterdir() if not (MAC_BIN_DIR / entry.name).is_file()
    )
    if missing:
        return fail(
            f"no macOS arm64 build of {', '.join(missing)}: its files are left out of a build "
            "for darwin/arm64 (a build constraint), so there is no program for the Mac"
        )
    return 0


def step_vet() -> int:
    """Run ``go vet`` for every package."""
    return 0 if go_step([GO, "vet", "./..."], VET_SECONDS, "go vet") is not None else 1


def step_test() -> int:
    """Run ``go test -count=1 -json`` and read the count of passed tests."""
    summary = GoTestSummary()
    run = run_limited(
        [GO, "test", "-count=1", "-timeout", f"{int(TEST_SECONDS) - 20}s", "-json", "./..."],
        TEST_SECONDS,
        summary=summary,
    )
    print("\n".join(summary.lines()))
    if summary.cached:
        return fail(f"{summary.cached} results were cached, and a test must run")
    if run.killed is not None:
        return fail(run.killed)
    if summary.failed or summary.failed_packages:
        return fail("a test or a package failed")
    if run.code != 0:
        return fail(f"go test exited with {run.code}")
    if summary.passed < 1:
        return fail("no test ran and passed: the repo needs at least one test")
    return 0


def main_binaries() -> list[str]:
    """Return the names of the binaries of the ``main`` packages, from ``go list``.

    Raises:
        StepError: If ``go list`` fails or runs too long.
    """
    args = [GO, "list", "-f", '{{if eq .Name "main"}}{{.Target}}{{end}}', "./..."]
    try:
        done = subprocess.run(  # noqa: S603 — a fixed command, no shell
            args,
            cwd=REPO,
            env=child_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=LIST_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise StepError("go list passed its time limit") from None
    if done.returncode != 0:
        raise StepError(f"go list exited with {done.returncode}: {tail(done.stderr.splitlines())}")
    return sorted({Path(line.strip()).name for line in done.stdout.splitlines() if line.strip()})


def step_run() -> int:
    """Run each binary with ``--help``."""
    try:
        names = main_binaries()
    except StepError as exc:
        return fail(str(exc))
    if not names:
        print("no binary: there is nothing to run")
        return 0
    deadline = time.monotonic() + RUN_TOTAL_SECONDS
    failed = False
    for name in names:
        binary = BIN_DIR / name
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"{name}: not run, the step passed its time limit")
            failed = True
            continue
        if not binary.is_file():
            print(f"{name}: the build did not make {binary}")
            failed = True
            continue
        run = run_limited([str(binary), "--help"], min(BIN_SECONDS, left), watch_build=False)
        if run.killed is not None:
            print(f"{name} --help: {run.killed}")
            failed = True
        elif run.code != 0:
            print(f"{name} --help: exit {run.code}\n{tail(run.lines)}")
            failed = True
        else:
            print(f"{name} --help: exit 0")
    return 1 if failed else 0


STEPS = {"build": step_build, "vet": step_vet, "run": step_run, "test": step_test}


def cgroup_peak() -> str:
    """Return the peak memory of this container's cgroup, as text, or ``unknown``."""
    try:
        return f"{int(Path('/sys/fs/cgroup/memory.peak').read_text().strip())} B"
    except UNREADABLE:
        return "unknown"


def resources_line(seconds: float) -> str:
    """Return the line that ends every step: its time and what it used.

    ``memory.peak`` of the cgroup includes the page cache, which the kernel gives back before it kills
    anything. ``largest process`` is the resident size of the largest child that ran (``ru_maxrss``).
    """
    largest = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024
    return (
        f"resources: {seconds:.1f} s, cgroup peak memory {cgroup_peak()}, "
        f"largest process {largest} B, /build {tree_size(BUILD)} B"
    )


def main(argv: list[str]) -> int:
    """Run the step that ``argv`` names."""
    if len(argv) != 2 or argv[1] not in STEPS:
        print(f"usage: go-check.py {' | '.join(STEPS)}", file=sys.stderr)
        return 2
    started = time.monotonic()
    # A named volume starts with the folders of the image, and a plain folder does not.
    for name in ("GOTMPDIR", "GOCACHE"):
        if os.environ.get(name):
            Path(os.environ[name]).mkdir(parents=True, exist_ok=True)
    code = STEPS[argv[1]]()
    print(resources_line(time.monotonic() - started))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
