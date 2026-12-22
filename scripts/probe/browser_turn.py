"""Open the real PWA as the probe user in a headless browser and send one turn (FRE-1919).

Run it as ``make probe-browser MSG="..."``. The Python side does what must not fail: it reads the
credentials, takes the lock, checks the gateway log for an owner turn, starts the browser as a
child process, scans every file the run wrote for the secrets, and prints the result. The
browser side is ``scripts/probe/browser/run.mjs`` (Playwright, the version that
``seshat-pwa/package-lock.json`` pins).

The credentials go to the child on its standard input, as JSON. They are never in argv, in the
environment, in a log line, in a trace, in a HAR file, in a video or in a screenshot. The run writes
none of the first four. After the run, this module scans the output folder for the secrets and
their URL-encoded and base64 forms. A hit deletes the file and fails the run.

Rules of the run (``docs/guides/PROBE_TURNS.md``):

* The probe user only. The two ``CF-Access-*`` headers go to the origins of the PWA and of the
  gateway, and nowhere else (``scripts/probe/browser/policy.mjs``).
* One browser at a time: an exclusive lock on :data:`LOCK_PATH`.
* No run while a turn of the owner runs or ran in the last minutes. The check reads the gateway log
  (``task_started`` of a ``CHAT`` task without ``probe_turn=True``). It fails closed: when it
  cannot read the log, the run does not start.

Exit codes: 0 the turn finished and the page shows an answer; 1 the run failed, or a secret was
found in an output file; 2 bad arguments,
bad credentials, a missing browser, a busy lock or an owner turn.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlsplit

from scripts.probe.credentials import (
    DEFAULT_CREDENTIALS_PATH,
    ProbeConfigError,
    ProbeCredentials,
    Redactor,
    load_credentials,
)

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
RUNNER: Final = REPO_ROOT / "scripts" / "probe" / "browser" / "run.mjs"
PLAYWRIGHT_DIR: Final = REPO_ROOT / "seshat-pwa" / "node_modules" / "playwright"
LOCK_PATH: Final = Path("/tmp/seshat-browser-probe.lock")
DEFAULT_TURN_TIMEOUT_S: Final = 240
DEFAULT_VIEWPORT: Final = "390x844"
#: How long ago an owner turn may have started. A newer one means the owner uses Seshat now.
DEFAULT_OWNER_QUIET_S: Final = 300
#: How far back the log check reads, to find a turn that is still in flight.
_LOG_LOOKBACK_S: Final = 1800

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LOG_LINE = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\dT[\d:.]+Z) \[\w+\s*\] (?P<event>\S+)")
_KV = re.compile(r"(?P<key>[A-Za-z_]+)=(?P<value>\S+)")
_VIEWPORT = re.compile(r"^(\d{3,4})x(\d{3,4})$")


class BrowserProbeError(Exception):
    """The run cannot start or has failed. The message holds no secret."""


@dataclass(frozen=True)
class OwnerActivity:
    """What the gateway log says about turns of the owner.

    Attributes:
        busy: ``True`` when the run must not start.
        reason: Why, in one sentence. Empty when not busy.
    """

    busy: bool
    reason: str


def check_owner_activity(log_text: str, *, now: datetime, quiet_s: int) -> OwnerActivity:
    """Decide from gateway log text whether an owner turn runs, or ran lately.

    A ``task_started`` line with ``channel=CHAT`` and without ``probe_turn=True`` is a turn of the
    owner. It counts when it has no ``task_completed`` or ``task_failed`` line (in flight), or when
    it started less than ``quiet_s`` seconds ago. Any task in flight, probe or not, also blocks the
    run: one more turn would load the model server.

    Args:
        log_text: The text of ``docker logs`` for the gateway container.
        now: The current time, in UTC.
        quiet_s: How many seconds an owner turn blocks the run after it started.

    Returns:
        An :class:`OwnerActivity`.
    """
    started: dict[str, tuple[datetime, bool]] = {}
    ended: set[str] = set()
    for raw in log_text.splitlines():
        line = _ANSI.sub("", raw)
        head = _LOG_LINE.match(line)
        if head is None:
            continue
        event = head["event"]
        if event not in {"task_started", "task_completed", "task_failed"}:
            continue
        fields = {m["key"]: m["value"] for m in _KV.finditer(line)}
        trace = fields.get("trace_id", "")
        if not trace:
            continue
        if event == "task_started":
            if fields.get("channel") != "CHAT":
                continue
            when = datetime.fromisoformat(head["ts"]).replace(tzinfo=UTC)
            started[trace] = (when, fields.get("probe_turn") == "True")
        else:
            ended.add(trace)
    for trace, (when, is_probe) in started.items():
        in_flight = trace not in ended
        if in_flight:
            who = "probe" if is_probe else "owner"
            return OwnerActivity(True, f"a {who} turn is in flight (trace {trace})")
        if not is_probe and now - when < timedelta(seconds=quiet_s):
            return OwnerActivity(
                True, f"an owner turn started less than {quiet_s} s ago (trace {trace})"
            )
    return OwnerActivity(False, "")


def _gateway_container() -> str:
    """Return the name of the gateway container.

    ``PROBE_GATEWAY_CONTAINER`` names it. Without it, the one container whose name ends with
    ``seshat-gateway`` is used.

    Raises:
        BrowserProbeError: Docker is not readable, or the name is not unique.
    """
    named = os.environ.get("PROBE_GATEWAY_CONTAINER", "").strip()
    if named:
        return named
    try:
        done = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BrowserProbeError(
            f"cannot list containers ({type(exc).__name__}); the owner-turn check needs the "
            "gateway log. The run does not start."
        ) from exc
    names = [n for n in done.stdout.split() if n.endswith("seshat-gateway")]
    if len(names) != 1:
        raise BrowserProbeError(
            f"found {len(names)} gateway containers; set PROBE_GATEWAY_CONTAINER to one name"
        )
    return names[0]


def read_gateway_log(container: str) -> str:
    """Read the recent log of the gateway container.

    Args:
        container: The container name.

    Returns:
        The log text (stdout and stderr).

    Raises:
        BrowserProbeError: The log cannot be read.
    """
    try:
        done = subprocess.run(
            ["docker", "logs", "--since", f"{_LOG_LOOKBACK_S}s", container],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BrowserProbeError(
            f"cannot read the gateway log ({type(exc).__name__}). The run does not start."
        ) from exc
    return done.stdout + done.stderr


def secret_forms(secrets: Sequence[str]) -> tuple[bytes, ...]:
    """Return every byte form of the secrets that a file scan looks for.

    Args:
        secrets: The secret values.

    Returns:
        Each value as it is, URL-encoded and base64-encoded (UTF-8 bytes).
    """
    forms: set[bytes] = set()
    for secret in secrets:
        if not secret:
            continue
        forms.add(secret.encode())
        forms.add(quote(secret, safe="").encode())
        forms.add(base64.b64encode(secret.encode()))
    return tuple(forms)


def scan_for_secrets(folder: Path, secrets: Sequence[str]) -> list[Path]:
    """Find files under ``folder`` that hold a secret in any form.

    Args:
        folder: The output folder of a run.
        secrets: The secret values.

    Returns:
        The paths that hold a secret. Empty means the folder is clean.
    """
    forms = secret_forms(secrets)
    hits: list[Path] = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if any(form in data for form in forms):
            hits.append(path)
    return hits


def mask_hostnames(text: str, creds: ProbeCredentials) -> str:
    """Replace the hostnames of the PWA and the gateway, in any scheme and bare.

    A report that master pastes into a ticket then holds no hostname.

    Args:
        text: The text to print.
        creds: The probe credentials, which hold the two origins.

    Returns:
        The text with ``<origin>`` for each origin and ``<host>`` for each bare host.
    """
    origins = sorted({creds.pwa_origin, creds.base_url}, key=len, reverse=True)
    for origin in origins:
        text = text.replace(origin, "<origin>")
    for host in sorted({urlsplit(o).netloc for o in origins}, key=len, reverse=True):
        text = text.replace(host, "<host>")
    return text


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe-browser", description="Send one turn through the real PWA as the probe user."
    )
    parser.add_argument("--message", required=True)
    parser.add_argument("--session", help="Continue this session (uuid). Default: a new one.")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TURN_TIMEOUT_S)
    parser.add_argument("--viewport", default=DEFAULT_VIEWPORT, help="WxH, default 390x844.")
    parser.add_argument("--out-dir", type=Path, help="Where screenshot.png goes. Default: new.")
    parser.add_argument("--owner-quiet", type=int, default=DEFAULT_OWNER_QUIET_S)
    parser.add_argument("--credentials", type=Path, default=DEFAULT_CREDENTIALS_PATH)
    return parser


def build_config(
    creds: ProbeCredentials, args: argparse.Namespace, out_dir: Path
) -> dict[str, Any]:
    """Build the JSON document that goes to the browser child on its standard input.

    Args:
        creds: The probe credentials.
        args: The parsed command line.
        out_dir: The folder for the screenshot.

    Returns:
        The config. It holds the secrets, so it must go to stdin only.

    Raises:
        BrowserProbeError: The viewport is malformed.
    """
    match = _VIEWPORT.match(args.viewport)
    if match is None:
        raise BrowserProbeError("--viewport must look like 390x844")
    if args.session:
        try:
            uuid.UUID(args.session)
        except ValueError as exc:  # the id goes into a URL path
            raise BrowserProbeError("--session must be a uuid") from exc
    origins = sorted({creds.pwa_origin, creds.base_url})
    return {
        "pwaUrl": creds.pwa_origin,
        "allowedOrigins": origins,
        "headers": creds.headers(),
        "secrets": list(creds.secret_values()),
        "message": args.message,
        "session": args.session,
        "timeoutMs": args.timeout * 1000,
        "viewport": {"width": int(match[1]), "height": int(match[2])},
        "outDir": str(out_dir),
    }


def _stop_group(child: subprocess.Popen[str], *, grace_s: int) -> None:
    """End the child and every process of its group. A browser must not outlive the run.

    Playwright starts Chromium in a group of its own, and closes it when the child gets SIGTERM.
    So the child gets SIGTERM and a grace time first, then the whole group gets SIGKILL.
    """
    if grace_s:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            child.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def _run_child(config: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    """Run the browser child, and kill its whole process group when it ends or hangs."""
    child = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        ["node", str(RUNNER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=REPO_ROOT,
        start_new_session=True,
        text=True,
    )
    try:
        stdout, stderr = child.communicate(json.dumps(config), timeout=timeout_s + 120)
    except subprocess.TimeoutExpired as exc:
        _stop_group(child, grace_s=5)
        raise BrowserProbeError("the browser child did not end in time; it was stopped") from exc
    finally:
        _stop_group(child, grace_s=0)
    last = stdout.strip().splitlines()[-1] if stdout.strip() else ""
    try:
        parsed: dict[str, Any] = json.loads(last)
    except json.JSONDecodeError as exc:
        tail = " | ".join(stderr.strip().splitlines()[-3:])
        raise BrowserProbeError(f"the browser child gave no result. stderr: {tail[:400]}") from exc
    return parsed


def format_result(result: dict[str, Any], *, total_s: float) -> str:
    """Format the run result as ``key: value`` lines. The answer is last.

    Args:
        result: The JSON document of the browser child, already redacted.
        total_s: Seconds the run took, browser start included.

    Returns:
        The text to print.
    """
    lines = [
        f"session_id: {result.get('session_id')}",
        f"trace_id: {result.get('trace_id')}",
        f"total_time_s: {total_s:.3f}",
        f"screenshot: {result.get('screenshot')}",
        f"websocket_opened: {result.get('ws_opened')}",
        f"cookies_after_load: {', '.join(result.get('cookie_names') or []) or 'none'}",
        f"access_cookie_host_only: {result.get('cookie_host_only')}",
        f"requests_with_access_headers: {result.get('requests_with_access_headers')}",
        f"header_leaks: {len(result.get('header_leaks') or [])}",
        f"other_origins_without_headers: {', '.join(result.get('other_origins') or []) or 'none'}",
    ]
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    for key in ("console_errors", "page_errors", "alerts"):
        items = result.get(key) or []
        lines.append(f"{key}: {len(items)}")
        lines.extend(f"  - {item}" for item in items)
    failed = result.get("failed_requests") or []
    lines.append(f"failed_requests: {len(failed)}")
    for item in failed:
        extra = f" {item['failure']}" if item.get("failure") else ""
        lines.append(f"  - {item['status']} {item['method']} {item['url']}{extra}")
    lines.append("answer:")
    lines.append(result.get("answer") or "")
    return "\n".join(lines)


def run(args: argparse.Namespace, creds: ProbeCredentials, redact: Redactor) -> int:
    """Run one browser turn. The lock and the owner check come first.

    Args:
        args: The parsed command line.
        creds: The probe credentials.
        redact: The redactor that holds the secrets.

    Returns:
        The exit code.

    Raises:
        BrowserProbeError: A precondition failed, or the child gave no result.
    """
    if not PLAYWRIGHT_DIR.is_dir():
        raise BrowserProbeError("the browser library is missing: run `npm ci` in seshat-pwa")
    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BrowserProbeError("another browser probe runs (lock held)") from exc
        activity = check_owner_activity(
            read_gateway_log(_gateway_container()),
            now=datetime.now(UTC),
            quiet_s=args.owner_quiet,
        )
        if activity.busy:
            raise BrowserProbeError(f"not starting: {activity.reason}")
        out_dir = args.out_dir or Path(tempfile.mkdtemp(prefix="seshat-probe-browser-"))
        out_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        result = _run_child(build_config(creds, args, out_dir), args.timeout)
        total_s = time.monotonic() - started
        leaked = scan_for_secrets(out_dir, creds.secret_values())
        if leaked:
            for path in leaked:
                path.unlink()
            print(
                f"probe-browser: a secret was in {len(leaked)} output file(s); they are deleted: "
                + ", ".join(p.name for p in leaked),
                file=sys.stderr,
            )
            return 1
        text = redact(format_result(result, total_s=total_s))
        text = mask_hostnames(text, creds)
        print(text)
        return 0 if result.get("ok") else 1
    finally:
        os.close(lock_fd)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments without the program name. ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 ok, 1 the run failed, 2 a precondition failed.
    """
    args = _build_parser().parse_args(argv)
    try:
        creds = load_credentials(args.credentials)
    except ProbeConfigError as exc:
        print(f"probe-browser: {exc}", file=sys.stderr)
        return 2
    redact = Redactor(creds.secret_values())
    try:
        return run(args, creds, redact)
    except BrowserProbeError as exc:
        print(f"probe-browser: {redact(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
