"""Owner alert when a background model role fails three times in a row (FRE-1292).

Nobody sees a failure of a background role: no chat turn shows it, and the health endpoint stays
green. In August 2026 a spent account limit failed Captain's Log and the session summaries for two
days with no message.

**Where it counts.** ``LiteLLMClient.respond`` carries :func:`counts_role_outcome`. That is the one
place where a call ends for its caller, on the local path and on the cloud path. Retries inside a
call, the local path's error mapping and every ``raise`` below are one outcome here. The count is
by the ``role`` argument of the call, which is the name in ``config/model_roles.yaml``.

**Rules.**

- A call that returns is a success. It sets the role's counter to zero and re-arms the alert.
- A call that raises an ``Exception`` is a failure, an own timeout included.
- A canceled call, a call that the own cost gate refused, and a call that waited too long for an
  inference slot are not failures. The request never ran, or the caller stopped it. The counter does
  not change.
- At :data:`FAILURE_THRESHOLD` failures in a row the owner gets one message through
  :func:`~personal_agent.service.owner_ntfy.push_to_owner`. Later failures stay silent until a call
  succeeds. A message that ntfy did not accept re-arms the alert, so the next failure tries again.
- The counters live in this process's memory. A restart sets them to zero. A job that makes no call
  gives no alarm.
- The message holds the role, the model, the class names of the error chain and the HTTP status. It
  never holds the text of an error, because a vendor error can repeat a part of the request.
- Nothing here raises into the caller of the model. The send runs as a background task.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, TypeVar, cast

from personal_agent.service.owner_ntfy import push_to_owner
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

#: Failures in a row of one role that send the message.
FAILURE_THRESHOLD = 3

#: Background roles, by their name in ``config/model_roles.yaml`` (and ``ModelRole.value``). The
#: owner sees a failure of ``primary``, ``sub_agent``, ``artifact_builder`` and ``vision`` in the
#: chat, so they are not here.
WATCHED_ROLES: frozenset[str] = frozenset(
    {
        "entity_extraction",
        "captains_log",
        "session_summary",
        "insights",
        "compressor",
        "span_extraction",
        "entailment",
    }
)

_CHAIN_LIMIT = 8

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


@dataclass
class _RoleState:
    """Counter of one role.

    Attributes:
        failures: Failed calls in a row.
        alerted: The message was sent (or is being sent) and no call has succeeded since.
    """

    failures: int = 0
    alerted: bool = False


_states: dict[str, _RoleState] = {}
_lock = threading.Lock()
_pending: set[asyncio.Task[None]] = set()


def _spawn(coro: Coroutine[object, object, None]) -> None:
    """Run ``coro`` in the background and hold a reference until it ends."""
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def describe_failure(exc: BaseException) -> tuple[str, int | None]:
    """Name the error class chain and the HTTP status of ``exc``.

    Args:
        exc: The error that ended the call.

    Returns:
        The class names from the outer error to its causes, joined by `` > ``, and the first
        HTTP status found on the chain (``None`` when there is none). It never holds an error
        text.
    """
    names: list[str] = []
    status: int | None = None
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(names) < _CHAIN_LIMIT:
        seen.add(id(current))
        names.append(type(current).__name__)
        if status is None:
            for holder in (current, getattr(current, "response", None)):
                value = getattr(holder, "status_code", None)
                if isinstance(value, int) and not isinstance(value, bool):
                    status = value
                    break
        current = current.__cause__ or current.__context__
    return " > ".join(names), status


def failure_message(role: str, model: str, exc: BaseException, failures: int) -> str:
    """Build the alert text.

    Args:
        role: The role name.
        model: The model that the client calls.
        exc: The error of the call that crossed the threshold.
        failures: Failed calls in a row.

    Returns:
        The role, the model, the error class chain, the HTTP status and what the owner can do.
    """
    classes, status = describe_failure(exc)
    error = classes if status is None else f"{classes}, HTTP {status}"
    return (
        f"Seshat role {role} failed {failures} calls in a row.\n"
        f"Model: {model}\n"
        f"Error: {error}\n"
        "Check the provider credit, the limits and the API key, or the local model server. "
        "No new alert for this role until a call succeeds."
    )


async def _send(role: str, message: str) -> None:
    """Send the alert; re-arm the role when ntfy did not accept it."""
    sent = False
    try:
        sent = await push_to_owner(message, trace_id=f"role-failure-{role}")
    except Exception:  # noqa: BLE001 - an alert failure never reaches the model caller
        log.warning("role_failure_alert_send_error", role=role)
    log.info("role_failure_alert", role=role, sent=sent)
    if not sent:
        with _lock:
            state = _states.get(role)
            if state is not None:
                state.alerted = False


def note_success(role: str) -> None:
    """Record a call that returned: the failure count goes to zero and the alert re-arms.

    Args:
        role: The role name.
    """
    if role not in WATCHED_ROLES:
        return
    with _lock:
        state = _states.get(role)
        if state is not None:
            state.failures = 0
            state.alerted = False


def note_failure(role: str, model: str, exc: BaseException) -> None:
    """Record a failed call; send one message when the role reaches the threshold.

    Args:
        role: The role name. A role outside :data:`WATCHED_ROLES` is ignored.
        model: The model that the client calls.
        exc: The error that ended the call.
    """
    if role not in WATCHED_ROLES:
        return
    with _lock:
        state = _states.setdefault(role, _RoleState())
        state.failures += 1
        failures = state.failures
        if failures < FAILURE_THRESHOLD or state.alerted:
            return
        state.alerted = True
    _spawn(_send(role, failure_message(role, model, exc, failures)))


def _is_failure(exc: Exception) -> bool:
    """Return whether ``exc`` is a model failure for the counter.

    A refusal by the own cost gate and an inference slot timeout mean that the request never ran.
    """
    from personal_agent.cost_gate import BudgetDenied  # noqa: PLC0415 - lazy to avoid a cycle
    from personal_agent.llm_client.concurrency import InferenceSlotTimeout  # noqa: PLC0415

    return not isinstance(exc, (BudgetDenied, InferenceSlotTimeout))


def counts_role_outcome(fn: F) -> F:
    """Decorate ``LiteLLMClient.respond``: count its outcome for the role-failure alert.

    The wrapper adds nothing to the call. The alert code is guarded, so it never raises into the
    caller, and the original error or result passes through unchanged.

    Args:
        fn: The ``respond`` method. Its second argument is the ``ModelRole``.

    Returns:
        The wrapped method, with the same signature.
    """

    @functools.wraps(fn)
    async def wrapper(self: Any, role: Any, *args: Any, **kwargs: Any) -> Any:
        name = getattr(role, "value", None)
        try:
            result = await fn(self, role, *args, **kwargs)
        except Exception as exc:
            try:
                if isinstance(name, str) and _is_failure(exc):
                    note_failure(name, str(getattr(self, "_litellm_model", "")), exc)
            except Exception:  # noqa: BLE001 - AC-6: never reaches the caller
                log.warning("role_failure_alert_error", role=name)
            raise
        try:
            if isinstance(name, str):
                note_success(name)
        except Exception:  # noqa: BLE001 - AC-6: never reaches the caller
            log.warning("role_failure_alert_error", role=name)
        return result

    return cast(F, wrapper)


async def wait_for_pending_alerts() -> None:
    """Wait until every background alert task has finished (for tests)."""
    while _pending:
        await asyncio.gather(*_pending, return_exceptions=True)


def reset_alert_state() -> None:
    """Forget every counter (for tests)."""
    with _lock:
        _states.clear()
