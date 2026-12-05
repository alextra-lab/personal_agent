"""FRE-1804 AC-3 — the thinking canary and the generation probe work with Qwen4 bound as primary.

The catalog is a copy of the real files with the one documented binding line changed (see
``test_qwen4_thinking_controls.py``). The stub transport answers HTTP 500 for every body that
the Qwen4 template refuses, and streams reasoning only when the body turns thinking on.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.concurrency import set_inference_concurrency_controller
from personal_agent.llm_client.models import ModelConfig
from personal_agent.observability.slm_health import probe as probe_module
from personal_agent.observability.slm_health.cache import clear_cache
from personal_agent.observability.slm_health.thinking_canary import run_thinking_canary
from tests.personal_agent.llm_client.test_qwen4_thinking_controls import (
    LOCAL_BASE_URL,
    OFF,
    ON_HIGH,
    QWEN4,
    QWEN4_MODEL_ID,
    _catalog_at,
    _permissive_guard,
    _swapped_root,
    assert_template_safe,
    template_refusal,
)


@pytest.fixture(autouse=True)
def _isolation() -> Iterator[None]:
    clear_cache()
    set_inference_concurrency_controller(None)
    yield
    clear_cache()
    set_inference_concurrency_controller(None)
    litellm_client_module._guarded_httpx_clients.clear()
    litellm_client_module._guarded_async_http_handlers.clear()


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": QWEN4_MODEL_ID,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _stream(thinking: bool) -> bytes:
    deltas = [{"role": "assistant", "reasoning_content": "17 plus 25 is 42."}] if thinking else []
    deltas.append({"role": "assistant", "content": "42"})
    lines = [_chunk(d) for d in deltas] + [_chunk({}, "stop")]
    lines.append(
        {
            **_chunk({}),
            "choices": [],
            "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
        }
    )
    return (
        b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in lines) + b"data: [DONE]\n\n"
    )


def _env(catalog: ModelConfig, bodies: list[dict[str, Any]]) -> ExitStack:
    async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if template_refusal(body) is not None:
            return httpx.Response(500, json={"error": {"message": "template"}}, request=request)
        thinking = body["chat_template_kwargs"]["enable_thinking"]
        return httpx.Response(
            200,
            content=_stream(thinking),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    stack = ExitStack()
    for target in (
        "personal_agent.llm_client.factory.load_model_config",
        "personal_agent.config.load_model_config",
        "personal_agent.config.model_loader.load_model_config",
    ):
        stack.enter_context(patch(target, return_value=catalog))
    stack.enter_context(
        patch(
            "personal_agent.llm_client.provider_health.fetch_served_model_ids",
            new=AsyncMock(return_value={QWEN4_MODEL_ID}),
        )
    )
    stack.enter_context(
        patch(
            "personal_agent.observability.slm_health.probe._provider_active_count",
            return_value=0,
        )
    )
    stack.enter_context(
        patch.object(litellm_client_module, "get_domain_guard", return_value=_permissive_guard())
    )
    stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle))
    return stack


@pytest.fixture
def swapped_catalog(tmp_path: Path) -> ModelConfig:
    return _catalog_at(_swapped_root(tmp_path))


@pytest.mark.asyncio
async def test_canary_reads_both_arms_and_does_not_skip(swapped_catalog: ModelConfig) -> None:
    bodies: list[dict[str, Any]] = []
    with _env(swapped_catalog, bodies):
        result = await run_thinking_canary(base_url=LOCAL_BASE_URL, trace_id="fre1804")

    assert result.skip_reason is None
    assert result.error is None
    assert result.ok is True
    assert result.on_reasoning_chars and result.on_reasoning_chars > 0
    assert result.off_reasoning_chars == 0
    on_body, off_body = bodies
    assert on_body["chat_template_kwargs"] == ON_HIGH
    assert off_body["chat_template_kwargs"] == OFF
    for body in bodies:
        assert_template_safe(body)


@pytest.mark.asyncio
async def test_canary_goes_red_when_the_off_control_does_not_take_effect(
    swapped_catalog: ModelConfig,
) -> None:
    """Seeded negative: a server that thinks despite enable_thinking false reads red."""
    bodies: list[dict[str, Any]] = []

    async def _always_thinks(_self: Any, request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=_stream(True),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    with (
        _env(swapped_catalog, []) as stack,
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _always_thinks),
    ):
        result = await run_thinking_canary(base_url=LOCAL_BASE_URL, trace_id="fre1804")
        del stack
    assert result.ok is False


@pytest.mark.asyncio
async def test_generation_probe_sends_a_template_safe_body_and_reads_up(
    swapped_catalog: ModelConfig,
) -> None:
    bodies: list[dict[str, Any]] = []

    def _client(*, timeout: float) -> httpx.AsyncClient:
        async def _answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if template_refusal(body) is not None:
                return httpx.Response(500, json={"error": "template"}, request=request)
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}}]}, request=request
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_answer), timeout=timeout)

    with (
        _env(swapped_catalog, []),
        patch.object(probe_module, "create_guarded_http_client", _client),
    ):
        ok, reason = await probe_module._probe_generation(
            base_url=LOCAL_BASE_URL, timeout_s=5.0, trace_id="fre1804"
        )

    assert (ok, reason) == (True, None)
    assert len(bodies) == 1
    assert bodies[0]["model"] == QWEN4_MODEL_ID
    assert bodies[0]["chat_template_kwargs"] == ON_HIGH
    assert_template_safe(bodies[0])


@pytest.mark.asyncio
async def test_generation_probe_body_for_flash_next_is_unchanged(tmp_path: Path) -> None:
    """The plain llama.cpp dialect adds no chat_template_kwargs to the probe (default thinks).

    FRE-1804: the real primary is Qwen4 since 2026-12-05, so this test reverts the one binding
    line in a copy, which is the documented revert.
    """
    root = _swapped_root(tmp_path)
    roles = root / "config" / "model_roles.yaml"
    roles.write_text(
        roles.read_text().replace(f"deployment: {QWEN4},", "deployment: qwen3.8-flash-next,")
    )
    catalog = _catalog_at(root)
    assert catalog.roles["primary"].deployment == "qwen3.8-flash-next"
    bodies: list[dict[str, Any]] = []

    def _client(*, timeout: float) -> httpx.AsyncClient:
        async def _answer(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}}]}, request=request
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_answer), timeout=timeout)

    flash_id = catalog.models["qwen3.8-flash-next"].id
    with (
        patch.object(probe_module, "create_guarded_http_client", _client),
        patch.object(
            probe_module,
            "_resolve_probe_target",
            AsyncMock(return_value=(("slm_local", flash_id), None)),
        ),
        patch("personal_agent.config.model_loader.load_model_config", return_value=catalog),
    ):
        ok, _ = await probe_module._probe_generation(
            base_url=LOCAL_BASE_URL, timeout_s=5.0, trace_id="fre1804"
        )

    assert ok is True
    assert bodies == [
        {
            "model": flash_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": False,
        }
    ]
    assert QWEN4 not in json.dumps(bodies)
