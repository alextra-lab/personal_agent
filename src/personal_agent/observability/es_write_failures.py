"""Scheduled summary of the log events that Elasticsearch rejected (FRE-1899).

The counters live in :mod:`personal_agent.telemetry.es_write_failures`. The count of
one process is lost at each restart, so the brainstem scheduler writes it to the
monitor index family once per interval. A search then shows which events fail, and
a restart does not erase it.

The document holds keyword fields only, apart from the date ``run_at`` and the
integer ``total_failures``. It holds an event name, an error type and a field name,
never a reason text and never a document body.

**No loop.** The summary goes straight to the Elasticsearch client, not through
``ElasticsearchLogger.log_event``. A failure of this write is logged with the
exception class name only and is not counted as a rejected write.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from personal_agent.config.settings import get_settings
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.es_write_failures import (
    WriteFailureRegistry,
)
from personal_agent.telemetry.es_write_failures import (
    registry as default_registry,
)
from personal_agent.telemetry.trace import SystemTraceContext

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch

log = get_logger(__name__)

KIND = "system:es_write_failures"
MAX_SIGNATURES = 200
"""Cap on the ``signatures`` list of one document."""


def build_summary(
    reg: WriteFailureRegistry,
    *,
    run_at: datetime,
    trace_id: str,
) -> dict[str, Any]:
    """Build the summary document from the counters of one process.

    Args:
        reg: Registry to read.
        run_at: Time of the run (UTC).
        trace_id: Trace id of the scheduler tick.

    Returns:
        A JSON-ready document. ``signatures`` holds ``event|error_type|field|count``
        strings, most frequent first.
    """
    counts = reg.snapshot()
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return {
        "kind": KIND,
        "run_at": run_at.isoformat(),
        "trace_id": trace_id,
        "process_started_at": reg.started_at.isoformat(),
        "total_failures": sum(counts.values()),
        "failing_events": sorted({event for (event, _, _) in counts}),
        "signatures": [
            f"{event}|{error_type}|{field}|{count}"
            for (event, error_type, field), count in ordered[:MAX_SIGNATURES]
        ],
    }


async def run_scheduled_write_failure_summary(
    *,
    es_client: "AsyncElasticsearch | None",
    reg: WriteFailureRegistry | None = None,
) -> dict[str, Any] | None:
    """Write one summary document from the brainstem scheduler.

    Args:
        es_client: Already-open client owned by the scheduler. ``None`` means no
            document this tick.
        reg: Registry to read. Defaults to the process-wide one.

    Returns:
        The document, or ``None`` when the summary is disabled or there is no
        client. A failed write still returns the document, so the scheduler does
        not retry on every loop pass. The write failure is logged by exception
        class name only.
    """
    settings = get_settings()
    if not getattr(settings, "es_write_failure_summary_enabled", True) or es_client is None:
        return None

    now = datetime.now(timezone.utc)
    ctx = SystemTraceContext.new("es_write_failure_summary")
    doc = build_summary(reg or default_registry, run_at=now, trace_id=ctx.trace_id)
    index = f"{settings.es_write_failure_summary_index_prefix}-{now.strftime('%Y-%m')}"
    try:
        await es_client.index(index=index, id=str(uuid.uuid4()), document=doc)
    except Exception as exc:  # noqa: BLE001 - a monitor tick must not crash the scheduler
        # Not recorded in the registry: a rejected summary must not feed the next one.
        log.warning(
            "es_write_failure_summary_write_failed",
            error_type=type(exc).__name__,
            trace_id=ctx.trace_id,
        )
        return doc
    log.info(
        "es_write_failure_summary_written",
        index=index,
        total_failures=doc["total_failures"],
        failing_events=len(doc["failing_events"]),
        trace_id=ctx.trace_id,
    )
    return doc
