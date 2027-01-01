"""Records of the prefix cache for a driver that measures compactions (FRE-2040, stage 4a).

The server reuses a cached prefix in steps of 32 tokens (live logs of the Splash server). From
the first token that a compaction changed, a driver predicts how many tokens the next call finds
in the cache. Two events keep the result: :class:`Compaction` (the measure) and
:class:`Contaminated` (a call whose cache reading the driver must not trust).

Large texts (a list, a version, a block) go into the log by hash: ``EventLog.blob``, or
``Run.item`` for a payload that a second start must find again.
"""

from __future__ import annotations

from typing import Final

from scripts.lab.core.events import Compaction, Contaminated, EventLog
from scripts.lab.core.wire import CallResult

PREFIX_STEP: Final = 32


def predicted_cached(first_changed_token: int, step: int = PREFIX_STEP) -> int:
    """Return the tokens that the server can still find in its cache.

    Args:
        first_changed_token: The index (from 0) of the first token that differs from the
            list that the server holds.
        step: The step of the reuse.

    Returns:
        ``first_changed_token`` rounded down to a multiple of ``step``.
    """
    return first_changed_token // step * step


def _first_part(result: CallResult) -> tuple[int, int]:
    """Return ``in`` and ``cached`` of the first request of a call."""
    if result.parts:
        return result.parts[0].tokens_in, result.parts[0].cached
    return result.tokens_in, result.cached


def record_compaction(
    events: EventLog,
    result: CallResult,
    *,
    case: str,
    arm: str,
    n: int,
    first_changed_token: int | None,
    estimate: bool = False,
    list_hash: str | None = None,
) -> Compaction:
    """Write the event of one compaction, from the first main call that read the new list.

    Args:
        events: The event log.
        result: The result of that call, from :meth:`Caller.call`.
        case: The case of the run.
        arm: The arm of the run.
        n: The number of the compaction in the turn, from 1.
        first_changed_token: The first token that the compaction changed, from the offline
            token lists. ``None`` when it is not known.
        estimate: True when ``first_changed_token`` is an estimate and not a token count.
        list_hash: The hash of the stored list, if the driver stored it.

    Returns:
        The stamped event.
    """
    tokens_in, cached = _first_part(result)
    predicted = None if first_changed_token is None else predicted_cached(first_changed_token)
    return events.emit(
        Compaction(
            call_id=result.call_id,
            case=case,
            arm=arm,
            n=n,
            tokens_in=tokens_in,
            cached=cached,
            first_changed_token=first_changed_token,
            predicted_cached=predicted,
            gap=None if predicted is None else cached - predicted,
            read_again=result.tokens_read,
            estimate=estimate,
            list_hash=list_hash,
        )
    )


def mark_contamination(
    events: EventLog,
    result: CallResult,
    *,
    predicted_cached: int | None,
    restarted: bool = False,
) -> tuple[Contaminated, ...]:
    """Mark a call whose cache reading is not a clean measure.

    Args:
        events: The event log.
        result: The result of the call.
        predicted_cached: The offline prediction for this call, or ``None`` when there is none.
        restarted: True when a new process took the run over before this call.

    Returns:
        The events that were written: one for each reason that applies, none for a clean call.
    """
    _, cached = _first_part(result)
    reasons: list[tuple[str, int | None]] = []
    if predicted_cached is not None and cached > predicted_cached:
        reasons.append(("cached_above_prediction", predicted_cached))
    if result.retried > 0:
        reasons.append(("after_retry", predicted_cached))
    if restarted:
        reasons.append(("after_restart", predicted_cached))
    return tuple(
        events.emit(
            Contaminated(
                call_id=result.call_id,
                reason=reason,  # type: ignore[arg-type]
                cached=cached,
                predicted_cached=predicted,
            )
        )
        for reason, predicted in reasons
    )
