"""Brainstem scheduler for adaptive second brain consolidation (Phase 2.2).

This module monitors system resources and triggers second brain consolidation
when conditions are met (idle time, low resource usage). Also runs data
lifecycle tasks (Phase 2.3): hourly disk check, daily archive, weekly purge.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

from personal_agent.brainstem.sensors.sensors import poll_system_metrics
from personal_agent.captains_log.feedback import FeedbackPoller
from personal_agent.captains_log.linear_client import LinearClient
from personal_agent.config import load_model_config, resolve_role_model_key
from personal_agent.config.settings import get_settings
from personal_agent.llm_client.models import Placement
from personal_agent.memory.service import MemoryService
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from personal_agent.second_brain.quality_monitor import ConsolidationQualityMonitor
from personal_agent.telemetry import SENSOR_POLL, get_logger
from personal_agent.telemetry.lifecycle import PURGE_DATA_TYPES
from personal_agent.telemetry.lifecycle_manager import DataLifecycleManager
from personal_agent.telemetry.queries import TelemetryQueries
from personal_agent.telemetry.spans import RootSpanState, close_root_span, open_root_span
from personal_agent.telemetry.trace import SystemTraceContext

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch
    from opentelemetry.trace import Tracer

    from personal_agent.brainstem.sensors.metrics_daemon import MetricsDaemon
    from personal_agent.telemetry.es_logger import ElasticsearchLogger

log = get_logger(__name__)
settings = get_settings()

#: How often the tick looks for memory work that waited for the chat to be quiet (FRE-2030).
#: Short against the quiet time of one minute: the facts arrive at most this long after it.
_LOCAL_JOB_TICK_SECONDS = 15.0

#: How far back a consolidation pass reads captures (FRE-2041). A local model server that is off
#: for days leaves the captures of those days open (no Turn); the pass must still reach the oldest
#: one when the server is back. The window costs one file stat per capture and one Turn-id query
#: per 500 captures (``SecondBrainConsolidator._unconsolidated_captures``); a file is parsed only
#: when no Turn holds its id.
_CONSOLIDATION_LOOKBACK_DAYS = 30


def _parse_graph_timestamp(value: object) -> datetime | None:
    """Coerce a Neo4j-returned timestamp to an aware ``datetime``.

    Timestamps are stored as ISO strings, but the driver may hand back a native
    temporal type depending on how a node was written, so both are accepted. A
    naive value is assumed UTC — everything in the graph is written that way, and
    treating it as local time would silently shift idle-threshold arithmetic.

    Args:
        value: The raw property value.

    Returns:
        An aware datetime, or ``None`` when the value is unusable.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    elif hasattr(value, "to_native"):
        parsed = value.to_native()
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _result_attempted(result: dict[str, int]) -> int:
    """Return how many sessions a sweep result shows as attempted (FRE-2030)."""
    return (
        result["generated"]
        + result["skipped"]
        + result["failed"]
        + result["evidence_unavailable"]
        + result["refused"]
    )


def _new_scheduler_trace_id(source: str) -> str:
    """Mint a system-scoped trace id for one scheduler operation (ADR-0074 §I3).

    Each logical scheduler operation (consolidation tick, lifecycle iteration,
    quality-monitor run, feedback poll, backfill) mints its own trace id so
    structured logs and downstream bus events stay correlated within the
    operation while remaining distinguishable from organic user traffic via
    the ``system:<source>`` ``kind`` field.

    Args:
        source: Short identifier of the scheduler operation, e.g.
            ``"scheduler.consolidation"`` or ``"scheduler.lifecycle"``.

    Returns:
        Newly-minted UUID trace id.
    """
    return SystemTraceContext.new(source).trace_id


# Lifecycle schedule (Phase 2.3)
LIFECYCLE_CHECK_INTERVAL_SECONDS = 60  # Check every minute whether to run tasks
# Schema-reference check (FRE-1897): the time limit of one run, and the wait before a retry
# after a failure.
SCHEMA_REFERENCE_CHECK_TIMEOUT_SECONDS = 600
SCHEMA_REFERENCE_RETRY_SECONDS = 3600
# Wait after the gateway start before an overdue check runs: it stays after the DomainGuard warm
# and off the startup path.
SCHEMA_REFERENCE_START_DELAY_SECONDS = 900
# Time limit of the read of the newest result doc at start.
SCHEMA_REFERENCE_LAST_RUN_READ_TIMEOUT_SECONDS = 10


def schema_reference_first_run(
    *,
    newest_run_at: datetime | None,
    started_at: datetime,
    now: datetime,
    interval_seconds: float,
) -> datetime:
    """Decide when the first schema-reference check after a gateway start is due.

    Args:
        newest_run_at: The ``run_at`` of the newest result doc, or ``None`` if the check never ran.
        started_at: When the scheduler started.
        now: The current time.
        interval_seconds: The check interval.

    Returns:
        The start time plus the start delay when the last run is older than the interval or does
        not exist. Otherwise the last run plus the interval.
    """
    interval = timedelta(seconds=interval_seconds)
    if newest_run_at is None or now - newest_run_at >= interval:
        return started_at + timedelta(seconds=SCHEMA_REFERENCE_START_DELAY_SECONDS)
    return newest_run_at + interval


DISK_CHECK_INTERVAL_SECONDS = 3600  # Hourly disk check
ARCHIVE_HOUR_UTC = 2  # Daily archive at 2 AM UTC
PURGE_WEEKDAY = 6  # Sunday
PURGE_HOUR_UTC = 3  # Weekly purge at 3 AM UTC Sunday

BACKFILL_INTERVAL_SECONDS = 600  # Captain's Log ES backfill every 10 minutes (FRE-30)
EMBEDDING_BACKFILL_INTERVAL_SECONDS = 3600  # Entity embedding backfill hourly (FRE-659)


def most_recent_purge_slot(now: datetime) -> datetime:
    """Return the last Sunday 03:00 UTC at or before ``now`` (FRE-1994).

    Args:
        now: A timezone-aware instant.

    Returns:
        The start of the purge slot that ``now`` is in.
    """
    now_utc = now.astimezone(timezone.utc)
    days_back = (now_utc.weekday() - PURGE_WEEKDAY) % 7
    slot = (now_utc - timedelta(days=days_back)).replace(
        hour=PURGE_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if slot > now_utc:
        slot -= timedelta(days=7)
    return slot


def purge_is_due(last_slot_run: datetime | None, now: datetime) -> bool:
    """Return True when the purge of the slot that ``now`` is in has not run.

    A purge that missed its hour runs at the next tick, on any day of the week. After a
    restart no run is known, so the purge runs at the first tick.

    Args:
        last_slot_run: The slot that the last purge ran for, or ``None`` when none is known.
        now: A timezone-aware instant.

    Returns:
        Whether the purge must run now.
    """
    return last_slot_run is None or most_recent_purge_slot(now) > last_slot_run


class BrainstemScheduler:
    """Scheduler for second brain consolidation tasks.

    Monitors system state and triggers consolidation when:
    - System has been idle for configured duration
    - CPU and memory usage are below thresholds
    - No active requests

    Usage:
        scheduler = BrainstemScheduler()
        await scheduler.start()  # Runs in background
        # ... later ...
        await scheduler.stop()
    """

    def __init__(
        self,
        lifecycle_es_client: object | None = None,
        backfill_es_logger: object | None = None,
        memory_service: MemoryService | None = None,
        quality_monitor: ConsolidationQualityMonitor | None = None,
        metrics_daemon: "MetricsDaemon | None" = None,
        linear_client: LinearClient | None = None,
        tracer: "Tracer | None" = None,
        es_logger_getter: "Callable[[], ElasticsearchLogger | None] | None" = None,
    ) -> None:  # noqa: D107
        """Initialize scheduler with consolidation thresholds and optional lifecycle ES client.

        ``es_logger_getter`` (FRE-1851) returns the logger of a *connected* Elasticsearch
        handler, or ``None``. When it is given, it wins over ``lifecycle_es_client`` and
        ``backfill_es_logger``, and the scheduler reads it at each use. A handler that attaches
        after the scheduler started (FRE-361) is then picked up, and a handler that was closed
        at shutdown is let go. The scheduler never owns the client, so it never closes it.
        """
        self.running = False
        # ADR-0129 D3 / FRE-1069: tracer each scheduler tick opens its root span
        # with. Defaults to the process-wide tracer; tests inject their own
        # tracer bound to an in-memory exporter.
        self._tracer = tracer
        self.consolidator: SecondBrainConsolidator | None = None
        self.last_consolidation: datetime | None = None
        self.last_request_time: datetime | None = None
        self._active_request_count = 0
        # Consolidation observability (FRE-560): a perpetually-skipping scheduler
        # stalled silently for 15h because skip reasons were debug-only. These
        # counters feed a periodic INFO ``consolidation_health`` line.
        self._consolidations_run = 0
        self._consolidation_skips_active = 0
        self._consolidation_skips_min_interval = 0
        self._consolidation_coalesced = 0
        self._consolidation_in_progress = False
        self._last_request_captured_at: datetime | None = None
        # FRE-2030: captures that wait for the chat to be quiet (local extraction model). True at
        # start: a restart cannot tell what an earlier process left open, and the consolidator
        # finds the open captures itself. ``_memory_work_since`` is the start of the wait.
        self._memory_work_pending = True
        self._memory_work_since: datetime | None = datetime.now(timezone.utc)
        self._memory_retry_not_before: datetime | None = None
        self._memory_tick_task: asyncio.Task[None] | None = None
        # FRE-2030: since when a sweep tick found the chat busy (local summary model), for the
        # same upper bound as the extraction.
        self._summary_blocked_since: datetime | None = None
        self._started_at: datetime | None = None
        self._last_health_emit: tuple[int, int, int, int] | None = None
        self._lifecycle_task: asyncio.Task[None] | None = None
        # ADR-0124 D1 (FRE-947): the session-digest idle sweep. Its own single-flight
        # guard, following the consolidation guard's pattern.
        self._session_summary_task: asyncio.Task[None] | None = None
        self._summary_sweep_in_progress = False
        # FRE-987: when the sweep last learned of a condition it shares across every
        # session — an exhausted cap, an unwritable graph — and when that condition is
        # expected to clear. In-process and lost on restart *by design*: it is an
        # optimisation, not the bound. The durable bound is each session's own
        # `summary_retry_after`, so a restart re-scans, stamps, and settles rather than
        # replaying the spend.
        self._summary_sweep_paused_until: datetime | None = None
        self.metrics_daemon = metrics_daemon

        # Retained (not merely forwarded) because the session-digest sweep reads the
        # durable captures index through it — the local capture directory is not
        # durable in the gateway container (FRE-992).
        self._es_logger_getter = es_logger_getter
        self._static_es_client = lifecycle_es_client

        # Data lifecycle (Phase 2.3)
        self.lifecycler = DataLifecycleManager()
        self._last_disk_check: datetime | None = None
        self._last_archive_date: date | None = None
        self._last_purge_slot: datetime | None = None  # slot of the last weekly purge
        self._static_backfill_es_logger = backfill_es_logger
        self._es_client_seen = self._lifecycle_es_client is not None
        self._last_backfill_run: datetime | None = None
        self._last_embedding_backfill_run: datetime | None = None  # FRE-659
        self._last_quality_check_date: date | None = None
        self._last_feedback_date: date | None = None  # ADR-0040
        self.feedback_poller: FeedbackPoller | None = (
            FeedbackPoller(linear_client) if linear_client else None
        )
        self._linear_client = linear_client
        self.memory_service: MemoryService | None = memory_service
        self._last_freshness_review_week: tuple[int, int] | None = None
        self._last_kg_stats_projection_date: date | None = None  # FRE-1210 T6.1
        self.feedback_polling_hour_utc = settings.feedback_polling_hour_utc
        self._last_outcome_ingestion_date: date | None = None  # ADR-0105 D7
        self.outcome_ingestion_hour_utc = settings.outcome_ingestion_hour_utc
        self._last_sysgraph_maintenance_date: date | None = None  # ADR-0105 D8
        self.sysgraph_maintenance_hour_utc = settings.sysgraph_maintenance_hour_utc
        self.quality_monitor = quality_monitor or ConsolidationQualityMonitor(
            memory_service=memory_service,
            telemetry_queries=TelemetryQueries(
                es_client=cast("AsyncElasticsearch | None", self._lifecycle_es_client)
            ),
        )

        # Configuration from settings
        self.resource_gating_enabled = getattr(
            settings, "second_brain_resource_gating_enabled", True
        )
        self.idle_time_seconds = getattr(
            settings, "second_brain_idle_time_seconds", 300
        )  # 5 minutes
        self.cpu_threshold = getattr(settings, "second_brain_cpu_threshold", 50.0)  # 50%
        self.memory_threshold = getattr(settings, "second_brain_memory_threshold", 70.0)  # 70%
        self.min_consolidation_interval_seconds = getattr(
            settings, "second_brain_min_interval_seconds", 3600
        )  # 1 hour
        self.quality_monitor_enabled = getattr(settings, "quality_monitor_enabled", True)
        self.quality_monitor_daily_run_hour_utc = getattr(
            settings, "quality_monitor_daily_run_hour_utc", 5
        )
        self.quality_monitor_anomaly_window_days = getattr(
            settings, "quality_monitor_anomaly_window_days", 7
        )

        # Joinability probe (ADR-0074 Phase 5 / FRE-376)
        self._last_joinability_probe_run: datetime | None = None
        self.joinability_probe_enabled = getattr(settings, "joinability_probe_enabled", True)
        self.joinability_probe_interval_seconds = getattr(
            settings, "joinability_probe_interval_seconds", 3600
        )

        # SLM-health monitor (FRE-399 Layer 3 / ADR-0083)
        self._last_slm_health_probe_run: datetime | None = None
        self.slm_health_probe_enabled = getattr(settings, "slm_health_probe_enabled", True)
        self.slm_health_probe_interval_seconds = getattr(
            settings, "slm_health_probe_interval_seconds", 60.0
        )
        self.slm_health_probe_down_interval_seconds = getattr(
            settings, "slm_health_probe_down_interval_seconds", 60.0
        )

        # Cache-erosion monitor (ADR-0078 / FRE-1189)
        self._last_cache_erosion_probe_run: datetime | None = None
        self.cache_erosion_probe_enabled = getattr(settings, "cache_erosion_probe_enabled", True)
        self.cache_erosion_probe_interval_seconds = getattr(
            settings, "cache_erosion_probe_interval_seconds", 3600
        )

        # Delivery-ratio probe (FRE-1051 / FRE-1189)
        # Rejected-write summary (FRE-1899)
        self._last_es_write_failure_summary_run: datetime | None = None
        self.es_write_failure_summary_enabled = getattr(
            settings, "es_write_failure_summary_enabled", True
        )
        self.es_write_failure_summary_interval_seconds = getattr(
            settings, "es_write_failure_summary_interval_seconds", 3600
        )
        self._last_delivery_ratio_probe_run: datetime | None = None
        self.delivery_ratio_probe_enabled = getattr(settings, "delivery_ratio_probe_enabled", True)
        self.delivery_ratio_probe_interval_seconds = getattr(
            settings, "delivery_ratio_probe_interval_seconds", 86400
        )

        # Schema-reference check (FRE-1897)
        # When the next check is due. ``None`` until the first lifecycle tick reads the newest
        # result doc: that tick decides the time and never runs the check itself.
        self._created_at: datetime = datetime.now(timezone.utc)
        self._schema_reference_next_run: datetime | None = None
        self._schema_reference_check_task: asyncio.Task[None] | None = None
        self.schema_reference_check_enabled = getattr(
            settings, "schema_reference_check_enabled", True
        )
        self.schema_reference_check_interval_seconds = getattr(
            settings, "schema_reference_check_interval_seconds", 86400
        )

        # DomainGuard blocklist warm (FRE-1162): moves the URLhaus feed fetch off the
        # request path onto this scheduler's startup + periodic jobs. Interval is
        # derived from the guard's own TTL setting rather than a fixed constant, so it
        # scales with a non-default TTL instead of over/under-polling it: capped to
        # [30s, 300s], targeting a quarter of the TTL in between.
        self._last_domain_guard_warm_run: datetime | None = None
        _domain_guard_ttl = float(getattr(settings, "url_guard_cache_ttl_seconds", 21600))
        self.domain_guard_warm_interval_seconds = min(300.0, max(30.0, _domain_guard_ttl / 4))

    async def start(self) -> None:
        """Start the scheduler background task."""
        start_trace_id = _new_scheduler_trace_id("scheduler.lifecycle")
        if self.running:
            log.warning("scheduler_already_running", trace_id=start_trace_id)
            return

        self.running = True
        self._started_at = datetime.now(timezone.utc)
        log.info("brainstem_scheduler_started", trace_id=start_trace_id)

        # DomainGuard blocklist warm (FRE-1162): synchronous warm before the
        # background jobs are spawned, so requests handled during the periodic
        # job's first ~60s cold-start gap still see a real blocklist instead of
        # only the 3-entry bundled fallback.
        try:
            from personal_agent.security import GuardMode, get_domain_guard

            guard = get_domain_guard()
            if guard.mode is not GuardMode.OFF:
                await guard.ensure_loaded()
            self._last_domain_guard_warm_run = datetime.now(timezone.utc)
        except Exception as guard_warm_err:
            log.warning(
                "domain_guard_startup_warm_failed",
                error=str(guard_warm_err),
                exc_info=True,
                trace_id=start_trace_id,
            )

        # Data lifecycle loop (hourly disk check, daily archive, weekly purge)
        self._lifecycle_task = asyncio.create_task(self._lifecycle_loop())
        # Session-digest idle sweep (ADR-0124 D1)
        self._session_summary_task = asyncio.create_task(self._session_summary_sweep_loop())
        # Memory work that waited for the chat to be quiet (FRE-2030)
        self._memory_tick_task = asyncio.create_task(self._memory_tick_loop())

    async def stop(self) -> None:
        """Stop the scheduler."""
        stop_trace_id = _new_scheduler_trace_id("scheduler.lifecycle")
        self.running = False
        pending_tasks = [
            task
            for task in (
                self._lifecycle_task,
                self._session_summary_task,
                self._memory_tick_task,
                self._schema_reference_check_task,
            )
            if task is not None and not task.done()
        ]
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._lifecycle_task = None
        self._session_summary_task = None
        self._memory_tick_task = None
        self._schema_reference_check_task = None

        queries = getattr(self.quality_monitor, "_queries", None)
        if isinstance(queries, TelemetryQueries):
            await queries.disconnect()
        log.info("brainstem_scheduler_stopped", trace_id=stop_trace_id)

    async def _run_schema_reference_check(self, trace_id: str) -> None:
        """Run one schema-reference check with a time limit (FRE-1897).

        The last-run time advances only when the check wrote a result doc. After a failure, a
        timeout or a ``None`` return (disabled, no ES client), the next try comes after
        ``SCHEMA_REFERENCE_RETRY_SECONDS``, not on the next tick.

        Args:
            trace_id: Trace id of the lifecycle iteration that started the check.
        """
        from personal_agent.observability.schema_reference.scheduler_runner import (
            run_scheduled_schema_reference_check,
        )

        try:
            async with asyncio.timeout(SCHEMA_REFERENCE_CHECK_TIMEOUT_SECONDS):
                doc = await run_scheduled_schema_reference_check(
                    es_client=cast("AsyncElasticsearch | None", self._lifecycle_es_client)
                )
        except TimeoutError:
            log.warning(
                "schema_reference_check_timed_out",
                timeout_seconds=SCHEMA_REFERENCE_CHECK_TIMEOUT_SECONDS,
                trace_id=trace_id,
            )
            doc = None
        except Exception as schema_reference_err:
            log.warning(
                "schema_reference_check_failed",
                error=str(schema_reference_err),
                exc_info=True,
                trace_id=trace_id,
            )
            doc = None
        finished = datetime.now(timezone.utc)
        if doc is not None:
            wait = self.schema_reference_check_interval_seconds
        else:
            wait = min(SCHEMA_REFERENCE_RETRY_SECONDS, self.schema_reference_check_interval_seconds)
        self._schema_reference_next_run = finished + timedelta(seconds=wait)

    async def _schema_reference_first_due(self, now: datetime, trace_id: str) -> datetime:
        """Read the newest result doc and decide when the first check is due (FRE-1897).

        A failed read (or no ES client) gives the start time plus the interval.

        Args:
            now: The current time.
            trace_id: Trace id of the lifecycle iteration.

        Returns:
            The time of the first check after this start.
        """
        from personal_agent.observability.schema_reference.sink import newest_run_at

        interval = self.schema_reference_check_interval_seconds
        if self._lifecycle_es_client is None:
            return self._created_at + timedelta(seconds=interval)
        try:
            async with asyncio.timeout(SCHEMA_REFERENCE_LAST_RUN_READ_TIMEOUT_SECONDS):
                newest = await newest_run_at(
                    cast("AsyncElasticsearch", self._lifecycle_es_client),
                    prefix=settings.schema_reference_check_index_prefix,
                )
        except Exception as read_err:
            log.warning(
                "schema_reference_last_run_read_failed",
                error=type(read_err).__name__,
                trace_id=trace_id,
            )
            return self._created_at + timedelta(seconds=interval)
        return schema_reference_first_run(
            newest_run_at=newest,
            started_at=self._created_at,
            now=now,
            interval_seconds=interval,
        )

    @property
    def _lifecycle_es_client(self) -> object | None:
        """The Elasticsearch client to write to now, or ``None`` (FRE-1851)."""
        if self._es_logger_getter is not None:
            return getattr(self._es_logger_getter(), "client", None)
        return self._static_es_client

    @_lifecycle_es_client.setter
    def _lifecycle_es_client(self, client: object | None) -> None:
        self._static_es_client = client

    @property
    def _backfill_es_logger(self) -> object | None:
        """The Elasticsearch logger for the Captain's Log backfill now, or ``None`` (FRE-1851)."""
        if self._es_logger_getter is not None:
            return self._es_logger_getter()
        return self._static_backfill_es_logger

    @_backfill_es_logger.setter
    def _backfill_es_logger(self, es_logger: object | None) -> None:
        self._static_backfill_es_logger = es_logger

    def _note_es_client(self, trace_id: str | None) -> None:
        """Log once when the Elasticsearch client appears or goes away (FRE-1851).

        A tick without a client logs nothing here. The line is for a late attach: it tells the
        owner that the monitors write again.

        Args:
            trace_id: Trace id of the lifecycle iteration.
        """
        present = self._lifecycle_es_client is not None
        if present == self._es_client_seen:
            return
        self._es_client_seen = present
        log.info(
            "brainstem_es_client_attached" if present else "brainstem_es_client_lost",
            trace_id=trace_id,
        )

    @property
    def active_request_count(self) -> int:
        """Get the number of currently active service requests."""
        return self._active_request_count

    def notify_request_start(self) -> None:
        """Record that request handling has started."""
        self._active_request_count += 1

    def notify_request_end(self) -> None:
        """Record that request handling has ended.

        Decrements the active request counter and updates the last completed
        request timestamp used by idle-time consolidation checks.
        """
        self._active_request_count = max(0, self._active_request_count - 1)
        self.last_request_time = datetime.now(timezone.utc)

    def record_request(self) -> None:
        """Backward-compatible alias for request completion.

        Call this from the orchestrator/service when a request completes.
        """
        self.notify_request_end()

    def role_runs_locally(self, role: str) -> bool:
        """Return whether the deployment bound to ``role`` runs on the owner's Mac (FRE-2030).

        Args:
            role: A role name of ``config/model_roles.yaml``.

        Returns:
            True when the deployment's provider has local placement. A cloud model is False: its
            job has no chat to wait for, and everything stays as it was.
        """
        config = load_model_config()
        return config.placement_of(resolve_role_model_key(role)) is Placement.LOCAL

    def chat_is_quiet(self, now: datetime | None = None) -> bool:
        """Return whether the chat is quiet: no turn runs and the last one ended long enough ago.

        The one rule of the memory jobs on a local model (FRE-2030): the fact extraction and the
        session summary. ``_active_request_count`` covers a turn from the start of the model work
        to its end, also a turn that waits for the owner: a question or an approval holds the
        count until its own timeout (180 s for an approval, 300 s for ``ask_owner``), so such a
        turn holds the memory for minutes, never for hours.

        Args:
            now: The current instant. ``None`` reads the clock.

        Returns:
            True when the memory work of a local model may start.
        """
        if self._active_request_count > 0:
            return False
        if self.last_request_time is None:
            return True
        at = now if now is not None else datetime.now(timezone.utc)
        return (at - self.last_request_time).total_seconds() >= (
            settings.second_brain_local_quiet_seconds
        )

    def _wait_is_over(self, since: datetime | None, now: datetime) -> bool:
        """Return whether a memory job has waited for the quiet time longer than the bound.

        Args:
            since: When the job began to wait, or ``None``.
            now: The current instant.

        Returns:
            True when one job may run between two turns: no turn runs, and the wait reached
            ``second_brain_local_max_wait_seconds``.
        """
        return (
            self._active_request_count == 0
            and since is not None
            and (now - since).total_seconds() >= settings.second_brain_local_max_wait_seconds
        )

    def _mark_memory_work_pending(self, *, trace_id: str | None, reason: str) -> None:
        """Remember that captures wait for a later pass; the tick starts it (FRE-2030)."""
        if not self._memory_work_pending:
            self._memory_work_since = datetime.now(timezone.utc)
            log.info("consolidation_deferred_for_chat", reason=reason, trace_id=trace_id)
        self._memory_work_pending = True
        if self._memory_work_since is None:
            self._memory_work_since = datetime.now(timezone.utc)

    async def on_request_captured(self, trace_id: str, session_id: str) -> None:
        """Event-driven handler for ``request.captured`` events (ADR-0041).

        Called by the event bus consumer instead of waiting for the polling
        loop. Converges on the same ``_should_consolidate`` /
        ``_trigger_consolidation`` path so the min-interval gate still applies.

        Args:
            trace_id: Request trace identifier.
            session_id: Session that originated the request.
        """
        if not settings.enable_second_brain:
            return

        self._last_request_captured_at = datetime.now(timezone.utc)
        log.info(
            "event_request_captured_received",
            trace_id=trace_id,
            session_id=session_id,
        )

        if await self._should_consolidate(trace_id=trace_id):
            await self._trigger_consolidation(trace_id=trace_id)

    async def _should_consolidate(self, *, trace_id: str | None = None) -> bool:
        """Check if consolidation should be triggered.

        Two layers of gating:

        1. **Universal guards** (always active): no in-flight requests, and at
           least ``min_consolidation_interval_seconds`` since the last run.
        2. **Host-resource guards** (deployment-conditional, behind
           ``resource_gating_enabled``): idle time, CPU load, memory pressure.

        The host-resource guards exist for the **local-inference deployment
        mode** — agent and LLM on the same machine (e.g. Apple-silicon laptop
        running a local model server). There, background consolidation competes with
        user-facing inference for GPU/CPU/memory, so we defer until the host
        is quiet. Under the current **remote-inference deployment** (VPS +
        cloud or a tunnelled model server), host metrics don't correlate with inference
        load, so the gates are disabled via
        ``AGENT_SECOND_BRAIN_RESOURCE_GATING_ENABLED=false`` and only the
        universal guards apply. See ADR-0041 §Update 2026-05-14 (FRE-326).

        Args:
            trace_id: Trace identifier of the enclosing operation (ADR-0074
                §I3). Threaded from ``on_request_captured`` (request trace)
                or minted by ``_trigger_consolidation`` callers.

        Returns:
            True if conditions are met for consolidation.
        """
        # Cloud / remote-inference deployment (FRE-560): consolidation runs on the
        # gateway and its entity extraction is a cloud API, so it does not compete
        # with user inference for any local GPU and there is no idle to wait for.
        # Consolidate on every captured event — the active-request gate, min-interval
        # throttle and host-resource guards below are all local-inference concerns.
        # The single-flight guard in _trigger_consolidation coalesces bursts (e.g.
        # eval runs). Previously the active-request gate sat ahead of this switch and,
        # because request.captured is published while its own request is still in
        # flight, skipped 100% of the time — stalling the KG write pipeline.
        # FRE-2030: the extraction model runs on the owner's Mac, and it is also the model of the
        # chat. A pass that starts in the answer of a turn runs while the owner asks the next
        # question. So the pass starts only when the chat is quiet. This sits before the
        # resource gate on purpose: CPU and memory of the VPS say nothing about the Mac, and the
        # gate's one-hour interval would hold the facts back for an hour. A captured event that
        # finds the chat busy is not lost (the FRE-560 fault): it marks the work as pending, and
        # the tick (``_memory_tick_loop``) starts the pass after the quiet time.
        if self.role_runs_locally("entity_extraction"):
            if self.chat_is_quiet():
                return True
            self._mark_memory_work_pending(trace_id=trace_id, reason="chat_busy")
            return False

        if not self.resource_gating_enabled:
            return True

        # --- Local-inference deployment only: defer to protect the on-device GPU. ---
        if self._active_request_count > 0:
            self._consolidation_skips_active += 1
            log.debug(
                "consolidation_skipped_active_requests",
                active_request_count=self._active_request_count,
                trace_id=trace_id,
            )
            return False

        # Check minimum interval since last consolidation
        if self.last_consolidation:
            time_since_last = (datetime.now(timezone.utc) - self.last_consolidation).total_seconds()
            if time_since_last < self.min_consolidation_interval_seconds:
                self._consolidation_skips_min_interval += 1
                log.debug(
                    "consolidation_skipped_min_interval",
                    seconds_since_last=time_since_last,
                    min_interval=self.min_consolidation_interval_seconds,
                    trace_id=trace_id,
                )
                return False

        # Check idle time
        if self.last_request_time:
            idle_time = (datetime.now(timezone.utc) - self.last_request_time).total_seconds()
            if idle_time < self.idle_time_seconds:
                return False
        else:
            # No requests yet - allow consolidation after initial delay
            return True

        # Check system resources and emit metrics for ES/dashboards
        try:
            if self.metrics_daemon is not None:
                latest_sample = self.metrics_daemon.get_latest()
                if latest_sample is None:
                    log.debug("consolidation_skipped_no_metrics_daemon_sample", trace_id=trace_id)
                    return False
                metrics = latest_sample.metrics
            else:
                metrics = await asyncio.to_thread(poll_system_metrics)
            cpu_load = metrics.get("perf_system_cpu_load", 0.0)
            memory_used = metrics.get("perf_system_mem_used", 0.0)
            gpu_load = metrics.get("perf_system_gpu_load")

            if self.metrics_daemon is None:
                # Emit sensor_poll here only for fallback mode. In normal mode,
                # the daemon emits SENSOR_POLL continuously.
                log.info(
                    SENSOR_POLL,
                    cpu_load=cpu_load,
                    memory_used=memory_used,
                    gpu_load=gpu_load,
                    disk_usage=metrics.get("perf_system_disk_usage_percent"),
                    component="scheduler",
                    trace_id=trace_id,
                )

            if cpu_load > self.cpu_threshold:
                log.info(
                    "consolidation_skipped_cpu_high",
                    cpu_load=cpu_load,
                    threshold=self.cpu_threshold,
                    trace_id=trace_id,
                )
                return False

            if memory_used > self.memory_threshold:
                log.info(
                    "consolidation_skipped_memory_high",
                    memory_used=memory_used,
                    threshold=self.memory_threshold,
                    trace_id=trace_id,
                )
                return False

            return True

        except Exception as e:
            log.warning(
                "consolidation_check_failed",
                error=str(e),
                trace_id=trace_id,
            )
            return False

    async def _session_summary_sweep_loop(self) -> None:
        """Periodically regenerate digests for sessions that have gone quiet.

        The trigger is deliberately **not** "when did the session end" — sessions are
        Postgres rows with ``last_active_at`` that resume indefinitely, and
        session-end is not observable. The question the sweep asks is "when is the
        projection stale", which is answerable from state the graph already holds.
        """
        while self.running:
            root_span_state: RootSpanState | None = None
            try:
                await asyncio.sleep(settings.session_summary_sweep_interval_seconds)
                if not self.running:
                    break
                # ADR-0129 D3 / FRE-1069: root span for this tick, opened only once
                # there is real work to do (not on the break-above path).
                root_span_state = open_root_span("scheduler.session_summary", tracer=self._tracer)
                await self.run_session_summary_sweep(
                    trace_id=_new_scheduler_trace_id("scheduler.session_summary")
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — a sweep must never kill its loop
                log.error(
                    "session_summary_sweep_loop_error",
                    error=str(e),
                    exc_info=True,
                    trace_id=_new_scheduler_trace_id("scheduler.session_summary"),
                )
            finally:
                if root_span_state is not None:
                    close_root_span(*root_span_state)

    async def run_session_summary_sweep(self, *, trace_id: str) -> dict[str, int]:
        """Regenerate digests for every dirty-and-idle session (ADR-0124 D1).

        Each session is regenerated **wholesale** from its canonical captures and
        published through an atomic conditional write, so a sweep can never overwrite
        a session that received a turn while the model was thinking.

        Logging contract (FRE-1025): every call emits **exactly one** INFO-level
        record naming the outcome. A call that returns early logs
        ``session_summary_sweep_returned_early`` with a structured ``reason`` field
        (``disabled``, ``already_in_progress``, ``paused``, ``deferred_to_consolidation``
        or ``exception``); a call that runs to completion — including finding zero
        dirty-idle sessions — logs ``session_summary_sweep_completed`` unconditionally.
        A tick that clears an expired FRE-987 stand-down carries that transition as a
        ``resumed_from_pause`` field on whichever of those two records terminates the
        tick, rather than as a separate log line, so the one-record-per-call guarantee
        holds. Before this, three of the four early-return paths logged at ``debug``
        (invisible in production) and one logged nothing at all — a deferred sweep, a
        stood-down sweep and a dead sweep loop were indistinguishable from outside.

        Args:
            trace_id: Trace identifier of this sweep (ADR-0074 §I3), threaded into
                generation, the write, and every structured log below.

        Returns:
            Counts of ``considered``, ``generated``, ``skipped``,
            ``evidence_unavailable``, ``failed`` and ``refused``. Returned rather than
            logged alone so tests and the post-deploy population check read the same
            numbers.

            ``evidence_unavailable`` is broken out from ``skipped`` deliberately, and
            the two now have **opposite** effects on the graph (FRE-992). A floor skip
            is "this session does not warrant a digest" and marks it clean; evidence
            unavailable is "the producer could not read what this session was made of"
            and records a *failure*. They used to write identical graph state, which is
            how 46 sessions carrying 2-17 turns were retired without a digest and
            without a trace: the sweep counted them separately while the graph could
            not tell them apart.
        """
        result = {
            "considered": 0,
            "generated": 0,
            "skipped": 0,
            "evidence_unavailable": 0,
            "failed": 0,
            "refused": 0,
        }

        # FRE-1025: every early-return below logs exactly one INFO record naming the
        # reason it did no work — a deferred sweep, a stood-down sweep, and a dead
        # sweep loop used to be identical from outside (silence at the production log
        # level), which cost an operator ~20 minutes and three false hypotheses
        # verifying a healthy FRE-987 deploy. The reason is a structured field
        # (`reason=`) rather than baked into the message, so it is queryable.
        if not settings.session_summary_enabled or self.memory_service is None:
            log.info(
                "session_summary_sweep_returned_early",
                reason="disabled",
                trace_id=trace_id,
            )
            return result

        if self._summary_sweep_in_progress:
            log.info(
                "session_summary_sweep_returned_early",
                reason="already_in_progress",
                trace_id=trace_id,
            )
            return result

        # Stood down on a condition that belongs to the CAP or the STORE rather than to
        # any one session (FRE-987). Both are global: if one session is budget-denied or
        # cannot be written, every other session this tick fails the same way. Without
        # this the sweep walks the backlog one session per tick, each attempt inflating
        # counters and — when the failure came after a successful model call — paying
        # for a digest nothing records.
        #
        # `resumed_from_pause` carries a just-cleared pause forward onto whichever
        # record actually terminates this tick, instead of its own separate log line —
        # two INFO records for one tick would break the "exactly one" guarantee above.
        resumed_from_pause: str | None = None
        now = datetime.now(timezone.utc)
        if self._summary_sweep_paused_until is not None:
            if now < self._summary_sweep_paused_until:
                log.info(
                    "session_summary_sweep_returned_early",
                    reason="paused",
                    trace_id=trace_id,
                    resumes_at=self._summary_sweep_paused_until.isoformat(),
                )
                return result
            resumed_from_pause = self._summary_sweep_paused_until.isoformat()
            self._summary_sweep_paused_until = None

        # A consolidation pass is itself advancing `ended_at`, so sweeping across one
        # would just generate writes the conditional predicate then refuses.
        if self._consolidation_in_progress:
            log.info(
                "session_summary_sweep_returned_early",
                reason="deferred_to_consolidation",
                trace_id=trace_id,
                resumed_from_pause=resumed_from_pause,
            )
            return result

        # FRE-2030: the summary model runs on the owner's Mac, as the chat does. One rule with the
        # extraction (``chat_is_quiet``): no turn runs and the last one ended a quiet time ago.
        # The same upper bound too: after ``second_brain_local_max_wait_seconds`` of a busy chat,
        # one session is summarised between two turns. A cloud model skips this block.
        local_summary = self.role_runs_locally("session_summary")
        capped = False
        if local_summary:
            if self.chat_is_quiet(now):
                self._summary_blocked_since = None
            else:
                if self._summary_blocked_since is None:
                    self._summary_blocked_since = now
                if self._wait_is_over(self._summary_blocked_since, now):
                    capped = True
                    self._summary_blocked_since = now
                else:
                    log.info(
                        "session_summary_sweep_returned_early",
                        reason="waiting_for_quiet",
                        trace_id=trace_id,
                        resumed_from_pause=resumed_from_pause,
                    )
                    return result

        self._summary_sweep_in_progress = True
        try:
            sessions = await self.memory_service.find_dirty_idle_sessions(
                idle_threshold_seconds=settings.session_summary_idle_threshold_seconds,
                max_attempts=settings.session_summary_max_attempts,
                trace_id=trace_id,
            )
            result["considered"] = len(sessions)

            for row in sessions:
                if local_summary and (
                    self._active_request_count > 0
                    or (not capped and not self.chat_is_quiet())
                    or (capped and _result_attempted(result) >= 1)
                ):
                    # A turn started, or the one job of the capped run is done: the rest of
                    # the sessions stay dirty for the next quiet time.
                    log.info(
                        "session_summary_sweep_stopped_for_chat",
                        trace_id=trace_id,
                        considered=result["considered"],
                    )
                    break
                pause_until = await self._sweep_one_session(row, result=result, trace_id=trace_id)
                if pause_until is not None:
                    self._summary_sweep_paused_until = pause_until
                    log.warning(
                        "session_summary_sweep_stood_down",
                        trace_id=trace_id,
                        resumes_at=pause_until.isoformat(),
                        considered=result["considered"],
                        attempted=_result_attempted(result),
                    )
                    break
        except Exception as e:
            # A tick that dies here used to be silent from this function's own
            # perspective — the loop's ERROR log (scheduler.py `_session_summary_sweep_loop`)
            # catches it too, but at a fresh trace_id disconnected from this tick, and
            # only when reached via the loop rather than a direct call.
            log.info(
                "session_summary_sweep_returned_early",
                reason="exception",
                error=str(e),
                trace_id=trace_id,
                resumed_from_pause=resumed_from_pause,
            )
            raise
        finally:
            self._summary_sweep_in_progress = False

        log.info(
            "session_summary_sweep_completed",
            **result,
            trace_id=trace_id,
            resumed_from_pause=resumed_from_pause,
        )
        return result

    async def _sweep_one_session(
        self, row: dict[str, Any], *, result: dict[str, int], trace_id: str
    ) -> datetime | None:
        """Regenerate and publish one session's digest, updating ``result`` in place.

        Returns:
            ``None`` to carry on sweeping, or the instant the sweep should stand down
            until (FRE-987) — set when this session hit a condition every other session
            shares: an exhausted budget cap, or a graph that accepted nothing.
        """
        from personal_agent.captains_log.capture import load_session_captures  # noqa: PLC0415
        from personal_agent.memory.session_digest import (  # noqa: PLC0415
            SessionSummaryStatus,
            SessionWriteResult,
            SummaryFailureReason,
            next_retry_after,
        )
        from personal_agent.second_brain.session_summary import (  # noqa: PLC0415
            MIN_TURNS_FOR_DIGEST,
            generate_session_digest,
        )

        assert self.memory_service is not None  # guarded by the caller

        session_id = row["session_id"]
        started_at = _parse_graph_timestamp(row["started_at"])
        # Captured BEFORE generation, and the write is predicated on it still holding.
        # Re-reading it after generation would reintroduce exactly the
        # time-of-check-to-time-of-use window the conditional write exists to close.
        expected_ended_at = _parse_graph_timestamp(row["ended_at"])
        if started_at is None or expected_ended_at is None:
            log.warning(
                "session_summary_sweep_unparseable_timestamps",
                session_id=session_id,
                trace_id=trace_id,
            )
            return None

        now = datetime.now(timezone.utc)

        def paced(condition_clears_at: datetime | None = None) -> datetime:
            """When this session may next be attempted."""
            return next_retry_after(
                attempt_index=int(row.get("summary_attempt_count") or 0) + 1,
                now=now,
                base_seconds=settings.session_summary_retry_backoff_base_seconds,
                max_seconds=settings.session_summary_retry_backoff_max_seconds,
                condition_clears_at=condition_clears_at,
            )

        def stand_down(what: str) -> datetime:
            """Log and return the instant the sweep resumes after an unwritable graph."""
            log.error(
                "session_summary_write_unavailable",
                session_id=session_id,
                trace_id=trace_id,
                write=what,
                # The expensive half: for `digest` the model call is already paid for and
                # nothing recorded it, so an unbounded sweep would buy it again next tick.
                paid_for_nothing=what == "digest",
            )
            return paced()

        read = await load_session_captures(
            session_id,
            started_at=started_at,
            ended_at=expected_ended_at,
            es_client=self._lifecycle_es_client,
            trace_id=trace_id,
        )
        captures = list(read.captures)

        # Fail closed on any read that cannot be shown whole (FRE-992, ADR-0124 AC-8).
        # Three distinct conditions, one verdict:
        #   * the read itself is unproven — a store was unreachable, a capture would
        #     not parse, or the query hit its size bound;
        #   * the graph knows of more turns than both stores together hold;
        #   * nothing was found at all, which asserts a conclusion about content the
        #     producer never saw. This is the case that retired 46 sessions.
        # None of them may advance freshness. Marking a session clean here writes
        # "the projection ran" over a projection that could not run, and nothing
        # re-examines a session once that stamp is set.
        graph_turn_count = int(row.get("graph_turn_count") or 0)
        if not read.complete or not captures or len(captures) < graph_turn_count:
            log.warning(
                "session_summary_evidence_unavailable",
                session_id=session_id,
                trace_id=trace_id,
                capture_count=len(captures),
                graph_turn_count=graph_turn_count,
                source=read.source.value,
                unreadable=read.unreadable,
                stores_unavailable=read.stores_unavailable,
                read_complete=read.complete,
            )
            # Only a *deterministic* shortfall spends the retry budget. A store that
            # could not be reached is transient by nature — the same read may succeed
            # on the next sweep — so it records the failure loudly but leaves the
            # session retryable forever, exactly as a budget denial does. Charging an
            # outage to the bound would let a ten-minute Elasticsearch restart retire
            # every session swept during it, which is this ticket's own defect wearing
            # a different mask.
            recorded = await self.memory_service.record_session_summary_failure(
                session_id,
                expected_ended_at=expected_ended_at,
                failure_reason=SummaryFailureReason.EVIDENCE_UNAVAILABLE.value,
                evidence_failure=not read.stores_unavailable,
                retry_after=paced(),
                # Bounded by its OWN counter since FRE-992, so spending the shared one as
                # well only shortens some *other* reason's budget: two store outages
                # followed by one genuine schema failure would retire the session on that
                # first real failure. The comment above says this path leaves the session
                # retryable "exactly as a budget denial does" — this is the half of that
                # claim the shared counter was quietly contradicting (FRE-987).
                spend_attempt=False,
                trace_id=trace_id,
            )
            # Counted on the write, not on the verdict, so the counters still partition
            # `considered` — a session that took a turn mid-read was not written off,
            # it was refused, and the next sweep sees it afresh.
            if recorded is SessionWriteResult.UNAVAILABLE:
                result["refused"] += 1
                return stand_down("failure")
            result[
                "evidence_unavailable" if recorded is SessionWriteResult.ACCEPTED else "refused"
            ] += 1
            return None

        # Below the floor on a read that IS whole — a positively-established
        # single-turn session, which ADR-0124 D2 deliberately gives no digest.
        if len(captures) < MIN_TURNS_FOR_DIGEST:
            accepted = await self.memory_service.mark_session_projection_clean(
                session_id,
                expected_ended_at=expected_ended_at,
                generated_at=now,
                trace_id=trace_id,
            )
            if accepted is SessionWriteResult.UNAVAILABLE:
                result["refused"] += 1
                return stand_down("clean")
            result["skipped" if accepted is SessionWriteResult.ACCEPTED else "refused"] += 1
            return None

        outcome = await generate_session_digest(
            captures,
            session_id=session_id,
            ended_at=expected_ended_at,
            trace_id=trace_id,
            tracer=self._tracer,
        )

        if outcome.status is SessionSummaryStatus.FAILED:
            result["failed"] += 1
            denied = outcome.failure_reason is SummaryFailureReason.BUDGET_DENIED
            retry_after = paced(outcome.retry_after)
            recorded = await self.memory_service.record_session_summary_failure(
                session_id,
                expected_ended_at=expected_ended_at,
                failure_reason=(
                    outcome.failure_reason.value if outcome.failure_reason else "unknown"
                ),
                retry_after=retry_after,
                # A denial never reached the model, so it is evidence about the cap and
                # not about this session. Spending the shared counter on it would leave a
                # session that its first genuine deterministic failure retires (FRE-987).
                spend_attempt=not denied,
                trace_id=trace_id,
            )
            if recorded is SessionWriteResult.UNAVAILABLE:
                return stand_down("failure")
            # The cap is exhausted for every session, not just this one.
            return retry_after if denied else None

        if outcome.status is SessionSummaryStatus.SKIPPED_BELOW_FLOOR:
            # Reachable only when the producer declines for its own reasons (the
            # settings guard it re-checks for non-scheduled callers); the turn floor
            # itself is applied above, against a read already proven whole. Advance
            # freshness ONLY — never write label/digest=None over a session that
            # already carries a good digest, and never write a deflated recount over a
            # correct turn_count.
            accepted = await self.memory_service.mark_session_projection_clean(
                session_id,
                expected_ended_at=expected_ended_at,
                generated_at=now,
                trace_id=trace_id,
            )
            written = "clean"
            if accepted is SessionWriteResult.ACCEPTED:
                result["skipped"] += 1
        else:
            accepted = await self.memory_service.write_session_digest(
                session_id,
                expected_ended_at=expected_ended_at,
                generated_at=now,
                turn_count=len(captures),
                label=outcome.label,
                digest=outcome.digest,
                trace_id=trace_id,
            )
            written = "digest"
            if accepted is SessionWriteResult.ACCEPTED:
                result["generated"] += 1

        if accepted is SessionWriteResult.ACCEPTED:
            return None

        result["refused"] += 1
        if accepted is SessionWriteResult.REFUSED:
            # The session took a turn mid-generation. It is dirty again, and the
            # next sweep picks it up — no retry here, which would race the same way.
            # Deliberately NOT paced and deliberately not a stand-down: this is the
            # feature working, and treating a busy session as an outage would let one
            # active conversation pause digests for every other session.
            return None

        # Nothing was persisted. For a generated digest the model call is already paid
        # for and no stamp records that it happened, so an unpaused sweep buys the same
        # digest again on the next tick, and the next, for as long as the store is
        # broken — the failure mode this ticket exists to remove, arriving through the
        # success path (FRE-987 plan review).
        return stand_down(written)

    async def _trigger_consolidation(
        self, *, trace_id: str | None = None, capped: bool = False
    ) -> None:
        """Trigger second brain consolidation and publish consolidation.completed.

        Args:
            trace_id: Trace identifier of the enclosing operation
                (ADR-0074 §I3). Threaded from ``on_request_captured`` or
                minted by ad-hoc callers.
            capped: The upper bound of a local extraction model (FRE-2030): the owner chats
                without a quiet minute, so this pass handles ONE capture between two turns and
                stops when a turn starts. Ignored for a cloud model.
        """
        # Single-flight (FRE-560): the event-driven path can fire on every captured
        # event, so coalesce concurrent triggers into the running pass rather than
        # starting overlapping consolidations over the same on-disk captures.
        if self._consolidation_in_progress:
            self._consolidation_coalesced += 1
            log.debug("consolidation_already_in_progress", trace_id=trace_id)
            # FRE-2030: the running pass may have read its captures before this one was
            # written. Without the mark, that capture would wait for the next event.
            self._memory_work_pending = True
            return

        self._consolidation_in_progress = True
        log.info("consolidation_triggered", trace_id=trace_id)
        local = False

        try:
            local = self.role_runs_locally("entity_extraction")
            limit = 1 if (local and capped) else 50
            # Work that arrives while this pass runs sets the mark again (above and in
            # ``_should_consolidate``). The mark is cleared here, before the pass reads anything.
            self._memory_work_pending = False
            if not self.consolidator:
                self.consolidator = SecondBrainConsolidator()

            # should_pause cooperatively yields to in-flight requests to protect the
            # on-device GPU in the local-inference deployment. In cloud (resource
            # gating off) entity extraction is a cloud API, so there is no GPU to
            # protect — pass None so the pass runs to completion (FRE-560).
            should_pause = (
                (lambda: self._active_request_count > 0)
                if self.resource_gating_enabled and not local
                else None
            )
            # FRE-2030: a local model starts no call while the chat is busy. The pass ends
            # (it does not wait) and the tick starts a new one after the next quiet time. The
            # capped pass stops only for a running turn: it exists for a day with no quiet time.
            should_stop: Callable[[], bool] | None = None
            if local:
                should_stop = (
                    (lambda: self._active_request_count > 0)
                    if capped
                    else (lambda: not self.chat_is_quiet())
                )

            # Consolidate recent captures (up to ``limit``, from the last
            # ``_CONSOLIDATION_LOOKBACK_DAYS`` days)
            result = await self.consolidator.consolidate_recent_captures(
                days=_CONSOLIDATION_LOOKBACK_DAYS,
                limit=limit,
                should_pause=should_pause,
                should_stop=should_stop,
            )

            # Only mark a consolidation interval when real captures were found.
            # If captures_processed=0 the dir was empty (e.g. fresh container startup);
            # leaving last_consolidation=None lets the scheduler retry promptly once
            # captures arrive rather than waiting the full min_consolidation_interval.
            if result.get("captures_processed", 0) > 0:
                self.last_consolidation = datetime.now(timezone.utc)

            self._consolidations_run += 1
            log.info(
                "consolidation_completed",
                **result,
                trace_id=trace_id,
            )
            if local:
                self._note_local_pass(result, limit=limit, trace_id=trace_id)

            # Publish consolidation.completed event (Phase 3, ADR-0041)
            await self._publish_consolidation_completed(result, trace_id=trace_id)

        except Exception as e:
            log.error(
                "consolidation_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            if local:
                # The pass did not finish; what it left stays open for the next one, a quiet
                # time later (a fault of the stores would otherwise repeat every tick).
                self._memory_work_pending = True
                self._memory_retry_not_before = datetime.now(timezone.utc) + timedelta(
                    seconds=settings.second_brain_local_quiet_seconds
                )
        finally:
            self._consolidation_in_progress = False

    def _note_local_pass(self, result: dict[str, Any], *, limit: int, trace_id: str | None) -> None:
        """Decide from the result of a pass of a local model whether more work waits (FRE-2030).

        Args:
            result: The summary of ``consolidate_recent_captures``.
            limit: The capture limit of the pass. A full pass may have left captures unread.
            trace_id: Trace identifier of the pass, for the log line.
        """
        now = datetime.now(timezone.utc)
        self._memory_retry_not_before = None
        if result.get("server_unavailable"):
            # The Mac sleeps or the model is not loaded: wait before the next call, so the
            # failures that the owner alert counts (three in a row) stay few.
            self._memory_retry_not_before = now + timedelta(
                seconds=settings.second_brain_local_retry_seconds
            )
            log.warning(
                "consolidation_retry_scheduled",
                retry_not_before=self._memory_retry_not_before.isoformat(),
                trace_id=trace_id,
            )
        elif result.get("captures_left_open", 0) > 0:
            # A call that returned no usable facts (a counted attempt, the cap of five still
            # applies): do not call again in the next tick.
            self._memory_retry_not_before = now + timedelta(
                seconds=settings.second_brain_local_quiet_seconds
            )
        more = bool(
            result.get("stopped_for_chat")
            or result.get("server_unavailable")
            or result.get("captures_left_open", 0) > 0
            or result.get("captures_processed", 0) >= limit
        )
        if more:
            self._memory_work_pending = True
        # The wait for the upper bound starts again after every pass.
        self._memory_work_since = now if self._memory_work_pending else None

    async def _memory_tick_loop(self) -> None:
        """Start the memory work that waited for the chat to be quiet (FRE-2030).

        The captured event of a turn arrives while the turn still runs, so the event path
        cannot start the pass. This loop does: a short tick looks for pending work and starts
        it when the chat is quiet. One rule for the extraction and the session summary.
        """
        while self.running:
            try:
                await asyncio.sleep(_LOCAL_JOB_TICK_SECONDS)
                if not self.running:
                    break
                await self.run_pending_memory_work()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — a tick must never kill its loop
                log.error(
                    "memory_tick_loop_error",
                    error=str(e),
                    exc_info=True,
                    trace_id=_new_scheduler_trace_id("scheduler.memory_tick"),
                )

    async def run_pending_memory_work(self) -> bool:
        """Start one consolidation pass when work waits and the rule allows it.

        Returns:
            True when a pass ran.
        """
        if not settings.enable_second_brain or not self._memory_work_pending:
            return False
        if self._consolidation_in_progress:
            return False
        if not self.role_runs_locally("entity_extraction"):
            # A cloud model has no chat to wait for: the event path already ran it.
            self._memory_work_pending = False
            return False
        now = datetime.now(timezone.utc)
        if self._memory_retry_not_before is not None and now < self._memory_retry_not_before:
            return False
        trace_id = _new_scheduler_trace_id("scheduler.memory_tick")
        if self.chat_is_quiet(now):
            await self._trigger_consolidation(trace_id=trace_id)
            return True
        if self._wait_is_over(self._memory_work_since, now):
            log.info("consolidation_capped_run", trace_id=trace_id)
            await self._trigger_consolidation(trace_id=trace_id, capped=True)
            return True
        return False

    async def _publish_consolidation_completed(
        self, result: dict[str, Any], *, trace_id: str | None = None
    ) -> None:
        """Publish ``consolidation.completed`` to trigger insights and promotion consumers.

        Args:
            result: Summary dict returned by ``consolidate_recent_captures``.
            trace_id: Trace identifier of the enclosing consolidation
                operation (ADR-0074 §I3). Threaded onto bus-publish status
                logs.
        """
        from personal_agent.events.bus import get_event_bus
        from personal_agent.events.models import (
            STREAM_CONSOLIDATION_COMPLETED,
            ConsolidationCompletedEvent,
        )

        event = ConsolidationCompletedEvent(
            captures_processed=result.get("captures_processed", 0),
            entities_created=result.get("entities_created", 0),
            entities_promoted=result.get("entities_promoted", 0),
            source_component="brainstem.scheduler",
        )
        try:
            await get_event_bus().publish(STREAM_CONSOLIDATION_COMPLETED, event)
            log.debug(
                "consolidation_completed_event_emitted",
                captures_processed=event.captures_processed,
                trace_id=trace_id,
            )
        except Exception as exc:
            log.warning(
                "consolidation_completed_event_publish_failed",
                error=str(exc),
                trace_id=trace_id,
            )

    def _emit_consolidation_health(self, *, now: datetime, trace_id: str | None = None) -> None:
        """Emit a ``consolidation_health`` INFO line when consolidation state changed.

        A perpetually-skipping consolidation scheduler stalled silently for ~15h
        (FRE-560) because skip reasons were debug-only. This surfaces the standing
        counters at INFO, but only when one has moved since the last emit — so an
        idle scheduler stays quiet while a stalled-but-receiving one is loud.

        Args:
            now: Current UTC instant (passed in so the lifecycle loop's clock is reused).
            trace_id: Enclosing lifecycle-iteration trace id (ADR-0074 §I3).
        """
        snap = (
            self._consolidations_run,
            self._consolidation_skips_active,
            self._consolidation_skips_min_interval,
            self._consolidation_coalesced,
        )
        if snap == self._last_health_emit:
            return
        self._last_health_emit = snap
        log.info(
            "consolidation_health",
            consolidations_run=snap[0],
            skips_active_requests=snap[1],
            skips_min_interval=snap[2],
            coalesced=snap[3],
            active_request_count=self._active_request_count,
            consolidation_in_progress=self._consolidation_in_progress,
            seconds_since_last_consolidation=(
                (now - self.last_consolidation).total_seconds() if self.last_consolidation else None
            ),
            last_request_captured_at=(
                self._last_request_captured_at.isoformat()
                if self._last_request_captured_at
                else None
            ),
            scheduler_uptime_s=(
                (now - self._started_at).total_seconds() if self._started_at else None
            ),
            trace_id=trace_id,
        )

    async def _run_weekly_purge_if_due(self, now: datetime) -> None:
        """Run the purge of every file-based data type when this slot has not run (FRE-1994).

        Args:
            now: Current UTC instant.
        """
        if not purge_is_due(self._last_purge_slot, now):
            return
        for data_type in PURGE_DATA_TYPES:
            await self.lifecycler.purge_expired_data(data_type)
        self._last_purge_slot = most_recent_purge_slot(now)

    async def _lifecycle_loop(self) -> None:
        """Run data lifecycle tasks: hourly disk check, daily 2AM archive, weekly Sunday 3AM purge."""
        while self.running:
            root_span_state: RootSpanState | None = None
            iteration_trace_id: str | None = None
            try:
                await asyncio.sleep(LIFECYCLE_CHECK_INTERVAL_SECONDS)

                # ADR-0129 D3 / FRE-1069: root span for this tick — opened after the
                # idle sleep (matching _session_summary_sweep_loop's pattern) so the
                # span measures the tick's actual work, not idle wait time, and
                # opened before the trace-id mint below so it reads this span's
                # identity instead of minting a disconnected one.
                root_span_state = open_root_span("scheduler.lifecycle", tracer=self._tracer)
                iteration_trace_id = _new_scheduler_trace_id("scheduler.lifecycle")

                now = datetime.now(timezone.utc)
                lifecycle_enabled = getattr(settings, "data_lifecycle_enabled", True)

                # Consolidation health (FRE-560): surface a perpetually-skipping
                # scheduler at INFO without DEBUG. Emitted only on state change.
                self._emit_consolidation_health(now=now, trace_id=iteration_trace_id)
                self._note_es_client(iteration_trace_id)

                # Hourly: disk check (and alert if >80%)
                if lifecycle_enabled and (
                    self._last_disk_check is None
                    or (now - self._last_disk_check).total_seconds() >= DISK_CHECK_INTERVAL_SECONDS
                ):
                    await self.lifecycler.check_disk_usage()
                    self._last_disk_check = now

                # Captain's Log ES backfill (FRE-30): periodic replay when ES available
                if self._backfill_es_logger and (
                    self._last_backfill_run is None
                    or (now - self._last_backfill_run).total_seconds() >= BACKFILL_INTERVAL_SECONDS
                ):
                    try:
                        from personal_agent.captains_log.backfill import run_backfill

                        await run_backfill(self._backfill_es_logger)
                        self._last_backfill_run = now
                    except Exception as backfill_err:
                        log.warning(
                            "captains_log_backfill_failed",
                            error=str(backfill_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Hourly: entity + Claim embedding backfill (FRE-659, extended to
                # Claims by FRE-768) — re-embed entities and Claims whose embedding is
                # missing or zero-vectored (baked during an embedder outage) once the
                # embedder is reachable. Idempotent and outage-safe.
                if (
                    self.memory_service is not None
                    and getattr(settings, "embedding_backfill_enabled", True)
                    and (
                        self._last_embedding_backfill_run is None
                        or (now - self._last_embedding_backfill_run).total_seconds()
                        >= EMBEDDING_BACKFILL_INTERVAL_SECONDS
                    )
                ):
                    eb_trace_id = _new_scheduler_trace_id("scheduler.embedding_backfill")
                    try:
                        await self.memory_service.backfill_missing_embeddings(trace_id=eb_trace_id)
                        self._last_embedding_backfill_run = now
                    except Exception as eb_err:
                        log.warning(
                            "embedding_backfill_failed",
                            error=str(eb_err),
                            exc_info=True,
                            trace_id=eb_trace_id,
                        )

                # Hourly: joinability probe (ADR-0074 Phase 5 / FRE-376)
                if self.joinability_probe_enabled and (
                    self._last_joinability_probe_run is None
                    or (now - self._last_joinability_probe_run).total_seconds()
                    >= self.joinability_probe_interval_seconds
                ):
                    try:
                        from personal_agent.observability.joinability.scheduler_runner import (
                            run_scheduled_probe,
                        )

                        await run_scheduled_probe(
                            es_client=cast(
                                "AsyncElasticsearch | None",
                                self._lifecycle_es_client,
                            )
                        )
                        self._last_joinability_probe_run = now
                    except Exception as probe_err:
                        log.warning(
                            "joinability_probe_failed",
                            error=str(probe_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Every minute (FRE-2048; was 5 min), and every minute while 'down': SLM-health monitor
                # (FRE-399 Layer 3 / ADR-0083; ADR-0144 D4 rule 4 / FRE-1435)
                from personal_agent.observability.slm_health.scheduler_runner import (
                    run_scheduled_slm_health_probe,
                    slm_health_probe_interval_s,
                )

                if self.slm_health_probe_enabled and (
                    self._last_slm_health_probe_run is None
                    or (now - self._last_slm_health_probe_run).total_seconds()
                    >= slm_health_probe_interval_s(
                        normal_s=self.slm_health_probe_interval_seconds,
                        down_s=self.slm_health_probe_down_interval_seconds,
                    )
                ):
                    try:
                        await run_scheduled_slm_health_probe(
                            es_client=cast(
                                "AsyncElasticsearch | None",
                                self._lifecycle_es_client,
                            )
                        )
                        self._last_slm_health_probe_run = now
                    except Exception as slm_probe_err:
                        log.warning(
                            "slm_health_probe_failed",
                            error=str(slm_probe_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Hourly: cache-erosion probe (ADR-0078 / FRE-1189). Unlike the
                # joinability/SLM-health runners above, this runner can return None on a
                # recoverable condition (disabled, no ES client) that is not an exception —
                # so the timestamp only advances on a produced doc, not unconditionally.
                if self.cache_erosion_probe_enabled and (
                    self._last_cache_erosion_probe_run is None
                    or (now - self._last_cache_erosion_probe_run).total_seconds()
                    >= self.cache_erosion_probe_interval_seconds
                ):
                    try:
                        from personal_agent.observability.cache_erosion.scheduler_runner import (
                            run_scheduled_cache_erosion_probe,
                        )

                        cache_erosion_doc = await run_scheduled_cache_erosion_probe(
                            es_client=cast(
                                "AsyncElasticsearch | None",
                                self._lifecycle_es_client,
                            )
                        )
                        if cache_erosion_doc is not None:
                            self._last_cache_erosion_probe_run = now
                    except Exception as cache_erosion_err:
                        log.warning(
                            "cache_erosion_probe_failed",
                            error=str(cache_erosion_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Daily: delivery-ratio probe (FRE-1051 / FRE-1189). Same None-vs-exception
                # distinction as cache-erosion above (disabled, no ES client, or Postgres
                # unreachable all return None rather than raising).
                if self.delivery_ratio_probe_enabled and (
                    self._last_delivery_ratio_probe_run is None
                    or (now - self._last_delivery_ratio_probe_run).total_seconds()
                    >= self.delivery_ratio_probe_interval_seconds
                ):
                    try:
                        from personal_agent.observability.delivery_ratio.scheduler_runner import (
                            run_scheduled_delivery_ratio_probe,
                        )

                        delivery_ratio_doc = await run_scheduled_delivery_ratio_probe(
                            es_client=cast(
                                "AsyncElasticsearch | None",
                                self._lifecycle_es_client,
                            )
                        )
                        if delivery_ratio_doc is not None:
                            self._last_delivery_ratio_probe_run = now
                    except Exception as delivery_ratio_err:
                        log.warning(
                            "delivery_ratio_probe_failed",
                            error=str(delivery_ratio_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Hourly: summary of the log events that Elasticsearch rejected (FRE-1899).
                # The runner writes a document on every tick, so a missing document means
                # the monitor did not run.
                if self.es_write_failure_summary_enabled and (
                    self._last_es_write_failure_summary_run is None
                    or (now - self._last_es_write_failure_summary_run).total_seconds()
                    >= self.es_write_failure_summary_interval_seconds
                ):
                    try:
                        from personal_agent.observability.es_write_failures import (
                            run_scheduled_write_failure_summary,
                        )

                        write_failure_doc = await run_scheduled_write_failure_summary(
                            es_client=cast(
                                "AsyncElasticsearch | None",
                                self._lifecycle_es_client,
                            )
                        )
                        if write_failure_doc is not None:
                            self._last_es_write_failure_summary_run = now
                    except Exception as write_failure_err:
                        log.warning(
                            "es_write_failure_summary_failed",
                            error_type=type(write_failure_err).__name__,
                            trace_id=iteration_trace_id,
                        )

                # DomainGuard blocklist warm (FRE-1162) — the request-path hook only
                # ever reads memory now; this periodic job is what keeps that memory
                # fresh, at an interval derived from the guard's TTL (see __init__).
                if (
                    self._last_domain_guard_warm_run is None
                    or (now - self._last_domain_guard_warm_run).total_seconds()
                    >= self.domain_guard_warm_interval_seconds
                ):
                    try:
                        from personal_agent.security import GuardMode, get_domain_guard

                        guard = get_domain_guard()
                        if guard.mode is not GuardMode.OFF:
                            await guard.ensure_loaded()
                        self._last_domain_guard_warm_run = now
                    except Exception as guard_warm_err:
                        log.warning(
                            "domain_guard_warm_failed",
                            error=str(guard_warm_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Daily: schema-reference check (FRE-1897). It reads four stores for about half
                # a minute, so it runs as a background task with its own time limit and never
                # holds up this tick. It runs after the DomainGuard warm above. The first tick
                # after start only decides when the check is due (from the newest result doc),
                # so a restart neither runs it at once nor skips it for good.
                if self.schema_reference_check_enabled:
                    if self._schema_reference_next_run is None:
                        self._schema_reference_next_run = await self._schema_reference_first_due(
                            now, iteration_trace_id
                        )
                    elif (
                        self._schema_reference_check_task is None
                        or self._schema_reference_check_task.done()
                    ) and now >= self._schema_reference_next_run:
                        self._schema_reference_check_task = asyncio.create_task(
                            self._run_schema_reference_check(iteration_trace_id)
                        )

                # Daily at 2 AM UTC: archive old data
                today = now.date()
                if (
                    lifecycle_enabled
                    and now.hour == ARCHIVE_HOUR_UTC
                    and (self._last_archive_date is None or self._last_archive_date != today)
                ):
                    for data_type in (
                        "file_logs",
                        "captains_log_captures",
                        "captains_log_reflections",
                    ):
                        await self.lifecycler.archive_old_data(data_type)
                    self._last_archive_date = today

                # Weekly purge (Sunday 3 AM UTC slot): runs at the next tick when the hour
                # was missed. File-based data types only: ES retention is ILM-managed for
                # every family as of FRE-1036, no client-side sweep left to run.
                year, week, _ = now.isocalendar()
                if lifecycle_enabled:
                    await self._run_weekly_purge_if_due(now)

                # Weekly freshness review (FRE-166 / ADR-0042)
                if (
                    settings.freshness_enabled
                    and self.memory_service is not None
                    and (
                        self._last_freshness_review_week is None
                        or self._last_freshness_review_week != (year, week)
                    )
                ):
                    from personal_agent.brainstem.jobs.freshness_review import (
                        parse_freshness_review_schedule,
                        run_freshness_review,
                    )

                    fr_minute, fr_hour, fr_weekday = parse_freshness_review_schedule(
                        settings.freshness_review_schedule_cron
                    )
                    if (
                        now.weekday() == fr_weekday
                        and now.hour == fr_hour
                        and now.minute == fr_minute
                    ):
                        trace_fb = f"freshness-review-{year}-W{week:02d}"
                        try:
                            await run_freshness_review(self.memory_service, trace_fb)
                        except Exception as fr_err:
                            log.warning(
                                "freshness_review_failed",
                                trace_id=trace_fb,
                                error=str(fr_err),
                                exc_info=True,
                            )
                        self._last_freshness_review_week = (year, week)

                # Daily kg_stats projection (FRE-1210 T6.1) -- a separate job from the
                # weekly freshness review above, not a cadence change to it; see
                # brainstem/jobs/kg_stats_projection.py's module docstring for why.
                if (
                    settings.freshness_enabled
                    and self.memory_service is not None
                    and (
                        self._last_kg_stats_projection_date is None
                        or self._last_kg_stats_projection_date != today
                    )
                ):
                    from personal_agent.brainstem.jobs.kg_stats_projection import (
                        parse_kg_stats_projection_schedule,
                        run_kg_stats_projection,
                    )

                    kg_minute, kg_hour = parse_kg_stats_projection_schedule(
                        settings.kg_stats_projection_schedule_cron
                    )
                    if now.hour == kg_hour and now.minute == kg_minute:
                        trace_kg = f"kg-stats-projection-{today.isoformat()}"
                        try:
                            await run_kg_stats_projection(self.memory_service, trace_kg)
                        except Exception as kg_err:
                            log.warning(
                                "kg_stats_projection_failed",
                                trace_id=trace_kg,
                                error=str(kg_err),
                                exc_info=True,
                            )
                        self._last_kg_stats_projection_date = today

                # Daily Linear feedback polling (ADR-0040 / ADR-0041 Phase 3)
                # Insights and promotion run reactively via consolidation.completed events;
                # feedback poller publishes feedback.received for cg:insights and cg:feedback.
                if (
                    self.feedback_poller is not None
                    and getattr(settings, "feedback_polling_enabled", True)
                    and now.hour == self.feedback_polling_hour_utc
                    and (self._last_feedback_date is None or self._last_feedback_date != today)
                ):
                    feedback_events: list[Any] = []
                    try:
                        feedback_events = await self.feedback_poller.check_for_feedback()
                        if feedback_events:
                            await self.feedback_poller.process_feedback(feedback_events)
                            await self._publish_feedback_events(
                                feedback_events, trace_id=iteration_trace_id
                            )
                        self._last_feedback_date = today
                        log.info(
                            "feedback_polling_completed",
                            events_count=len(feedback_events),
                            trace_id=iteration_trace_id,
                        )
                    except Exception as poll_err:
                        log.warning(
                            "feedback_polling_failed",
                            error=str(poll_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Daily ticket-outcome ingestion (ADR-0105 D7 / FRE-717)
                if (
                    self._linear_client is not None
                    and getattr(settings, "outcome_ingestion_enabled", True)
                    and now.hour == self.outcome_ingestion_hour_utc
                    and (
                        self._last_outcome_ingestion_date is None
                        or self._last_outcome_ingestion_date != today
                    )
                ):
                    try:
                        from personal_agent.brainstem.jobs.outcome_ingestion import (
                            run_outcome_ingestion,
                        )

                        await run_outcome_ingestion(
                            self._linear_client, trace_id=iteration_trace_id
                        )
                        self._last_outcome_ingestion_date = today
                    except Exception as outcome_err:
                        log.warning(
                            "outcome_ingestion_failed",
                            error=str(outcome_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Daily sysgraph maintenance -- VACUUM (ANALYZE) (ADR-0105 D8 / FRE-718)
                if (
                    getattr(settings, "sysgraph_maintenance_enabled", True)
                    and now.hour == self.sysgraph_maintenance_hour_utc
                    and (
                        self._last_sysgraph_maintenance_date is None
                        or self._last_sysgraph_maintenance_date != today
                    )
                ):
                    try:
                        from personal_agent.brainstem.jobs.sysgraph_maintenance import (
                            run_sysgraph_maintenance,
                        )

                        # run_sysgraph_maintenance never raises -- its return value, not an
                        # exception, is how a swallowed internal failure is told apart from a
                        # completed pass. Only advance the date on success, or a failed run
                        # gets marked done for the day and never retried (FRE-718 code review).
                        if await run_sysgraph_maintenance(trace_id=iteration_trace_id):
                            self._last_sysgraph_maintenance_date = today
                    except Exception as maintenance_err:
                        log.warning(
                            "sysgraph_maintenance_failed",
                            error=str(maintenance_err),
                            exc_info=True,
                            trace_id=iteration_trace_id,
                        )

                # Daily quality monitoring (FRE-32)
                if self.quality_monitor_enabled and (
                    now.hour == self.quality_monitor_daily_run_hour_utc
                    and (
                        self._last_quality_check_date is None
                        or self._last_quality_check_date != today
                    )
                ):
                    await self._run_quality_monitoring(trace_id=iteration_trace_id)
                    self._last_quality_check_date = today

            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error(
                    "lifecycle_loop_error",
                    error=str(e),
                    exc_info=True,
                    trace_id=iteration_trace_id,
                )
            finally:
                if root_span_state is not None:
                    close_root_span(*root_span_state)

    async def _publish_feedback_events(
        self, feedback_events: list[Any], *, trace_id: str | None = None
    ) -> None:
        """Publish ``feedback.received`` events for each processed feedback label.

        Args:
            feedback_events: List of ``FeedbackEvent`` dataclasses from the poller.
            trace_id: Trace identifier of the enclosing scheduler iteration
                (ADR-0074 §I3).
        """
        from personal_agent.captains_log.linear_client import (
            extract_issue_identifier_from_description,
        )
        from personal_agent.events.bus import get_event_bus
        from personal_agent.events.models import STREAM_FEEDBACK_RECEIVED, FeedbackReceivedEvent

        bus = get_event_bus()
        for fe in feedback_events:
            fingerprint: str | None = None
            try:
                if self._linear_client is not None:
                    issue = await self._linear_client.get_issue(fe.issue_id)
                    desc = str(issue.get("description") or "")
                    fingerprint = extract_issue_identifier_from_description(desc) or None
            except Exception:
                pass  # fingerprint remains None; event still published without it

            event = FeedbackReceivedEvent(
                issue_id=fe.issue_id,
                issue_identifier=fe.issue_identifier,
                label=fe.label,
                fingerprint=fingerprint,
                source_component="brainstem.scheduler",
            )
            try:
                await bus.publish(STREAM_FEEDBACK_RECEIVED, event)
            except Exception as exc:
                log.warning(
                    "feedback_event_publish_failed",
                    issue_identifier=fe.issue_identifier,
                    label=fe.label,
                    error=str(exc),
                    trace_id=trace_id,
                )

    async def _run_quality_monitoring(self, *, trace_id: str | None = None) -> None:
        """Run quality monitor checks without breaking scheduler loops.

        Args:
            trace_id: Trace identifier of the enclosing scheduler iteration
                (ADR-0074 §I3); when ``None`` a quality-monitor-scoped trace
                is minted so the run log line is still correlated.
        """
        trace_id = trace_id or _new_scheduler_trace_id("scheduler.quality_monitor")
        try:
            await self.quality_monitor.check_entity_extraction_quality(
                days=self.quality_monitor_anomaly_window_days, trace_id=trace_id
            )
        except Exception as e:
            log.warning(
                "quality_monitor_entity_check_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )

        try:
            await self.quality_monitor.check_graph_health(trace_id=trace_id)
        except Exception as e:
            log.warning(
                "quality_monitor_graph_check_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )

        anomalies_count = 0
        try:
            anomalies = await self.quality_monitor.detect_anomalies(
                days=self.quality_monitor_anomaly_window_days, trace_id=trace_id
            )
            anomalies_count = len(anomalies)
            if anomalies and settings.graph_quality_stream_enabled:
                await self._emit_graph_quality_anomalies(anomalies, trace_id=trace_id)
        except Exception as e:
            log.warning(
                "quality_monitor_anomaly_check_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )

        log.info(
            "quality_monitor_run_completed",
            anomalies_count=anomalies_count,
            days=self.quality_monitor_anomaly_window_days,
            trace_id=trace_id,
        )

    async def _emit_graph_quality_anomalies(
        self, anomalies: list[Any], *, trace_id: str | None = None
    ) -> None:
        """Dual-write each anomaly to JSONL and publish a bus event (ADR-0060 §D8 Stream 8).

        Follows ADR-0054 D4 ordering: durable append first, bus publish second.
        Bus failures are logged and swallowed.

        Args:
            anomalies: List of ``Anomaly`` objects from ``detect_anomalies()``.
            trace_id: Trace identifier of the enclosing quality-monitor run
                (ADR-0074 §I3). Stamped onto the per-anomaly ``GraphQualityAnomaly``
                records and bus events so downstream insights consumers can
                join on the same trace.
        """
        import dataclasses
        import json
        from pathlib import Path

        from personal_agent.events.bus import get_event_bus
        from personal_agent.events.models import (
            STREAM_GRAPH_QUALITY_ANOMALY,
            GraphQualityAnomalyEvent,
        )
        from personal_agent.insights.fingerprints import pattern_fingerprint
        from personal_agent.second_brain.quality_monitor import GraphQualityAnomaly

        today = date.today().isoformat()
        output_dir = Path("telemetry/graph_quality")
        output_dir.mkdir(parents=True, exist_ok=True)
        jsonl_path = output_dir / f"GQ-{today}.jsonl"
        bus = get_event_bus()

        # ADR-0074 §I4: ensure a non-None trace_id for the typed event.
        effective_trace_id = trace_id or _new_scheduler_trace_id("graph_quality_anomaly")
        for anomaly in anomalies:
            fp = pattern_fingerprint("graph_quality", anomaly.anomaly_type, anomaly.message)
            gqa = GraphQualityAnomaly(
                fingerprint=fp,
                trace_id=effective_trace_id,
                anomaly_type=anomaly.anomaly_type,
                severity=anomaly.severity,
                message=anomaly.message,
                observed_value=anomaly.observed_value,
                expected_range=anomaly.expected_range,
                metadata=anomaly.metadata,
                observation_date=today,
            )
            # Durable write first (ADR-0054 D4)
            try:
                line = json.dumps(dataclasses.asdict(gqa)) + "\n"
                with jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception as exc:
                log.warning(
                    "graph_quality_anomaly_jsonl_failed",
                    fingerprint=fp,
                    anomaly_type=anomaly.anomaly_type,
                    error=str(exc),
                    trace_id=trace_id,
                )
                continue  # Skip bus publish if durable write failed

            # Bus publish second (ADR-0054 D4)
            try:
                event = GraphQualityAnomalyEvent(
                    fingerprint=fp,
                    anomaly_type=gqa.anomaly_type,
                    severity=gqa.severity,
                    message=gqa.message,
                    observed_value=gqa.observed_value,
                    expected_range=gqa.expected_range,
                    metadata=gqa.metadata,
                    observation_date=gqa.observation_date,
                    source_component="brainstem.scheduler",
                )
                await bus.publish(STREAM_GRAPH_QUALITY_ANOMALY, event)
                log.debug(
                    "graph_quality_anomaly_published",
                    fingerprint=fp,
                    anomaly_type=gqa.anomaly_type,
                    severity=gqa.severity,
                    trace_id=trace_id,
                )
            except Exception as exc:
                log.warning(
                    "graph_quality_anomaly_bus_failed",
                    fingerprint=fp,
                    anomaly_type=anomaly.anomaly_type,
                    error=str(exc),
                    trace_id=trace_id,
                )
