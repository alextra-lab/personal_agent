"""The background retry of the Elasticsearch attach, and what a late attach wires (FRE-361)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from personal_agent.telemetry.es_attach import ES_ATTACH_DELAYS, retry_es_attach


class _Handler:
    """A handler whose ``connect()`` answers from a script."""

    def __init__(self, answers: list[bool]) -> None:
        self._answers = list(answers)
        self.connects = 0
        self.quiet: list[bool] = []

    async def connect(self, *, log_failure: bool = True) -> bool:
        self.connects += 1
        self.quiet.append(not log_failure)
        return self._answers.pop(0)


async def _no_sleep(_: float) -> None:
    return None


class TestRetry:
    @pytest.mark.asyncio
    async def test_retries_until_connected_then_wires_once(self) -> None:
        handler = _Handler([False, False, True])
        waits: list[float] = []
        wired: list[object] = []

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        async def on_attached(h: Any) -> None:
            wired.append(h)

        ok = await retry_es_attach(handler, on_attached, delays=(1.0, 2.0, 4.0, 8.0), sleep=sleep)  # type: ignore[arg-type]
        assert ok is True
        assert handler.connects == 3
        assert waits == [1.0, 2.0, 4.0]
        assert wired == [handler]

    @pytest.mark.asyncio
    async def test_goes_on_every_minute_after_the_list_and_wires_at_the_end(self) -> None:
        """FRE-1851: the list ends the fast tries, not the retries."""
        handler = _Handler([False] * 6 + [True])
        waits: list[float] = []
        wired: list[object] = []

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        async def on_attached(h: Any) -> None:
            wired.append(h)

        ok = await retry_es_attach(handler, on_attached, delays=(1.0, 2.0, 3.0), sleep=sleep)  # type: ignore[arg-type]
        assert ok is True
        assert handler.connects == 7
        assert waits == [1.0, 2.0, 3.0, 60.0, 60.0, 60.0, 60.0]
        assert wired == [handler]

    @pytest.mark.asyncio
    async def test_after_the_list_there_is_one_line_that_says_it_goes_on_and_no_line_per_try(
        self,
    ) -> None:
        """The list ends with one line that says the retry goes on. Then each try is quiet."""
        from tests._helpers.log_capture import capture_log_records

        handler = _Handler([False] * 3 + [False] * 20 + [True])

        async def on_attached(_: Any) -> None:
            return None

        with capture_log_records() as records:
            ok = await retry_es_attach(
                handler,  # type: ignore[arg-type]
                on_attached,
                delays=(1.0, 2.0, 3.0),
                sleep=_no_sleep,
            )
        assert ok is True
        events = [r.get("event") for r in records]
        assert events.count("elasticsearch_attach_continuing") == 1
        assert events.count("elasticsearch_attach_retry_succeeded") == 1
        assert "elasticsearch_attach_gave_up" not in events
        # Nothing else is logged for the 20 quiet tries (the handler is the stub, so its own
        # failure line is not here: the next test checks that it is told to stay quiet).
        assert len(records) == 2
        assert handler.quiet == [False, False, False] + [True] * 21

    @pytest.mark.asyncio
    async def test_a_raised_error_after_the_list_is_not_logged_per_try(self) -> None:
        """A raised error in the quiet phase adds no line."""
        from tests._helpers.log_capture import capture_log_records

        class _AlwaysRaising(_Handler):
            async def connect(self, *, log_failure: bool = True) -> bool:
                self.connects += 1
                if self.connects > 10:
                    return True
                raise ConnectionError("refused")

        handler = _AlwaysRaising([])

        async def on_attached(_: Any) -> None:
            return None

        with capture_log_records() as records:
            await retry_es_attach(handler, on_attached, delays=(1.0,), sleep=_no_sleep)  # type: ignore[arg-type]
        events = [r.get("event") for r in records]
        assert events.count("elasticsearch_attach_retry_failed") == 1  # the one try in the list

    @pytest.mark.asyncio
    async def test_cancel_stops_it_in_the_wait_and_it_does_not_try_again(self) -> None:
        """The lifespan cancels the task at shutdown. A cancel during a wait ends it cleanly."""
        handler = _Handler([False] * 50)
        gate = asyncio.Event()
        waits = 0

        async def sleep(_: float) -> None:
            nonlocal waits
            waits += 1
            if waits > 3:  # in the steady phase
                await gate.wait()

        async def on_attached(_: Any) -> None:
            raise AssertionError("must not wire")

        task = asyncio.create_task(
            retry_es_attach(handler, on_attached, delays=(1.0, 2.0), sleep=sleep)  # type: ignore[arg-type]
        )
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done()
        connects = handler.connects
        task.cancel()
        results = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        await asyncio.sleep(0)
        assert handler.connects == connects  # no try after the cancel

    @pytest.mark.asyncio
    async def test_a_wiring_failure_after_the_list_still_ends_the_task(self) -> None:
        """A wiring failure after the list still ends the task."""
        handler = _Handler([False, False, True])

        async def on_attached(_: Any) -> None:
            raise RuntimeError("wiring broke")

        ok = await retry_es_attach(handler, on_attached, delays=(1.0,), sleep=_no_sleep)  # type: ignore[arg-type]
        assert ok is False
        assert handler.connects == 3

    @pytest.mark.asyncio
    async def test_a_wiring_failure_is_logged_and_does_not_kill_the_task(self) -> None:
        handler = _Handler([True])

        async def on_attached(_: Any) -> None:
            raise RuntimeError("wiring broke")

        ok = await retry_es_attach(handler, on_attached, delays=(1.0,), sleep=_no_sleep)  # type: ignore[arg-type]
        assert ok is False

    @pytest.mark.asyncio
    async def test_a_connect_that_raises_is_logged_by_type_and_the_retries_go_on(self) -> None:
        """A raised error ends one try, not the task. Its text (it may hold a URL) is not logged."""
        from tests._helpers.log_capture import capture_log_records

        class _Raising(_Handler):
            async def connect(self, *, log_failure: bool = True) -> bool:
                self.connects += 1
                if self.connects == 1:
                    raise ConnectionError("http://user:hunter2-secret@es:9200 refused")
                return True

        handler = _Raising([])
        wired: list[object] = []

        async def on_attached(h: Any) -> None:
            wired.append(h)

        with capture_log_records() as records:
            ok = await retry_es_attach(
                handler,  # type: ignore[arg-type]
                on_attached,
                delays=(1.0, 2.0),
                sleep=_no_sleep,
            )
        assert ok is True
        assert wired == [handler]
        failed = [r for r in records if r.get("event") == "elasticsearch_attach_retry_failed"]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "ConnectionError"
        assert "hunter2-secret" not in str(records)

    @pytest.mark.asyncio
    async def test_waits_before_the_first_retry(self) -> None:
        """The caller made the first attempt, so a retry never fires at once."""
        handler = _Handler([True])
        waits: list[float] = []

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        async def on_attached(_: Any) -> None:
            return None

        await retry_es_attach(handler, on_attached, delays=(2.0, 4.0), sleep=sleep)  # type: ignore[arg-type]
        assert waits == [2.0]

    def test_the_delays_end_the_retries_like_the_broker(self) -> None:
        from personal_agent.dev_broker.server import ES_ATTACH_DELAYS as BROKER_DELAYS

        assert ES_ATTACH_DELAYS == BROKER_DELAYS

    @pytest.mark.asyncio
    async def test_the_task_does_not_block_its_caller(self) -> None:
        """Started as a task, the retry returns control at once (startup never waits)."""
        gate = asyncio.Event()

        async def sleep(_: float) -> None:
            await gate.wait()

        handler = _Handler([True])

        async def on_attached(_: Any) -> None:
            return None

        task = asyncio.create_task(
            retry_es_attach(handler, on_attached, delays=(60.0,), sleep=sleep)  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
        assert not task.done()
        assert handler.connects == 0
        gate.set()
        assert await task is True


class TestLateAttachWiring:
    @pytest.mark.asyncio
    async def test_wire_es_handler_does_everything_a_first_attach_does(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.captains_log import capture as capture_module
        from personal_agent.captains_log import manager as manager_module
        from personal_agent.service import app as app_module

        calls: list[str] = []
        monkeypatch.setattr(
            app_module, "add_elasticsearch_handler", lambda h: calls.append("logging")
        )
        monkeypatch.setattr(app_module, "set_es_indexer", lambda i: calls.append("indexer"))
        monkeypatch.setattr(app_module, "build_es_indexer_from_handler", lambda h: object())
        monkeypatch.setattr(
            capture_module, "set_default_es_handler", lambda h: calls.append("capture")
        )
        monkeypatch.setattr(
            manager_module.CaptainLogManager,
            "set_default_es_handler",
            staticmethod(lambda h: calls.append("manager")),
        )
        backfilled: list[object] = []

        async def fake_backfill(logger: object) -> None:
            backfilled.append(logger)

        from personal_agent.captains_log import backfill as backfill_module

        monkeypatch.setattr(backfill_module, "run_backfill", fake_backfill)
        es_logger = SimpleNamespace(client=object())
        handler = SimpleNamespace(es_logger=es_logger)
        app = SimpleNamespace(state=SimpleNamespace())

        await app_module._wire_es_handler(app, handler)  # type: ignore[arg-type]
        await asyncio.sleep(0)

        assert calls == ["logging", "indexer", "capture", "manager"]
        assert app.state.es_client is es_logger.client
        assert backfilled == [es_logger]

    def test_the_lifespan_refuses_a_cloud_gateway_without_a_credential_before_any_store(
        self,
    ) -> None:
        """The check runs first in the lifespan, so no store is touched on a refusal."""
        import inspect

        from personal_agent.service import app as app_module

        source = inspect.getsource(app_module.lifespan)
        check = source.index("require_es_credentials(settings)")
        assert check < source.index("prepare_workspace")
        assert check < source.index("ElasticsearchHandler(")

    def test_the_lifespan_retries_in_the_background_and_cancels_on_shutdown(self) -> None:
        import inspect

        from personal_agent.service import app as app_module

        source = inspect.getsource(app_module.lifespan)
        assert "retry_es_attach(" in source
        assert "asyncio.create_task(\n                retry_es_attach" in source
        assert "es_attach_task.cancel()" in source

    def test_the_lifespan_ends_the_retry_before_it_tears_anything_down(self) -> None:
        """FRE-1851: the retry can run for the whole life of the process now.

        A late attach that lands in the middle of the shutdown would wire a handler, and start a
        backfill, over components that are being stopped. So the task ends first.
        """
        import inspect

        from personal_agent.service import app as app_module

        source = inspect.getsource(app_module.lifespan)
        shutdown = source[source.index('log.info("service_shutting_down")') :]
        assert shutdown.index("es_attach_task.cancel()") < shutdown.index("scheduler.stop()")
