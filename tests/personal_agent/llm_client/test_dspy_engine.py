"""FRE-1715: Captain's Log DSPy jobs stay on LiteLLM after the DSPy 3.4 engine change.

DSPy 3.4 defaults ``dspy.LM`` to ``engine="auto"``, which calls providers through
its bundled native client. The transport seam, the ``reasoning_effort`` mapping and
the ``response_cost`` that ``dspy_gate.collect_dspy_cost`` settles against all
belong to the LiteLLM route, so ``configure_dspy_lm`` must select that route.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from personal_agent.config import load_model_config
from personal_agent.llm_client import dspy_adapter
from personal_agent.llm_client.models import ModelDefinition


def _model_def(*, provider: str, model_id: str, effort: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        provider=provider,
        id=model_id,
        endpoint=None,
        default_timeout=600,
        resolve_mode=lambda: SimpleNamespace(resolved_reasoning_effort=effort),
        resolve_dialect=lambda _provider_def: None,
    )


_COMPLETION: dict[str, Any] = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """Capture requests at the httpx transport, and refuse every real socket.

    The native DSPy engine does not use httpx, so a regression fails on the socket
    refusal and never reaches a provider.
    """
    seen: list[httpx.Request] = []

    def handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(200, json=_COMPLETION, request=request)

    def refuse(self: socket.socket, address: object) -> None:
        raise AssertionError(f"real socket connect to {address!r}")

    monkeypatch.setattr(dspy_adapter.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    yield seen


def _run(target: SimpleNamespace, *, is_cloud: bool, prompt: str) -> Any:
    with patch.object(
        dspy_adapter, "resolve_dspy_target", return_value=("deployment", target, is_cloud)
    ):
        lm = dspy_adapter.configure_dspy_lm("captains_log", base_url="http://slm.invalid")
    lm.cache = False
    lm(prompt)
    return lm


def test_cloud_job_uses_litellm_and_records_its_cost(wire: list[httpx.Request]) -> None:
    """The cost that the job reservation settles against comes from LiteLLM's response_cost."""
    target = _model_def(provider="openai", model_id="gpt-4o-mini")

    lm = _run(target, is_cloud=True, prompt="cloud")

    assert [str(r.url) for r in wire] == ["https://api.openai.com/v1/chat/completions"]
    entry = lm.history[-1]
    assert entry["cost"] == pytest.approx(0.000045)
    assert entry["usage"]["prompt_tokens"] == 100
    assert entry["usage"]["completion_tokens"] == 50


def test_cloud_job_forwards_the_declared_reasoning_effort(wire: list[httpx.Request]) -> None:
    """FRE-1007: the deployment's declared effort reaches the wire."""
    target = _model_def(provider="openai", model_id="gpt-5.1", effort="low")

    _run(target, is_cloud=True, prompt="effort")

    assert json.loads(wire[0].content)["reasoning_effort"] == "low"


def test_local_job_uses_litellm_at_the_local_endpoint(wire: list[httpx.Request]) -> None:
    """A local deployment reaches its own endpoint, with the /v1 suffix applied."""
    target = _model_def(provider="slm_local", model_id="local-model")

    _run(target, is_cloud=False, prompt="local")

    assert [str(r.url) for r in wire] == ["http://slm.invalid/v1/chat/completions"]
    assert json.loads(wire[0].content)["model"] == "local-model"


def _catalog_target(key: str, mode: str | None = None) -> ModelDefinition:
    """The real catalog entry of ``key``, optionally with ``mode`` as its default mode."""
    definition = load_model_config().models[key]
    if mode is not None:
        definition = definition.model_copy(update={"default_mode": mode})
    return definition


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("worker", {"preserve_thinking": False, "enable_thinking": False}),
        (
            "default",
            {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"},
        ),
        (
            "fast",
            {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "low"},
        ),
    ],
)
def test_local_qwen4_job_sends_its_thinking_control(
    wire: list[httpx.Request], mode: str, expected: dict[str, bool | str]
) -> None:
    """FRE-1902: the Qwen4 template refuses a body with no ``chat_template_kwargs`` (FRE-1804).

    The DSPy path used to send none, so a Qwen4 binding on a DSPy job fell to the manual
    fallback. The block must be the one that every other local call sends, at the top level
    of the request body.
    """
    target = _catalog_target("qwen4-35b-a3b", mode)

    _run(target, is_cloud=False, prompt="qwen4")

    assert json.loads(wire[0].content)["chat_template_kwargs"] == expected


def test_local_thinking_on_job_on_the_plain_dialect_sends_no_block(
    wire: list[httpx.Request],
) -> None:
    """``llamacpp_qwen`` sends the block only to turn thinking off, so a thinking-on mode is unchanged."""
    target = _catalog_target("qwen3.8-flash-next")
    assert target.resolve_mode().enable_thinking is True

    _run(target, is_cloud=False, prompt="plain")

    assert "chat_template_kwargs" not in json.loads(wire[0].content)


@pytest.mark.parametrize(
    ("mode", "sampler"),
    [
        (
            "worker",
            {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5},
        ),
        (
            "default",
            {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.0},
        ),
        (
            "fast",
            {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.0},
        ),
    ],
)
def test_local_qwen4_job_sends_the_declared_sampler_of_its_mode(
    wire: list[httpx.Request], mode: str, sampler: dict[str, float]
) -> None:
    """FRE-1902: a local DSPy call runs as the deployment is configured, not at DSPy's defaults.

    The sampler comes from the builder that the local client uses, so the two cannot drift.
    """
    _run(_catalog_target("qwen4-35b-a3b", mode), is_cloud=False, prompt="sampler")

    body = json.loads(wire[0].content)
    assert {k: body[k] for k in sampler} == sampler


def test_the_dspy_sampler_is_the_clients_own_block() -> None:
    """The DSPy path adds no value that the client's builder would not send."""
    from personal_agent.llm_client.litellm_client import _dialect_params

    definition = _catalog_target("qwen4-35b-a3b", "worker")
    dialect = definition.resolve_dialect(load_model_config().providers["slm_local"])
    assert dialect is not None
    declared = _dialect_params(dialect, definition.resolve_mode())

    with patch.object(
        dspy_adapter, "resolve_dspy_target", return_value=("deployment", definition, False)
    ):
        lm = dspy_adapter.configure_dspy_lm("captains_log", base_url="http://slm.invalid")

    assert lm.kwargs["extra_body"] == declared["extra_body"]
    for name in ("temperature", "top_p", "presence_penalty"):
        assert lm.kwargs[name] == declared[name]


def test_local_thinking_on_job_on_the_plain_dialect_sends_its_sampler(
    wire: list[httpx.Request],
) -> None:
    """The plain dialect keeps its own sampler, and still sends no thinking block."""
    target = _catalog_target("qwen3.8-flash-next")
    mode = target.resolve_mode()

    _run(target, is_cloud=False, prompt="plain sampler")

    body = json.loads(wire[0].content)
    assert body["temperature"] == mode.temperature
    assert body["top_p"] == mode.top_p
    assert "chat_template_kwargs" not in body
