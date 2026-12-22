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

import httpx
import openai
import pytest
import structlog

from personal_agent.config.model_loader import ModelRoleError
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


def _status_error(status: int) -> openai.APIStatusError:
    """The error the OpenAI SDK raises for an HTTP *status* (the local and role path)."""
    request = httpx.Request("POST", "http://localhost:8503/v1/embeddings")
    response = httpx.Response(status, request=request)
    return openai.APIStatusError("provider said no", response=response, body=None)


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    """The error ``raise_for_status`` raises on the managed path."""
    request = httpx.Request("POST", "http://embedder.invalid/v1/embeddings")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("provider said no", request=request, response=response)


class TestAPermanentErrorIsNotRetried:
    """A retry cannot fix a rejected credential or a bad request. It only adds latency."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    async def test_an_sdk_client_error_makes_one_attempt(self, status: int) -> None:
        with _config(), _provider(_status_error(status)) as provider:
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 1
        assert all(x == 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_managed_path_401_makes_one_attempt(self) -> None:
        with _config(), _provider(_http_status_error(401)) as provider:
            await generate_embedding("my medication", mode="query")

        assert provider.await_count == 1

    @pytest.mark.asyncio
    async def test_a_missing_credential_makes_no_second_resolution(self) -> None:
        with (
            patch(
                "personal_agent.memory.embeddings._get_embedding_config",
                side_effect=ModelRoleError("credential unset"),
            ) as config,
            _provider([_response([0.5] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert config.call_count == 1
        assert provider.await_count == 0
        assert all(x == 0.0 for x in vector)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
    async def test_a_transient_status_is_retried(self, status: int) -> None:
        with (
            _config(),
            _provider([_status_error(status), _response([0.5] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert any(x != 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_permanent_error_on_the_retry_still_gives_up(self) -> None:
        with _config(), _provider([ConnectionError("blip"), _status_error(401)]) as provider:
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert all(x == 0.0 for x in vector)


class TestAZeroVectorIsAFailedAttempt:
    """A provider that answers 200 with an all-zero vector raises nothing, yet recall is dead."""

    @pytest.mark.asyncio
    async def test_a_zero_vector_then_a_real_one_returns_the_real_one(self) -> None:
        with (
            _config(),
            _provider([_response([0.0] * _DIMS), _response([0.5] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert any(x != 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_two_zero_vectors_give_up_after_two_attempts(self) -> None:
        with (
            _config(),
            _provider([_response([0.0] * _DIMS), _response([0.0] * _DIMS)]) as provider,
        ):
            vector = await generate_embedding("my medication", mode="query")

        assert provider.await_count == 2
        assert all(x == 0.0 for x in vector)

    @pytest.mark.asyncio
    async def test_a_batch_with_one_zero_row_is_retried(self) -> None:
        bad = _response([0.5] * _DIMS, [0.0] * _DIMS)
        good = _response([0.5] * _DIMS, [0.4] * _DIMS)
        with _config(), _provider([bad, good]) as provider:
            vectors = await generate_embeddings_batch(["a", "b"], mode="query")

        assert provider.await_count == 2
        assert all(any(x != 0.0 for x in v) for v in vectors)

    @pytest.mark.asyncio
    async def test_a_document_zero_vector_is_not_retried(self) -> None:
        with _config(), _provider([_response([0.0] * _DIMS)]) as provider:
            await generate_embedding("a fact", mode="document")

        assert provider.await_count == 1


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
