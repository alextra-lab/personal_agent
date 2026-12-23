"""The fetch step of the Go publish check (ADR-0159 Amendment 2, B6.1, B6.2; FRE-1967).

The gateway runs this script in the fetch container (the ``go-check`` image), on the ``dev-fetch``
network. That network reaches only the PyPI hosts, ``static.crates.io`` and ``proxy.golang.org``, through
its own proxy. The container gets only ``go.mod`` and ``go.sum`` of the result commit, at ``/input``,
read-only. It gets no source file of the repo. ``go mod download`` compiles nothing and runs no code
of a module, so no repo code can run here.

What the script does:

1. Read ``go.mod`` and ``go.sum`` from ``/input``. ``go.mod`` must be there, and each file may be at most
   8 MiB. A program with no dependency has no ``go.sum``, so that file may be missing.
2. Run ``go mod download`` in ``/input`` with the environment of the ``go_fetch`` profile
   (``GOMODCACHE=/env/gomod``, ``GOFLAGS=-mod=readonly``, ``GOPROXY=https://proxy.golang.org`` with no
   ``direct``, ``GOVCS=*:off``, ``GOTOOLCHAIN=local``, ``GOWORK=off``) and one more variable,
   ``GOSUMDB=off``. The checksum database is not reachable from this network, and the lines of ``go.sum``
   are the only authority of the check: Go compares every download with them. A line that is missing
   cannot be added, because ``/input`` is read-only, so the step fails ("updating go.sum: read-only").
   A line that is wrong fails with Go's "SECURITY ERROR".
3. Stop at a time limit, at a size cap of ``/env`` and at a file count of ``/env``, as ``fetch-env.py``
   does for Python and ``fetch-rust.py`` does for Rust.

A ``go.mod`` that needs a newer Go than the image holds fails at once, before any download:
``GOTOOLCHAIN=local`` never fetches a toolchain, also not through the allowed host (B4.3). A ``replace``
to a folder of the repo fails here, because the folder is not in ``/input`` (stage 5 does not support it).

The exit status decides the step: 0 passes, anything else fails. The script prints the tail of what Go
printed, one line for the reason of a failure, and a last line ``resources:``. The gateway keeps the tail
of the output as the messages of the step. This file uses only the standard library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

INPUT = Path(os.environ.get("SESHAT_FETCH_INPUT", "/input"))
ENV_DIR = Path(os.environ.get("SESHAT_FETCH_ENV", "/env"))
GO = os.environ.get("SESHAT_FETCH_GO", "go")

MAX_FILE_BYTES = 8 * 1024 * 1024
#: The time limit of the whole step. The gateway's run limit (200 s) is above it.
TOTAL_SECONDS = float(os.environ.get("SESHAT_FETCH_TOTAL_SECONDS", "170"))
MAX_ENV_BYTES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_BYTES", str(1024 * 1024 * 1024)))
MAX_ENV_FILES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_FILES", "100000"))
POLL_SECONDS = float(os.environ.get("SESHAT_FETCH_POLL_SECONDS", "1"))
TAIL_LINES = 40
KEEP_LINES = 2000

#: The errors of reading a number from a file. A tuple in a name, because the formatter of this repo
#: (Python 3.14 syntax) would write ``except OSError, ValueError:``, and the image runs Python 3.13.
UNREADABLE = (OSError, ValueError)


class FetchError(Exception):
    """A reason to fail the step. The message is printed on the line that starts with ``FAIL``."""


def read_inputs(root: Path) -> dict[str, int]:
    """Check the two input files and return their sizes.

    Args:
        root: The folder with ``go.mod`` and ``go.sum``.

    Returns:
        The size in bytes of each file that exists.

    Raises:
        FetchError: If ``go.mod`` is missing, a file is not a regular file, or a file is too large.
    """
    sizes: dict[str, int] = {}
    for name in ("go.mod", "go.sum"):
        path = root / name
        try:
            info = path.lstat()
        except OSError:
            if name == "go.mod":
                raise FetchError("go.mod is missing from the result commit") from None
            continue  # a program with no dependency has no go.sum
        if not path.is_file() or path.is_symlink():
            raise FetchError(f"{name} is not a regular file")
        if info.st_size > MAX_FILE_BYTES:
            raise FetchError(f"{name} is larger than {MAX_FILE_BYTES} bytes")
        sizes[name] = info.st_size
    return sizes


def tree_usage(root: Path) -> tuple[int, int]:
    """Return ``(bytes, files)`` under ``root``. Links count as one file and are not followed."""
    total = files = 0
    for folder, _dirs, names in os.walk(root):
        for name in names:
            files += 1
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                continue
    return total, files


def child_env() -> dict[str, str]:
    """Return the environment of ``go``: the fixed one of the container, and no checksum database."""
    env = dict(os.environ)
    env["GOSUMDB"] = "off"
    env["GOTOOLCHAIN"] = "local"
    env["GOWORK"] = "off"
    env["GOFLAGS"] = "-mod=readonly"
    return env


def download(deadline: float) -> tuple[int, list[str], str | None]:
    """Run ``go mod download`` under the limits.

    Args:
        deadline: The ``time.monotonic`` value after which the step must stop.

    Returns:
        ``(exit status, the last lines of the output, the reason of a kill or None)``.
    """
    (ENV_DIR / "gomod").mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(  # noqa: S603 — a fixed command, no shell
        [GO, "mod", "download"],
        cwd=INPUT,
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
        while not finished.wait(POLL_SECONDS):
            if time.monotonic() > deadline:
                kill(f"the step passed its time limit of {TOTAL_SECONDS:.0f} s")
                return
            size, files = tree_usage(ENV_DIR)
            if size > MAX_ENV_BYTES or files > MAX_ENV_FILES:
                kill(
                    f"the environment passed the size limit ({size} B of {MAX_ENV_BYTES} B, "
                    f"{files} files of {MAX_ENV_FILES})"
                )
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    lines: list[str] = []
    for line in proc.stdout or ():
        lines.append(line.rstrip("\n"))
        if len(lines) > 2 * KEEP_LINES:
            del lines[:-KEEP_LINES]
    code = proc.wait()
    finished.set()
    watcher.join(timeout=5)
    if not reason:
        size, files = tree_usage(ENV_DIR)
        if size > MAX_ENV_BYTES or files > MAX_ENV_FILES:
            reason.append(
                f"the environment passed the size limit ({size} B of {MAX_ENV_BYTES} B, "
                f"{files} files of {MAX_ENV_FILES})"
            )
    # A go that was killed leaves its children in the group. Kill the whole group once more.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    del lines[:-KEEP_LINES]
    return code, lines, reason[0] if reason else None


def main() -> int:
    """Download the modules of ``go.mod`` under the limits. Return the exit status."""
    started = time.monotonic()
    try:
        read_inputs(INPUT)
        code, lines, killed = download(started + TOTAL_SECONDS)
    except FetchError as exc:
        print(f"FAIL: {exc}")
        return 1
    print("\n".join(lines[-TAIL_LINES:]))
    if killed is not None:
        print(f"FAIL: {killed}")
        return 1
    if code != 0:
        print(f"FAIL: go mod download exited with {code}")
        return 1
    size, files = tree_usage(ENV_DIR)
    print(
        f"fetched the modules of go.mod, {size} B in {files} files, {time.monotonic() - started:.1f} s"
    )
    return 0


def cgroup_peak() -> str:
    """Return the peak memory of this container's cgroup, as text, or ``unknown``."""
    try:
        return f"{int(Path('/sys/fs/cgroup/memory.peak').read_text().strip())} B"
    except UNREADABLE:
        return "unknown"


if __name__ == "__main__":
    status = main()
    print(f"resources: cgroup peak memory {cgroup_peak()}")
    sys.exit(status)
