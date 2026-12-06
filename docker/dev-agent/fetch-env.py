"""The fetch step of the Python publish check (ADR-0159 A3.4, A4.2; FRE-1827).

The gateway runs this script in the fetch container, on the ``dev-fetch`` network. That network
reaches only ``pypi.org`` and ``files.pythonhosted.org``, through its own proxy. The container gets
only ``pyproject.toml`` and ``uv.lock`` of the result, at ``/input``, read-only. It installs the
locked dependencies into ``/env/venv`` and nothing else. No repo code is present, so none can run.

The one command, on the pinned ``uv`` (ADR-0159 A3.4):

    uv --project /input sync --frozen --no-install-project --no-install-workspace --no-build --no-config

* ``--frozen``: install what ``uv.lock`` says, with no lookup and no change of the lock.
* ``--no-install-project`` and ``--no-install-workspace``: do not install the project, or any
  member of a workspace. Neither is present, and a build would run repo code.
* ``--no-build``: build no source distribution. A package with no wheel fails, and a dependency
  from a path or a source tree cannot be built.
* ``--no-config``: ignore ``[tool.uv]`` of the repo's ``pyproject.toml``, and any ``uv.toml``.

The Python, the environment path and the cache come from the image's environment variables
(``UV_PYTHON_DOWNLOADS=never``, ``UV_PYTHON_PREFERENCE=only-system``, ``UV_PROJECT_ENVIRONMENT``,
``UV_CACHE_DIR``), which ``config/dev_agent/container_profiles.yaml`` declares.

Two limits that Docker does not give: a wall-clock limit on ``uv``, and a size limit on the
environment, which the script watches while ``uv`` writes. The exit status decides the step.
This file uses only the standard library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

UV = os.environ.get("SESHAT_FETCH_UV", "uv")
INPUT = Path(os.environ.get("SESHAT_FETCH_INPUT", "/input"))
ENV_DIR = Path(os.environ.get("SESHAT_FETCH_ENV", "/env"))
UV_SECONDS = float(os.environ.get("SESHAT_FETCH_UV_SECONDS", "170"))
MAX_ENV_BYTES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_BYTES", str(1024 * 1024 * 1024)))
MAX_ENV_FILES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_FILES", "100000"))
POLL_SECONDS = 0.5
TAIL_CHARS = 2000

SYNC_FLAGS: tuple[str, ...] = (
    "--frozen",
    "--no-install-project",
    "--no-install-workspace",
    "--no-build",
    "--no-config",
)


def env_size(root: Path) -> tuple[int, int]:
    """Return the bytes and the file count under ``root``. Links count as one entry, unfollowed."""
    total = count = 0
    for folder, _dirs, files in os.walk(root):
        for name in files:
            count += 1
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                continue
    return total, count


def main() -> int:
    """Run ``uv sync`` under the limits. Return the exit status."""
    for name in ("pyproject.toml", "uv.lock"):
        if not (INPUT / name).is_file():
            print(f"FAIL: {name} is missing from the result commit")
            return 1
    command = [UV, "--project", str(INPUT), "sync", *SYNC_FLAGS]
    print("running:", " ".join(command), flush=True)
    proc = subprocess.Popen(  # noqa: S603 — a fixed command, no shell
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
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
        # The watcher never calls proc.poll(): only the main thread reaps the process.
        started = time.monotonic()
        while not finished.wait(POLL_SECONDS):
            if time.monotonic() - started > UV_SECONDS:
                kill(f"uv passed its time limit of {UV_SECONDS:.0f} s")
                return
            size, count = env_size(ENV_DIR)
            if size > MAX_ENV_BYTES or count > MAX_ENV_FILES:
                kill(
                    f"the environment passed the size limit "
                    f"({size} B of {MAX_ENV_BYTES} B, {count} files of {MAX_ENV_FILES})"
                )
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    output, _ = proc.communicate()
    finished.set()
    watcher.join(timeout=5)
    print(output[-TAIL_CHARS:], end="" if output.endswith("\n") else "\n")
    if reason:
        print(f"FAIL: {reason[0]}")
        return 1
    if proc.returncode != 0:
        print(f"FAIL: uv sync exited with {proc.returncode}")
        return 1
    # The watcher polls, so uv can write past the limit and exit between two polls. Check once more.
    size, count = env_size(ENV_DIR)
    if size > MAX_ENV_BYTES or count > MAX_ENV_FILES:
        print(
            f"FAIL: the environment passed the size limit "
            f"({size} B of {MAX_ENV_BYTES} B, {count} files of {MAX_ENV_FILES})"
        )
        return 1
    print(f"environment: {size} B in {count} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
