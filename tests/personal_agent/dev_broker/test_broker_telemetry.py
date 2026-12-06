# ruff: noqa: D101, D102, D103
"""What the broker ships to Elasticsearch (FRE-1831): only events of numbers and ids."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from personal_agent.dev_broker import server
from personal_agent.dev_broker.telemetry import BrokerEventFilter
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
            "dev_broker_settled",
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
        ],
    )
    def test_it_stops_every_other_event(self, event: str) -> None:
        assert not BrokerEventFilter().filter(_record(event))

    def test_it_stops_a_record_with_no_event_dict(self) -> None:
        plain = logging.LogRecord("x", logging.INFO, __file__, 1, "plain text", None, None)
        assert not BrokerEventFilter().filter(plain)
        assert not BrokerEventFilter().filter(_record(None))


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
