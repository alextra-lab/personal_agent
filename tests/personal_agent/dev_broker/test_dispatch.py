# ruff: noqa: D101, D102
"""The broker's dispatch path, route to provider wire (ADR-0159 D5.13; FRE-1808).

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
from decimal import ROUND_UP, Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import httpx
import pytest
import pytest_asyncio
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

from personal_agent.config import load_model_config, settings
from personal_agent.config.config_guard import repo_root
from personal_agent.cost_gate import load_budget_config
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.dispatch import LiteLLMDispatcher, ModelRequest, refuses_temperature
from personal_agent.dev_broker.ledger import Settled
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.models import Dialect
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.security import DomainGuard, GuardMode

from .fakes import FakeClock, FakeLedger

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_NOON = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
_SONNET = "claude_sonnet"
_SOL = "gpt-6.1-sol"
_QWEN4 = "qwen4-35b-a3b"
_ROUTES = ["glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway", _SONNET, _SOL, _QWEN4]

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
_TURN_ONE: list[dict[str, object]] = [
    {"role": "system", "content": "You build web pages."},
    {"role": "user", "content": "make index.html"},
]
_TURN_TWO: list[dict[str, object]] = [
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
    *,
    tool: bool,
    cache_read: int = 0,
    cache_write: int = 0,
    fresh: int = 100,
    thinking: str | None = None,
) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "text", "text": "Done."}]
    if tool:
        content = [
            {"type": "text", "text": "Listing the files."},
            {"type": "tool_use", "id": "toolu_9", "name": "bash", "input": {"cmd": "ls"}},
        ]
    if thinking is not None:
        content.insert(0, {"type": "thinking", "thinking": thinking, "signature": "sig-abc"})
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


def _glm_answer() -> dict[str, object]:
    """A chat completion, as Scaleway answers."""
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1760900000,
        "model": "glm-5.3",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Done."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100},
    }


def _responses_answer(*, tool: bool, cached: int = 0, total_in: int = 1000) -> dict[str, object]:
    output: list[dict[str, object]] = [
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


def _slm_host() -> str:
    """The host of the model server, as the deployment declares it (``AGENT_SLM_BASE_URL``)."""
    host = urlsplit(settings.resolved_slm_base_url).hostname
    assert host
    return host


def _qwen4_stream(*, content: str = "Done.", prompt: int = 1000, completion: int = 100) -> str:
    """A llama.cpp answer as server-sent events: one content chunk, then the usage chunk."""
    head = {"id": "chatcmpl-q4", "object": "chat.completion.chunk", "created": 1, "model": "q"}
    chunks = [
        {**head, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}}]},
        {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {
            **head,
            "choices": [],
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            },
        },
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


@dataclass
class _Provider:
    """The fake provider: records each request, answers from ``answers``.

    An answer is a JSON object, or a string of server-sent events (the model server streams).
    """

    answers: list[dict[str, object] | str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        hosts = {"api.anthropic.com", "api.openai.com", "api.scaleway.ai", _slm_host()}
        if request.url.host not in hosts:
            raise AssertionError(f"a request to an unexpected host: {request.url.host}")
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            return httpx.Response(
                200, content=answer.encode(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=answer)

    def body(self, index: int = -1) -> dict[str, object]:
        body: dict[str, object] = json.loads(self.requests[index].content)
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
            providers=load_model_config().providers,
        )
        return route, ledger

    async def post(
        self,
        model_key: str,
        body: dict[str, object],
        *,
        token: str = _TOKEN,
        via: tuple[ModelRoute, FakeLedger] | None = None,
    ) -> tuple[httpx.Response, FakeLedger]:
        """Post one request. ``via`` keeps one route (and its thinking store) across calls."""
        route, ledger = via or self.route(model_key)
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

    guard = _allowlist("api.anthropic.com", "api.openai.com", "api.scaleway.ai", _slm_host())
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


def at(value: object, *path: str | int) -> object:
    """Follow keys and indexes into parsed JSON."""
    for step in path:
        if isinstance(step, int):
            assert isinstance(value, list), (step, value)
            value = value[step]
        else:
            assert isinstance(value, dict), (step, value)
            value = value[step]
    return value


def blocks(value: object) -> list[dict[str, object]]:
    """Return a parsed JSON list of objects."""
    assert isinstance(value, list)
    assert all(isinstance(b, dict) for b in value)
    return value


@dataclass(frozen=True)
class _Stream:
    tool_calls: list[dict[str, object]]
    finish_reason: object
    usage: object


def _stream(text: str) -> _Stream:
    events = _sse_events(text)
    assert events[-1] == "[DONE]"
    chunks = [e for e in events if isinstance(e, dict)]
    with_choice = [c for c in chunks if at(c, "choices")]
    calls: list[dict[str, object]] = []
    for chunk in with_choice:
        delta = at(chunk, "choices", 0, "delta")
        assert isinstance(delta, dict)
        calls += blocks(delta.get("tool_calls", []))
    return _Stream(
        calls, at(with_choice[-1], "choices", 0, "finish_reason"), at(chunks[-1], "usage")
    )


def _sse_events(text: str) -> list[dict[str, object] | str]:
    events: list[dict[str, object] | str] = []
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


class TestQwen4Route:
    """FRE-1864: a job on the owner's Mac. The wire request, and a call that costs nothing."""

    async def test_the_request_that_leaves_for_the_model_server(self, world: _World) -> None:
        world.provider.answers = [_qwen4_stream()]
        response, _ = await world.post(
            _QWEN4,
            {
                "messages": _TURN_ONE,
                "tools": _TOOLS,
                "tool_choice": "auto",
                # OpenCode 2.2.5 sends none of these for this model (measured on the pinned
                # image). A later one might: the mode's sampler must still be the one on the wire.
                "temperature": 0.55,
                "top_p": 1,
                "reasoning_effort": "low",
                "max_tokens": 40_000,
            },
        )

        assert response.status_code == 200, response.text
        [request] = world.provider.requests
        assert request.url.host == _slm_host()
        assert request.url.path.endswith("/v1/chat/completions")
        body = world.provider.body()
        assert body["model"] == "unsloth/qwen4-35b-a3b"
        assert at(body, "tools", 0, "function", "name") == "bash"
        # The catalog's default mode, as the gateway sends it for the standard effort level:
        # thinking on at effort high, and the sampler of the Qwen thinking card. The agent's
        # temperature, top_p and reasoning_effort do not change it.
        assert body["chat_template_kwargs"] == {
            "preserve_thinking": False,
            "enable_thinking": True,
            "reasoning_effort": "high",
        }
        assert body["temperature"] == 1.0
        assert body["top_p"] == 0.95
        assert body["top_k"] == 20
        assert "reasoning_effort" not in body
        assert body["stream"] is True
        # The agent asks for more (40,000): the local clamp (local_max_output_tokens, FRE-1983) is
        # 32,768. The catalog's 16,384 binds the chat, not the job route. The paid models keep 8,192.
        assert body["max_tokens"] == 32768

    async def test_a_call_costs_nothing_and_settles_as_a_known_cost_of_zero(
        self, world: _World
    ) -> None:
        world.provider.answers = [_qwen4_stream(prompt=1234, completion=56)]
        response, ledger = await world.post(
            _QWEN4,
            {"messages": _TURN_ONE, "stream": True, "stream_options": {"include_usage": True}},
        )

        assert response.status_code == 200, response.text
        [(amount, _bound, max_output, _now)] = ledger.reserved
        assert amount == Decimal(0)
        assert max_output == 32768
        settled = _settled(ledger)
        assert (settled.cost_usd, settled.input_tokens, settled.output_tokens) == (0, 1234, 56)
        assert at(_stream(response.text).usage, "prompt_tokens") == 1234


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
        stream = _stream(response.text)
        [call] = stream.tool_calls
        assert call["id"] == "toolu_9"
        assert call["function"] == {"name": "bash", "arguments": '{"cmd": "ls"}'}
        assert stream.finish_reason == "tool_calls"
        assert at(stream.usage, "prompt_tokens") == 500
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
        assert at(body, "tools", 0, "name") == "bash"
        assert at(body, "tools", 0, "input_schema", "required") == ["cmd"]
        # The catalog's default mode of claude_sonnet: adaptive thinking at effort high.
        assert at(body, "thinking", "type") == "adaptive"
        assert at(body, "output_config", "effort") == "high"

    async def test_the_tool_result_turn_translates_to_tool_use_and_tool_result(
        self, world: _World
    ) -> None:
        world.provider.answers = [_anthropic_answer(tool=False)]
        response, ledger = await world.post(_SONNET, {"messages": _TURN_TWO, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        assert at(response.json(), "choices", 0, "message", "content") == "Done."
        body = world.provider.body()
        assistant = next(m for m in blocks(at(body, "messages")) if m["role"] == "assistant")
        [tool_use] = [b for b in blocks(assistant["content"]) if b["type"] == "tool_use"]
        assert tool_use["id"] == "call_1"
        assert tool_use["input"] == {"cmd": "ls"}
        result = at(body, "messages", -1)
        assert at(result, "role") == "user"
        [tool_result] = [b for b in blocks(at(result, "content")) if b["type"] == "tool_result"]
        assert tool_result["tool_use_id"] == "call_1"
        # The broker holds no stored block for this turn, so the call goes out with thinking off
        # and no thinking block (the thinking tests below cover the stored case).
        assert not [b for b in blocks(assistant["content"]) if b["type"] == "thinking"]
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
        assert at(body, "tools", -1, "cache_control") == {"type": "ephemeral"}
        assert at(body, "system", -1, "cache_control") == {"type": "ephemeral"}
        # The tail: the last message of the request is the tool result, and it carries the marker.
        # Without it, the growing conversation of a tool loop is re-read at the full price.
        content = blocks(at(body, "messages", -1, "content"))
        [tool_result] = [b for b in content if b["type"] == "tool_result"]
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
        stream = _stream(response.text)
        [call] = stream.tool_calls
        assert call["id"] == "call_9"
        assert call["function"] == {"name": "bash", "arguments": '{"cmd": "ls"}'}
        assert at(stream.usage, "prompt_tokens") == 1000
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
        assert at(body, "tools", 0, "name") == "bash"
        # The catalog's default mode of gpt-6.1-sol: reasoning effort medium.
        assert at(body, "reasoning", "effort") == "medium"
        # Sol's reasoning cannot be off, so the dialect refuses a sampler.
        assert "temperature" not in body

    async def test_the_tool_result_turn_translates_to_function_call_output(
        self, world: _World
    ) -> None:
        world.provider.answers = [_responses_answer(tool=False)]
        response, ledger = await world.post(_SOL, {"messages": _TURN_TWO, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        assert at(response.json(), "choices", 0, "message", "content") == "Done."
        items = blocks(world.provider.body()["input"])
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
        assert cost == Decimal("0.001991")  # 1000 tokens x USD 1.99143/MTok (FRE-1927)


class TestBrokerRulesOnTheNewRoutes:
    async def test_the_reservation_is_priced_at_the_highest_rate_that_its_bound_reaches(
        self, world: _World
    ) -> None:
        world.provider.answers = [_anthropic_answer(tool=False), _responses_answer(tool=False)]
        _, sonnet = await world.post(_SONNET, {"messages": _TURN_ONE})
        _, sol = await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS})

        # Sonnet: a cache write at 1.25x the $2 input price. Sol: a small call stays below the tier of
        # 272,000 prompt tokens ($2.50 for a cache write, $10 for output). See worst_case.py.
        for ledger, input_rate, output_rate in (
            (sonnet, "0.0000025", "0.00001"),
            (sol, "0.0000025", "0.00001"),
        ):
            [(amount, bound, max_output, _)] = ledger.reserved
            highest = Decimal(bound) * Decimal(input_rate) + Decimal(max_output) * Decimal(
                output_rate
            )
            assert amount == highest.quantize(Decimal("0.000001"), rounding=ROUND_UP)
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
        # The catalog mode of Qwen4 owns the sampler, as the gateway sends it (FRE-1864).
        (_QWEN4, True),
    ],
)
def test_only_the_dialects_that_refuse_a_sampler_lose_the_agents_temperature(
    model_key: str, refuses: bool
) -> None:
    """The broker drops the temperature for the adaptive, GPT-5 and llama.cpp Qwen4 models."""
    from personal_agent.llm_client.factory import get_llm_client_for_key

    client = get_llm_client_for_key(model_key, budget_role="dev_agent")

    assert refuses_temperature(client) is refuses


class _StubClient:
    """What ``refuses_temperature`` reads of a client: its dialect and its resolved mode."""

    def __init__(self, dialect: Dialect, effort: str | None) -> None:
        self._dialect = dialect
        self.model_def = SimpleNamespace(
            resolve_mode=lambda: SimpleNamespace(reasoning_effort=effort)
        )

    def dialect_for_role(self, _role: object) -> Dialect:
        return self._dialect


@pytest.mark.parametrize(
    ("effort", "refuses"),
    [
        ("none", False),
        ("minimal", True),
        ("low", True),
        ("medium", True),
        ("high", True),
        (None, True),
    ],
)
def test_a_gpt5_model_keeps_the_temperature_only_at_effort_none(
    effort: str | None, refuses: bool
) -> None:
    """The mode's resolved effort decides, not whether the domain happens to contain none."""
    client = _StubClient(Dialect.OPENAI_GPT5, effort)

    assert refuses_temperature(client) is refuses  # type: ignore[arg-type]


class _RecordingClient:
    """A client that records the keyword arguments of ``respond``."""

    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    async def respond(self, **kwargs: object) -> object:
        self.kwargs = kwargs
        return object()


@pytest.mark.asyncio
@pytest.mark.parametrize(("timeout", "expected"), [(720.0, 720.0), (None, None)])
async def test_the_deadline_of_a_local_call_reaches_the_client(
    timeout: float | None, expected: float | None
) -> None:
    """A local call names the broker's deadline (FRE-1983); a paid call names none.

    The catalog's 600 s `default_timeout` is the client's wall-clock bound unless the broker names one.
    """
    client = _RecordingClient()
    dispatcher = object.__new__(LiteLLMDispatcher)
    dispatcher._clients = {"m": client}  # type: ignore[assignment]
    dispatcher._no_temperature = frozenset()
    dispatcher._no_forced_choice = frozenset()
    request = ModelRequest(
        model_key="m",
        messages=({"role": "user", "content": "hi"},),
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=10,
        timeout_seconds=timeout,
    )

    await dispatcher.dispatch(request, MagicMock())

    assert client.kwargs["timeout_s"] == expected


class TestWhatTheAgentCannotAskFor:
    """FRE-1808 review, A and B, on each route's wire: no provider request leaves."""

    _HOSTED: list[dict[str, object]] = [
        {"type": "web_search_20260209", "name": "web_search"},
        {"type": "web_fetch_20260209", "name": "web_fetch"},
        {"type": "code_execution_20250825", "name": "code_execution"},
        {"type": "bash_20250124", "name": "bash"},
        {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
        {"type": "memory_20250818", "name": "memory"},
        {"type": "advisor_20260301", "name": "advisor", "model": "claude-opus-5-5"},
        {"type": "mcp", "server_label": "x", "server_url": "https://mcp.example.test/sse"},
        {"type": "web_search"},
        {"name": "x", "input_schema": {"type": "object"}},
    ]

    @pytest.mark.parametrize("model_key", _ROUTES)
    async def test_no_hosted_tool_reaches_the_provider(self, world: _World, model_key: str) -> None:
        for hosted in self._HOSTED:
            response, ledger = await world.post(
                model_key, {"messages": _TURN_ONE, "tools": [*_TOOLS, hosted]}
            )

            assert response.status_code == 400, hosted
            assert ledger.reserved == []
        assert world.provider.requests == []

    @pytest.mark.parametrize("model_key", _ROUTES)
    async def test_no_bad_tool_choice_reaches_the_provider(
        self, world: _World, model_key: str
    ) -> None:
        choices: list[object] = [
            {"type": "web_search"},
            {"type": "mcp", "server_url": "https://mcp.example.test/sse"},
            {"type": "tool", "name": "bash"},
            {"type": "function", "function": {"name": "advisor"}},
            "any",
        ]
        for choice in choices:
            response, _ = await world.post(
                model_key, {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": choice}
            )

            assert response.status_code == 400, choice
        assert world.provider.requests == []

    @pytest.mark.parametrize(
        ("model_key", "answer"),
        [
            (_SONNET, _anthropic_answer(tool=False)),
            (_SOL, _responses_answer(tool=False)),
            ("glm-5.3-scaleway", _glm_answer()),
        ],
    )
    async def test_a_long_lived_cache_marker_never_reaches_the_provider(
        self, world: _World, model_key: str, answer: dict[str, object]
    ) -> None:
        marker = {"type": "ephemeral", "ttl": "1h"}
        world.provider.answers = [answer]
        messages = [
            {"role": "system", "content": "You build web pages.", "cache_control": marker},
            {
                "role": "user",
                "content": [{"type": "text", "text": "go", "cache_control": marker}],
                "cache_control": marker,
            },
        ]
        tools = [{**_TOOLS[0], "cache_control": marker}]

        response, _ = await world.post(model_key, {"messages": messages, "tools": tools})

        assert response.status_code == 200, response.text
        assert '"ttl"' not in world.provider.requests[0].content.decode()
        assert '"1h"' not in world.provider.requests[0].content.decode()

    async def test_the_markers_of_a_sonnet_request_stay_at_the_four_of_the_client(
        self, world: _World
    ) -> None:
        marker = {"type": "ephemeral", "ttl": "1h"}
        world.provider.answers = [_anthropic_answer(tool=False)]
        messages = [{**m, "cache_control": marker} for m in _TURN_TWO]

        await world.post(_SONNET, {"messages": messages, "tools": _TOOLS})

        assert json.dumps(world.provider.body()).count('"cache_control"') <= 4


def _schema_with_refs(copies: int, *, where: str) -> dict[str, object]:
    """A tool schema of one 2 KB definition that ``copies`` properties point at."""
    big: dict[str, object] = {"type": "string", "description": "d" * 2000}
    schema: dict[str, object] = {
        "type": "object",
        "properties": {f"p{i}": {"$ref": f"#/{where}/Big"} for i in range(copies)},
    }
    if where == "components/schemas":
        schema["components"] = {"schemas": {"Big": big}}
    else:
        schema[where] = {"Big": big}
    return schema


def _answer_for(model_key: str) -> dict[str, object]:
    if model_key == _SONNET:
        return _anthropic_answer(tool=False)
    if model_key == _SOL:
        return _responses_answer(tool=False)
    return _glm_answer()


class TestToolSchemasDoNotGrowAfterTheBound:
    """FRE-1810 review: the bound counts what leaves, so a schema cannot expand after it.

    litellm 1.106.0 and 1.114.2 inline each ``$ref`` of a schema that has ``definitions`` or
    ``components.schemas`` (``sanitize_input_schema_for_anthropic``, then ``unpack_legacy_defs``
    in ``litellm_core_utils/prompt_templates/common_utils.py``). The route refuses a ``$ref``.
    """

    def test_litellm_does_inline_a_ref_so_the_refusal_is_needed(self) -> None:
        """The hazard, on litellm itself: 35 refs to one definition become 35 copies of it."""
        from litellm.litellm_core_utils.prompt_templates.common_utils import (
            sanitize_input_schema_for_anthropic,
        )

        schema = _schema_with_refs(35, where="definitions")

        sent = sanitize_input_schema_for_anthropic(schema)

        assert len(json.dumps(sent)) > 35 * 2000

    @pytest.mark.parametrize("model_key", _ROUTES)
    @pytest.mark.parametrize("where", ["definitions", "components/schemas", "$defs"])
    async def test_a_tool_schema_with_refs_is_a_400_with_no_provider_request(
        self, world: _World, model_key: str, where: str
    ) -> None:
        tool = {
            "type": "function",
            "function": {
                "name": "big",
                "description": "x",
                "parameters": _schema_with_refs(35, where=where),
            },
        }

        world.provider.answers = [_answer_for(model_key)]

        response, ledger = await world.post(model_key, {"messages": _TURN_ONE, "tools": [tool]})

        assert response.status_code == 400, response.text
        assert ledger.reserved == []
        assert world.provider.requests == []

    @pytest.mark.parametrize("model_key", _ROUTES)
    async def test_the_body_that_leaves_is_not_larger_than_the_bound(
        self, world: _World, model_key: str
    ) -> None:
        big_tool = {
            "type": "function",
            "function": {
                "name": "big",
                "description": "x",
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"p{i}": {"type": "string", "description": "d" * 500} for i in range(30)
                    },
                    # A definition that no property points at is sent as it is.
                    "$defs": {"Unused": {"type": "string", "description": "u" * 5000}},
                },
            },
        }
        world.provider.answers = [_answer_for(model_key)]

        response, ledger = await world.post(
            model_key, {"messages": _TURN_ONE, "tools": [*_TOOLS, big_tool]}
        )

        assert response.status_code == 200, response.text
        [(_, bound, _, _)] = ledger.reserved
        [request] = world.provider.requests
        assert len(request.content) <= bound


class TestNullToolCallsOnTheWire:
    """A client that echoes ``tool_calls: null`` on a plain-text turn can still call."""

    @pytest.mark.parametrize(
        ("model_key", "answer"),
        [("glm-5.3-scaleway", _glm_answer()), (_SONNET, _anthropic_answer(tool=False))],
    )
    async def test_the_call_goes_out(
        self, world: _World, model_key: str, answer: dict[str, object]
    ) -> None:
        world.provider.answers = [answer]
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello", "tool_calls": None},
            {"role": "user", "content": "again"},
        ]

        response, _ = await world.post(model_key, {"messages": messages, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        assert len(world.provider.requests) == 1


class TestSonnetThinkingOnTheWire:
    """FRE-1808 review, D: the signed thinking of a tool turn goes back, or thinking goes off."""

    async def test_the_second_request_carries_the_thinking_block_before_the_tool_use(
        self, world: _World
    ) -> None:
        world.provider.answers = [
            _anthropic_answer(tool=True, thinking="I will list the files."),
            _anthropic_answer(tool=False),
        ]
        via = world.route(_SONNET)
        first, _ = await world.post(_SONNET, {"messages": _TURN_ONE, "tools": _TOOLS}, via=via)
        [call] = _stream_free_tool_calls(first)
        turn_two = [
            *_TURN_ONE,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call],
            },
            {"role": "tool", "tool_call_id": call["id"], "content": "index.html"},
        ]

        second, _ = await world.post(_SONNET, {"messages": turn_two, "tools": _TOOLS}, via=via)

        assert second.status_code == 200, second.text
        body = world.provider.body()
        assert at(body, "thinking", "type") == "adaptive"
        assistant = next(m for m in blocks(at(body, "messages")) if m["role"] == "assistant")
        kinds = [b["type"] for b in blocks(assistant["content"])]
        assert kinds.index("thinking") < kinds.index("tool_use")
        thinking = next(b for b in blocks(assistant["content"]) if b["type"] == "thinking")
        assert thinking["signature"] == "sig-abc"
        assert thinking["thinking"] == "I will list the files."

    async def test_without_the_blocks_the_request_has_thinking_off_and_no_thinking_block(
        self, world: _World
    ) -> None:
        """A broker that restarted between two calls of a tool loop."""
        world.provider.answers = [_anthropic_answer(tool=False)]

        response, _ = await world.post(_SONNET, {"messages": _TURN_TWO, "tools": _TOOLS})

        assert response.status_code == 200, response.text
        body = world.provider.body()
        assert at(body, "thinking") == {"type": "disabled"}
        assert "output_config" not in body
        assistant = next(m for m in blocks(at(body, "messages")) if m["role"] == "assistant")
        assert not [b for b in blocks(assistant["content"]) if "thinking" in str(b["type"])]

    async def test_a_user_note_after_the_tool_results_still_needs_the_blocks(
        self, world: _World
    ) -> None:
        """A broker that restarted, and a user message that follows the tool message."""
        world.provider.answers = [_anthropic_answer(tool=False)]
        messages = [*_TURN_TWO, {"role": "user", "content": "note"}]

        await world.post(_SONNET, {"messages": messages, "tools": _TOOLS})

        assert at(world.provider.body(), "thinking") == {"type": "disabled"}

    async def test_the_first_call_of_a_job_keeps_thinking_on(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=False)]

        await world.post(_SONNET, {"messages": _TURN_ONE, "tools": _TOOLS})

        assert at(world.provider.body(), "thinking", "type") == "adaptive"


def _stream_free_tool_calls(response: httpx.Response) -> list[dict[str, object]]:
    """The tool calls of a non-streamed completion."""
    return blocks(at(response.json(), "choices", 0, "message", "tool_calls"))


class TestForcedToolChoice:
    """FRE-1808 review, E: Anthropic refuses a forced tool choice while thinking is on."""

    @pytest.mark.parametrize(
        "choice",
        ["required", {"type": "function", "function": {"name": "bash"}}],
        ids=["required", "named"],
    )
    async def test_sonnet_gets_auto(self, world: _World, choice: object) -> None:
        world.provider.answers = [_anthropic_answer(tool=True)]

        response, _ = await world.post(
            _SONNET, {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": choice}
        )

        assert response.status_code == 200, response.text
        assert at(world.provider.body(), "tool_choice", "type") == "auto"

    async def test_sonnet_keeps_none(self, world: _World) -> None:
        world.provider.answers = [_anthropic_answer(tool=False)]

        await world.post(_SONNET, {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": "none"})

        assert at(world.provider.body(), "tool_choice", "type") == "none"

    @pytest.mark.parametrize(
        ("choice", "wire"),
        [
            ("required", {"type": "any"}),
            ({"type": "function", "function": {"name": "bash"}}, {"type": "tool", "name": "bash"}),
        ],
        ids=["required", "named"],
    )
    async def test_sonnet_keeps_a_forced_choice_when_thinking_is_off(
        self, world: _World, choice: object, wire: dict[str, object]
    ) -> None:
        """No stored thinking block: the call goes out with thinking off, and Anthropic allows it."""
        world.provider.answers = [_anthropic_answer(tool=True)]

        response, _ = await world.post(
            _SONNET, {"messages": _TURN_TWO, "tools": _TOOLS, "tool_choice": choice}
        )

        assert response.status_code == 200, response.text
        body = world.provider.body()
        assert at(body, "thinking") == {"type": "disabled"}
        assert body["tool_choice"] == wire

    async def test_sol_keeps_a_forced_choice(self, world: _World) -> None:
        world.provider.answers = [_responses_answer(tool=True)]

        await world.post(_SOL, {"messages": _TURN_ONE, "tools": _TOOLS, "tool_choice": "required"})

        assert world.provider.body()["tool_choice"] == "required"
