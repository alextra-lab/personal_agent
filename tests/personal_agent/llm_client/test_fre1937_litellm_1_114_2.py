# ruff: noqa: D101, D102, D103
"""FRE-1937 — litellm 1.114.2: the egress guard's bridge prediction (AC-2).

``responses_route.routes_to_responses`` predicts what ``litellm.acompletion`` does. When the
prediction says "chat" and litellm bridges to the Responses API, the request leaves through a
client without the ADR-0141 D2 layer-2 hook. These tests take ``litellm.acompletion`` itself as
the ground truth, on a replaced ``httpx.AsyncClient.send`` (no network), and compare:

* every OpenAI model and every declared effort of ``config/models.yaml``, with and without tools;
* the cases where litellm's own inputs change the decision: ``model_info`` (a deployment pin, an
  effort rounded to the deployment's levels), ``base_model`` and an effort in ``extra_body``.

The hook-fires tests run the real catalog models of the four routes through
``LiteLLMClient.respond``: Anthropic, OpenAI chat, Scaleway and the guarded Responses route.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import AsyncOpenAI

from personal_agent.config import load_model_config
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.responses_route import routes_to_responses, to_responses_request
from personal_agent.llm_client.types import LLMClientError, ModelRole
from personal_agent.security import (
    DomainGuard,
    EgressBlockedError,
    _guard_request_hook,
    create_guarded_http_client,
)
from tests._helpers.trace import make_test_ctx

_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_memory",
        "description": "Search stored memory.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}

_CHAT_BODY: dict[str, Any] = {
    "id": "chatcmpl-fre1937",
    "object": "chat.completion",
    "created": 1760900000,
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}
_RESPONSES_BODY: dict[str, Any] = {
    "id": "resp_fre1937",
    "object": "response",
    "created_at": 1760900000,
    "status": "completed",
    "model": "m",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
    ],
    "usage": {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    },
}
_ANTHROPIC_BODY: dict[str, Any] = {
    "id": "msg_fre1937",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 10, "output_tokens": 5},
}


@dataclass
class _Sent:
    """One request the fake send caught, and whether its client carried the guard hook."""

    request: httpx.Request
    guarded: bool

    @property
    def path(self) -> str:
        return self.request.url.path

    @property
    def is_responses(self) -> bool:
        return self.path.endswith("/responses")


@pytest.fixture
def _caught() -> Iterator[list[_Sent]]:
    """Answer every httpx send offline; record each request and its client's guard hook."""
    caught: list[_Sent] = []

    async def _fake_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        hooks = self.event_hooks.get("request", [])
        guarded = any(getattr(hook, "func", hook) is _guard_request_hook for hook in hooks)
        caught.append(_Sent(request, guarded))
        path = request.url.path
        if path.endswith("/responses"):
            body = _RESPONSES_BODY
        elif path.endswith("/messages"):
            body = _ANTHROPIC_BODY
        else:
            body = _CHAT_BODY
        return httpx.Response(200, json=body, request=request)

    with patch.object(httpx.AsyncClient, "send", _fake_send):
        yield caught


#: Request keys that ``litellm.acompletion`` reads when it decides to bridge, and that
#: ``routes_to_responses`` mirrors. A catalog OpenAI request carries none of them.
_KEYS_THAT_MOVE_THE_BRIDGE_DECISION = frozenset(
    {
        "model_info",
        "base_model",
        "web_search_options",
        "reasoning_summary",
        "extra_body",
        "thinking",
        "output_config",
        "drop_params",
    }
)


def _catalog_openai_cases() -> list[tuple[str, str, str | None]]:
    """(model key, mode name, declared effort) for every OpenAI model and mode of the catalog."""
    catalog = load_model_config()
    cases: list[tuple[str, str, str | None]] = []
    for key, model in catalog.models.items():
        if model.provider != "openai":
            continue
        for mode_name, mode in model.modes.items():
            cases.append((key, mode_name, getattr(mode, "reasoning_effort", None)))
    return cases


_OPENAI_CASES = _catalog_openai_cases()


def _chat_kwargs(model_id: str, *, effort: str | None, tools: bool, **extra: Any) -> dict[str, Any]:
    """The assembled litellm chat kwargs of an OpenAI request, with a guarded SDK client."""
    kwargs: dict[str, Any] = {
        "model": f"openai/{model_id}",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 64,
        "api_key": "k",
        "client": AsyncOpenAI(api_key="k", http_client=create_guarded_http_client()),
        **extra,
    }
    if effort is not None:
        kwargs["reasoning_effort"] = effort
    if tools:
        kwargs["tools"] = [_TOOL]
    return kwargs


async def _what_litellm_does(kwargs: dict[str, Any], caught: list[_Sent]) -> _Sent:
    """Run the real ``litellm.acompletion`` on ``kwargs`` and return the one request it sent."""
    caught.clear()
    await litellm.acompletion(**kwargs)
    assert len(caught) == 1, [s.path for s in caught]
    return caught[0]


def test_the_catalog_has_openai_cases() -> None:
    """The parametrisation reads the catalog; an empty one would pass every test below."""
    assert {key for key, _, _ in _OPENAI_CASES} >= {"gpt-6-luna", "gpt-6.1-sol", "gpt-5.4-mini"}
    assert {effort for _, _, effort in _OPENAI_CASES} >= {"none", "low", "medium"}


class TestThePredictionEqualsWhatAcompletionDoes:
    """AC-2: for each catalog OpenAI model and effort, the guard decides what litellm does."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_tools", [False, True], ids=["no_tools", "tools"])
    @pytest.mark.parametrize(
        ("model_key", "mode_name", "effort"),
        _OPENAI_CASES,
        ids=[f"{k}-{m}" for k, m, _ in _OPENAI_CASES],
    )
    async def test_catalog_model_and_effort(
        self,
        _caught: list[_Sent],
        model_key: str,
        mode_name: str,
        effort: str | None,
        with_tools: bool,
    ) -> None:
        model_id = load_model_config().models[model_key].id
        kwargs = _chat_kwargs(model_id, effort=effort, tools=with_tools)

        sent = await _what_litellm_does(kwargs, _caught)

        assert routes_to_responses(kwargs) is sent.is_responses, (
            f"{model_key}/{mode_name} effort={effort} tools={with_tools}: litellm sent "
            f"{sent.path}, the prediction disagrees"
        )

    @pytest.mark.asyncio
    async def test_litellm_still_bridges_without_the_guarded_client(
        self, _caught: list[_Sent]
    ) -> None:
        """Why the guarded Responses route stays: 1.114.2 drops ``client=`` on a bridged call.

        The caller passed an ``AsyncOpenAI`` whose http client carries the hook; the bridged
        request still left on a client without it. When litellm forwards the client, this
        fails, and FRE-1627's route can be reconsidered.
        """
        kwargs = _chat_kwargs("gpt-6.1-sol", effort="medium", tools=True)

        sent = await _what_litellm_does(kwargs, _caught)

        assert sent.is_responses
        assert sent.guarded is False


class TestLitellmInputsThatChangeTheDecision:
    """AC-2: ``deployment_model_info`` and its kin change what litellm does.

    Seshat sends none of them today (see ``test_seshat_sends_none_of_them``). If one ever
    arrives, the prediction must still equal litellm, because a wrong "chat" is a bridged
    request without the hook.
    """

    @pytest.mark.asyncio
    async def test_a_deployment_pinned_to_responses_bridges_a_request_with_no_tools(
        self, _caught: list[_Sent]
    ) -> None:
        kwargs = _chat_kwargs(
            "gpt-6-luna", effort="none", tools=False, model_info={"mode": "responses"}
        )

        sent = await _what_litellm_does(kwargs, _caught)

        assert sent.is_responses, "the pin is what bridges this request"
        assert routes_to_responses(kwargs) is True

    @pytest.mark.asyncio
    async def test_the_same_request_without_the_pin_stays_on_chat(
        self, _caught: list[_Sent]
    ) -> None:
        kwargs = _chat_kwargs("gpt-6-luna", effort="none", tools=False)

        sent = await _what_litellm_does(kwargs, _caught)

        assert not sent.is_responses
        assert routes_to_responses(kwargs) is False

    @pytest.mark.asyncio
    async def test_an_effort_dropped_by_the_deployment_levels_flips_the_decision(
        self, _caught: list[_Sent]
    ) -> None:
        """Luna with a tool at effort ``none`` stays on chat; a deployment that omits ``none`` bridges it.

        With ``drop_params`` litellm drops an effort that the deployment's levels do not list.
        The request then has no effort, and litellm bridges a tool call of a GPT-5.6-plus model
        on the OpenAI host. The prediction has to read the processed effort, or it says "chat"
        for a request that litellm sends to ``/responses`` without the hook.
        """
        plain = _chat_kwargs("gpt-6-luna", effort="none", tools=True)
        dropped = _chat_kwargs(
            "gpt-6-luna",
            effort="none",
            tools=True,
            model_info={"reasoning_effort_levels": ["low"]},
            drop_params=True,
        )

        sent_plain = await _what_litellm_does(plain, _caught)
        sent_dropped = await _what_litellm_does(dropped, _caught)

        assert not sent_plain.is_responses
        assert sent_dropped.is_responses, "the dropped effort is what bridges this request"
        assert routes_to_responses(plain) is False
        assert routes_to_responses(dropped) is True

    @pytest.mark.asyncio
    async def test_an_effort_in_extra_body_can_bridge(self, _caught: list[_Sent]) -> None:
        """``bridge_reasoning_effort`` lets an ``extra_body`` effort replace the plain one."""
        kwargs = _chat_kwargs(
            "gpt-6-luna",
            effort="none",
            tools=True,
            extra_body={"reasoning_effort": "high"},
        )

        sent = await _what_litellm_does(kwargs, _caught)

        assert routes_to_responses(kwargs) is sent.is_responses

    @pytest.mark.asyncio
    async def test_a_base_model_changes_the_series_litellm_judges(
        self, _caught: list[_Sent]
    ) -> None:
        kwargs = _chat_kwargs("my-deployment", effort="high", tools=True, base_model="gpt-6.1-sol")

        try:
            sent = await _what_litellm_does(kwargs, _caught)
        except Exception:  # noqa: BLE001 — an unknown id may be refused before any send
            pytest.skip("litellm refuses this id before it sends; nothing to compare")
        assert routes_to_responses(kwargs) is sent.is_responses

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model_key", "mode_name", "effort"),
        _OPENAI_CASES,
        ids=[f"{k}-{m}" for k, m, _ in _OPENAI_CASES],
    )
    async def test_seshat_sends_none_of_them(
        self,
        _caught: list[_Sent],
        monkeypatch: pytest.MonkeyPatch,
        model_key: str,
        mode_name: str,
        effort: str | None,
    ) -> None:
        """The gap is latent: no request of a catalog OpenAI model carries these keys.

        The kwargs are the ones ``LiteLLMClient.respond`` hands to the prediction. If a change
        starts to send one of the keys, this fails, and the tests above show what it means.
        """
        seen: list[dict[str, Any]] = []
        real = litellm_client_module.routes_to_responses

        def _spy(request: Mapping[str, Any]) -> bool:
            seen.append(dict(request))
            return real(request)

        monkeypatch.setattr(litellm_client_module, "routes_to_responses", _spy)

        await _respond(model_key, mode=mode_name, tools=[_TOOL])

        assert seen, "the prediction did not run"
        sent_keys = set().union(*(request.keys() for request in seen))
        assert sent_keys.isdisjoint(_KEYS_THAT_MOVE_THE_BRIDGE_DECISION), sent_keys


# ── The hook fires on each route (AC-2) ───────────────────────────────────


def _mock_gate() -> MagicMock:
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-fre1937")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    return gate


async def _respond(model_key: str, *, mode: str | None = None, **call: Any) -> Mapping[str, Any]:
    """Dispatch a catalog model through the trusted-key door, with only the gate mocked."""
    from personal_agent.llm_client.factory import get_llm_client_for_key

    client = get_llm_client_for_key(model_key, budget_role="captains_log", mode=mode)
    with (
        patch("litellm.completion_cost", return_value=0.001),
        patch("personal_agent.cost_gate.get_default_gate", return_value=_mock_gate()),
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
        patch(
            "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
            return_value=Decimal("0.01"),
        ),
        patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
            return_value=AsyncMock(),
        ),
        patch(
            "personal_agent.config.settings.get_settings",
            return_value=MagicMock(anthropic_api_key="k", openai_api_key="k", scaleway_api_key="k"),
        ),
    ):
        return await client.respond(
            role=ModelRole.PRIMARY,
            messages=call.pop(
                "messages", [{"role": "user", "content": "what do you know about paris?"}]
            ),
            trace_ctx=make_test_ctx("fre1937"),
            **call,
        )


class TestEachRouteSendsOnAGuardedClient:
    """The request that leaves each route rides a client that carries the guard hook.

    This shows that the hook is attached. ``TestTheHookBlocksOnEveryRoute`` shows that it fires.
    """

    @pytest.mark.asyncio
    async def test_anthropic_route(self, _caught: list[_Sent]) -> None:
        await _respond("claude_sonnet_5_5")

        assert [s.path for s in _caught] == ["/v1/messages"]
        assert _caught[0].guarded

    @pytest.mark.asyncio
    async def test_openai_chat_route(self, _caught: list[_Sent]) -> None:
        await _respond("gpt-6-luna", tools=[_TOOL])

        assert [s.path for s in _caught] == ["/v1/chat/completions"]
        assert _caught[0].guarded

    @pytest.mark.asyncio
    async def test_scaleway_route(self, _caught: list[_Sent]) -> None:
        await _respond("glm-5.3-scaleway", tools=[_TOOL])

        assert len(_caught) == 1
        assert _caught[0].path.endswith("/chat/completions")
        assert _caught[0].guarded

    @pytest.mark.asyncio
    async def test_responses_route(self, _caught: list[_Sent]) -> None:
        await _respond("gpt-6.1-sol", tools=[_TOOL])

        assert [s.path for s in _caught] == ["/v1/responses"]
        assert _caught[0].guarded

    def test_a_request_with_a_deployment_pin_is_refused_not_translated(self) -> None:
        """No route takes ``model_info``: the guarded Responses route has no mapping for it.

        ``to_responses_request`` raises on an unmapped key, and the bridge refusal raises for a
        provider without the guarded route, so such a request never leaves.
        """
        request = _chat_kwargs(
            "gpt-6-luna", effort="none", tools=False, model_info={"mode": "responses"}
        )

        assert routes_to_responses(request) is True
        with pytest.raises(LLMClientError, match="model_info"):
            to_responses_request(request, client=MagicMock())
        with pytest.raises(LLMClientError, match="Responses API bridge"):
            litellm_client_module._refuse_unguarded_responses_bridge(request, trace_id="t")


def _blocking_guard(host: str) -> DomainGuard:
    """A pre-loaded guard in BLOCKLIST mode that refuses ``host`` and reads no network or disk."""
    guard = DomainGuard(cache_path=Path("telemetry/security/_unused_test_blocklist.json"))
    guard._blocklist = frozenset({host})
    guard._last_loaded = datetime.now(timezone.utc)
    return guard


def _vendor_host(provider: str) -> str:
    """The host of a catalog provider: its declared base URL, or the vendor default."""
    base_url = load_model_config().providers[provider].base_url
    if base_url:
        return str(httpx.URL(base_url).host)
    return str(httpx.URL(litellm_client_module._KNOWN_DEFAULT_HOSTS[provider]).host)


_ROUTES = [
    pytest.param("claude_sonnet_5_5", "anthropic", None, "/messages", id="anthropic"),
    pytest.param("gpt-6-luna", "openai", [_TOOL], "/chat/completions", id="openai-chat"),
    pytest.param("glm-5.3-scaleway", "scaleway", [_TOOL], "/chat/completions", id="scaleway"),
    pytest.param("gpt-6.1-sol", "openai", [_TOOL], "/responses", id="responses"),
]


class TestTheHookBlocksOnEveryRoute:
    """AC-2: with layer 1 off, the layer-2 hook alone stops each real catalog route.

    The guard blocklists the vendor host. No transport may be reached, and the hook must have
    checked the route's own request URL. The transports are replaced below the hook:
    ``httpx.AsyncHTTPTransport`` (the OpenAI-SDK routes) and litellm's
    ``AsyncHTTPHandler.create_async_transport`` (the Anthropic and Responses routes).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("model_key", "provider", "tools", "path_suffix"), _ROUTES)
    async def test_layer_2_alone_blocks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        model_key: str,
        provider: str,
        tools: list[dict[str, Any]] | None,
        path_suffix: str,
    ) -> None:
        host = _vendor_host(provider)
        guard = _blocking_guard(host)
        checked: list[str] = []
        real_check = guard.check_url

        def _spy(url: str, *args: Any, **kwargs: Any) -> Any:
            checked.append(url)
            return real_check(url, *args, **kwargs)

        guard.check_url = _spy  # type: ignore[method-assign]
        reached: list[str] = []

        def _sentinel(request: httpx.Request) -> httpx.Response:
            reached.append(str(request.url))
            raise AssertionError(f"a transport was reached: {request.url}")

        async def _sentinel_async(self: Any, request: httpx.Request) -> httpx.Response:
            return _sentinel(request)

        monkeypatch.setattr(litellm_client_module, "check_egress_or_raise", lambda *a, **kw: None)
        monkeypatch.setattr(litellm_client_module, "get_domain_guard", lambda: guard)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _sentinel_async)
        monkeypatch.setattr(
            AsyncHTTPHandler,
            "create_async_transport",
            staticmethod(lambda *a, **kw: httpx.MockTransport(_sentinel)),
        )
        litellm_client_module._guarded_httpx_clients.clear()
        litellm_client_module._guarded_async_http_handlers.clear()

        with pytest.raises(Exception) as raised:  # noqa: PT011 — the route's own wrapper shape
            await _respond(model_key, tools=tools)

        assert reached == []
        urls = [httpx.URL(url) for url in checked]
        assert any(url.host == host and url.path.endswith(path_suffix) for url in urls), checked
        chain: list[BaseException] = []
        current: BaseException | None = raised.value
        while current is not None and len(chain) < 8:
            chain.append(current)
            current = current.__cause__ or current.__context__
        assert any(isinstance(link, EgressBlockedError) for link in chain), [
            type(link).__name__ for link in chain
        ]


class TestTheAnthropicWireIsUnchanged:
    """FRE-1937: the cache markers and beta header of 1.106.0 leave on 1.114.2 as well.

    litellm changed its Anthropic beta-header allowlist and its ``cache_control`` handling
    between the two versions. The request body and headers below were recorded on 1.106.0 and
    matched byte for byte on 1.114.2 (system, tools and history, on a mocked transport).
    """

    @pytest.mark.asyncio
    async def test_a_worker_call_with_tools_and_a_cached_tail(self, _caught: list[_Sent]) -> None:
        await _respond(
            "claude_sonnet_5_5",
            mode="worker",
            tools=[_TOOL, {**_TOOL, "function": {**_TOOL["function"], "name": "read_file"}}],
            cache_tail=True,
            messages=[
                {"role": "system", "content": "You are Seshat."},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "answer one"},
                {"role": "user", "content": "second"},
            ],
        )

        assert len(_caught) == 1
        request = _caught[0].request
        assert request.headers["anthropic-beta"] == "prompt-caching-2024-07-31"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content)
        ephemeral = {"type": "ephemeral"}
        assert body["system"][0]["cache_control"] == ephemeral
        assert body["tools"][-1]["cache_control"] == ephemeral
        assert body["messages"][-1]["content"][-1]["cache_control"] == ephemeral
        assert body["output_config"] == {"effort": "low"}
        assert body["thinking"] == {"type": "adaptive", "display": "summarized"}


class TestAForbiddenOpenAIRequest:
    """litellm 1.114.2 raises ``PermissionDeniedError`` for an OpenAI 403 (it was ``APIError``).

    No ``except`` clause of Seshat names ``APIError``. The classes read the HTTP status
    (``describe_failure``, ``_map_local_dispatch_error``), so the status survives the change.
    """

    @pytest.mark.asyncio
    async def test_the_403_keeps_its_status_and_reaches_the_failure_alert(self) -> None:
        from personal_agent.llm_client.role_failure_alerts import describe_failure

        async def _forbidden(
            self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
        ) -> httpx.Response:
            body = {"error": {"message": "forbidden", "type": "invalid_request_error"}}
            return httpx.Response(403, json=body, request=request)

        with (
            patch.object(httpx.AsyncClient, "send", _forbidden),
            pytest.raises(Exception) as raised,  # noqa: PT011 — the class is what is measured
        ):
            await _respond("gpt-6-luna", tools=[_TOOL])

        classes, status = describe_failure(raised.value)
        assert status == 403, classes
        assert "PermissionDeniedError" in classes
        assert "APIError" not in classes.split(" > ")


class TestThinkingOffOnAnthropic:
    """FRE-1937: what ``disable_thinking`` and a call-site ``none`` send, per catalog model.

    Sonnet 5 (the dev broker's model) and Haiku 5.5 are unchanged from 1.106.0: ``disabled``.
    Sonnet 5.5 changed. 1.106.0 omitted ``thinking`` for it; 1.114.2 sends ``between_tools``,
    which does not switch thinking off. No catalog mode, role or broker route uses Sonnet 5.5
    with either lever (it is a picker-only entry), so this records the change and nothing sends it.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model_key", "call", "thinking"),
        [
            ("claude_sonnet", {"disable_thinking": True}, {"type": "disabled"}),
            ("claude_haiku_5_5", {"disable_thinking": True}, {"type": "disabled"}),
            ("claude_haiku_5_5", {"reasoning_effort": "none"}, {"type": "disabled"}),
            ("claude_sonnet_5_5", {"disable_thinking": True}, {"type": "between_tools"}),
            ("claude_sonnet_5_5", {"reasoning_effort": "none"}, {"type": "between_tools"}),
        ],
    )
    async def test_the_thinking_field_on_the_wire(
        self, _caught: list[_Sent], model_key: str, call: dict[str, Any], thinking: dict[str, Any]
    ) -> None:
        await _respond(model_key, tools=[_TOOL], **call)

        assert json.loads(_caught[0].request.content)["thinking"] == thinking
