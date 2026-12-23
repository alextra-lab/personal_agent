"""What the gateway knows about the local model server's prompt cache (FRE-1815).

The prefix warm-up (``orchestrator.prefix_warmup``) sends one prefill-only request so that the
model server holds the stable start of the primary's prompt before the owner's first question.
This module keeps the small amount of state that the warm-up needs to stay out of the way:

* when a real primary call, or a warm-up, last used the prompt start of a deployment and a catalog
  mode (the effort level sits early in the prompt, so each mode has its own prompt start);
* which sessions made a primary call lately, to estimate how many of the server's slots are held;
* when each session and mode were last warmed;
* the warm-ups that run now, so that a real user-facing call can cancel them.

The state lives in this process only. It is an estimate of the server's cache, not a reading of it.
A restart of the gateway clears it, and a warm-up is then allowed again.
"""

from __future__ import annotations

import asyncio
import time

_Key = tuple[str, str]


class PrefixWarmState:
    """Process-wide record of recent use of the local prompt start."""

    def __init__(self) -> None:
        """Start with an empty record."""
        self._prefix_used: dict[_Key, float] = {}
        self._session_calls: dict[str, dict[str, float]] = {}
        self._warmed: dict[tuple[str, str, str], float] = {}
        self._running: dict[str, dict[asyncio.Task[object], _Key]] = {}
        self._expected_start: dict[_Key, str] = {}

    def note_real_primary_call(
        self, deployment_key: str, mode: str | None, session_id: str | None
    ) -> None:
        """Record a real primary call: it uses this prompt start and this session's slot.

        Args:
            deployment_key: The deployment that serves the call.
            mode: The catalog mode of the call.
            session_id: The session of the call, if any.
        """
        now = time.monotonic()
        self._prefix_used[(deployment_key, mode or "")] = now
        if session_id:
            self._session_calls.setdefault(deployment_key, {})[session_id] = now

    def expect_start(self, deployment_key: str, mode: str | None, start_hash: str) -> None:
        """Remember the start that the owner's turns should send at this level (FRE-1955).

        The check at gateway start computes it from the same builders as a turn. A real call
        whose own hash equals it confirms the start (see ``prefix_start_record``).

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            start_hash: The ``wire_start_hash`` that the check computed.
        """
        self._expected_start[(deployment_key, mode or "")] = start_hash

    def expected_start(self, deployment_key: str, mode: str | None) -> str | None:
        """Return the hash set by :meth:`expect_start`, or ``None``.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.

        Returns:
            The expected ``wire_start_hash``, or ``None`` when the check did not run.
        """
        return self._expected_start.get((deployment_key, mode or ""))

    def cancel_warmups(self, deployment_key: str) -> int:
        """Cancel the warm-ups that run against a deployment.

        A real user-facing call calls this before it takes its slot, so a warm-up never delays it.

        Args:
            deployment_key: The deployment that a real call is about to use.

        Returns:
            The number of tasks that were cancelled.
        """
        tasks = self._running.get(deployment_key)
        if not tasks:
            return 0
        cancelled = 0
        for task, key in list(tasks.items()):
            if not task.done():
                task.cancel()
                cancelled += 1
                # The prompt start was not read in full: it is not warm.
                self._prefix_used.pop(key, None)
        return cancelled

    def forget_prefix(self, deployment_key: str, mode: str | None) -> None:
        """Mark a prompt start as not warm, after a warm-up that failed.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
        """
        self._prefix_used.pop((deployment_key, mode or ""), None)

    def forget_warmed(self, deployment_key: str, mode: str | None, session_id: str) -> None:
        """Clear the rate-limit mark of a warm-up that read nothing (FRE-1955).

        The warm-up at gateway start makes one later try after a failure. The mark of the failed
        try would refuse it for the whole window.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            session_id: The session that was warmed.
        """
        self._warmed.pop((deployment_key, mode or "", session_id), None)

    def prefix_recently_used(self, deployment_key: str, mode: str | None, window_s: float) -> bool:
        """Say whether a call or a warm-up used this prompt start within the window.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            window_s: The window in seconds.

        Returns:
            True when the server most likely still holds this prompt start.
        """
        used = self._prefix_used.get((deployment_key, mode or ""))
        return used is not None and time.monotonic() - used < window_s

    def slots_held(self, deployment_key: str, window_s: float, *, excluding: str | None) -> int:
        """Count the other sessions that made a primary call within the window.

        Each such session probably holds a slot of the server. The count is an estimate.

        Args:
            deployment_key: The deployment.
            window_s: The window in seconds.
            excluding: A session to leave out: the one that is being warmed.

        Returns:
            The number of sessions.
        """
        now = time.monotonic()
        calls = self._session_calls.get(deployment_key, {})
        return sum(1 for sid, at in calls.items() if sid != excluding and now - at < window_s)

    def warmed_recently(
        self, deployment_key: str, mode: str | None, session_id: str, window_s: float
    ) -> bool:
        """Say whether this session and mode got a warm-up within the window.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            session_id: The session.
            window_s: The window in seconds.

        Returns:
            True when a warm-up was started for this session and mode in the window.
        """
        at = self._warmed.get((deployment_key, mode or "", session_id))
        return at is not None and time.monotonic() - at < window_s

    def start_warmup(
        self,
        deployment_key: str,
        mode: str | None,
        session_id: str,
        task: asyncio.Task[object],
    ) -> None:
        """Record a warm-up that starts now, for the rate limit and for cancellation.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            session_id: The session that is warmed.
            task: The task that sends the request.
        """
        now = time.monotonic()
        self._warmed[(deployment_key, mode or "", session_id)] = now
        self._prefix_used[(deployment_key, mode or "")] = now
        running = self._running.setdefault(deployment_key, {})
        running[task] = (deployment_key, mode or "")
        task.add_done_callback(lambda done: running.pop(done, None))


_state: PrefixWarmState | None = None


def get_prefix_warm_state() -> PrefixWarmState:
    """Return the process-wide state.

    Returns:
        The one :class:`PrefixWarmState` of this process.
    """
    global _state
    if _state is None:
        _state = PrefixWarmState()
    return _state


def reset_prefix_warm_state() -> None:
    """Drop the state. For tests."""
    global _state
    _state = None
