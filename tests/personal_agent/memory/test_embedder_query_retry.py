"""One short, bounded retry of a recall query embedding (FRE-1120).

The FRE-1116 analysis caught one embedder failure that succeeded 37 seconds later. A recall
query embedding therefore gets a second attempt before the call gives up and returns the zero
vector that every recall arm reads as a failure (FRE-1476). Document embeddings, which feed
writes and the backfill, keep exactly one attempt.

Every test mocks the provider call. None reaches an embedder.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog

from personal_agent.memory import embeddings
from personal_agent.memory.embeddings import generate_embedding, generate_embeddings_batch

_DIMS = 1024
_CONFIG = ("Qwen/Qwen3-Embedding-0.6B", "http://localhost:8503/v1", "unused")


def _response(*vectors: list[float]) -> MagicMock:
    response = MagicMock()
    response.data = [MagicMock(embedding=v) for v in vectors]
    return response


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The delay is real in production; the tests must not sleep for it."""
    monkeypatch.setattr(embeddings, "_QUERY_RETRY_DELAY_S", 0.0, raising=False)


def _provider(side_effect: object) -> AbstractContextManager[AsyncMock]:
    return patch(
        "personal_agent.memory.embeddings._call_embeddings_api",
        new_callable=AsyncMock,
        side_effect=side_effect,
    )


def _config() -> AbstractContextManager[Any]:
    return patch("personal_agent.memory.embeddings._get_embedding_config", return_value=_CONFIG)


class TestQueryEmbeddingRetries:
    @pytest.mark.asyncio
    async def test_a_failure_then_success_returns_the_real_vector(self) -> None:
        with (
            _config(),
            _provider([ConnectionError("blip"), _response([0.5] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert any(x != 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_timeout_then_success_returns_the_real_vector(self) -> None:
        with (
            _config(),
            _provider([TimeoutError(), _response([0.5] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert any(x != 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_two_failures_give_up_after_exactly_two_attempts(self) -> None:
        with _config(), _provider(ConnectionError("down")) as provider:
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert all(x == 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_first_success_makes_one_attempt(self) -> None:
        with _config(), _provider([_response([0.5] * _DIMS)]) as provider:
            await generate_embedding("my medication", mode="query")

        assert provider.await_count == 1

    @pytest.mark.asyncio
    async def test_the_retry_is_logged_so_a_recovery_is_visible(self) -> None:
        with (
            _config(),
            _provider([ConnectionError("blip"), _response([0.5] * _DIMS)]),
            structlog.testing.capture_logs() as logs,
        ):
            await generate_embedding("my medication", mode="query")

        events = [entry["event"] for entry in logs]
        assert "embedding_query_retry" in events
        assert "embedding_query_retry_recovered" in events

    @pytest.mark.asyncio
    async def test_the_batch_query_call_retries_too(self) -> None:
        with (
            _config(),
            _provider([ConnectionError("blip"), _response([0.5] * _DIMS, [0.4] * _DIMS)]) as p,
        ):
            vectors = await generate_embeddings_batch(["a", "b"], mode="query")

        assert p.await_count == 2
        assert all(any(x != 0.0 for x in v) for v in vectors)


class TestTheRetryIsBounded:
    @pytest.mark.asyncio
    async def test_a_hanging_retry_is_cut_off_at_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(embeddings, "_QUERY_RETRY_TIMEOUT_S", 0.05, raising=False)

        async def _hang_on_the_second_call(*args: object, **kwargs: object) -> object:
            if provider.await_count == 1:
                raise ConnectionError("blip")
            await asyncio.sleep(30)
            return _response([0.5] * _DIMS)

        with _config(), _provider(_hang_on_the_second_call) as provider:
            started = time.monotonic()
            vector = await generate_embedding("my medication", mode="query")
            elapsed = time.monotonic() - started

        assert provider.await_count == 2
        assert elapsed < 2.0
        assert all(x == 0.0 for x in vector)

    def test_the_production_bounds_are_a_few_seconds_at_most(self) -> None:
        assert embeddings._QUERY_RETRY_DELAY_S + embeddings._QUERY_RETRY_TIMEOUT_S <= 5.0


class TestDocumentEmbeddingIsUnchanged:
    """Writes and the backfill keep one attempt: a retry there only adds latency to a batch."""

    @pytest.mark.asyncio
    async def test_a_document_failure_makes_one_attempt(self) -> None:
        with _config(), _provider(ConnectionError("down")) as provider:
            vector = await generate_embedding("a fact", mode="document")

        assert provider.await_count == 1
        assert all(x == 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_document_batch_failure_makes_one_attempt(self) -> None:
        with _config(), _provider(ConnectionError("down")) as provider:
            await generate_embeddings_batch(["a", "b"])

        assert provider.await_count == 1
