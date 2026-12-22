"""Retry the attach of the Elasticsearch handler in the background (FRE-361).

The gateway attached the handler once, at boot. A refusal at that moment (Elasticsearch still
starting, or a 401 with security on) lost Elasticsearch logging until the next restart. This
follows the pattern of the dev broker (``dev_broker/server.py``, FRE-1831): the first attempt is
the caller's, and these retries run as a task that never blocks startup.

The retries do not end (FRE-1851). The list of delays is the fast start. After it, one try each
``ES_ATTACH_STEADY_DELAY`` seconds goes on until the handler attaches or the task is cancelled
(the lifespan cancels it at shutdown). The gateway starts without Elasticsearch, so an outage
can be longer than the list.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from personal_agent.telemetry.es_handler import ElasticsearchHandler

log = get_logger(__name__)

#: Seconds to wait before each of the first retries: about nine minutes in all, no wait over a
#: minute. The same shape as ``dev_broker.server.ES_ATTACH_DELAYS``. Retries go on after the list,
#: each ``ES_ATTACH_STEADY_DELAY`` seconds.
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

#: Seconds between the tries after the list of delays.
ES_ATTACH_STEADY_DELAY: float = 60.0


async def retry_es_attach(
    handler: ElasticsearchHandler,
    on_attached: Callable[[ElasticsearchHandler], Awaitable[None]],
    *,
    delays: Sequence[float] = ES_ATTACH_DELAYS,
    steady_delay: float = ES_ATTACH_STEADY_DELAY,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Connect the handler once Elasticsearch accepts it, then wire it in.

    Run this as a background task. The caller makes the first attempt, so this waits before each
    try. It tries for the length of ``delays``, logging each failure. Then it logs one line that
    it goes on, and tries every ``steady_delay`` seconds with no line per try, until the handler
    attaches. Cancel the task to stop it: the wait or the connect ends at once, and no try follows.

    Args:
        handler: The handler whose first ``connect()`` failed.
        on_attached: Awaited once, after a successful connect. It does the wiring that the caller
            does after a first attempt that works.
        delays: The seconds to wait before each of the first retries.
        steady_delay: The seconds to wait between the tries after ``delays``.
        sleep: The wait. A test passes its own.

    Returns:
        ``True`` once attached, ``False`` when the wiring after a connect failed.
    """
    attempt = 0
    for delay in delays:
        attempt += 1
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
            return await _wire(handler, on_attached, attempt)

    log.warning(
        "elasticsearch_attach_continuing",
        every_seconds=steady_delay,
        trace_id=None,
    )
    while True:
        attempt += 1
        await sleep(steady_delay)
        try:
            connected = await handler.connect(log_failure=False)
        except Exception:  # noqa: BLE001 - quiet by design: the line above says that it goes on
            continue
        if connected:
            return await _wire(handler, on_attached, attempt)


async def _wire(
    handler: ElasticsearchHandler,
    on_attached: Callable[[ElasticsearchHandler], Awaitable[None]],
    attempt: int,
) -> bool:
    """Run the wiring after a successful connect.

    Args:
        handler: The connected handler.
        on_attached: The wiring.
        attempt: The number of the try that connected.

    Returns:
        ``True`` when the wiring worked, ``False`` when it raised (the error is logged).
    """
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
