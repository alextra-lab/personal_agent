"""One step of the Rust publish check (ADR-0159 Amendment 2, B5.3, B5.4; FRE-1965).

The gateway runs this script once for each step, each in its own container, as::

    python3 /opt/check/rust-check.py build | run | test | clippy

The container has no network. The vendor folder that the fetch step built is at ``/env/vendor`` and the
exported repo is at ``/repo``, both read-only. ``/build`` is a volume that the four steps share: it
holds the target folder and the temporary files, so the test and clippy steps do not compile the
dependencies again. The exit status decides the step: 0 passes, anything else fails. The script prints
a short account, and the gateway keeps the tail of it as the messages of the step.

Every ``cargo`` call gets ``--locked --offline`` and two ``--config`` arguments that replace the
crates.io source with the vendor folder. A source ``--config`` wins over any config file (the Cargo
book), so a repo file cannot send the build to another source.

**Where cargo runs.** Cargo reads ``.cargo/config.toml`` from the current directory and the folders
above it, not from the folder of ``--manifest-path``. So the script runs cargo in ``/opt/check``, in
the read-only root of the image, and names the repo with ``--manifest-path``. A ``.cargo/config.toml``
of the repo is never read. That closes the ``build.rustc-wrapper`` and ``target.<triple>.runner`` hole
of B5.4, and no step can leave a config file where a later step reads it (``/build`` is not above
``/opt/check``). ``CARGO_HOME`` is a small ``noexec`` tmpfs for the same reason.

The steps:

``build``
    ``cargo build --all-targets --message-format short``. A lock that ``Cargo.toml`` does not match fails here (``--locked``).
``run``
    Each ``bin`` target of the workspace members, run with ``--help`` for at most 10 seconds. A repo with
    no ``bin`` passes with the message "no binary".
``test``
    ``cargo test``. At least one test must pass, and none may fail. The count is read from the lines
    ``test result: ok. N passed``.
``clippy``
    ``cargo clippy --all-targets --message-format short -- -D warnings``. The short format prints one
    line for each diagnostic, so the last lines of the output that the job keeps name the errors.

This file uses only the standard library, because it runs with the image's own Python.
"""

from __future__ import annotations

import json
import os
import re
import resource
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(os.environ.get("SESHAT_CHECK_REPO", "/repo"))
VENDOR = os.environ.get("SESHAT_CHECK_VENDOR", "/env/vendor")
BUILD = Path(os.environ.get("SESHAT_CHECK_BUILD", "/build"))
#: Where cargo runs. No config file lives in it or above it (see the module text).
CARGO_CWD = Path(os.environ.get("SESHAT_CHECK_CWD", "/opt/check"))
CARGO = os.environ.get("SESHAT_CHECK_CARGO", "cargo")
#: Time limits in seconds. The gateway's run limit of each step is above these.
BUILD_SECONDS = float(os.environ.get("SESHAT_CHECK_BUILD_SECONDS", "780"))
TEST_SECONDS = float(os.environ.get("SESHAT_CHECK_TEST_SECONDS", "250"))
CLIPPY_SECONDS = float(os.environ.get("SESHAT_CHECK_CLIPPY_SECONDS", "520"))
METADATA_SECONDS = float(os.environ.get("SESHAT_CHECK_METADATA_SECONDS", "10"))
BIN_SECONDS = float(os.environ.get("SESHAT_CHECK_BIN_SECONDS", "10"))
RUN_TOTAL_SECONDS = float(os.environ.get("SESHAT_CHECK_RUN_TOTAL_SECONDS", "40"))
#: The size cap of ``/build`` (the ``/build`` cap of the ``rust_check`` profile: 3 GiB, B3.2).
MAX_BUILD_BYTES = int(os.environ.get("SESHAT_CHECK_MAX_BUILD_BYTES", str(3 * 1024**3)))
POLL_SECONDS = float(os.environ.get("SESHAT_CHECK_POLL_SECONDS", "2"))
TAIL_LINES = 40
#: The most lines that a step keeps in memory. A build prints far fewer.
KEEP_LINES = 2000

TEST_RESULT = re.compile(r"^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed;", re.MULTILINE)


#: Tuples in names, because the formatter of this repo (Python 3.14 syntax) would write
#: ``except OSError, ValueError:``, and the image runs Python 3.13.
UNREADABLE = (OSError, ValueError)
BAD_METADATA = (ValueError, KeyError, TypeError)


class StepError(Exception):
    """A reason to fail the step. The message is printed on the line that starts with ``FAIL``."""


def source_config() -> list[str]:
    """Return the ``--config`` arguments that replace crates.io with the vendor folder."""
    return [
        "--config",
        'source.crates-io.replace-with = "vendored"',
        "--config",
        f"source.vendored.directory = {json.dumps(VENDOR)}",
    ]


def cargo_args(*subcommand: str, extra: tuple[str, ...] = ()) -> list[str]:
    """Return the full cargo command line of one call.

    Args:
        subcommand: ``build``, ``test`` and so on, with the flags that go before ``--``.
        extra: Arguments after ``--``.

    Returns:
        The command line.
    """
    args = [
        CARGO,
        *subcommand,
        "--locked",
        "--offline",
        "--manifest-path",
        str(REPO / "Cargo.toml"),
        *source_config(),
    ]
    return [*args, "--", *extra] if extra else args


def child_env() -> dict[str, str]:
    """Return the environment of cargo: the fixed one of the container, and no colour."""
    env = dict(os.environ)
    env["CARGO_TERM_COLOR"] = "never"
    env["CARGO_NET_OFFLINE"] = "true"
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
        results: Every line that starts with ``test result:``, from the whole output.
        killed: The reason of a kill, or ``None`` when the command ended on its own.
    """

    def __init__(self) -> None:
        """Start empty."""
        self.code = 0
        self.lines: list[str] = []
        self.results: list[str] = []
        self.killed: str | None = None


def run_limited(args: list[str], seconds: float, *, watch_build: bool = True) -> Run:
    """Run a command in its own process group, under a time limit and the size cap of ``/build``.

    Args:
        args: The command.
        seconds: The time limit.
        watch_build: Whether to kill the command when ``/build`` passes its cap.

    Returns:
        What the command did.
    """
    proc = subprocess.Popen(  # noqa: S603 — a fixed command, no shell
        args,
        cwd=CARGO_CWD,
        env=child_env(),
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
        lines.append(text)
        if text.startswith("test result:"):
            run.results.append(text)
        if len(lines) > 2 * KEEP_LINES:
            del lines[:-KEEP_LINES]
    run.code = proc.wait()
    finished.set()
    watcher.join(timeout=5)
    if not reason and watch_build and tree_size(BUILD) > MAX_BUILD_BYTES:
        reason.append(f"/build passed its size cap (more than {MAX_BUILD_BYTES} B)")
    # A cargo that was killed leaves its children in the group. Kill the whole group once more.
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


def cargo_step(args: list[str], seconds: float, what: str) -> Run | None:
    """Run one cargo call and print its tail. Return the run, or ``None`` when the step failed."""
    run = run_limited(args, seconds)
    print(tail(run.lines))
    if run.killed is not None:
        print(f"FAIL: {run.killed}")
        return None
    if run.code != 0:
        print(f"FAIL: {what} exited with {run.code}")
        return None
    return run


def step_build() -> int:
    """Run ``cargo build --all-targets`` with one line for each diagnostic."""
    run = cargo_step(
        cargo_args("build", "--all-targets", "--message-format", "short"),
        BUILD_SECONDS,
        "cargo build",
    )
    return 0 if run is not None else 1


def step_test() -> int:
    """Run ``cargo test`` and read the count of passed tests."""
    run = cargo_step(cargo_args("test"), TEST_SECONDS, "cargo test")
    if run is None:
        return 1
    results = TEST_RESULT.findall("\n".join(run.results))
    passed = sum(int(n) for status, n, _failed in results if status == "ok")
    failed = sum(int(f) for _status, _n, f in results) + sum(
        1 for status, _n, _f in results if status != "ok"
    )
    print(f"tests passed: {passed}, failed: {failed}")
    if failed:
        return fail("a test failed")
    if passed < 1:
        return fail("no test ran and passed: the repo needs at least one test")
    return 0


def step_clippy() -> int:
    """Run ``cargo clippy --all-targets -- -D warnings`` with one line for each diagnostic."""
    args = cargo_args(
        "clippy", "--all-targets", "--message-format", "short", extra=("-D", "warnings")
    )
    return 0 if cargo_step(args, CLIPPY_SECONDS, "cargo clippy") is not None else 1


def bin_targets() -> tuple[Path, list[tuple[str, str]]]:
    """Return the target folder and the ``(package, bin name)`` of each binary of the workspace.

    Raises:
        StepError: If ``cargo metadata`` fails or prints no valid JSON.
    """
    args = [
        CARGO,
        "metadata",
        "--no-deps",
        "--format-version",
        "1",
        "--locked",
        "--offline",
        "--manifest-path",
        str(REPO / "Cargo.toml"),
        *source_config(),
    ]
    # The metadata JSON is one line on stdout, and warnings go to stderr: keep them apart.
    try:
        done = subprocess.run(  # noqa: S603 — a fixed command, no shell
            args,
            cwd=CARGO_CWD,
            env=child_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=METADATA_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise StepError("cargo metadata passed its time limit") from None
    if done.returncode != 0:
        raise StepError(
            f"cargo metadata exited with {done.returncode}: {tail(done.stderr.splitlines())}"
        )
    try:
        meta = json.loads(done.stdout)
        target_dir = Path(meta["target_directory"])
        bins = sorted(
            (str(package["name"]), str(target["name"]))
            for package in meta["packages"]
            for target in package["targets"]
            if "bin" in target["kind"]
        )
    except BAD_METADATA:
        raise StepError("cargo metadata printed no valid JSON") from None
    return target_dir, bins


def step_run() -> int:
    """Run each binary with ``--help``."""
    try:
        target_dir, bins = bin_targets()
    except StepError as exc:
        return fail(str(exc))
    if not bins:
        print("no binary: there is nothing to run")
        return 0
    deadline = time.monotonic() + RUN_TOTAL_SECONDS
    failed = False
    for _package, name in bins:
        binary = target_dir / "debug" / name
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


STEPS = {"build": step_build, "run": step_run, "test": step_test, "clippy": step_clippy}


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
        print(f"usage: rust-check.py {' | '.join(STEPS)}", file=sys.stderr)
        return 2
    started = time.monotonic()
    code = STEPS[argv[1]]()
    print(resources_line(time.monotonic() - started))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
