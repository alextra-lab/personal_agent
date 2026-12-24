"""Start and stop the test databases on demand (FRE-1979).

The test stack (`docker-compose.test.yml`: Postgres, Elasticsearch and Neo4j) holds about 2.3 GB
of memory. It runs only while tests need it:

- `ensure` starts it when it is not up. The root `tests/conftest.py` calls it when a run selects an
  integration test. `make test-infra-up` calls it too.
- `idle-stop` stops it when no test used it for a set time. A systemd timer runs it every five
  minutes (`docker/test-stack/`). It does nothing while the pytest lock is held.

Why a timer, and not a stop at the end of a run: every pytest run on this host holds
`/tmp/seshat-pytest.lock` from its start to its end, so the run itself can never take that lock to
stop the stack. A timer takes the lock only when no run is active. It also stops a stack that a
user started by hand and forgot.

The compose project name `seshat` is shared with production services. This module never runs
`down`, never removes a volume and never removes orphans. It names its three services. `stop` keeps
the containers and the volumes, so the data of the test databases survives a stop.

This file uses the standard library only: the systemd unit runs it with the system Python.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

#: The three services of `docker-compose.test.yml`. Every stop and start command names them.
SERVICES: tuple[str, ...] = ("postgres-test", "elasticsearch-test", "neo4j-test")
#: The compose project of the running test stack. Production services share this name.
PROJECT = "seshat"
#: The host ports of the three services (Postgres, Elasticsearch, Neo4j Bolt).
PORTS: tuple[int, ...] = (5433, 9201, 7688)

DEFAULT_LOCK = Path("/tmp/seshat-pytest.lock")  # noqa: S108 - the host convention of every run
DEFAULT_STAMP = Path("/tmp/seshat-test-stack.last-use")  # noqa: S108
DEFAULT_IDLE_MINUTES = 30
#: Seconds that `up --wait` may take until the three health checks pass.
START_TIMEOUT_SECONDS = 300
#: Seconds that Neo4j gets to shut down. The default of 10 kills it (exit 137), and the next start
#: has to recover the store.
STOP_GRACE_SECONDS = 60

REPO_ROOT = Path(__file__).resolve().parents[1]


class _Item(Protocol):
    def get_closest_marker(self, name: str) -> object | None: ...


def main_checkout(repo_root: Path) -> Path:
    """Return the main checkout of the repository that holds ``repo_root``.

    A worktree has its own directory, which goes away with the worktree. The bind mount of
    `init.sql` must not point into it, so compose resolves relative paths against the main checkout.

    Args:
        repo_root: The root of the checkout or worktree that runs this code.

    Returns:
        The parent of the shared `.git` directory, or ``repo_root`` when git cannot say.
    """
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except OSError:
        return repo_root
    except subprocess.SubprocessError:
        return repo_root
    common = Path(out)
    return common.parent if common.name == ".git" else repo_root


def compose_command(docker: str, compose_file: Path, project_dir: Path) -> list[str]:
    """Return the compose prefix for the shared test stack.

    Args:
        docker: The docker binary.
        compose_file: The test compose file.
        project_dir: The directory against which compose resolves relative paths.

    Returns:
        The argument list up to, and not including, the compose sub-command.
    """
    return [
        docker,
        "compose",
        "-p",
        PROJECT,
        "-f",
        str(compose_file),
        "--project-directory",
        str(project_dir),
    ]


def touch_stamp(stamp: Path, hold_minutes: int = 0) -> None:
    """Record that the stack is in use now, or hold it for ``hold_minutes`` more.

    The time only moves forward. A later run with no hold does not cut short the hold of a user
    who started the stack by hand.

    Args:
        stamp: The stamp file. Its modification time is the time of the last use.
        hold_minutes: Push the time into the future, so the idle clock starts later.
    """
    try:
        when = time.time() + hold_minutes * 60
        try:
            when = max(when, stamp.stat().st_mtime)
        except OSError:
            pass  # no stamp yet
        stamp.touch()
        os.utime(stamp, (when, when))
    except OSError:
        pass  # a stamp that cannot be written only means an earlier stop; never fail a run


def ports_answer(ports: Sequence[int] = PORTS) -> bool:
    """Return True when every port of the test stack accepts a connection."""
    for port in ports:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except OSError:
            return False
    return True


def ensure_up(
    *,
    docker: str = "docker",
    compose_file: Path = REPO_ROOT / "docker-compose.test.yml",
    project_dir: Path | None = None,
    stamp: Path = DEFAULT_STAMP,
    probe: Callable[[], bool] = ports_answer,
    hold_minutes: int = 0,
) -> bool:
    """Start the test stack when it is not up, and record the use.

    `--no-recreate` keeps a running container as it is. A container that another worker uses is
    never recreated by this call.

    Args:
        docker: The docker binary.
        compose_file: The test compose file.
        project_dir: The directory for relative paths. Defaults to the main checkout.
        stamp: The stamp file of the last use.
        probe: Returns True when the three ports answer.
        hold_minutes: Keep the stack at least this long after the last use.

    Returns:
        True when the stack is up, False when the start failed. It never raises.
    """
    touch_stamp(stamp, hold_minutes)
    if probe():
        return True
    command = [
        *compose_command(docker, compose_file, project_dir or main_checkout(REPO_ROOT)),
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        str(START_TIMEOUT_SECONDS),
        "--no-recreate",
        *SERVICES,
    ]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=START_TIMEOUT_SECONDS + 60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"test stack: start failed ({type(exc).__name__})", file=sys.stderr)
        return False
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        print("test stack: start failed: " + " | ".join(tail), file=sys.stderr)
        return False
    touch_stamp(stamp, hold_minutes)
    return True


def idle_stop(
    *,
    docker: str = "docker",
    compose_file: Path = REPO_ROOT / "docker-compose.test.yml",
    project_dir: Path | None = None,
    lock: Path = DEFAULT_LOCK,
    stamp: Path = DEFAULT_STAMP,
    idle_minutes: int = DEFAULT_IDLE_MINUTES,
    now: Callable[[], float] = time.time,
) -> str:
    """Stop the test stack when no test used it for ``idle_minutes``.

    The lock is taken without waiting. When a run holds it, nothing happens. The stop keeps the
    lock until it ends, so a run that starts meanwhile waits for the stop and then starts the
    stack again.

    Args:
        docker: The docker binary.
        compose_file: The test compose file.
        project_dir: The directory for relative paths. Defaults to the main checkout.
        lock: The pytest lock file of this host.
        stamp: The stamp file of the last use.
        idle_minutes: The idle time before a stop.
        now: The clock, for tests.

    Returns:
        One of `lock-held`, `no-stamp`, `fresh`, `stopped`, `stop-failed`.
    """
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o664)
    except OSError:
        return "lock-held"  # a lock that cannot be opened is not proof that no test runs
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "lock-held"
        try:
            last_use = stamp.stat().st_mtime
        except OSError:
            touch_stamp(stamp)  # first look: start the clock, stop nothing
            return "no-stamp"
        if now() - last_use < idle_minutes * 60:
            return "fresh"
        command = [
            *compose_command(docker, compose_file, project_dir or main_checkout(REPO_ROOT)),
            "stop",
            "-t",
            str(STOP_GRACE_SECONDS),
            *SERVICES,
        ]
        try:
            done = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=STOP_GRACE_SECONDS + 120,
            )
        except OSError:
            return "stop-failed"
        except subprocess.SubprocessError:
            return "stop-failed"
        return "stopped" if done.returncode == 0 else "stop-failed"
    finally:
        os.close(fd)  # closing the descriptor releases the flock


_DATABASE_SKIP = re.compile(r"postgres|neo4j|elasticsearch|test-infra-up|:5433|:7688|:9201", re.I)


def is_database_skip(reason: str) -> bool:
    """Return True when a skip reason says that a test database is not reachable.

    A test that skips for this reason and carries no `integration` mark would run, with the stack up,
    in a run that never starts the stack. The root conftest lists such tests at the end of a run.

    Args:
        reason: The text of a skip.

    Returns:
        True when the reason names a test database.
    """
    return bool(_DATABASE_SKIP.search(reason))


def session_needs_stack(
    items: Sequence[_Item],
    *,
    collect_only: bool,
    is_xdist_worker: bool,
    environ: Mapping[str, str],
) -> bool:
    """Decide whether a pytest session must start the test stack.

    Only a session that selected an integration test starts it. CI starts its own databases, so
    it never does. A collect-only run and an xdist worker never do.

    Args:
        items: The collected items after `-m` deselection.
        collect_only: True for `--collect-only`.
        is_xdist_worker: True inside an xdist worker (the controller decides).
        environ: The process environment.

    Returns:
        True when the session must call `ensure_up`.
    """
    if collect_only or is_xdist_worker:
        return False
    if environ.get("CI") or environ.get("SESHAT_TEST_STACK_AUTOSTART") == "0":
        return False
    return any(item.get_closest_marker("integration") for item in items)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("ensure", "idle-stop"))
    parser.add_argument("--docker", default="docker")
    parser.add_argument("--compose-file", type=Path, default=REPO_ROOT / "docker-compose.test.yml")
    parser.add_argument("--project-dir", type=Path, default=None)
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--stamp", type=Path, default=DEFAULT_STAMP)
    parser.add_argument("--idle-minutes", type=int, default=DEFAULT_IDLE_MINUTES)
    parser.add_argument(
        "--hold-minutes",
        type=int,
        default=0,
        help="ensure: keep the stack up this long after the last use (a look at the data)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line.

    Args:
        argv: The arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        The exit code. A stop that was skipped is a success.
    """
    args = _parser().parse_args(argv)
    if args.command == "ensure":
        ok = ensure_up(
            docker=args.docker,
            compose_file=args.compose_file,
            project_dir=args.project_dir,
            stamp=args.stamp,
            hold_minutes=args.hold_minutes,
        )
        print("test stack: up" if ok else "test stack: not started")
        return 0 if ok else 1
    result = idle_stop(
        docker=args.docker,
        compose_file=args.compose_file,
        project_dir=args.project_dir,
        lock=args.lock,
        stamp=args.stamp,
        idle_minutes=args.idle_minutes,
    )
    messages = {
        "lock-held": "test stack: the pytest lock is held, no stop",
        "no-stamp": "test stack: no stamp, the idle clock starts now",
        "fresh": "test stack: used lately, no stop",
        "stopped": f"test stack: idle, stopped {' '.join(SERVICES)}",
        "stop-failed": "test stack: the stop failed",
    }
    print(messages[result])
    return 1 if result == "stop-failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
