"""FRE-1851: a connect that is a retry in an outage can be told to stay quiet."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests._helpers.log_capture import capture_log_records

from personal_agent.telemetry.es_handler import ElasticsearchHandler
from personal_agent.telemetry.es_logger import ElasticsearchLogger


def _failing_client() -> MagicMock:
    client = MagicMock()
    client.info = AsyncMock(side_effect=ConnectionError("refused"))
    client.close = AsyncMock()
    return client


@pytest.mark.asyncio
async def test_a_failed_connect_logs_the_failure_by_default() -> None:
    """The first try says why it failed."""
    es_logger = ElasticsearchLogger("http://localhost:9201")
    with (
        patch("personal_agent.telemetry.es_client.build_es_client", return_value=_failing_client()),
        capture_log_records() as records,
    ):
        assert await es_logger.connect() is False
    assert [r.get("event") for r in records].count("elasticsearch_connection_failed") == 1


@pytest.mark.asyncio
async def test_a_quiet_failed_connect_logs_nothing_and_still_closes_the_client() -> None:
    """A retry in a long outage adds no line per try, and it does not leak the client."""
    es_logger = ElasticsearchLogger("http://localhost:9201")
    client = _failing_client()
    with (
        patch("personal_agent.telemetry.es_client.build_es_client", return_value=client),
        capture_log_records() as records,
    ):
        assert await es_logger.connect(log_failure=False) is False
    assert "elasticsearch_connection_failed" not in [r.get("event") for r in records]
    client.close.assert_awaited_once()
    assert es_logger.client is None


@pytest.mark.asyncio
async def test_the_handler_passes_the_quiet_flag_on() -> None:
    """The handler hands the flag to its logger."""
    handler = ElasticsearchHandler("http://localhost:9201")
    with patch.object(handler.es_logger, "connect", new=AsyncMock(return_value=False)) as connect:
        assert await handler.connect(log_failure=False) is False
    connect.assert_awaited_once_with(log_failure=False)
