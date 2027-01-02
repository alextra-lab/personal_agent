"""Tests for brainstem scheduler."""

import asyncio
import inspect
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

import personal_agent.brainstem.scheduler as scheduler_module
from personal_agent.brainstem.scheduler import BrainstemScheduler
from personal_agent.brainstem.sensors.metrics_daemon import MetricsSample
from personal_agent.security import GuardMode


@pytest_asyncio.fixture
async def scheduler():
    """Create scheduler instance for testing.

    Patch env-sensitive settings to canonical test values so that tests are
    independent of whatever the local .env has set:
    - resource_gating_enabled=True  → preconditions (idle/CPU/memory) are evaluated
    - idle_time_seconds=300         → 5-minute idle window the tests assume
    - min_interval_seconds=3600     → 1-hour minimum consolidation interval
    """
    with (
        patch.object(scheduler_module.settings, "second_brain_resource_gating_enabled", True),
        patch.object(scheduler_module.settings, "second_brain_idle_time_seconds", 300.0),
        patch.object(scheduler_module.settings, "second_brain_min_interval_seconds", 3600),
        # FRE-2030: these tests describe the host-resource gate of a cloud binding. The rule of
        # a local model is in test_fre2030_quiet_rule.py.
        patch.object(BrainstemScheduler, "role_runs_locally", lambda self, role: False),
    ):
        sched = BrainstemScheduler()
        yield sched
        if sched.running:
            await sched.stop()


@pytest.mark.asyncio
class TestSchedulerInitialization:
    """Test scheduler initialization and configuration."""

    async def test_default_initialization(self, scheduler):
        """Test scheduler initializes with default values."""
        assert not scheduler.running
        assert scheduler.consolidator is None
        assert scheduler.last_consolidation is None
        assert scheduler.last_request_time is None
        assert scheduler.active_request_count == 0

        # Check default thresholds
        assert scheduler.idle_time_seconds == 300  # 5 minutes
        assert scheduler.cpu_threshold == 50.0
        assert scheduler.memory_threshold == 70.0
        assert scheduler.min_consolidation_interval_seconds == 3600  # 1 hour

    async def test_initialization_with_custom_settings(self):
        """Test scheduler respects custom settings."""
        # Need to patch settings at module level before import
        mock_obj = MagicMock()
        mock_obj.second_brain_idle_time_seconds = 600
        mock_obj.second_brain_cpu_threshold = 30.0
        mock_obj.second_brain_memory_threshold = 60.0
        mock_obj.second_brain_min_interval_seconds = 7200

        with patch("personal_agent.brainstem.scheduler.settings", mock_obj):
            sched = BrainstemScheduler()

            assert sched.idle_time_seconds == 600
            assert sched.cpu_threshold == 30.0
            assert sched.memory_threshold == 60.0
            assert sched.min_consolidation_interval_seconds == 7200

            if sched.running:
                await sched.stop()


@pytest.mark.asyncio
class TestSchedulerStartStop:
    """Test scheduler start and stop functionality."""

    async def test_start_scheduler(self, scheduler):
        """Test starting the scheduler."""
        await scheduler.start()

        assert scheduler.running is True

    async def test_start_already_running(self, scheduler):
        """Test starting scheduler when already running does nothing."""
        await scheduler.start()
        assert scheduler.running is True

        # Try to start again
        await scheduler.start()
        assert scheduler.running is True  # Still running

    async def test_stop_scheduler(self, scheduler):
        """Test stopping the scheduler."""
        await scheduler.start()
        assert scheduler.running is True

        await scheduler.stop()
        assert scheduler.running is False

    async def test_stop_not_running(self, scheduler):
        """Test stopping scheduler when not running."""
        assert not scheduler.running
        await scheduler.stop()
        assert not scheduler.running


@pytest.mark.asyncio
class TestRequestRecording:
    """Test request time recording."""

    async def test_notify_request_start_increments_active_count(self, scheduler):
        """Starting a request increments active request count."""
        assert scheduler.active_request_count == 0

        scheduler.notify_request_start()

        assert scheduler.active_request_count == 1

    async def test_notify_request_end_decrements_and_updates_timestamp(self, scheduler):
        """Ending a request decrements active count and updates timestamp."""
        scheduler.notify_request_start()
        before = datetime.now(timezone.utc)

        scheduler.notify_request_end()
        after = datetime.now(timezone.utc)

        assert scheduler.active_request_count == 0
        assert scheduler.last_request_time is not None
        assert before <= scheduler.last_request_time <= after

    async def test_record_request_updates_timestamp(self, scheduler):
        """Test that record_request updates last_request_time."""
        assert scheduler.last_request_time is None

        before = datetime.now(timezone.utc)
        scheduler.record_request()
        after = datetime.now(timezone.utc)

        assert scheduler.last_request_time is not None
        assert before <= scheduler.last_request_time <= after

    async def test_multiple_record_requests(self, scheduler):
        """Test recording multiple requests."""
        scheduler.record_request()
        first_time = scheduler.last_request_time

        await asyncio.sleep(0.01)  # Small delay

        scheduler.record_request()
        second_time = scheduler.last_request_time

        assert second_time > first_time


@pytest.mark.asyncio
class TestConsolidationTriggerConditions:
    """Test conditions for triggering consolidation."""

    async def test_should_consolidate_no_previous_consolidation_no_requests(self, scheduler):
        """Test consolidation allowed when no previous consolidation and no requests."""
        with patch("personal_agent.brainstem.scheduler.settings") as mock_settings:
            mock_settings.enable_second_brain = True

            # Mock resource check to pass
            with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
                mock_metrics.return_value = {
                    "perf_system_cpu_load": 20.0,
                    "perf_system_mem_used": 40.0,
                }

                should = await scheduler._should_consolidate()
                assert should is True

    async def test_should_not_consolidate_when_request_active(self, scheduler):
        """Test consolidation is blocked while a request is in progress."""
        scheduler.notify_request_start()
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            mock_metrics.return_value = {
                "perf_system_cpu_load": 20.0,
                "perf_system_mem_used": 40.0,
            }

            should = await scheduler._should_consolidate()
            assert should is False

    async def test_should_not_consolidate_too_soon_after_last(self, scheduler):
        """Test consolidation blocked if too soon after last consolidation."""
        # Set last consolidation to 30 minutes ago (less than 1 hour minimum)
        scheduler.last_consolidation = datetime.now(timezone.utc) - timedelta(minutes=30)

        should = await scheduler._should_consolidate()
        assert should is False

    async def test_should_consolidate_after_minimum_interval(self, scheduler):
        """Test consolidation allowed after minimum interval."""
        # Set last consolidation to 2 hours ago
        scheduler.last_consolidation = datetime.now(timezone.utc) - timedelta(hours=2)
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            mock_metrics.return_value = {
                "perf_system_cpu_load": 20.0,
                "perf_system_mem_used": 40.0,
            }

            should = await scheduler._should_consolidate()
            assert should is True

    async def test_should_not_consolidate_not_idle_long_enough(self, scheduler):
        """Test consolidation blocked if system not idle long enough."""
        # Last request 2 minutes ago (less than 5 minute idle requirement)
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=2)

        should = await scheduler._should_consolidate()
        assert should is False

    async def test_should_consolidate_after_idle_period(self, scheduler):
        """Test consolidation allowed after sufficient idle time."""
        # Last request 10 minutes ago (more than 5 minute requirement)
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            mock_metrics.return_value = {
                "perf_system_cpu_load": 20.0,
                "perf_system_mem_used": 40.0,
            }

            should = await scheduler._should_consolidate()
            assert should is True

    async def test_should_not_consolidate_cpu_too_high(self, scheduler):
        """Test consolidation blocked if CPU load too high."""
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            # CPU at 60% (above 50% threshold)
            mock_metrics.return_value = {
                "perf_system_cpu_load": 60.0,
                "perf_system_mem_used": 40.0,
            }

            should = await scheduler._should_consolidate()
            assert should is False

    async def test_should_not_consolidate_memory_too_high(self, scheduler):
        """Test consolidation blocked if memory usage too high."""
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            # Memory at 80% (above 70% threshold)
            mock_metrics.return_value = {
                "perf_system_cpu_load": 20.0,
                "perf_system_mem_used": 80.0,
            }

            should = await scheduler._should_consolidate()
            assert should is False

    async def test_should_not_consolidate_on_metrics_error(self, scheduler):
        """Test consolidation blocked if resource metrics fail."""
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_metrics:
            mock_metrics.side_effect = Exception("Metrics collection failed")

            should = await scheduler._should_consolidate()
            assert should is False


@pytest.mark.asyncio
class TestConsolidationExecution:
    """Test consolidation execution."""

    async def test_trigger_consolidation_success(self, scheduler):
        """Test successful consolidation trigger."""
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {
            "captures_processed": 10,
            "entities_extracted": 25,
        }

        with patch("personal_agent.brainstem.scheduler.SecondBrainConsolidator") as mock_class:
            mock_class.return_value = mock_consolidator

            await scheduler._trigger_consolidation()

            # Verify consolidator was created
            assert scheduler.consolidator is not None

            # Verify consolidation was called
            mock_consolidator.consolidate_recent_captures.assert_called_once()
            call_kwargs = mock_consolidator.consolidate_recent_captures.call_args.kwargs
            assert call_kwargs["days"] == 30
            assert call_kwargs["limit"] == 50
            assert callable(call_kwargs["should_pause"])

            # Verify last_consolidation timestamp was updated
            assert scheduler.last_consolidation is not None
            assert (datetime.now(timezone.utc) - scheduler.last_consolidation).total_seconds() < 1

    async def test_trigger_consolidation_reuses_consolidator(self, scheduler):
        """Test that consolidator instance is reused."""
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {"captures_processed": 5}

        scheduler.consolidator = mock_consolidator

        await scheduler._trigger_consolidation()

        # Should reuse existing consolidator
        assert scheduler.consolidator is mock_consolidator
        mock_consolidator.consolidate_recent_captures.assert_called_once()
        call_kwargs = mock_consolidator.consolidate_recent_captures.call_args.kwargs
        assert call_kwargs["days"] == 30
        assert call_kwargs["limit"] == 50
        assert callable(call_kwargs["should_pause"])

    async def test_trigger_consolidation_error_handling(self, scheduler):
        """Test consolidation error handling."""
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.side_effect = Exception(
            "Consolidation failed"
        )

        with patch("personal_agent.brainstem.scheduler.SecondBrainConsolidator") as mock_class:
            mock_class.return_value = mock_consolidator

            # Should not raise exception
            await scheduler._trigger_consolidation()

            # Consolidator should still be set
            assert scheduler.consolidator is not None


@pytest.mark.asyncio
class TestDaemonBackedResourceChecks:
    """Test scheduler consolidation checks with daemon metrics source."""

    async def test_should_consolidate_uses_daemon_latest_without_polling(self, scheduler):
        """When daemon is present, scheduler reads latest sample and skips direct polling."""
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        daemon = MagicMock()
        daemon.get_latest.return_value = MetricsSample(
            timestamp=datetime.now(timezone.utc).timestamp(),
            metrics={
                "perf_system_cpu_load": 10.0,
                "perf_system_mem_used": 20.0,
            },
        )
        scheduler.metrics_daemon = daemon

        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as mock_poll:
            should = await scheduler._should_consolidate()
            assert should is True
            mock_poll.assert_not_called()
            daemon.get_latest.assert_called_once()

    async def test_should_not_consolidate_without_daemon_sample(self, scheduler):
        """When daemon has no sample yet, resource check should fail closed."""
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        daemon = MagicMock()
        daemon.get_latest.return_value = None
        scheduler.metrics_daemon = daemon

        should = await scheduler._should_consolidate()
        assert should is False


@pytest.mark.asyncio
class TestQualityMonitorScheduling:
    """Test quality monitor scheduling and error handling."""

    async def test_lifecycle_loop_triggers_quality_monitor_daily(self, scheduler):
        """Lifecycle loop runs quality monitor once per configured day/hour."""
        scheduler.running = True
        scheduler._last_quality_check_date = None
        scheduler.quality_monitor_daily_run_hour_utc = datetime.now(timezone.utc).hour
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch.object(scheduler, "_run_quality_monitoring", new=AsyncMock()) as mock_quality,
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()
            mock_quality.assert_awaited_once()

    async def test_lifecycle_loop_triggers_sysgraph_maintenance_daily(self, scheduler):
        """Lifecycle loop runs sysgraph maintenance once per configured day/hour (ADR-0105 D8).

        Advances _last_sysgraph_maintenance_date when the job reports success.
        """
        scheduler.running = True
        scheduler._last_sysgraph_maintenance_date = None
        scheduler.sysgraph_maintenance_hour_utc = datetime.now(timezone.utc).hour
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.brainstem.jobs.sysgraph_maintenance.run_sysgraph_maintenance",
                new=AsyncMock(return_value=True),
            ) as mock_maintenance,
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False
            mock_settings.sysgraph_maintenance_enabled = True

            await scheduler._lifecycle_loop()
            mock_maintenance.assert_awaited_once()
            assert scheduler._last_sysgraph_maintenance_date is not None

    async def test_lifecycle_loop_does_not_advance_date_when_maintenance_reports_failure(
        self, scheduler
    ):
        """A failed pass must not be marked done for the day (FRE-718 code review).

        The scheduler previously advanced the date unconditionally, permanently skipping a
        day's maintenance whenever the job swallowed an internal failure.
        """
        scheduler.running = True
        scheduler._last_sysgraph_maintenance_date = None
        scheduler.sysgraph_maintenance_hour_utc = datetime.now(timezone.utc).hour
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.brainstem.jobs.sysgraph_maintenance.run_sysgraph_maintenance",
                new=AsyncMock(return_value=False),
            ) as mock_maintenance,
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False
            mock_settings.sysgraph_maintenance_enabled = True

            await scheduler._lifecycle_loop()
            mock_maintenance.assert_awaited_once()
            assert scheduler._last_sysgraph_maintenance_date is None

    async def test_lifecycle_loop_skips_sysgraph_maintenance_outside_its_hour(self, scheduler):
        """The daily-hour gate does not fire on hours other than the configured one."""
        scheduler.running = True
        scheduler._last_sysgraph_maintenance_date = None
        other_hour = (datetime.now(timezone.utc).hour + 1) % 24
        scheduler.sysgraph_maintenance_hour_utc = other_hour
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.brainstem.jobs.sysgraph_maintenance.run_sysgraph_maintenance",
                new=AsyncMock(),
            ) as mock_maintenance,
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False
            mock_settings.sysgraph_maintenance_enabled = True

            await scheduler._lifecycle_loop()
            mock_maintenance.assert_not_awaited()

    async def test_run_quality_monitoring_continues_after_component_failure(self, scheduler):
        """Quality monitor failures are isolated and do not crash scheduler execution."""
        scheduler.quality_monitor.check_entity_extraction_quality = AsyncMock(
            side_effect=Exception("entity check failed")
        )
        scheduler.quality_monitor.check_graph_health = AsyncMock(return_value=object())
        scheduler.quality_monitor.detect_anomalies = AsyncMock(return_value=[object(), object()])

        await scheduler._run_quality_monitoring()

        scheduler.quality_monitor.check_entity_extraction_quality.assert_awaited_once()
        scheduler.quality_monitor.check_graph_health.assert_awaited_once()
        scheduler.quality_monitor.detect_anomalies.assert_awaited_once()


@pytest.mark.asyncio
class TestConsolidationCloudPath:
    """FRE-560: in cloud (resource_gating_enabled=False) consolidation must fire
    on every captured event regardless of in-flight request count or interval.

    The bug: the active-request gate was a universal guard ahead of the
    resource-gating switch, so the event-driven trigger (published while its own
    request is still in flight) was skipped 100% of the time and the KG write
    pipeline stalled.
    """

    async def test_cloud_consolidates_even_with_active_request(self, scheduler):
        """Gating off + a request in flight + no prior consolidation → True."""
        scheduler.resource_gating_enabled = False
        scheduler.notify_request_start()  # count == 1 (the triggering request)
        assert await scheduler._should_consolidate() is True

    async def test_cloud_ignores_min_interval(self, scheduler):
        """Gating off → the min-interval throttle does not apply (dropped in cloud)."""
        scheduler.resource_gating_enabled = False
        scheduler.last_consolidation = datetime.now(timezone.utc)  # just ran
        assert await scheduler._should_consolidate() is True

    async def test_local_still_blocks_on_active_request(self, scheduler):
        """Gating on → active-request guard still defers (local-MLX unchanged)."""
        scheduler.resource_gating_enabled = True
        scheduler.notify_request_start()
        scheduler.last_request_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        with patch("personal_agent.brainstem.scheduler.poll_system_metrics") as m:
            m.return_value = {"perf_system_cpu_load": 20.0, "perf_system_mem_used": 40.0}
            assert await scheduler._should_consolidate() is False
        assert scheduler._consolidation_skips_active >= 1

    async def test_on_request_captured_triggers_in_cloud(self, scheduler):
        """on_request_captured drains via _trigger_consolidation even mid-request."""
        scheduler.resource_gating_enabled = False
        scheduler.notify_request_start()  # count == 1
        with (
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch.object(scheduler, "_trigger_consolidation", new=AsyncMock()) as mock_trigger,
        ):
            mock_settings.enable_second_brain = True
            await scheduler.on_request_captured(trace_id="t-1", session_id="s-1")
            mock_trigger.assert_awaited_once()
        assert scheduler._last_request_captured_at is not None

    async def test_should_pause_is_none_in_cloud(self, scheduler):
        """Gating off → consolidator runs with should_pause=None (no GPU to protect)."""
        scheduler.resource_gating_enabled = False
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {"captures_processed": 1}
        scheduler.consolidator = mock_consolidator

        await scheduler._trigger_consolidation()

        call_kwargs = mock_consolidator.consolidate_recent_captures.call_args.kwargs
        assert call_kwargs["should_pause"] is None

    async def test_should_pause_callable_in_local_reflects_active_count(self, scheduler):
        """Gating on → should_pause is a callable that is True while a request is active."""
        scheduler.resource_gating_enabled = True
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {"captures_processed": 1}
        scheduler.consolidator = mock_consolidator

        await scheduler._trigger_consolidation()

        should_pause = mock_consolidator.consolidate_recent_captures.call_args.kwargs[
            "should_pause"
        ]
        assert callable(should_pause)
        assert should_pause() is False
        scheduler.notify_request_start()
        assert should_pause() is True

    async def test_single_flight_guard_coalesces(self, scheduler):
        """A second trigger while one is in progress is dropped (and counted)."""
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {"captures_processed": 1}
        scheduler.consolidator = mock_consolidator
        scheduler._consolidation_in_progress = True

        await scheduler._trigger_consolidation()

        mock_consolidator.consolidate_recent_captures.assert_not_called()
        assert scheduler._consolidation_coalesced >= 1

    async def test_consolidation_run_counter_increments(self, scheduler):
        """A completed consolidation increments the run counter."""
        mock_consolidator = AsyncMock()
        mock_consolidator.consolidate_recent_captures.return_value = {"captures_processed": 3}
        scheduler.consolidator = mock_consolidator

        before = scheduler._consolidations_run
        await scheduler._trigger_consolidation()
        assert scheduler._consolidations_run == before + 1
        assert scheduler._consolidation_in_progress is False  # reset in finally

    async def test_health_emit_only_on_state_change(self, scheduler):
        """_emit_consolidation_health logs a consolidation_health line only when counters move."""
        import structlog

        scheduler._created_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        now = datetime.now(timezone.utc)

        with structlog.testing.capture_logs() as cap1:
            scheduler._emit_consolidation_health(now=now, trace_id="h-1")
        health = [e for e in cap1 if e.get("event") == "consolidation_health"]
        assert len(health) == 1
        assert "consolidations_run" in health[0]
        assert "skips_active_requests" in health[0]
        assert "scheduler_uptime_s" in health[0]

        # No change → no emit.
        with structlog.testing.capture_logs() as cap2:
            scheduler._emit_consolidation_health(now=now, trace_id="h-2")
        assert [e for e in cap2 if e.get("event") == "consolidation_health"] == []

        # Counter moves → emit again.
        scheduler._consolidations_run += 1
        with structlog.testing.capture_logs() as cap3:
            scheduler._emit_consolidation_health(now=now, trace_id="h-3")
        assert [e for e in cap3 if e.get("event") == "consolidation_health"]


@pytest.mark.asyncio
class TestDomainGuardWarmScheduling:
    """FRE-1162: DomainGuard blocklist warm moves off the request path onto the scheduler."""

    async def test_start_warms_domain_guard_before_spawning_tasks(self, scheduler):
        """start() warms the guard synchronously — closes the cold-start gap before the
        first _lifecycle_loop tick (~60s later) would otherwise leave early requests
        seeing only the 3-entry bundled fallback.
        """
        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.BLOCKLIST
        mock_guard.ensure_loaded = AsyncMock()

        with patch("personal_agent.security.get_domain_guard", return_value=mock_guard):
            await scheduler.start()

        mock_guard.ensure_loaded.assert_awaited_once()
        assert scheduler._last_domain_guard_warm_run is not None

    async def test_start_skips_domain_guard_warm_in_off_mode(self, scheduler):
        """OFF mode never touches the network, even at startup."""
        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.OFF
        mock_guard.ensure_loaded = AsyncMock()

        with patch("personal_agent.security.get_domain_guard", return_value=mock_guard):
            await scheduler.start()

        mock_guard.ensure_loaded.assert_not_awaited()

    async def test_lifecycle_loop_warms_domain_guard_when_due(self, scheduler):
        """The periodic job calls ensure_loaded() and advances the warm timestamp."""
        scheduler.running = True
        scheduler._last_domain_guard_warm_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.BLOCKLIST
        mock_guard.ensure_loaded = AsyncMock()

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch("personal_agent.security.get_domain_guard", return_value=mock_guard),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_guard.ensure_loaded.assert_awaited_once()
        assert scheduler._last_domain_guard_warm_run is not None

    async def test_lifecycle_loop_skips_domain_guard_warm_when_recent(self, scheduler):
        """Within the interval, the loop does not call ensure_loaded() again."""
        scheduler.running = True
        now = datetime.now(timezone.utc)
        scheduler._last_domain_guard_warm_run = now
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = now

        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.BLOCKLIST
        mock_guard.ensure_loaded = AsyncMock()

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch("personal_agent.security.get_domain_guard", return_value=mock_guard),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_guard.ensure_loaded.assert_not_awaited()

    async def test_lifecycle_loop_skips_domain_guard_warm_in_off_mode(self, scheduler):
        """OFF mode never touches the network from the periodic job either."""
        scheduler.running = True
        scheduler._last_domain_guard_warm_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.OFF
        mock_guard.ensure_loaded = AsyncMock()

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch("personal_agent.security.get_domain_guard", return_value=mock_guard),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_guard.ensure_loaded.assert_not_awaited()

    async def test_lifecycle_loop_domain_guard_warm_survives_failure(self, scheduler):
        """A warm failure is caught, logged, and does not advance the timestamp (retries next tick)."""
        scheduler.running = True
        scheduler._last_domain_guard_warm_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_guard = MagicMock()
        mock_guard.mode = GuardMode.BLOCKLIST
        mock_guard.ensure_loaded = AsyncMock(side_effect=RuntimeError("feed unreachable"))

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch("personal_agent.security.get_domain_guard", return_value=mock_guard),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()  # must not raise

        mock_guard.ensure_loaded.assert_awaited_once()
        assert scheduler._last_domain_guard_warm_run is None

    async def test_domain_guard_warm_interval_derived_from_ttl(self):
        """The warm interval is derived from the configured TTL, not a fixed constant."""
        cases = [(40, 30.0), (800, 200.0), (3600, 300.0)]
        for ttl, expected in cases:
            with patch.object(scheduler_module.settings, "url_guard_cache_ttl_seconds", ttl):
                sched = BrainstemScheduler()
                assert sched.domain_guard_warm_interval_seconds == expected
                if sched.running:
                    await sched.stop()


@pytest.mark.asyncio
class TestCacheErosionScheduling:
    """FRE-1189: cache-erosion probe scheduling (ADR-0078)."""

    async def test_lifecycle_loop_runs_probe_when_due(self, scheduler):
        """The periodic job calls the runner and advances the last-run timestamp."""
        scheduler.running = True
        scheduler._last_cache_erosion_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(return_value=MagicMock())

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.cache_erosion.scheduler_runner.run_scheduled_cache_erosion_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_awaited_once()
        assert scheduler._last_cache_erosion_probe_run is not None

    async def test_lifecycle_loop_skips_probe_when_recent(self, scheduler):
        """Within the interval, the loop does not call the runner again."""
        scheduler.running = True
        now = datetime.now(timezone.utc)
        scheduler._last_cache_erosion_probe_run = now
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = now

        mock_runner = AsyncMock(return_value=MagicMock())

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.cache_erosion.scheduler_runner.run_scheduled_cache_erosion_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_not_awaited()

    async def test_probe_failure_does_not_advance_timestamp(self, scheduler):
        """A runner exception is caught, logged, and does not advance the timestamp."""
        scheduler.running = True
        scheduler._last_cache_erosion_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(side_effect=RuntimeError("es down"))

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.cache_erosion.scheduler_runner.run_scheduled_cache_erosion_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()  # must not raise

        mock_runner.assert_awaited_once()
        assert scheduler._last_cache_erosion_probe_run is None

    async def test_probe_returning_none_does_not_advance_timestamp(self, scheduler):
        """A None return (not an exception) must not advance the timestamp either."""
        scheduler.running = True
        scheduler._last_cache_erosion_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(return_value=None)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.cache_erosion.scheduler_runner.run_scheduled_cache_erosion_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_awaited_once()
        assert scheduler._last_cache_erosion_probe_run is None


@pytest.mark.asyncio
class TestDeliveryRatioScheduling:
    """FRE-1189: delivery-ratio probe scheduling (FRE-1051)."""

    async def test_lifecycle_loop_runs_probe_when_due(self, scheduler):
        """The periodic job calls the runner and advances the last-run timestamp."""
        scheduler.running = True
        scheduler._last_delivery_ratio_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(return_value=MagicMock())

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner.run_scheduled_delivery_ratio_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_awaited_once()
        assert scheduler._last_delivery_ratio_probe_run is not None

    async def test_lifecycle_loop_skips_probe_when_recent(self, scheduler):
        """Within the interval, the loop does not call the runner again."""
        scheduler.running = True
        now = datetime.now(timezone.utc)
        scheduler._last_delivery_ratio_probe_run = now
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = now

        mock_runner = AsyncMock(return_value=MagicMock())

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner.run_scheduled_delivery_ratio_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_not_awaited()

    async def test_probe_failure_does_not_advance_timestamp(self, scheduler):
        """A runner exception is caught, logged, and does not advance the timestamp."""
        scheduler.running = True
        scheduler._last_delivery_ratio_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(side_effect=RuntimeError("pg down"))

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner.run_scheduled_delivery_ratio_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()  # must not raise

        mock_runner.assert_awaited_once()
        assert scheduler._last_delivery_ratio_probe_run is None

    async def test_probe_returning_none_does_not_advance_timestamp(self, scheduler):
        """A transient Postgres-open failure returns None and must not advance the timestamp."""
        scheduler.running = True
        scheduler._last_delivery_ratio_probe_run = None
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        mock_runner = AsyncMock(return_value=None)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner.run_scheduled_delivery_ratio_probe",
                new=mock_runner,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        mock_runner.assert_awaited_once()
        assert scheduler._last_delivery_ratio_probe_run is None


@pytest.mark.asyncio
class TestCacheErosionSettingsWiring:
    """AC-5 corollary: the interval is settings-driven, not just an instance attribute."""

    async def test_enabled_and_interval_come_from_settings(self):
        """Constructing BrainstemScheduler() copies these fields from settings."""
        with (
            patch.object(scheduler_module.settings, "cache_erosion_probe_enabled", False),
            patch.object(scheduler_module.settings, "cache_erosion_probe_interval_seconds", 1234),
        ):
            sched = BrainstemScheduler()
            assert sched.cache_erosion_probe_enabled is False
            assert sched.cache_erosion_probe_interval_seconds == 1234
            if sched.running:
                await sched.stop()


@pytest.mark.asyncio
class TestDeliveryRatioSettingsWiring:
    """AC-5 corollary (see TestCacheErosionSettingsWiring)."""

    async def test_enabled_and_interval_come_from_settings(self):
        """Constructing BrainstemScheduler() copies these fields from settings."""
        with (
            patch.object(scheduler_module.settings, "delivery_ratio_probe_enabled", False),
            patch.object(scheduler_module.settings, "delivery_ratio_probe_interval_seconds", 5678),
        ):
            sched = BrainstemScheduler()
            assert sched.delivery_ratio_probe_enabled is False
            assert sched.delivery_ratio_probe_interval_seconds == 5678
            if sched.running:
                await sched.stop()


@pytest.mark.asyncio
class TestCacheErosionCompressedInterval:
    """AC-1 / AC-3: real BrainstemScheduler, compressed interval, no manual invocation."""

    async def test_compressed_interval_produces_spaced_documents(self, scheduler):
        """Two runs under a compressed interval are spaced by the configured value."""
        from personal_agent.observability.cache_erosion.monitor import ErosionReport

        # Capture the real sleep BEFORE patching asyncio.sleep — calling the patched
        # name from inside its own replacement recurses forever (codex finding 1).
        real_sleep = asyncio.sleep

        scheduler.running = True
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)
        scheduler.cache_erosion_probe_enabled = True
        scheduler.cache_erosion_probe_interval_seconds = 0.2
        scheduler._last_cache_erosion_probe_run = None
        # Isolate the probe under test — every other real (unmocked) periodic job in
        # this loop (joinability, SLM-health, delivery-ratio, DomainGuard warm) adds
        # unpredictable per-tick network/IO overhead that erodes the timing margin
        # below, so disable/pre-satisfy each of them rather than let noise into the
        # measurement.
        scheduler.delivery_ratio_probe_enabled = False
        scheduler.schema_reference_check_enabled = False
        scheduler.joinability_probe_enabled = False
        scheduler.slm_health_probe_enabled = False
        scheduler._last_domain_guard_warm_run = datetime.now(timezone.utc)
        scheduler._lifecycle_es_client = AsyncMock()

        call_times: list[float] = []
        fake_report = ErosionReport(
            computed_at=datetime.now(timezone.utc), results=[], any_eroded=False, threshold=0.9
        )

        async def fake_compute_erosion_report(*args, **kwargs):
            call_times.append(time.monotonic())
            return fake_report

        tick_count = 0

        async def fast_sleep(_seconds: float) -> None:
            nonlocal tick_count
            tick_count += 1
            if tick_count > 15:
                scheduler.running = False
            await real_sleep(0.02)

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=fast_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.cache_erosion.scheduler_runner.compute_erosion_report",
                new=fake_compute_erosion_report,
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        assert len(call_times) >= 2, (
            "the scheduler must invoke the probe with no manual call (AC-1)"
        )
        gap = call_times[1] - call_times[0]
        # Lower-bound only (codex: don't assert an upper bound — slow CI can violate it
        # without a product defect). A comfortable fraction of the configured 0.2s
        # interval — well above a single 0.02s tick's overhead even under load — is
        # enough to show the loop did not fire on every tick regardless of interval
        # (AC-3).
        assert gap >= 0.08


@pytest.mark.asyncio
class TestDeliveryRatioCompressedInterval:
    """AC-1 / AC-3 (see TestCacheErosionCompressedInterval)."""

    async def test_compressed_interval_produces_spaced_documents(self, scheduler):
        """Two runs under a compressed interval are spaced by the configured value."""
        from personal_agent.observability.delivery_ratio.probe import DeliveryReport

        real_sleep = asyncio.sleep

        scheduler.running = True
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)
        scheduler.delivery_ratio_probe_enabled = True
        scheduler.delivery_ratio_probe_interval_seconds = 0.2
        scheduler._last_delivery_ratio_probe_run = None
        # Isolate the probe under test (see TestCacheErosionCompressedInterval for why).
        scheduler.cache_erosion_probe_enabled = False
        scheduler.joinability_probe_enabled = False
        scheduler.slm_health_probe_enabled = False
        scheduler.schema_reference_check_enabled = False
        scheduler._last_domain_guard_warm_run = datetime.now(timezone.utc)
        scheduler._lifecycle_es_client = AsyncMock()

        call_times: list[float] = []
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()
        fake_report = DeliveryReport(since=yesterday, until=yesterday, families=[])
        fake_conn = AsyncMock()

        async def fake_collect_report(*args, **kwargs):
            call_times.append(time.monotonic())
            return fake_report

        tick_count = 0

        async def fast_sleep(_seconds: float) -> None:
            nonlocal tick_count
            tick_count += 1
            if tick_count > 15:
                scheduler.running = False
            await real_sleep(0.02)

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=fast_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner.collect_report",
                new=fake_collect_report,
            ),
            patch(
                "personal_agent.observability.delivery_ratio.scheduler_runner._open_pg_conn",
                new=AsyncMock(return_value=fake_conn),
            ),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False

            await scheduler._lifecycle_loop()

        assert len(call_times) >= 2, (
            "the scheduler must invoke the probe with no manual call (AC-1)"
        )
        gap = call_times[1] - call_times[0]
        assert gap >= 0.08


@pytest.mark.asyncio
class TestSchedulerRootSpans:
    """AC-1/AC-2 (ADR-0129 D3, FRE-1069): each scheduler tick opens exactly one root
    span, and every log record it emits carries that span's identity and ``kind``.
    """

    async def test_lifecycle_loop_opens_exactly_one_root_span_with_full_log_coverage(
        self,
    ) -> None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        from tests._helpers.log_capture import capture_log_records

        provider = TracerProvider()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")

        scheduler = BrainstemScheduler(tracer=tracer)
        scheduler.running = True
        now = datetime.now(timezone.utc)
        # Skip every conditional job this tick — the only guaranteed log line is
        # _emit_consolidation_health, which always fires on the first call
        # (its "only on state change" guard compares against None).
        scheduler._last_disk_check = now
        scheduler._backfill_es_logger = None
        scheduler._last_embedding_backfill_run = now
        scheduler.joinability_probe_enabled = False
        scheduler.slm_health_probe_enabled = False
        scheduler.cache_erosion_probe_enabled = False
        scheduler.delivery_ratio_probe_enabled = False
        scheduler.schema_reference_check_enabled = False
        scheduler._last_domain_guard_warm_run = now
        scheduler._last_freshness_review_week = now.isocalendar()[:2]
        scheduler._last_kg_stats_projection_date = now.date()
        scheduler.feedback_poller = None
        scheduler._linear_client = None
        scheduler.quality_monitor_enabled = False

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch(
                "personal_agent.brainstem.scheduler.asyncio.sleep",
                new=stop_after_first_sleep,
            ),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            capture_log_records() as records,
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.freshness_enabled = False

            await scheduler._lifecycle_loop()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.parent is None
        assert span.attributes is not None
        assert span.attributes["personal_agent.kind"] == "system:scheduler.lifecycle"

        expected_trace_id = format(span.context.trace_id, "032x")
        expected_span_id = format(span.context.span_id, "016x")
        assert records, "expected at least one log record during the lifecycle tick"
        for record in records:
            assert record.get("trace_id") == expected_trace_id
            assert record.get("span_id") == expected_span_id
            assert record.get("kind") == "system:scheduler.lifecycle"

    async def test_session_summary_sweep_loop_opens_exactly_one_root_span(
        self,
    ) -> None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        from tests._helpers.log_capture import capture_log_records

        provider = TracerProvider()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")

        scheduler = BrainstemScheduler(tracer=tracer)
        scheduler.running = True
        # memory_service=None routes run_session_summary_sweep to its real,
        # already-logging "disabled" early return (cheap, deterministic, no
        # substrate needed) rather than mocking the method away entirely.
        scheduler.memory_service = None
        real_sweep = scheduler.run_session_summary_sweep

        async def noop_sleep(_: float) -> None:
            return None

        async def sweep_once_then_stop(*, trace_id: str) -> dict[str, int]:
            # The loop's own "if not self.running: break" runs BEFORE the root span
            # opens — flipping `running` during the sleep mock would exit before a
            # span is ever opened. Flip it here instead, after the span for this
            # iteration has already opened and the real sweep has run.
            result = await real_sweep(trace_id=trace_id)
            scheduler.running = False
            return result

        with (
            patch(
                "personal_agent.brainstem.scheduler.asyncio.sleep",
                new=noop_sleep,
            ),
            patch.object(
                scheduler,
                "run_session_summary_sweep",
                new=sweep_once_then_stop,
            ),
            capture_log_records() as records,
        ):
            await scheduler._session_summary_sweep_loop()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.parent is None
        assert span.attributes is not None
        assert span.attributes["personal_agent.kind"] == "system:scheduler.session_summary"

        expected_trace_id = format(span.context.trace_id, "032x")
        expected_span_id = format(span.context.span_id, "016x")
        assert records, "expected at least one log record during the sweep tick"
        for record in records:
            assert record.get("trace_id") == expected_trace_id
            assert record.get("span_id") == expected_span_id
            assert record.get("kind") == "system:scheduler.session_summary"


@pytest.mark.asyncio
class TestSchemaReferenceCheckScheduling:
    """FRE-1897: the daily schema-reference check runs in the background, not in the tick."""

    _RUNNER = (
        "personal_agent.observability.schema_reference.scheduler_runner."
        "run_scheduled_schema_reference_check"
    )
    _NEWEST = "personal_agent.observability.schema_reference.sink.newest_run_at"
    _START_DELAY = timedelta(seconds=scheduler_module.SCHEMA_REFERENCE_START_DELAY_SECONDS)

    async def _tick(self, scheduler, mock_runner, *, newest=None, newest_error=None, wait=True):
        """Run one lifecycle tick.

        ``newest`` is what the read of the newest result doc returns, ``newest_error`` makes
        that read fail. ``wait`` lets a started check finish while the patches hold.
        """
        scheduler.running = True
        scheduler._backfill_es_logger = None
        scheduler._last_disk_check = datetime.now(timezone.utc)

        async def stop_after_first_sleep(_: float) -> None:
            scheduler.running = False

        with (
            patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
            patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
            patch(self._RUNNER, new=mock_runner),
            patch(self._NEWEST, new=AsyncMock(return_value=newest, side_effect=newest_error)),
        ):
            mock_settings.data_lifecycle_enabled = False
            mock_settings.insights_enabled = False
            await asyncio.wait_for(scheduler._lifecycle_loop(), timeout=5)
            task = scheduler._schema_reference_check_task
            if wait and task is not None:
                await asyncio.wait_for(task, timeout=5)

    @staticmethod
    def _due(scheduler) -> None:
        scheduler._schema_reference_next_run = datetime.now(timezone.utc) - timedelta(seconds=1)

    # -- when the first check is due (the newest result doc decides) --------------------------

    async def test_no_prior_report_runs_after_the_start_delay_not_on_the_first_tick(
        self, scheduler
    ):
        scheduler._lifecycle_es_client = MagicMock()
        scheduler._created_at = (
            datetime.now(timezone.utc) - self._START_DELAY - timedelta(seconds=5)
        )
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner, newest=None)
        mock_runner.assert_not_awaited()
        assert scheduler._schema_reference_check_task is None
        assert scheduler._schema_reference_next_run == scheduler._created_at + self._START_DELAY
        await self._tick(scheduler, mock_runner, newest=None)  # the delay has passed
        mock_runner.assert_awaited_once()

    async def test_a_new_start_waits_for_the_start_delay(self, scheduler):
        scheduler._lifecycle_es_client = MagicMock()
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner, newest=None)
        await self._tick(scheduler, mock_runner, newest=None)
        mock_runner.assert_not_awaited()  # started just now: the delay has not passed

    async def test_a_report_two_hours_old_runs_at_report_plus_interval(self, scheduler):
        scheduler._lifecycle_es_client = MagicMock()
        report = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner, newest=report)
        await self._tick(scheduler, mock_runner, newest=report)
        mock_runner.assert_not_awaited()
        interval = timedelta(seconds=scheduler.schema_reference_check_interval_seconds)
        assert scheduler._schema_reference_next_run == report + interval

    async def test_a_report_thirty_hours_old_runs_after_the_start_delay(self, scheduler):
        scheduler._lifecycle_es_client = MagicMock()
        report = datetime.now(timezone.utc) - timedelta(hours=30)
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner, newest=report)
        mock_runner.assert_not_awaited()
        assert scheduler._schema_reference_next_run == scheduler._created_at + self._START_DELAY

    async def test_a_failed_read_falls_back_to_start_plus_interval(self, scheduler):
        scheduler._lifecycle_es_client = MagicMock()
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner, newest_error=RuntimeError("es down"))
        await self._tick(scheduler, mock_runner, newest_error=RuntimeError("es down"))
        mock_runner.assert_not_awaited()
        interval = timedelta(seconds=scheduler.schema_reference_check_interval_seconds)
        assert scheduler._schema_reference_next_run == scheduler._created_at + interval

    def test_the_first_run_rule_at_the_edge(self):
        now = datetime.now(timezone.utc)
        started = now - timedelta(minutes=1)
        interval = 86400.0
        edge = scheduler_module.schema_reference_first_run(
            newest_run_at=now - timedelta(seconds=interval),
            started_at=started,
            now=now,
            interval_seconds=interval,
        )
        assert edge == started + self._START_DELAY  # exactly one interval old is overdue

    # -- the scan itself ---------------------------------------------------------------------

    async def test_the_first_tick_after_start_does_not_run_it(self, scheduler):
        mock_runner = AsyncMock(return_value=MagicMock())
        await self._tick(scheduler, mock_runner)
        mock_runner.assert_not_awaited()
        assert scheduler._schema_reference_check_task is None

    async def test_runs_when_due_and_schedules_the_next_run_one_interval_on(self, scheduler):
        mock_runner = AsyncMock(return_value=MagicMock())
        self._due(scheduler)
        await self._tick(scheduler, mock_runner)
        mock_runner.assert_awaited_once()
        wait = (scheduler._schema_reference_next_run - datetime.now(timezone.utc)).total_seconds()
        assert wait == pytest.approx(scheduler.schema_reference_check_interval_seconds, abs=60)

    async def test_skips_before_it_is_due(self, scheduler):
        mock_runner = AsyncMock(return_value=MagicMock())
        scheduler._schema_reference_next_run = datetime.now(timezone.utc) + timedelta(minutes=5)
        await self._tick(scheduler, mock_runner)
        mock_runner.assert_not_awaited()

    async def test_a_hanging_scan_does_not_hold_up_the_tick(self, scheduler):
        async def hang(**_: object) -> None:
            await asyncio.Event().wait()

        self._due(scheduler)
        # The tick returns while the scan still runs.
        await self._tick(scheduler, hang, wait=False)
        task = scheduler._schema_reference_check_task
        assert task is not None and not task.done()
        await scheduler.stop()
        assert task.cancelled()

    async def test_a_scan_that_runs_past_its_limit_is_stopped(self, scheduler):
        async def hang(**_: object) -> None:
            await asyncio.Event().wait()

        self._due(scheduler)
        with patch.object(scheduler_module, "SCHEMA_REFERENCE_CHECK_TIMEOUT_SECONDS", 0.05):
            await self._tick(scheduler, hang)
        # No doc: the retry comes after SCHEMA_REFERENCE_RETRY_SECONDS, not on the next tick.
        wait = (scheduler._schema_reference_next_run - datetime.now(timezone.utc)).total_seconds()
        assert wait == pytest.approx(scheduler_module.SCHEMA_REFERENCE_RETRY_SECONDS, abs=60)

    async def test_a_runner_exception_does_not_stop_the_loop_and_retries_later(self, scheduler):
        mock_runner = AsyncMock(side_effect=RuntimeError("store down"))
        self._due(scheduler)
        await self._tick(scheduler, mock_runner)  # must not raise
        mock_runner.assert_awaited_once()
        wait = (scheduler._schema_reference_next_run - datetime.now(timezone.utc)).total_seconds()
        assert wait == pytest.approx(scheduler_module.SCHEMA_REFERENCE_RETRY_SECONDS, abs=60)

    async def test_a_none_return_retries_later(self, scheduler):
        mock_runner = AsyncMock(return_value=None)
        self._due(scheduler)
        await self._tick(scheduler, mock_runner)
        mock_runner.assert_awaited_once()
        wait = (scheduler._schema_reference_next_run - datetime.now(timezone.utc)).total_seconds()
        assert wait == pytest.approx(scheduler_module.SCHEMA_REFERENCE_RETRY_SECONDS, abs=60)

    async def test_a_disabled_check_is_not_called(self, scheduler):
        scheduler.schema_reference_check_enabled = False
        mock_runner = AsyncMock(return_value=MagicMock())
        self._due(scheduler)
        await self._tick(scheduler, mock_runner)
        mock_runner.assert_not_awaited()

    async def test_the_check_comes_after_the_domain_guard_warm(self):
        source = inspect.getsource(BrainstemScheduler._lifecycle_loop)
        assert source.index("_last_domain_guard_warm_run") < source.index(
            "_run_schema_reference_check"
        )


@pytest.mark.asyncio
class TestSchemaReferenceSettingsWiring:
    async def test_enabled_and_interval_come_from_settings(self):
        with (
            patch.object(scheduler_module.settings, "schema_reference_check_enabled", False),
            patch.object(
                scheduler_module.settings, "schema_reference_check_interval_seconds", 7200
            ),
        ):
            sched = BrainstemScheduler()
            assert sched.schema_reference_check_enabled is False
            assert sched.schema_reference_check_interval_seconds == 7200
            if sched.running:
                await sched.stop()
