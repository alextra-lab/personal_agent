"""Hermes shell hook: one usage row for each model call (FRE-1854).

Hermes starts this script on the events `post_api_request` and `post_auxiliary_call`, and writes the
event as JSON to its stdin. The script appends one line to `/opt/data/logs/usage/usage.jsonl`. The
shipper `filebeat-hermes` reads that folder (it is the `logs` subpath of the data volume).

Rules that this script keeps (design: docs/superpowers/specs/2026-12-14-hermes-telemetry-design.md, D4):
  - Allow-list projection. The row is built from named fields. The script never reads `response`,
    `assistant_message`, `base_url`, `tool_input` or `cwd`: the reply text and the deployment address
    cannot reach the row. A field that is new in a later Hermes version is not copied.
  - Session and turn ids are kept as they are (the owner's rule: ids stay, secrets and contact
    identifiers go).
  - No cost field (the owner decided: not shipped).
  - It must never fail loud. Hermes writes the first 400 characters of a hook's stderr into its own
    agent.log. So any error ends with exit code 0, no stdout and no stderr. File descriptor 2 goes to
    /dev/null before anything else runs.
  - It must never block long. Standard library only. Run it as `python -I -S`. The hook timeout in
    config.yaml is 2 seconds.
  - One `write()` of one line (under 4 KB) on a descriptor opened with `O_APPEND`: lines of two
    processes do not mix.
  - Rotation at 5 MB, under `flock` on `usage/.lock` with `LOCK_NB`. If another process holds the lock,
    this one skips the rotation and appends. The files are `usage.jsonl.1` to `usage.jsonl.3`.
  - The file mode is 0644 and the directory 0755 (hermes-config makes it), because the shipper runs
    without the capability to read a file of another user.

Test and local runs may pass the folder as the one argument. Hermes passes none.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

LOG_DIR = "/opt/data/logs/usage"
FILE_NAME = "usage.jsonl"
LOCK_NAME = ".lock"
ROTATE_BYTES = 5 * 1024 * 1024
KEEP = 3
MAX_TEXT = 256
MAX_LINE = 4000

_TEXT_FIELDS = ("platform", "model", "provider", "finish_reason", "aux_task")
_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def _text(value: object) -> str | None:
    """A short string, or None for a missing or empty value."""
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text[:MAX_TEXT] if text else None


def _count(value: object) -> int | None:
    """A non-negative integer, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(value))


def _seconds(value: object) -> float | None:
    """A non-negative float of seconds, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(max(0.0, float(value)), 3)


def project(payload: object, now: float | None = None) -> dict[str, Any]:
    """Build the row from the allow-listed fields of one hook payload.

    Args:
        payload: The decoded stdin JSON of the hook event.
        now: The clock in seconds, for a payload with no `started_at`.

    Returns:
        The row, with `ts_ms` first. An empty dict if the payload is not an object.
    """
    if not isinstance(payload, dict):
        return {}
    extra = payload.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    usage = extra.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    started = extra.get("started_at")
    seconds = float(started) if isinstance(started, (int, float)) and started > 0 else now
    row: dict[str, Any] = {"ts_ms": int((time.time() if seconds is None else seconds) * 1000)}
    session = _text(payload.get("session_id") or extra.get("session_id"))
    if session:
        row["session"] = session
    turn = _text(extra.get("turn_id"))
    if turn:
        row["turn"] = turn
    for name in _TEXT_FIELDS:
        value = _text(extra.get(name))
        if value:
            row[name] = value
    duration = _seconds(extra.get("api_duration"))
    if duration is not None:
        row["api_duration"] = duration
    for name in _COUNTERS:
        counted = _count(usage.get(name))
        if counted is not None:
            row[name] = counted
    calls = _count(extra.get("api_call_count"))
    if calls is not None:
        row["api_call_count"] = calls
    return row


def _rotate(directory: str) -> None:
    """Rename the files one step if the file is over the limit. Skip if the lock is busy."""
    import fcntl

    path = os.path.join(directory, FILE_NAME)
    try:
        if os.stat(path).st_size <= ROTATE_BYTES:
            return
    except OSError:
        return
    lock = os.open(os.path.join(directory, LOCK_NAME), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another process rotates: append and go on
        if os.stat(path).st_size <= ROTATE_BYTES:
            return  # the other process rotated first
        for index in range(KEEP - 1, 0, -1):
            source = f"{path}.{index}"
            if os.path.exists(source):
                os.replace(source, f"{path}.{index + 1}")
        os.replace(path, f"{path}.1")
    finally:
        os.close(lock)


def append(row: dict[str, Any], directory: str = LOG_DIR) -> None:
    """Append one row as one line. Rotates first when the file is over the limit."""
    line = json.dumps(row, separators=(",", ":"), ensure_ascii=True) + "\n"
    data = line.encode("ascii")
    if len(data) > MAX_LINE:
        return
    _rotate(directory)
    fd = os.open(os.path.join(directory, FILE_NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def main(argv: list[str]) -> None:
    """Read the payload from stdin and append the row. Never raises."""
    os.umask(0o022)
    payload = json.loads(sys.stdin.read())
    row = project(payload)
    if len(row) > 1:  # more than the timestamp alone
        append(row, argv[1] if len(argv) > 1 else LOG_DIR)


if __name__ == "__main__":
    try:
        # Hermes copies 400 characters of stderr into its own log. Nothing may reach it.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
        main(sys.argv)
    except BaseException:  # noqa: BLE001 - the hook must exit 0 and stay silent on every error
        pass
    os._exit(0)
