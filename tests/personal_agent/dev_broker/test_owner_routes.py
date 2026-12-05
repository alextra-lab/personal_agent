# ruff: noqa: D101, D102
"""The Sonnet 5 and GPT-6.1-sol routes of the broker (ADR-0159 D5.13; FRE-1808).

The real route, the real ``LiteLLMDispatcher`` and the real ``LiteLLMClient`` run. Only two things
are fake: the ledger (a ledger test needs the database, and :class:`FakeLedger` records the settle)
and the provider's HTTP transport. litellm's own request transformation therefore runs, so the
tests see the request that would leave for Anthropic and OpenAI, and the answer is parsed by
litellm the way a real answer is. No test sends a request to a provider.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

from personal_agent.config import load_model_config, settings
from personal_agent.config.config_guard import repo_root
from personal_agent.cost_gate import load_budget_config
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.dispatch import LiteLLMDispatcher
from personal_agent.dev_broker.ledger import Settled
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.security import DomainGuard, GuardMode

from .fakes import FakeClock, FakeLedger

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_NOON = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
_SONNET = "claude_sonnet"
_SOL = "gpt-6.1-sol"

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command.",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    }
]
_TURN_ONE = [
    {"role": "system", "content": "You build web pages."},
    {"role": "user", "content": "make index.html"},
]
_TURN_TWO = [
    *_TURN_ONE,
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "bash", "arguments": '{"cmd": "ls"}'},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "call_1", "content": "index.html"},
]


def _anthropic_answer(
    *, tool: bool, cache_read: int = 0, cache_write: int = 0, fresh: int = 100
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": "Done."}]
    if tool:
        content = [
            {"type": "text", "text": "Listing the files."},
            {"type": "tool_use", "id": "toolu_9", "name": "bash", "input": {"cmd": "ls"}},
        ]
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5",
        "content": content,
        "stop_reason": "tool_use" if tool else "end_turn",
        "usage": {
            "input_tokens": fresh,
            "output_tokens": 50,
            "cache_creation_input_tokens": cache_write,
            "cache_read_input_tokens": cache_read,
        },
    }


def _responses_answer(*, tool: bool, cached: int = 0, total_in: int = 1000) -> dict[str, Any]:
    output: list[dict[str, Any]] = [
        {
            "type": "message",
            "id": "msg_1",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Done.", "annotations": []}],
        }
    ]
    if tool:
        output = [
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_9",
                "name": "bash",
                "arguments": '{"cmd": "ls"}',
                "status": "completed",
            }
        ]
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1760900000,
        "status": "completed",
        "model": "gpt-6.1-sol",
        "output": output,
        "usage": {
            "input_tokens": total_in,
            "output_tokens": 50,
            "total_tokens": total_in + 50,
            "input_tokens_details": {"cached_tokens": cached},
            "output_tokens_details": {"reasoning_tokens": 10},
        },
    }


@dataclass
class _Provider:
    """The fake provider: records each request, answers from ``answers``."""

    answers: list[dict[str, Any]] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host not in {"api.anthropic.com", "api.openai.com", "api.scaleway.ai"}:
            raise AssertionError(f"a request to an unexpected host: {request.url.host}")
        return httpx.Response(200, json=self.answers.pop(0))

    def body(self, index: int = -1) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(self.requests[index].content)
        return body


@dataclass
class _World:
    config: BrokerConfig
    provider: _Provider
    guard: DomainGuard
    tracker: MagicMock

    def route(self, model_key: str) -> tuple[ModelRoute, FakeLedger]:
        ledger = FakeLedger(hash_token(_TOKEN), model_key)
        route = ModelRoute(
            config=self.config,
            ledger=ledger,
            dispatcher=LiteLLMDispatcher(self.config.models),
            catalog=load_model_config().models,
            clock=FakeClock(_NOON),
        )
        return route, ledger

    async def post(
        self, model_key: str, body: dict[str, Any], *, token: str = _TOKEN
    ) -> tuple[httpx.Response, FakeLedger]:
        route, ledger = self.route(model_key)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                content=json.dumps({"model": model_key, **body}).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
        return response, ledger


def _allowlist(*hosts: str) -> DomainGuard:
    return DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset(hosts))


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    """The broker's process as in production, with the provider's wire replaced."""
    provider = _Provider()
    transport = httpx.MockTransport(provider.handle)
    monkeypatch.setattr(
        AsyncHTTPHandler, "create_async_transport", staticmethod(lambda *a, **kw: transport)
    )

    # The OpenAI-SDK route (Scaleway, and OpenAI without tools) builds its own httpx client. No
    # request of these tests may reach the network, so its transport answers from the fake too.
    async def sdk_transport(
        self: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        return provider.handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", sdk_transport)
    litellm_client_module._guarded_async_http_handlers.clear()
    litellm_client_module._guarded_httpx_clients.clear()

    guard = _allowlist("api.anthropic.com", "api.openai.com", "api.scaleway.ai")
    monkeypatch.setattr(litellm_client_module, "get_domain_guard", lambda: guard)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-anthropic-key")
    monkeypatch.setattr(settings, "openai_api_key", "test-openai-key")
    monkeypatch.setattr(settings, "scaleway_secret_key", "test-scaleway-key")

    # CI has no budget.yaml (it is gitignored); respond() reads the role's estimate from it.
    example = repo_root() / "config" / "governance" / "budget.yaml.example"
    monkeypatch.setattr(
        "personal_agent.cost_gate.load_budget_config", lambda: load_budget_config(example)
    )
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-1")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    monkeypatch.setattr("personal_agent.cost_gate.get_default_gate", lambda: gate)
    tracker = MagicMock()
    tracker.connect = AsyncMock()
    tracker.record_api_call = AsyncMock()
    monkeypatch.setattr(
        "personal_agent.llm_client.cost_tracker.get_cost_tracker_service", lambda: tracker
    )
    register_model_pricing(load_model_config())
    try:
        yield _World(load_broker_config(), provider, guard, tracker)
    finally:
        litellm_client_module._guarded_async_http_handlers.clear()
        litellm_client_module._guarded_httpx_clients.clear()


def _sse_events(text: str) -> list[dict[str, Any] | str]:
    events: list[dict[str, Any] | str] = []
    for block in text.split("\n\n"):
        if not block.startswith("data: "):
            continue
        payload = block.removeprefix("data: ")
        events.append(payload if payload == "[DONE]" else json.loads(payload))
    return events


def _settled(ledger: FakeLedger, index: int = -1) -> Settled:
    outcome = ledger.settled[index][1]
    assert isinstance(outcome, Settled), outcome
    return outcome


class TestSonnetRoute:
    """AC-1: a full call through the Anthropic route, including the translation."""

    async def test_streamed_tool_call_and_settled_cost(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=True, cache_read=400)]
        response, ledger = await world.post(
            _SONNET,
            {
                "messages": _TURN_ONE,
                "tools": _TOOLS,
                "tool_choice": "auto",
                "temperature": 0.7,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        )

        assert response.status_code == 200, response.text
        events = _sse_events(response.text)
        assert events[-1] == "[DONE]"
        chunks = [e for e in events if isinstance(e, dict)]
        deltas = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
        [call] = [t for d in deltas for t in d.get("tool_calls", [])]
        assert call["id"] == "toolu_9"
        assert call["function"] == {"name": "bash", "arguments": '{"cmd": "ls"}'}
        assert [c["choices"][0]["finish_reason"] for c in chunks if c["choices"]][-1] == (
            "tool_calls"
        )
        assert chunks[-1]["usage"]["prompt_tokens"] == 500
        # 100 fresh input, 400 cached input, 50 output.
        assert _settled(ledger).cost_usd == Decimal("0.00078")

    async def test_the_request_that_leaves_for_anthropic(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=True)]
        await world.post(_SONNET, {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": "auto"})

        [request] = world.provider.requests
        assert request.url.host == "api.anthropic.com"
        assert request.url.path == "/v1/messages"
        body = world.provider.body()
        assert body["model"] == "claude-sonnet-5"
        assert body["max_tokens"] == 8192
        assert body["tools"][0]["name"] == "bash"
        assert body["tools"][0]["input_schema"]["required"] == ["cmd"]
        # The catalog's default mode of claude_sonnet: adaptive thinking at effort high.
        assert body["thinking"]["type"] == "adaptive"
        assert body["output_config"]["effort"] == "high"

    async def test_the_tool_result_turn_translates_to_tool_use_and_tool_result(
        self, world: _World
    ) -> None:
        world.provider.answers = [_anthropic_answer(tool=False)]
        response, ledger = await world.post(_SONNET, {"messages": _TURN_TWO, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "Done."
        body = world.provider.body()
        assistant = next(m for m in body["messages"] if m["role"] == "assistant")
        [tool_use] = [b for b in assistant["content"] if b["type"] == "tool_use"]
        assert tool_use["id"] == "call_1"
        assert tool_use["input"] == {"cmd": "ls"}
        result = body["messages"][-1]
        assert result["role"] == "user"
        [tool_result] = [b for b in result["content"] if b["type"] == "tool_result"]
        assert tool_result["tool_use_id"] == "call_1"
        # No thinking block is sent back: the broker does not carry Anthropic's thinking blocks.
        # Adaptive thinking lets a turn lack one, so the request stays valid (FRE-1808 report).
        assert not [b for b in assistant["content"] if b["type"] == "thinking"]
        assert _settled(ledger).cost_usd > 0

    async def test_the_agents_temperature_is_not_forwarded(self, world: _World) -> None:
        """The adaptive dialect refuses a sampler. A refusal would be a 502 on every call."""
        world.provider.answers = [_anthropic_answer(tool=False)]
        response, _ = await world.post(
            _SONNET, {"messages": _TURN_ONE, "temperature": 0.7, "tools": _TOOLS}
        )

        assert response.status_code == 200, response.text
        assert "temperature" not in world.provider.body()

    async def test_prompt_cache_markers_are_on_the_system_and_the_last_tool(
        self, world: _World
    ) -> None:
        world.provider.answers = [_anthropic_answer(tool=False)]
        await world.post(_SONNET, {"messages": _TURN_TWO, "tools": _TOOLS})

        body = world.provider.body()
        assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
        system = body["system"]
        assert system[-1]["cache_control"] == {"type": "ephemeral"}
        # The tail: the last message of the request is the tool result, and it carries the marker.
        # Without it, the growing conversation of a tool loop is re-read at the full price.
        [tool_result] = [b for b in body["messages"][-1]["content"] if b["type"] == "tool_result"]
        assert tool_result["cache_control"] == {"type": "ephemeral"}
        markers = json.dumps(body).count('"cache_control"')
        assert markers <= 4, "Anthropic refuses a request with more than four cache breakpoints"

    async def test_a_cache_write_settles_at_the_write_price(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=False, cache_write=300, fresh=100)]
        _, ledger = await world.post(_SONNET, {"messages": _TURN_ONE, "tools": _TOOLS})

        # 100 fresh at $2, 300 written at $2.50 (1.25x), 50 output at $10 per million.
        assert _settled(ledger).cost_usd == Decimal("0.00145")

    async def test_the_egress_guard_blocks_a_broker_that_allows_scaleway_only(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = _allowlist("api.scaleway.ai")
        monkeypatch.setattr(litellm_client_module, "get_domain_guard", lambda: guard)
        world.provider.answers = [_anthropic_answer(tool=False)]
        response, ledger = await world.post(_SONNET, {"messages": _TURN_ONE})

        assert response.status_code == 502
        assert world.provider.requests == []
        # Nothing was sent, so nothing is billed.
        assert ledger.settled[0][1].__class__.__name__ == "Failed"


class TestSolRoute:
    """AC-1: a full call through the OpenAI Responses route."""

    async def test_streamed_tool_call_and_settled_cost(self, world: _World) -> None:
        world.provider.answers = [_responses_answer(tool=True, cached=800)]
        response, ledger = await world.post(
            _SOL,
            {
                "messages": _TURN_ONE,
                "tools": _TOOLS,
                "tool_choice": "auto",
                "temperature": 0.7,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        )

        assert response.status_code == 200, response.text
        events = _sse_events(response.text)
        assert events[-1] == "[DONE]"
        chunks = [e for e in events if isinstance(e, dict)]
        deltas = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
        [call] = [t for d in deltas for t in d.get("tool_calls", [])]
        assert call["id"] == "call_9"
        assert call["function"] == {"name": "bash", "arguments": '{"cmd": "ls"}'}
        assert chunks[-1]["usage"]["prompt_tokens"] == 1000
        # 200 fresh input at $2, 800 cached at $0.10, 50 output at $10 per million.
        assert _settled(ledger).cost_usd == Decimal("0.00098")

    async def test_the_request_that_leaves_for_openai(self, world: _World) -> None:
        world.provider.answers = [_responses_answer(tool=True)]
        await world.post(
            _SOL,
            {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": "auto", "temperature": 0.7},
        )

        [request] = world.provider.requests
        assert request.url.host == "api.openai.com"
        assert request.url.path == "/v1/responses"
        body = world.provider.body()
        assert body["model"] == "gpt-6.1-sol"
        assert body["max_output_tokens"] == 8192
        assert body["store"] is False
        assert body["tools"][0]["name"] == "bash"
        # The catalog's default mode of gpt-6.1-sol: reasoning effort medium.
        assert body["reasoning"]["effort"] == "medium"
        # Sol's reasoning cannot be off, so the dialect refuses a sampler.
        assert "temperature" not in body

    async def test_the_tool_result_turn_translates_to_function_call_output(
        self, world: _World
    ) -> None:
        world.provider.answers = [_responses_answer(tool=False)]
        response, ledger = await world.post(_SOL, {"messages": _TURN_TWO, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "Done."
        items = world.provider.body()["input"]
        [call] = [i for i in items if i.get("type") == "function_call"]
        assert call["call_id"] == "call_1"
        [output] = [i for i in items if i.get("type") == "function_call_output"]
        assert output["call_id"] == "call_1"
        assert "index.html" in json.dumps(output["output"])
        assert _settled(ledger).cost_usd > 0

    async def test_the_egress_guard_blocks_a_broker_that_allows_scaleway_only(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = _allowlist("api.scaleway.ai")
        monkeypatch.setattr(litellm_client_module, "get_domain_guard", lambda: guard)
        world.provider.answers = [_responses_answer(tool=False)]
        response, _ = await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS})

        assert response.status_code == 502
        assert world.provider.requests == []


class TestCachedPrice:
    """AC-3: a call that reports cached tokens settles at the lower price."""

    async def test_sonnet_cache_read_is_a_tenth_of_the_input_price(self, world: _World) -> None:
        world.provider.answers = [
            _anthropic_answer(tool=False, cache_read=0, fresh=500),
            _anthropic_answer(tool=False, cache_read=500, fresh=0),
        ]
        _, cold = await world.post(_SONNET, {"messages": _TURN_ONE})
        _, warm = await world.post(_SONNET, {"messages": _TURN_ONE})

        assert _settled(cold).input_tokens == _settled(warm).input_tokens == 500
        assert _settled(cold).cost_usd == Decimal("0.0015")  # 500 x $2 + 50 x $10
        assert _settled(warm).cost_usd == Decimal("0.00060")  # 500 x $0.20 + 50 x $10

    async def test_sol_cache_read_is_a_twentieth_of_the_input_price(self, world: _World) -> None:
        world.provider.answers = [
            _responses_answer(tool=False, cached=0),
            _responses_answer(tool=False, cached=1000),
        ]
        _, cold = await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS})
        _, warm = await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS})

        assert _settled(cold).cost_usd == Decimal("0.0025")  # 1000 x $2 + 50 x $10
        assert _settled(warm).cost_usd == Decimal("0.0006")  # 1000 x $0.10 + 50 x $10

    async def test_the_cache_fields_reach_the_cost_record(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=False, cache_read=400)]
        await world.post(_SONNET, {"messages": _TURN_ONE})

        kwargs = world.tracker.record_api_call.await_args.kwargs
        assert kwargs["cache_read_input_tokens"] == 400
        assert kwargs["purpose"] == "dev_agent"

    async def test_glm_has_no_cached_price_so_it_settles_at_the_full_price(self) -> None:
        """Scaleway's models are not in litellm's price map and the catalog has no cached field."""
        import litellm
        from litellm import ModelResponse, Usage
        from litellm.types.utils import PromptTokensDetailsWrapper

        from personal_agent.llm_client.cost_estimator import actual_cost_for_response

        register_model_pricing(load_model_config())
        usage = Usage(prompt_tokens=1000, completion_tokens=0, total_tokens=1000)
        usage.prompt_tokens_details = PromptTokensDetailsWrapper(cached_tokens=800)
        response = ModelResponse(model="glm-5.3", usage=usage)

        cost = actual_cost_for_response(response=response, model="scaleway/glm-5.3")

        assert litellm.model_cost["scaleway/glm-5.3"].get("cache_read_input_token_cost") in (
            None,
            0,
            0.0,
        )
        assert cost == Decimal("0.002124")


class TestBrokerRulesOnTheNewRoutes:
    async def test_the_reservation_is_priced_at_the_models_own_rates(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=False), _responses_answer(tool=False)]
        _, sonnet = await world.post(_SONNET, {"messages": _TURN_ONE})
        _, sol = await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS})

        for ledger in (sonnet, sol):
            [(amount, bound, max_output, _)] = ledger.reserved
            # An empty-ish prompt bound times $2 per million, plus 8192 output tokens at $10.
            assert amount == (
                Decimal(bound) * Decimal("0.000002") + Decimal(max_output) * Decimal("0.00001")
            )
            assert max_output == 8192

    async def test_a_token_for_another_model_is_refused_on_each_route(self, world: _World) -> None:
        for token_model, asked in ((_SONNET, _SOL), (_SOL, _SONNET), (_SOL, "glm-5.3-scaleway")):
            world.provider.answers = []
            route, _ = world.route(token_model)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=build_model_app(route)),
                base_url="http://broker",
            ) as client:
                response = await client.post(
                    "/v1/chat/completions",
                    json={"model": asked, "messages": _TURN_ONE},
                    headers={"Authorization": f"Bearer {_TOKEN}"},
                )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "wrong_model"
        assert world.provider.requests == []


@pytest.mark.parametrize(
    ("model_key", "refuses"),
    [
        ("glm-5.3-scaleway", False),
        ("deepseek-v4.1-flash-scaleway", False),
        (_SONNET, True),
        (_SOL, True),
    ],
)
def test_only_the_dialects_that_refuse_a_sampler_lose_the_agents_temperature(
    model_key: str, refuses: bool
) -> None:
    """The broker drops the temperature for the Anthropic adaptive and OpenAI GPT-5 dialects."""
    from personal_agent.dev_broker.dispatch import refuses_temperature
    from personal_agent.llm_client.factory import get_llm_client_for_key

    client = get_llm_client_for_key(model_key, budget_role="dev_agent")

    assert refuses_temperature(client) is refuses
