"""FRE-899 (ADR-0120 T0, AC-1) -- each metered vendor puts one row in ``api_costs``.

Every test drives the real vendor code path with a recorded-shape HTTP response, and
writes through the real ``record_vendor_cost`` and ``CostTrackerService`` into an
ephemeral schema of the test-stack Postgres. The tests assert on the stored row, so a
cost that is a constant, a missing row, or an unconverted EUR amount fails.

No test calls a paid API: the HTTP layer is a mock transport or a patched client.
Skips cleanly if the test stack is not running (``make test-infra-up``).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import CostTrackerService, _normalize_asyncpg_dsn
from personal_agent.memory.embeddings import _embed_managed, generate_embedding
from personal_agent.memory.reranker import rerank
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.perplexity import perplexity_query_executor

# FRE-1979: these tests need the test stack (Postgres :5433, Neo4j :7688, Elasticsearch :9201).
# An integration run starts it. A unit run does not, so they are not unit tests.
pytestmark = pytest.mark.integration

_INIT_SQL = Path(__file__).resolve().parents[3] / "docker" / "postgres" / "init.sql"
_EUR_USD = 1.14


@pytest_asyncio.fixture
async def ledger() -> AsyncIterator[asyncpg.Pool]:
    """An ``api_costs`` table from ``init.sql`` in its own schema, wired into the tracker."""
    dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    schema = f"fre899_{uuid4().hex[:8]}"
    try:
        admin = await asyncpg.connect(dsn, timeout=5)
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    match = re.search(
        r"CREATE TABLE IF NOT EXISTS api_costs \(.*?\n\);\n", _INIT_SQL.read_text(), flags=re.DOTALL
    )
    assert match is not None
    await admin.execute(f"CREATE SCHEMA {schema}")
    await admin.execute(f"SET search_path TO {schema}")
    await admin.execute(match.group(0))
    pool = await asyncpg.create_pool(
        dsn, min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    tracker = CostTrackerService()
    tracker.pool = pool
    try:
        with patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
            return_value=tracker,
        ):
            yield pool
    finally:
        await pool.close()
        await admin.execute("SET search_path TO public")
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.close()


async def _rows(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT * FROM api_costs ORDER BY id")


def _ovh_handler(total_tokens: int) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [1.0, 2.0]}],
                "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
            },
        )

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_ovh_embedding_row_converts_eur_and_keeps_the_native_amount(ledger) -> None:
    """1000 tokens at EUR 0.10 per million tokens = EUR 0.0001 = USD 0.000114 at 1.14."""
    trace_id, session_id = str(uuid4()), str(uuid4())
    with patch("personal_agent.memory.embeddings.get_settings") as mock_settings:
        mock_settings.return_value.eur_usd_rate = _EUR_USD
        async with httpx.AsyncClient(transport=_ovh_handler(1000)) as client:
            await _embed_managed(
                ["hello"],
                "https://example.test",
                "tok",
                "Qwen3-Embedding-8B",
                client=client,
                dimensions=2,
                trace_id=trace_id,
                session_id=session_id,
            )

    (row,) = await _rows(ledger)
    assert row["provider"] == "ovh"
    assert row["purpose"] == "embedding"
    assert row["input_tokens"] == 1000
    assert row["cost_usd"] == Decimal("0.000114000000")
    assert row["cost_native"] == Decimal("0.000100000000")
    assert row["cost_currency"] == "EUR"
    assert row["trace_id"] == UUID(trace_id)
    assert row["session_id"] == UUID(session_id)


@pytest.mark.asyncio
async def test_ovh_embedding_cost_follows_the_usage_of_each_response(ledger) -> None:
    """Two responses with different usage give two different costs: the cost is not a constant."""
    with patch("personal_agent.memory.embeddings.get_settings") as mock_settings:
        mock_settings.return_value.eur_usd_rate = _EUR_USD
        for tokens in (1000, 4000):
            async with httpx.AsyncClient(transport=_ovh_handler(tokens)) as client:
                await _embed_managed(
                    ["hello"],
                    "https://example.test",
                    "tok",
                    "Qwen3-Embedding-8B",
                    client=client,
                    dimensions=2,
                    trace_id=str(uuid4()),
                    session_id=str(uuid4()),
                )

    rows = await _rows(ledger)
    assert [r["input_tokens"] for r in rows] == [1000, 4000]
    assert rows[1]["cost_usd"] == rows[0]["cost_usd"] * 4


@pytest.mark.asyncio
async def test_scaleway_fallback_row_is_eur_too(ledger) -> None:
    """The Scaleway fallback bills EUR 0.10 per million tokens: same conversion, provider scaleway."""
    from personal_agent.config.settings import AppConfig

    app_settings = AppConfig(
        substrate_profile="managed_embedder",
        managed_embedding_endpoint="https://oai.endpoints.ovh.net/v1",
        managed_embedding_token="tok",
        managed_embedding_model="Qwen3-Embedding-8B",
        local_fallback_embedding_endpoint="https://api.scaleway.ai/v1",
        local_fallback_embedding_model="qwen3-embedding-8b",
        local_fallback_embedding_token="scw-test-token",
        eur_usd_rate=_EUR_USD,
    )
    recorded = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.05] * 4096)],
        usage=SimpleNamespace(total_tokens=2500),
    )

    async def _ovh_down(*args: object, **kwargs: object) -> list[list[float]]:
        raise httpx.ConnectError("unreachable", request=httpx.Request("POST", "https://x"))

    with (
        patch("personal_agent.memory.embeddings.get_settings", return_value=app_settings),
        patch("personal_agent.memory.embeddings._embed_managed", side_effect=_ovh_down),
        patch(
            "personal_agent.memory.embeddings._call_embeddings_api",
            new_callable=AsyncMock,
            return_value=recorded,
        ),
    ):
        await generate_embedding("hello", trace_id=str(uuid4()), session_id=str(uuid4()))

    (row,) = await _rows(ledger)
    assert row["provider"] == "scaleway"
    assert row["input_tokens"] == 2500
    assert row["cost_native"] == Decimal("0.000250000000")
    assert row["cost_currency"] == "EUR"
    assert row["cost_usd"] == Decimal("0.000285000000")


@pytest.mark.asyncio
async def test_voyage_rerank_row_follows_the_usage_and_is_billed_in_usd(ledger) -> None:
    """Voyage rerank-3 bills USD 0.05 per million tokens: 250 tokens = USD 0.0000125."""
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "object": "list",
        "data": [{"index": 0, "relevance_score": 0.5}],
        "model": "rerank-3",
        "usage": {"total_tokens": 250},
    }
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=resp)
    trace_id, session_id = str(uuid4()), str(uuid4())

    with (
        patch(
            "personal_agent.memory.reranker._get_reranker_config",
            return_value=("rerank-3", "https://api.voyageai.com/v1"),
        ),
        patch("personal_agent.memory.reranker.create_guarded_http_client", return_value=client),
        patch("personal_agent.memory.reranker.get_settings") as mock_settings,
    ):
        mock_settings.return_value.reranker_enabled = True
        mock_settings.return_value.reranker_input_cap = 25
        mock_settings.return_value.voyage_api_key = "test-voyage-key"
        await rerank("q", ["a"], top_k=5, trace_id=trace_id, session_id=session_id)

    (row,) = await _rows(ledger)
    assert row["provider"] == "voyage"
    assert row["purpose"] == "reranker"
    assert row["input_tokens"] == 250
    assert row["cost_usd"] == Decimal("0.000012500000")
    # NULL native columns mean the call was billed in USD.
    assert row["cost_native"] is None
    assert row["cost_currency"] is None


def _perplexity_client(body: dict) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = 200
    resp.is_error = False
    resp.json.return_value = body
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


async def _ask_perplexity(body: dict, *, mode: str = "ask") -> TraceContext:
    ctx = TraceContext.new_trace(session_id=str(uuid4()))
    with (
        patch("personal_agent.tools.perplexity.settings") as mock_settings,
        patch(
            "personal_agent.tools.perplexity.create_guarded_http_client",
            return_value=_perplexity_client(body),
        ),
    ):
        mock_settings.perplexity_api_key = "test-key"
        mock_settings.perplexity_base_url = "https://api.perplexity.ai"
        mock_settings.perplexity_timeout_seconds = 90
        await perplexity_query_executor(query="What is Python?", mode=mode, ctx=ctx)
    return ctx


_ASK_BODY = {
    "id": "r1",
    "model": "sonar",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Python."}}],
    "citations": ["https://python.org"],
    "usage": {
        "prompt_tokens": 12,
        "completion_tokens": 340,
        "total_tokens": 352,
        "cost": {
            "input_tokens_cost": 0.000012,
            "output_tokens_cost": 0.00034,
            "request_cost": 0.005,
            "total_cost": 0.005352,
        },
    },
}


@pytest.mark.asyncio
async def test_perplexity_row_takes_the_cost_and_tokens_of_the_response(ledger) -> None:
    """The row carries the vendor-reported cost and the token counts of the reply."""
    ctx = await _ask_perplexity(_ASK_BODY)

    (row,) = await _rows(ledger)
    assert row["provider"] == "perplexity"
    assert row["model"] == "perplexity/sonar"
    assert row["purpose"] == "perplexity"
    assert row["input_tokens"] == 12
    assert row["output_tokens"] == 340
    assert row["cost_usd"] == Decimal("0.005352000000")
    assert row["trace_id"] == UUID(ctx.trace_id)
    assert row["session_id"] == UUID(ctx.session_id)


@pytest.mark.asyncio
async def test_perplexity_row_is_computed_from_tokens_when_the_response_has_no_cost(ledger) -> None:
    """sonar: USD 1 per million input and output tokens, plus USD 0.005 for the request."""
    body = {
        **_ASK_BODY,
        "usage": {"prompt_tokens": 1000, "completion_tokens": 3000, "total_tokens": 4000},
    }
    await _ask_perplexity(body)
    body = {
        **_ASK_BODY,
        "usage": {"prompt_tokens": 2000, "completion_tokens": 6000, "total_tokens": 8000},
    }
    await _ask_perplexity(body)

    first, second = await _rows(ledger)
    assert first["cost_usd"] == Decimal("0.009000000000")
    assert second["cost_usd"] == Decimal("0.013000000000")


@pytest.mark.asyncio
async def test_perplexity_deep_research_counts_citation_reasoning_and_search_queries(
    ledger,
) -> None:
    """sonar-deep-research: input 2, citation 2, reasoning 3, output 8 (USD per million), 5 per 1000 searches."""
    body = {
        **_ASK_BODY,
        "model": "sonar-deep-research",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 2000,
            "total_tokens": 2100,
            "citation_tokens": 5000,
            "reasoning_tokens": 800,
            "num_search_queries": 7,
        },
    }
    await _ask_perplexity(body, mode="research")

    (row,) = await _rows(ledger)
    assert row["model"] == "perplexity/sonar-deep-research"
    # 100*2e-6 + 5000*2e-6 + (2000-800)*8e-6 + 800*3e-6 + 7*0.005
    assert row["cost_usd"] == Decimal("0.057200000000")


@pytest.mark.asyncio
async def test_perplexity_response_without_usage_writes_no_row(ledger) -> None:
    """A reply with no usage writes no row."""
    body = {k: v for k, v in _ASK_BODY.items() if k != "usage"}
    await _ask_perplexity(body)
    assert await _rows(ledger) == []
