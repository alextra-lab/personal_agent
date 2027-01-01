"""FRE-2040: the public provider search of the lab writes no cost row and sends no alert.

No network: each provider is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr

from personal_agent.tools import web

_FIXTURES = Path(__file__).parent / "fixtures" / "web_search"
_KEY = "test-key-not-real"


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text())


def _client(exa: httpx.Response | None = None) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.exa.ai":
            return exa or httpx.Response(200, json=_fixture("exa_search.json"))
        return httpx.Response(200, json=_fixture("brave_llm_context.json"))

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("personal_agent.tools.web.settings.exa_api_key", SecretStr(_KEY))
    monkeypatch.setattr("personal_agent.tools.web.settings.brave_api_key", SecretStr(_KEY))


@pytest.mark.asyncio
async def test_it_calls_both_providers_and_returns_merged_hits_and_costs() -> None:
    async with _client() as client:
        result = await web.search_providers("paris temperature", client=client, trace_id="t")
    assert {c.provider for c in result.calls} == {"exa", "brave"}
    assert result.hits and {h.provider for h in result.hits} == {"exa", "brave"}
    billed = {c.provider: c.cost_usd for c in result.calls}
    assert billed["brave"] == web.settings.brave_search_cost_per_call_usd
    assert result.cost_usd == pytest.approx(sum(v for v in billed.values() if v is not None))


@pytest.mark.asyncio
async def test_it_uses_the_exa_cost_that_the_answer_reports() -> None:
    body = _fixture("exa_search.json") | {"costDollars": {"total": 0.0123}}
    async with _client(httpx.Response(200, json=body)) as client:
        result = await web.search_providers("q", client=client, trace_id="t")
    assert next(c.cost_usd for c in result.calls if c.provider == "exa") == 0.0123


@pytest.mark.asyncio
async def test_it_writes_no_cost_row_and_sends_no_alert() -> None:
    record = AsyncMock()
    with (
        patch("personal_agent.tools.web.record_vendor_cost", record),
        patch("personal_agent.tools.web.web_search_alerts") as alerts,
    ):
        async with _client() as client:
            await web.search_providers("q", client=client, trace_id="t")
    record.assert_not_called()
    assert alerts.method_calls == []


@pytest.mark.asyncio
async def test_a_provider_without_a_key_makes_no_call_and_has_no_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("personal_agent.tools.web.settings.exa_api_key", SecretStr(""))
    async with _client() as client:
        result = await web.search_providers("q", client=client, trace_id="t")
    exa = next(c for c in result.calls if c.provider == "exa")
    assert exa.failure is not None and exa.cost_usd is None and exa.http_status is None
