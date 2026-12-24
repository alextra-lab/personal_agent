# ruff: noqa: D101, D102, D103
"""What the broker ships to Elasticsearch (FRE-1831): only events of numbers and ids."""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from personal_agent.dev_broker import server
from personal_agent.dev_broker.telemetry import SHIPPED_EVENTS, BrokerEventFilter
from personal_agent.telemetry.vocabulary import validate_document


def _record(event: object, **extra: Any) -> logging.LogRecord:
    """A record as the structlog formatter hands it to a handler: the event dict is ``msg``."""
    msg = {"event": event, **extra} if event is not None else {"other": 1}
    return logging.LogRecord("personal_agent.x", logging.INFO, __file__, 1, msg, None, None)


class TestTheFilter:
    @pytest.mark.parametrize(
        "event",
        [
            "dev_job_model_call",
            "dev_broker_settle_failed",
            "dev_broker_reserved",
            "model_call_completed",
            "model_call_started",
        ],
    )
    def test_it_passes_the_call_events(self, event: str) -> None:
        assert BrokerEventFilter().filter(_record(event))

    @pytest.mark.parametrize(
        "event",
        [
            # The client's failure line holds the text of a provider's error, which can echo a
            # request and so the files in it.
            "litellm_request_failed",
            "cost_record_failed",
            "litellm_commit_failed",
            "elasticsearch_connected",
            "uvicorn_access",
            "",
            # N5: a prefix is not enough. A name that is not on the list stays on the console.
            "dev_broker_a_later_event",
            "dev_job_a_later_event",
            "dev_broker_",
            "dev_job_model_call_x",
        ],
    )
    def test_it_stops_every_other_event(self, event: str) -> None:
        assert not BrokerEventFilter().filter(_record(event))

    def test_it_stops_a_record_with_no_event_dict(self) -> None:
        plain = logging.LogRecord("x", logging.INFO, __file__, 1, "plain text", None, None)
        assert not BrokerEventFilter().filter(plain)
        assert not BrokerEventFilter().filter(_record(None))


_BROKER_SRC = Path(__file__).parents[3] / "src" / "personal_agent" / "dev_broker"
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


def _log_calls() -> list[tuple[str, str, ast.Call]]:
    """Every ``log.<level>(...)`` call in the broker package: file, event name, call."""
    found: list[tuple[str, str, ast.Call]] = []
    for path in sorted(_BROKER_SRC.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "log"
                and node.func.attr in _LOG_METHODS
                and node.args
            ):
                first = node.args[0]
                name = first.value if isinstance(first, ast.Constant) else "<computed>"
                found.append((path.name, str(name), node))
    return found


class TestWhatAShippedEventHolds:
    def test_the_scan_finds_the_broker_events(self) -> None:
        names = {name for _, name, _ in _log_calls()}
        assert {"dev_job_model_call", "dev_broker_settle_failed", "dev_broker_started"} <= names

    def test_no_broker_event_carries_the_text_of_an_exception(self) -> None:
        """N5: ``error=str(exc)`` can hold a provider's answer, which can echo a request."""
        offenders = [
            f"{file}:{call.lineno} {name}"
            for file, name, call in _log_calls()
            for keyword in call.keywords
            if keyword.arg in ("error", "error_message", "exc_info", "detail")
        ]
        assert offenders == []

    def test_every_listed_name_is_one_that_the_broker_emits_or_a_client_event(self) -> None:
        emitted = {name for _, name, _ in _log_calls()}
        # The ledger names its refusal event from the reason; the client emits the two call events.
        emitted |= {"dev_broker_budget_step", "dev_broker_cap_busy"}
        emitted |= {"model_call_started", "model_call_completed"}
        assert SHIPPED_EVENTS - emitted == set()

    def test_every_literal_broker_event_is_decided(self) -> None:
        """A new ``dev_broker_*`` event is console-only until it is listed: say so here."""
        # The probes note (FRE-1864) is a start-up line for the console, before the handler is up.
        console_only = {
            "dev_broker_es_unavailable",
            "dev_broker_es_attach_continuing",
            "dev_broker_egress_probes_dropped",
            # FRE-1988: the owner's edits, read from the view. Parameter names and a class name.
            "dev_broker_overrides_loaded",
            "dev_broker_overrides_unread",
        }
        literal = {
            name for _, name, _ in _log_calls() if name.startswith(("dev_broker_", "dev_job_"))
        }
        assert literal - SHIPPED_EVENTS - console_only == set()


class TestTheVocabulary:
    def test_the_guard_has_teeth(self) -> None:
        """A retired field name raises under test, so the call event test below proves something."""
        with pytest.raises(ValueError):
            validate_document({"@timestamp": "t", "event_type": "e", "latency_ms": 5})


@pytest.mark.asyncio
class TestAttach:
    async def test_it_attaches_the_handler_behind_the_filter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.telemetry import es_handler as es_module

        attached: list[logging.Handler] = []

        async def connect(self: Any) -> bool:
            return True

        monkeypatch.setattr(es_module.ElasticsearchHandler, "connect", connect)
        monkeypatch.setattr("personal_agent.telemetry.add_elasticsearch_handler", attached.append)

        handler = await server.attach_es_handler("http://elasticsearch:9200", "agent-logs")

        assert handler is not None
        assert attached == [handler]
        assert any(isinstance(f, BrokerEventFilter) for f in handler.filters)

    async def test_an_unreachable_elasticsearch_leaves_the_broker_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.telemetry import es_handler as es_module

        async def connect(self: Any) -> bool:
            return False

        monkeypatch.setattr(es_module.ElasticsearchHandler, "connect", connect)

        assert await server.attach_es_handler("http://elasticsearch:9200", "agent-logs") is None


@pytest.mark.asyncio
class TestTheAttachIsRetried:
    """N3: Elasticsearch that is not ready at broker start must not leave the broker blind."""

    async def test_it_retries_until_elasticsearch_answers_with_a_bounded_backoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers: list[object | None] = [None, None, object()]
        calls: list[str] = []

        async def attach(url: str, prefix: str) -> Any:
            calls.append(url)
            return answers.pop(0)

        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(server, "attach_es_handler", attach)

        handler = await server.attach_es_with_retry(
            "http://es", "agent-logs", delays=(1.0, 2.0, 4.0, 8.0), sleep=sleep
        )

        assert handler is not None
        assert len(calls) == 3
        assert slept == [1.0, 2.0]

    async def test_it_goes_on_every_minute_after_the_list_and_attaches_at_the_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FRE-1851: the list ends the fast tries, not the retries."""
        handler = object()
        answers: list[Any] = [None] * 6 + [handler]
        quiet: list[bool] = []

        async def attach(url: str, prefix: str, *, quiet_failure: bool = False) -> Any:
            quiet.append(quiet_failure)
            return answers.pop(0)

        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(server, "attach_es_handler", attach)

        assert (
            await server.attach_es_with_retry("http://es", "p", delays=(1.0, 2.0), sleep=sleep)
            is handler
        )
        assert slept == [1.0, 2.0, 60.0, 60.0, 60.0, 60.0]
        assert quiet == [False, False, False, True, True, True, True]

    async def test_after_the_list_it_says_once_that_it_goes_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._helpers.log_capture import capture_log_records

        answers: list[Any] = [None] * 12 + [object()]

        async def attach(url: str, prefix: str, *, quiet_failure: bool = False) -> Any:
            return answers.pop(0)

        async def sleep(seconds: float) -> None:
            return None

        monkeypatch.setattr(server, "attach_es_handler", attach)
        with capture_log_records() as records:
            await server.attach_es_with_retry("http://es", "p", delays=(1.0, 2.0), sleep=sleep)
        events = [r.get("event") for r in records]
        assert events.count("dev_broker_es_attach_continuing") == 1
        assert "dev_broker_es_gave_up" not in events

    async def test_a_cancel_ends_the_endless_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def attach(url: str, prefix: str, *, quiet_failure: bool = False) -> None:
            return None

        async def sleep(seconds: float) -> None:
            await asyncio.sleep(0)

        monkeypatch.setattr(server, "attach_es_handler", attach)
        task = asyncio.create_task(
            server.attach_es_with_retry("http://es", "p", delays=(1.0,), sleep=sleep)
        )
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        results = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)

    async def test_a_quiet_attach_does_not_log_the_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._helpers.log_capture import capture_log_records

        class _Handler:
            def __init__(self, *a: Any, **k: Any) -> None:
                self.seen: list[bool] = []

            async def connect(self, *, log_failure: bool = True) -> bool:
                self.seen.append(log_failure)
                return False

        monkeypatch.setattr("personal_agent.telemetry.es_handler.ElasticsearchHandler", _Handler)
        with capture_log_records() as records:
            assert await server.attach_es_handler("http://es", "p", quiet_failure=True) is None
            assert await server.attach_es_handler("http://es", "p") is None
        events = [r.get("event") for r in records]
        assert events == ["dev_broker_es_unavailable"]  # only the loud one

    def test_the_default_backoff_is_bounded(self) -> None:
        delays = server.ES_ATTACH_DELAYS
        assert 3 <= len(delays) <= 20
        assert max(delays) <= 60.0
        assert sum(delays) <= 15 * 60

    async def test_starting_it_does_not_wait_for_elasticsearch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entered = asyncio.Event()
        never = asyncio.Event()

        async def attach(url: str, prefix: str) -> Any:
            entered.set()
            await never.wait()  # Elasticsearch never answers

        monkeypatch.setattr(server, "attach_es_handler", attach)

        task = server.start_es_attach("http://es", "agent-logs")
        try:
            # The start returned at once, and the attach runs in the background.
            assert not task.done()
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
