"""The brainstem scheduler and its monitors follow a late Elasticsearch attach (FRE-1851).

The gateway attaches its Elasticsearch handler in the background when Elasticsearch is not
ready at start (FRE-361). The scheduler used to take the client once, at its own start, and
kept ``None`` for the whole run. These tests start the scheduler with an unconnected handler,
attach it, and check that the next write reaches the new client.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import structlog

import personal_agent.service.app as app_module
from personal_agent.brainstem.scheduler import BrainstemScheduler
from personal_agent.telemetry.es_attach import retry_es_attach
from personal_agent.telemetry.es_handler import ElasticsearchHandler

_RUN_BACKFILL = "personal_agent.captains_log.backfill.run_backfill"


def _attach(handler: ElasticsearchHandler) -> AsyncMock:
    """Make the handler look connected, as a successful ``connect()`` leaves it."""
    client = AsyncMock()
    handler.es_logger.client = client
    handler._connected = True
    return client


@pytest.fixture
def handler(monkeypatch: pytest.MonkeyPatch) -> ElasticsearchHandler:
    """An unconnected handler, installed as the gateway's ``es_handler``."""
    es_handler = ElasticsearchHandler("http://localhost:9201")  # the test stack; nothing connects
    monkeypatch.setattr(app_module, "es_handler", es_handler)
    return es_handler


@pytest.fixture
def scheduler(handler: ElasticsearchHandler) -> BrainstemScheduler:
    """A scheduler built the way the lifespan builds it, with the handler not connected.

    Only the write-failure summary monitor and the backfill are left on, so a tick shows
    what those two do.
    """
    sched = BrainstemScheduler(es_logger_getter=app_module._connected_es_logger)
    sched.joinability_probe_enabled = False
    sched.slm_health_probe_enabled = False
    sched.cache_erosion_probe_enabled = False
    sched.delivery_ratio_probe_enabled = False
    sched.schema_reference_check_enabled = False
    sched._last_domain_guard_warm_run = datetime.now(timezone.utc)
    sched.es_write_failure_summary_enabled = True
    return sched


async def _tick(sched: BrainstemScheduler) -> None:
    """Run exactly one lifecycle tick."""
    sched.running = True
    sched._last_disk_check = datetime.now(timezone.utc)

    async def stop_after_first_sleep(_: float) -> None:
        sched.running = False

    with (
        patch("personal_agent.brainstem.scheduler.asyncio.sleep", new=stop_after_first_sleep),
        patch("personal_agent.brainstem.scheduler.settings") as mock_settings,
    ):
        mock_settings.data_lifecycle_enabled = False
        mock_settings.insights_enabled = False
        await asyncio.wait_for(sched._lifecycle_loop(), timeout=5)


@pytest.mark.asyncio
class TestLateAttach:
    """The scheduler follows a handler that attaches after its start."""

    async def test_monitor_write_reaches_a_client_attached_after_start(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """Monitor write reaches a client attached after start."""
        await _tick(scheduler)  # no client yet: the monitor writes nothing
        assert scheduler._last_es_write_failure_summary_run is None

        client = _attach(handler)  # the background retry succeeds
        await _tick(scheduler)

        client.index.assert_awaited_once()
        assert scheduler._last_es_write_failure_summary_run is not None

    async def test_backfill_reaches_a_logger_attached_after_start(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """Backfill reaches a logger attached after start."""
        scheduler.es_write_failure_summary_enabled = False
        with patch(_RUN_BACKFILL, new=AsyncMock()) as run_backfill:
            await _tick(scheduler)
            run_backfill.assert_not_awaited()

            _attach(handler)
            await _tick(scheduler)

            run_backfill.assert_awaited_once_with(handler.es_logger)

    async def test_the_scheduler_lets_go_of_a_client_the_handler_closed(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """At shutdown the handler closes its client. The scheduler must not keep a copy."""
        _attach(handler)
        assert scheduler._lifecycle_es_client is handler.es_logger.client

        await handler.disconnect()

        assert scheduler._lifecycle_es_client is None
        assert scheduler._backfill_es_logger is None

    async def test_a_client_that_is_not_yet_verified_is_not_used(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """``connect()`` sets the client before ``info()`` answers. Until it answers: no client."""
        handler.es_logger.client = AsyncMock()  # built, not yet verified: _connected is False
        assert scheduler._lifecycle_es_client is None
        assert scheduler._backfill_es_logger is None

    async def test_no_client_logs_nothing_per_tick_and_attach_logs_once(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """No client logs nothing per tick and attach logs once."""
        scheduler.es_write_failure_summary_enabled = False
        with structlog.testing.capture_logs() as cap, patch(_RUN_BACKFILL, new=AsyncMock()):
            await _tick(scheduler)
            await _tick(scheduler)
            _attach(handler)
            await _tick(scheduler)
            await _tick(scheduler)

        names = [e["event"] for e in cap if str(e["event"]).startswith("brainstem_es_client")]
        assert names == ["brainstem_es_client_attached"]

    async def test_the_real_retry_attach_reaches_the_scheduler(
        self, scheduler: BrainstemScheduler, handler: ElasticsearchHandler
    ) -> None:
        """The path of production: ``retry_es_attach`` connects the handler, the tick then writes."""
        client = AsyncMock()
        attempts = 0

        async def connect() -> bool:
            nonlocal attempts
            attempts += 1
            if attempts < 3:  # Elasticsearch is still down for two tries
                return False
            handler.es_logger.client = client
            return True

        async def no_sleep(_: float) -> None:
            return None

        async def wired(_: ElasticsearchHandler) -> None:
            return None

        with patch.object(handler.es_logger, "connect", new=connect):
            attached = await retry_es_attach(handler, wired, delays=(0, 0, 0, 0), sleep=no_sleep)
        assert attached is True
        assert handler._connected is True

        await _tick(scheduler)

        client.index.assert_awaited_once()

    async def test_a_static_client_still_works(self) -> None:
        """The arguments of the old form are kept: a caller that passes a client gets it."""
        client = AsyncMock()
        sched = BrainstemScheduler(lifecycle_es_client=client)
        assert sched._lifecycle_es_client is client


class TestGetter:
    """The getter that the lifespan hands to the scheduler."""

    def test_no_handler_gives_no_logger(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No handler gives no logger."""
        monkeypatch.setattr(app_module, "es_handler", None)
        assert app_module._connected_es_logger() is None

    def test_an_unconnected_handler_gives_no_logger(self, handler: ElasticsearchHandler) -> None:
        """An unconnected handler gives no logger."""
        assert app_module._connected_es_logger() is None

    def test_a_connected_handler_gives_its_logger(self, handler: ElasticsearchHandler) -> None:
        """A connected handler gives its logger."""
        _attach(handler)
        assert app_module._connected_es_logger() is handler.es_logger


def test_the_lifespan_builds_the_scheduler_with_the_getter() -> None:
    """The lifespan has no test of its own: guard the one argument that this fix hangs on."""
    tree = ast.parse(inspect.getsource(app_module.lifespan).lstrip())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "BrainstemScheduler"
    ]
    assert len(calls) == 1
    keywords = {kw.arg: kw.value for kw in calls[0].keywords}
    getter = keywords.get("es_logger_getter")
    assert isinstance(getter, ast.Name) and getter.id == "_connected_es_logger"
    assert "lifecycle_es_client" not in keywords  # a copy taken at start is the defect
    assert "backfill_es_logger" not in keywords
