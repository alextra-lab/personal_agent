"""FRE-1922: how the run treats the owner's Mac, which serves the owner too.

Three rules, from master's brief:

1. One call at a time.
2. Before each batch, read the last five minutes of the gateway log. A ``task_started`` line
   without ``probe_turn=True`` is an owner turn. While one is there, wait. After ``max_wait_s``
   in total, stop (:class:`OwnerBusy`).
3. A call that takes over 60 s stops the whole run (:class:`CallTooSlow`). It is not retried and
   not skipped.

Nothing here writes to a store. The log is read with ``docker logs``.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

import httpx

GATEWAY_CONTAINER = "cloud-sim-seshat-gateway"
CALL_LIMIT_S = 60.0
POLL_S = 30.0
MAX_WAIT_S = 3 * 3600.0
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class OwnerBusy(RuntimeError):
    """An owner turn kept running for the whole waiting budget."""


class CallTooSlow(RuntimeError):
    """One call took longer than the limit. The run stops."""


def owner_turn_lines(log_text: str) -> list[str]:
    """Return the ``task_started`` lines that are not probe turns.

    Args:
        log_text: Gateway log text, colour codes allowed.

    Returns:
        The lines (colour codes removed) that start a task without ``probe_turn=True``.
    """
    lines = (_ANSI.sub("", line) for line in log_text.splitlines())
    return [line for line in lines if "task_started" in line and "probe_turn=True" not in line]


def read_gateway_log(container: str = GATEWAY_CONTAINER, since: str = "5m") -> str:
    """Read the recent gateway log (read-only)."""
    done = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        ["/usr/bin/docker", "logs", "--since", since, container],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return done.stdout + done.stderr


def wait_until_quiet(
    read_log: Callable[[], str],
    *,
    sleep: Callable[[float], None] = time.sleep,
    poll_s: float = POLL_S,
    max_wait_s: float = MAX_WAIT_S,
) -> float:
    """Block while an owner turn is in the log window.

    Args:
        read_log: Returns the log of the last five minutes.
        sleep: The sleep function (a fake in tests).
        poll_s: Seconds between two reads.
        max_wait_s: Total seconds to wait before giving up.

    Returns:
        The seconds waited (0 when the log was quiet at once).

    Raises:
        OwnerBusy: An owner turn was still in the window after ``max_wait_s``.
    """
    waited = 0.0
    while owner_turn_lines(read_log()):
        if waited >= max_wait_s:
            raise OwnerBusy(f"an owner turn was still in the gateway log after {waited:.0f} s")
        sleep(poll_s)
        waited += poll_s
    return waited


@dataclass(frozen=True)
class Reply:
    """What one call returned.

    Attributes:
        text: The message content.
        finish_reason: The finish reason, or None.
        fingerprint: ``system_fingerprint`` of the server, or None.
        secs: Wall seconds of the call.
        prompt_tokens: Prompt tokens, or None.
        completion_tokens: Completion tokens, or None.
    """

    text: str
    finish_reason: str | None
    fingerprint: str | None
    secs: float
    prompt_tokens: int | None
    completion_tokens: int | None


class Transport(Protocol):
    """Sends one request body and returns the reply."""

    def send(self, body: Mapping[str, object]) -> Reply:
        """Send one request.

        Args:
            body: The JSON body.

        Returns:
            The reply.

        Raises:
            CallTooSlow: The call took longer than the limit.
        """
        ...


class HttpTransport:
    """Sends to the local model server, one blocking call at a time."""

    def __init__(self, url: str, *, limit_s: float = CALL_LIMIT_S) -> None:
        """Build the transport.

        Args:
            url: The chat-completions URL.
            limit_s: The call limit in seconds.
        """
        self._url = url
        self._limit = limit_s
        self._client = httpx.Client(timeout=httpx.Timeout(limit_s, connect=10.0))

    def send(self, body: Mapping[str, object]) -> Reply:
        """Send one request. A timeout, or a call over the limit, raises ``CallTooSlow``."""
        started = time.monotonic()
        try:
            response = self._client.post(self._url, json=body)
        except httpx.TimeoutException as exc:
            raise CallTooSlow(f"a call did not answer within {self._limit:.0f} s") from exc
        secs = time.monotonic() - started
        response.raise_for_status()
        data = response.json()
        if secs > self._limit:
            raise CallTooSlow(f"a call took {secs:.1f} s (limit {self._limit:.0f} s)")
        choice = data["choices"][0]
        usage = data.get("usage") or {}
        return Reply(
            text=(choice.get("message") or {}).get("content") or "",
            finish_reason=choice.get("finish_reason"),
            fingerprint=data.get("system_fingerprint"),
            secs=round(secs, 2),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )
