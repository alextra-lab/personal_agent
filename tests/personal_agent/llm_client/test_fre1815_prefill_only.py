"""The prefill-only request and the hooks of the prefix warm-up (FRE-1815, option c).

Like ``test_local_via_litellm.py``, these tests use the real factory and the real litellm
dispatch. Only the outbound transport is replaced, so each assertion reads the request body that
went on the wire.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.concurrency import set_inference_concurrency_controller
from personal_agent.llm_client.litellm_client import LiteLLMClient
from personal_agent.llm_client.prefix_warm_state import (
    get_prefix_warm_state,
    reset_prefix_warm_state,
)
from personal_agent.llm_client.prompt_identity import PromptIdentity
from personal_agent.llm_client.types import ModelRole
from personal_agent.telemetry.trace import SystemTraceContext
from tests.personal_agent.llm_client.test_local_via_litellm import (
    BUDGET_KEY,
    _clear_guarded_client_caches,  # noqa: F401  (autouse fixture)
    _local_catalog,
    _permissive_guard,
    _plain_stream,
    _real_tracer,
    _reset_concurrency_singleton,  # noqa: F401  (autouse fixture)
)

_TOOLS = [
    {
        "type": "function",
        "function": {"name": "t1", "description": "d", "parameters": {"type": "object"}},
    }
]
_SYSTEM = "static system prompt"
_SESSION = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    reset_prefix_warm_state()
    yield
    reset_prefix_warm_state()
    set_inference_concurrency_controller(None)


class _Wire:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.events: list[str] = []


def _client_and_wire(stack: ExitStack) -> tuple[LiteLLMClient, _Wire]:
    from personal_agent.llm_client.factory import get_llm_client_for_key

    wire = _Wire()
    catalog = _local_catalog()

    async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
        wire.headers.append(dict(request.headers))
        wire.bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=_plain_stream(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    real_info = litellm_client_module.log.info

    def _record_info(event: str, **payload: Any) -> Any:
        wire.events.append(event)
        return real_info(event, **payload)

    stack.enter_context(
        patch("personal_agent.llm_client.factory.load_model_config", return_value=catalog)
    )
    stack.enter_context(patch("personal_agent.config.load_model_config", return_value=catalog))
    stack.enter_context(
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock())
    )
    stack.enter_context(patch.object(litellm_client_module.log, "info", _record_info))
    stack.enter_context(
        patch("personal_agent.telemetry.spans.get_tracer", return_value=_real_tracer())
    )
    stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle))
    client = get_llm_client_for_key(BUDGET_KEY, budget_role="main_inference")
    client._egress_guard = _permissive_guard()
    return client, wire


@pytest.mark.asyncio
async def test_prefill_only_sends_the_prefix_of_a_real_call_with_one_output_token() -> None:
    with ExitStack() as stack:
        client, wire = _client_and_wire(stack)
        trace_ctx = SystemTraceContext.new("fre1815", session_id=_SESSION)
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "What is the date?"}],
            trace_ctx=trace_ctx,
            system_prompt=_SYSTEM,
            tools=_TOOLS,
        )
        result = await client.prefill_only(
            messages=[{"role": "user", "content": "ready"}],
            system_prompt=_SYSTEM,
            tools=_TOOLS,
            trace_id="a" * 32,
            timeout_s=30.0,
        )
    real, warm = wire.bodies
    assert warm["max_tokens"] == 1
    assert warm["stream"] is True
    assert warm["messages"][0] == real["messages"][0] == {"role": "system", "content": _SYSTEM}
    assert warm["messages"][1]["content"] == "ready"
    differing = {k for k in set(real) | set(warm) if real.get(k) != warm.get(k)}
    assert differing <= {"messages", "max_tokens"}
    assert warm["cache_prompt"] is True
    assert warm["tools"] == real["tools"]
    # FRE-1971: the warm-up sends the strict form that a real turn sends.
    assert all(tool["function"]["strict"] is True for tool in warm["tools"])
    # The warm-up carries its own trace id and no session id: its span stays out of turn tables.
    assert wire.headers[1]["x-trace-id"] == "a" * 32
    assert "x-session-id" not in wire.headers[1]
    assert wire.headers[0]["x-session-id"] == _SESSION
    assert result.prompt_tokens == 1120
    assert result.cached_tokens == 900


@pytest.mark.asyncio
async def test_prefill_only_is_not_a_turn() -> None:
    """No model-call event, and it holds no concurrency slot."""
    with ExitStack() as stack:
        client, wire = _client_and_wire(stack)
        from personal_agent.llm_client.concurrency import get_inference_concurrency_controller

        seen_active: list[int] = []
        real_post = httpx.AsyncHTTPTransport.handle_async_request

        async def _spy(self: Any, request: httpx.Request) -> httpx.Response:
            status = get_inference_concurrency_controller().get_status()
            seen_active.append(status["models"].get(BUDGET_KEY, {}).get("active", 0))
            return await real_post(self, request)

        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _spy))
        await client.prefill_only(
            messages=[{"role": "user", "content": "ready"}],
            system_prompt=_SYSTEM,
            tools=_TOOLS,
            trace_id="b" * 32,
            timeout_s=30.0,
        )
    assert seen_active == [0]
    assert "model_call_completed" not in wire.events
    assert "model_call_started" not in wire.events


@pytest.mark.asyncio
async def test_a_real_user_facing_call_cancels_a_running_warmup() -> None:
    state = get_prefix_warm_state()
    with ExitStack() as stack:
        client, _wire = _client_and_wire(stack)
        warm = asyncio.create_task(asyncio.sleep(60))
        state.start_warmup(BUDGET_KEY, "default", "other", warm)
        assert state.prefix_recently_used(BUDGET_KEY, "default", 600)
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "hello"}],
            trace_ctx=SystemTraceContext.new("fre1815", session_id=_SESSION),
        )
        with pytest.raises(asyncio.CancelledError):
            await warm
    assert warm.cancelled()
    # The cancelled read was not complete, so the prompt start is not counted as warm.
    assert not state.prefix_recently_used(BUDGET_KEY, "default", 600)


@pytest.mark.asyncio
async def test_a_real_primary_call_marks_its_prompt_start_and_session() -> None:
    state = get_prefix_warm_state()
    identity = PromptIdentity(
        callsite="orchestrator.primary", static_prefix_hash="x", dynamic_hash="y"
    )
    with ExitStack() as stack:
        client, _wire = _client_and_wire(stack)
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "hello"}],
            trace_ctx=SystemTraceContext.new("fre1815", session_id=_SESSION),
            prompt_identity=identity,
        )
    assert state.prefix_recently_used(BUDGET_KEY, "default", 600)
    assert state.slots_held(BUDGET_KEY, 600, excluding=None) == 1
    assert state.slots_held(BUDGET_KEY, 600, excluding=_SESSION) == 0


@pytest.mark.asyncio
async def test_a_non_primary_call_does_not_mark_the_prompt_start() -> None:
    with ExitStack() as stack:
        client, _wire = _client_and_wire(stack)
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "hello"}],
            trace_ctx=SystemTraceContext.new("fre1815", session_id=_SESSION),
        )
    assert not get_prefix_warm_state().prefix_recently_used(BUDGET_KEY, "default", 600)
