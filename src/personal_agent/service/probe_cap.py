"""The ingress check of the probe identity's daily cost cap (FRE-1886).

The cap itself is a hard reservation inside ``CostGate.reserve``: every model call made in a
probe context counts against the ``probe`` cap. This check is the fast refusal in front of it.
When the cap is spent, ``/chat`` and ``/chat/stream`` return 429 before the turn starts, so a
spent cap leaves no session row, no dedup entry, no stream task and no gateway pipeline run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import structlog
from fastapi import HTTPException

from personal_agent.cost_gate import get_default_gate_or_none

log = structlog.get_logger(__name__)


def _seconds_to_next_utc_day(now: datetime | None = None) -> int:
    """Return the whole seconds until the next UTC midnight, which resets the daily cap."""
    moment = now or datetime.now(timezone.utc)
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return max(1, int((midnight - moment).total_seconds()))


async def refuse_when_probe_cap_spent() -> None:
    """Raise 429 when the probe identity has spent its daily cost cap.

    Call it for a probe request only, before any side effect. It fails closed: without a gate,
    or without a ``probe`` cap in the budget file, the turn is refused.

    Raises:
        HTTPException: 429 with ``Retry-After`` when the cap is spent or missing, 503 when no
            cost gate is registered.
    """
    gate = get_default_gate_or_none()
    if gate is None:
        log.error("probe_cap_gate_missing")
        raise HTTPException(status_code=503, detail="Cost gate unavailable")
    if await gate.probe_cap_spent():
        log.warning("probe_cap_spent_refused")
        raise HTTPException(
            status_code=429,
            detail="Daily probe cap spent",
            headers={"Retry-After": str(_seconds_to_next_utc_day())},
        )
