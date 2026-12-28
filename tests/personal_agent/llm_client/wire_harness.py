"""A transport stub for wire-request tests of the local llama.cpp dialects (FRE-1909).

It replaces only the HTTP transport. The real factory door, the real client and the real
``litellm.acompletion()`` build the request, so a test reads the serialized body that would
leave the process. The pattern is the one of ``test_qwen4_thinking_controls.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.llm_client.models import ModelConfig
from personal_agent.llm_client.types import ModelRole
from personal_agent.security import DomainGuard
from personal_agent.telemetry.trace import SystemTraceContext


def _sse_reply(model_id: str) -> bytes:
    chunks: list[dict[str, Any]] = [
        {"delta": {"role": "assistant", "content": "ok"}, "finish_reason": None},
        {"delta": {}, "finish_reason": "stop"},
    ]
    lines = [
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model_id,
            "choices": [{"index": 0, **chunk}],
        }
        for chunk in chunks
    ]
    usage = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model_id,
        "choices": [],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }
    payload = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in [*lines, usage])
    return payload + b"data: [DONE]\n\n"


def _permissive_guard() -> DomainGuard:
    guard = DomainGuard(cache_path=Path("telemetry/security/_unused_test_blocklist.json"))
    guard._blocklist = frozenset()
    guard._last_loaded = datetime.now(timezone.utc)
    return guard


@contextmanager
def wire_env(catalog: ModelConfig, bodies: list[dict[str, Any]], model_id: str) -> Iterator[None]:
    """Serve ``catalog`` to the factory and record each body that the transport receives."""

    async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=_sse_reply(model_id),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    with ExitStack() as stack:
        for target in (
            "personal_agent.llm_client.factory.load_model_config",
            "personal_agent.config.load_model_config",
            "personal_agent.config.model_loader.load_model_config",
        ):
            stack.enter_context(patch(target, return_value=catalog))
        stack.enter_context(
            patch.object(
                litellm_client_module, "get_domain_guard", return_value=_permissive_guard()
            )
        )
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle))
        yield


async def send_mode(
    catalog: ModelConfig,
    key: str,
    mode: str,
    *,
    messages: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """Send one request to a catalog entry in a named mode and return the wire body.

    Args:
        catalog: The catalog to serve to the factory.
        key: The deployment key.
        mode: The catalog mode to request.
        messages: The messages to send; one user message "hello" when omitted.
        tools: OpenAI-format tool definitions to send, or ``None`` for none.
        system_prompt: A system prompt to send, or ``None``.

    Returns:
        The JSON body that the stubbed transport received.
    """
    bodies: list[dict[str, Any]] = []
    model_id = catalog.models[key].id
    with wire_env(catalog, bodies, model_id):
        client = get_llm_client_for_key(key, budget_role="main_inference", mode=mode)
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=messages if messages is not None else [{"role": "user", "content": "hello"}],
            tools=tools,
            system_prompt=system_prompt,
            trace_ctx=SystemTraceContext.new("fre1909"),
        )
    assert len(bodies) == 1
    return bodies[0]


def wire_without_messages(body: dict[str, Any]) -> str:
    """The request body minus the messages, as one canonical JSON string."""
    return json.dumps({k: v for k, v in body.items() if k != "messages"}, sort_keys=True)
