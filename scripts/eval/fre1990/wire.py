"""The wire body of a request to the local model, built by the real client (FRE-1990).

The real factory door, the real client and the real ``litellm.acompletion()`` build the request.
Only the transport is stubbed, so the body that this module returns is the one that would leave
the process. The pattern is the one of ``tests/personal_agent/llm_client/wire_harness.py``.
"""

from __future__ import annotations

import asyncio
import json
import weakref
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.llm_client.models import ModelConfig
from personal_agent.llm_client.types import ModelRole
from personal_agent.security import DomainGuard
from personal_agent.telemetry.trace import SystemTraceContext

#: The catalog key of the local primary.
LOCAL_PRIMARY_KEY = "qwen4-35b-a3b"
#: The transport patch is global, so two builds must not overlap.
_BUILD_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_CATALOG_PATH = Path(__file__).resolve().parents[3] / "config" / "models.yaml"


def _sse_reply(model_id: str) -> bytes:
    def _chunk(
        choice: dict[str, Any] | None, usage: dict[str, int] | None = None
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model_id,
            "choices": [] if choice is None else [{"index": 0, **choice}],
        }
        if usage is not None:
            data["usage"] = usage
        return data

    chunks = [
        _chunk({"delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}),
        _chunk({"delta": {}, "finish_reason": "stop"}),
        _chunk(None, {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}),
    ]
    payload = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return payload + b"data: [DONE]\n\n"


def _permissive_guard() -> DomainGuard:
    guard = DomainGuard(cache_path=Path("telemetry/security/_unused_test_blocklist.json"))
    guard._blocklist = frozenset()
    guard._last_loaded = datetime.now(timezone.utc)
    return guard


def load_catalog() -> ModelConfig:
    """Load the model catalog of this checkout.

    Returns:
        The catalog.
    """
    return load_model_config(_CATALOG_PATH)


@contextmanager
def _wire_env(catalog: ModelConfig, bodies: list[dict[str, Any]], model_id: str) -> Iterator[None]:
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


async def build_body(
    catalog: ModelConfig,
    messages: Sequence[dict[str, Any]],
    *,
    system_prompt: str | None,
    tools: Sequence[dict[str, Any]] | None,
    max_tokens: int | None = None,
    preserve_thinking: bool = False,
) -> dict[str, Any]:
    """Build the request body that the real client sends for these inputs.

    Args:
        catalog: The model catalog.
        messages: The messages of the request, as the orchestrator hands them to the client.
        system_prompt: The static system prompt.
        tools: The tool definitions.
        max_tokens: The output cap, or ``None`` for the one of the deployment.
        preserve_thinking: The value of ``chat_template_kwargs.preserve_thinking``. The
            catalog declares ``false``.

    Returns:
        The JSON body. It has no secret and no address.
    """
    bodies: list[dict[str, Any]] = []
    model_id = catalog.models[LOCAL_PRIMARY_KEY].id
    lock = _BUILD_LOCKS.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with lock:
        await _send_through_stub(
            catalog, bodies, model_id, messages, system_prompt, tools, max_tokens
        )
    if len(bodies) != 1:
        raise RuntimeError(f"expected one wire request, the transport saw {len(bodies)}")
    body = bodies[0]
    kwargs = body.setdefault("chat_template_kwargs", {})
    kwargs["preserve_thinking"] = preserve_thinking
    return body


async def _send_through_stub(
    catalog: ModelConfig,
    bodies: list[dict[str, Any]],
    model_id: str,
    messages: Sequence[dict[str, Any]],
    system_prompt: str | None,
    tools: Sequence[dict[str, Any]] | None,
    max_tokens: int | None,
) -> None:
    with _wire_env(catalog, bodies, model_id):
        client = get_llm_client_for_key(
            LOCAL_PRIMARY_KEY, budget_role="main_inference", mode="default"
        )
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[dict(m) for m in messages],
            system_prompt=system_prompt,
            tools=[dict(t) for t in tools] if tools else None,
            max_tokens=max_tokens,
            trace_ctx=SystemTraceContext.new("fre1990-wire"),
        )
