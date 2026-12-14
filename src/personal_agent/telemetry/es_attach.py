"""Retry the attach of the Elasticsearch handler in the background (FRE-361).

The gateway attached the handler once, at boot. A refusal at that moment (Elasticsearch still
starting, or a 401 with security on) lost Elasticsearch logging until the next restart. This
follows the pattern of the dev broker (``dev_broker/server.py``, FRE-1831): the first attempt is
the caller's, and these retries run as a task that never blocks startup.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from personal_agent.telemetry.es_handler import ElasticsearchHandler

log = get_logger(__name__)

#: Seconds to wait before each retry. The list ends the retries: about nine minutes in all, no
#: wait over a minute. The same shape as ``dev_broker.server.ES_ATTACH_DELAYS``.
ES_ATTACH_DELAYS: tuple[float, ...] = (
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
    60.0,
    60.0,
    60.0,
    60.0,
    60.0,
)


async def retry_es_attach(
    handler: ElasticsearchHandler,
    on_attached: Callable[[ElasticsearchHandler], Awaitable[None]],
    *,
    delays: Sequence[float] = ES_ATTACH_DELAYS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Connect the handler once Elasticsearch accepts it, then wire it in.

    Run this as a background task. The caller makes the first attempt, so this waits before each
    try.

    Args:
        handler: The handler whose first ``connect()`` failed.
        on_attached: Awaited once, after a successful connect. It does the wiring that the caller
            does after a first attempt that works.
        delays: The seconds to wait before each retry. The retries end with the list.
        sleep: The wait. A test passes its own.

    Returns:
        ``True`` once attached, ``False`` after the last failed attempt.
    """
    for attempt, delay in enumerate(delays, start=1):
        await sleep(delay)
        try:
            connected = await handler.connect()
        except Exception as exc:  # noqa: BLE001 - one failed try must not end the retries
            # The type only: the text of an error can hold the URL, and a URL can hold a credential.
            log.warning(
                "elasticsearch_attach_retry_failed",
                attempt=attempt,
                error_type=type(exc).__name__,
                trace_id=None,
            )
            continue
        if connected:
            try:
                await on_attached(handler)
            except Exception as exc:  # noqa: BLE001 - a background task must log, not die unseen
                log.error(
                    "elasticsearch_attach_wiring_failed",
                    error_type=type(exc).__name__,
                    trace_id=None,
                )
                return False
            log.info("elasticsearch_attach_retry_succeeded", attempt=attempt, trace_id=None)
            return True
    log.warning("elasticsearch_attach_gave_up", attempts=len(delays) + 1, trace_id=None)
    return False
