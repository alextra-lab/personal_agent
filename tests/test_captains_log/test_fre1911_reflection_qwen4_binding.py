"""FRE-1911: ``captains_log`` binds local Qwen4 in its ``default`` mode.

The reflection path resolves its role to a DEPLOYMENT key before it reaches
``configure_dspy_lm`` (``resolve_role_model_key`` returns the key, not the binding), so the
binding's ``mode`` did not reach the DSPy call, and no concurrency slot was taken for it. These
tests pin what the owner chose: thinking on, effort high, BACKGROUND priority, and a timeout
above the measured worst case (104 s). All requests are captured at the httpx transport; no
socket opens and no model is called.
"""

from __future__ import annotations

import json
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest

from personal_agent.captains_log import reflection
from personal_agent.captains_log.models import CaptainLogEntry, CaptainLogEntryType
from personal_agent.captains_log.reflection_dspy import generate_reflection_dspy
from personal_agent.config import load_model_config, settings
from personal_agent.llm_client import dspy_adapter
from personal_agent.llm_client.concurrency import (
    InferenceConcurrencyController,
    InferencePriority,
    set_inference_concurrency_controller,
)

_DEPLOYMENT = "qwen4-35b-a3b"
_THINKING_ON = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"}

_COMPLETION: dict[str, Any] = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "unsloth/qwen4-35b-a3b",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """Capture requests at the httpx transport (the litellm boundary), and refuse sockets."""
    seen: list[httpx.Request] = []

    def handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(200, json=_COMPLETION, request=request)

    def refuse(self: socket.socket, address: object) -> None:
        raise AssertionError(f"real socket connect to {address!r}")

    real = dspy_adapter.configure_dspy_lm

    def uncached(*args: Any, **kwargs: Any) -> Any:
        lm = real(*args, **kwargs)
        lm.cache = False
        return lm

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(dspy_adapter, "configure_dspy_lm", uncached)
    yield seen


def _binding_mode() -> str | None:
    return reflection._binding_mode()


def _reflect(**overrides: Any) -> None:
    """Run the real DSPy reflection against the captured transport.

    The canned completion is not a parsable reflection, so the job raises after the request has
    left. The request body is what the tests read.
    """
    kwargs: dict[str, Any] = {
        "user_message": "hi",
        "trace_id": "trace-test",
        "steps_count": 1,
        "final_state": "COMPLETED",
        "reply_length": 5,
        "telemetry_summary": "",
        "captains_log_role": _DEPLOYMENT,
        "captains_log_mode": _binding_mode(),
    }
    kwargs.update(overrides)
    with patch.object(settings, "slm_base_url", "http://slm.invalid"):
        try:
            generate_reflection_dspy(**kwargs)
        except Exception:  # noqa: BLE001 - the canned reply is not a reflection
            pass


def _template_kwargs(wire: list[httpx.Request]) -> dict[str, Any]:
    assert wire, "no request reached the transport"
    body: dict[str, Any] = json.loads(wire[0].content)
    block: dict[str, Any] = body["chat_template_kwargs"]
    return block


def test_binding_is_local_qwen4_in_default_mode() -> None:
    """The committed binding names Qwen4 and its default mode."""
    binding = load_model_config().roles["captains_log"]

    assert binding.deployment == _DEPLOYMENT
    assert binding.mode == "default"
    assert _binding_mode() == "default"


def test_reflection_sends_thinking_on_and_high_effort(wire: list[httpx.Request]) -> None:
    """AC-1: the reflection request carries enable_thinking true and reasoning_effort high."""
    _reflect()

    assert _template_kwargs(wire) == _THINKING_ON


def test_reflection_keeps_the_binding_mode_when_the_catalogue_default_changes(
    wire: list[httpx.Request],
) -> None:
    """The binding says ``default``; a later change of the catalogue's default_mode must not move it.

    Simulated by resolving the deployment with ``default_mode`` set to ``worker`` (thinking off),
    the way the catalogue would read after such a change.
    """
    drifted = load_model_config().models[_DEPLOYMENT].model_copy(update={"default_mode": "worker"})

    with patch.object(
        dspy_adapter, "resolve_dspy_target", return_value=(_DEPLOYMENT, drifted, False)
    ):
        _reflect()

    assert _template_kwargs(wire) == _THINKING_ON


def test_without_the_binding_mode_a_changed_catalogue_default_would_win(
    wire: list[httpx.Request],
) -> None:
    """The control for the test above: with no mode passed, the drifted default is what is sent."""
    drifted = load_model_config().models[_DEPLOYMENT].model_copy(update={"default_mode": "worker"})

    with patch.object(
        dspy_adapter, "resolve_dspy_target", return_value=(_DEPLOYMENT, drifted, False)
    ):
        _reflect(captains_log_mode=None)

    assert _template_kwargs(wire) == {"preserve_thinking": False, "enable_thinking": False}


def test_reflection_timeout_is_above_the_measured_worst_case(wire: list[httpx.Request]) -> None:
    """FRE-1902 measured a maximum of 104 s per reflection; the request budget stays above 150 s."""
    lm = dspy_adapter.configure_dspy_lm(_DEPLOYMENT, mode="default")

    assert lm.kwargs["timeout"] >= 150


def _entry() -> CaptainLogEntry:
    return CaptainLogEntry(
        entry_id=str(uuid4()),
        type=CaptainLogEntryType.REFLECTION,
        title="t",
        rationale="r",
    )


class _RecordingController(InferenceConcurrencyController):
    """A controller that records each slot request and grants it at once."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, Any]] = []

    @asynccontextmanager
    async def request_slot(
        self,
        role: str,
        priority: InferencePriority = InferencePriority.USER_FACING,
        timeout: float | None = None,
        trace_id: str | None = None,
    ) -> AsyncIterator[None]:
        self.requests.append({"role": role, "priority": priority, "timeout": timeout})
        yield


async def _run_reflection(dspy_stub: Any) -> None:
    with ExitStack() as stack:
        for p in (
            patch(
                "personal_agent.captains_log.reflection._fetch_trace_events",
                AsyncMock(return_value=[]),
            ),
            patch("personal_agent.captains_log.reflection.DSPY_AVAILABLE", True),
            patch("personal_agent.captains_log.reflection.generate_reflection_dspy", new=dspy_stub),
        ):
            stack.enter_context(p)
        await reflection.generate_reflection_entry(
            user_message="hi",
            trace_id="trace-test",
            steps_count=1,
            final_state="COMPLETED",
            reply_length=5,
            session_id=str(uuid4()),
        )


@pytest.mark.asyncio
async def test_dspy_reflection_takes_a_background_slot_on_the_local_deployment() -> None:
    """AC-2: the local DSPy call ranks as BACKGROUND, so owner chat is served first."""
    controller = _RecordingController()
    seen: dict[str, Any] = {}

    def stub(**kwargs: Any) -> tuple[CaptainLogEntry, list[str]]:
        seen.update(kwargs)
        return _entry(), []

    set_inference_concurrency_controller(controller)
    try:
        await _run_reflection(stub)
    finally:
        set_inference_concurrency_controller(None)

    assert [(r["role"], r["priority"]) for r in controller.requests] == [
        (_DEPLOYMENT, InferencePriority.BACKGROUND)
    ]
    assert controller.requests[0]["timeout"] >= 120
    assert seen["captains_log_role"] == _DEPLOYMENT
    assert seen["captains_log_mode"] == "default"


@pytest.mark.asyncio
async def test_manual_fallback_keeps_the_binding_mode_and_background_priority() -> None:
    """The fallback client gets the binding's mode and the same BACKGROUND rank."""
    with (
        patch.object(reflection, "DSPY_AVAILABLE", False),
        patch(
            "personal_agent.captains_log.reflection._fetch_trace_events",
            AsyncMock(return_value=[]),
        ),
        patch("personal_agent.captains_log.reflection.get_llm_client_for_key") as get_client,
    ):
        get_client.return_value.respond = AsyncMock(return_value={"content": '{"rationale": "r"}'})

        await reflection.generate_reflection_entry(
            user_message="hi",
            trace_id="trace-test",
            steps_count=1,
            final_state="COMPLETED",
            reply_length=5,
        )

    get_client.assert_called_once_with(_DEPLOYMENT, budget_role="captains_log", mode="default")
    assert get_client.return_value.respond.call_args.kwargs["priority"] is (
        InferencePriority.BACKGROUND
    )
    assert get_client.return_value.respond.call_args.kwargs["priority_timeout"] >= 30
