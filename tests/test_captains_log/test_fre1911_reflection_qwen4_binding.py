"""FRE-1911: ``captains_log`` binds local Qwen4 in its ``default`` mode.

The reflection resolves its role to a DEPLOYMENT key (``resolve_role_model_key`` returns the
key, not the binding), so the binding's ``mode`` reaches the call only because the call site
passes it. These tests pin what the owner chose: thinking on, effort high, BACKGROUND priority,
and a request budget above the measured worst case (104 s). Since FRE-1938 the reflection is one
call through the real ``LiteLLMClient``; the requests are captured at ``litellm.acompletion`` and
no socket opens and no model is called.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.captains_log import reflection
from personal_agent.config import load_model_config, settings
from personal_agent.llm_client.concurrency import (
    InferenceConcurrencyController,
    InferencePriority,
    set_inference_concurrency_controller,
)

_DEPLOYMENT = "qwen4-35b-a3b"
_THINKING_ON = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"}
_THINKING_OFF = {"preserve_thinking": False, "enable_thinking": False}


class _Chunk:
    """One llama.cpp streaming chunk: the reflection tool call, as the local route reads it."""

    def model_dump(self) -> dict[str, Any]:
        arguments = json.dumps({"rationale": "r"})
        return {
            "id": "chunk-1",
            "choices": [
                {
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "emit_reflection", "arguments": arguments},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }


async def _stream() -> Any:
    yield _Chunk()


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


async def _reflect(
    *, mode: str | None = "default", controller: _RecordingController | None = None
) -> tuple[dict[str, Any], Any]:
    """Run the real reflection on the real Qwen4 client; return what reached litellm."""
    captured: dict[str, Any] = {}

    def _fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _stream()

    tracker = AsyncMock()
    with ExitStack() as stack:
        for p in (
            patch("litellm.acompletion", side_effect=_fake_acompletion),
            patch("litellm.completion_cost", return_value=0.0),
            patch("personal_agent.cost_gate.get_default_gate", return_value=MagicMock()),
            patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
            patch(
                "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
                return_value=Decimal("0"),
            ),
            patch(
                "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
                return_value=tracker,
            ),
            patch(
                "personal_agent.captains_log.reflection._fetch_trace_events",
                AsyncMock(return_value=[]),
            ),
            patch.object(reflection, "_binding_mode", return_value=mode),
            patch.object(reflection, "_apply_read_before_emit", AsyncMock()),
            patch.object(settings, "slm_base_url", "http://slm.invalid"),
        ):
            stack.enter_context(p)
        if controller is not None:
            set_inference_concurrency_controller(controller)
            stack.callback(set_inference_concurrency_controller, None)
        entry = await reflection.generate_reflection_entry(
            user_message="hi",
            trace_id="trace-test",
            steps_count=1,
            final_state="COMPLETED",
            reply_length=5,
            session_id=str(uuid4()),
            eval_mode=True,
        )
    return captured, entry


def _template_kwargs(captured: dict[str, Any]) -> dict[str, Any]:
    assert captured, "no request reached litellm"
    body: dict[str, Any] = captured["extra_body"]["chat_template_kwargs"]
    return body


def test_binding_is_local_qwen4_in_default_mode() -> None:
    """The committed binding names Qwen4 and its default mode."""
    binding = load_model_config().roles["captains_log"]

    assert binding.deployment == _DEPLOYMENT
    assert binding.mode == "default"
    assert reflection._binding_mode() == "default"


@pytest.mark.asyncio
async def test_reflection_sends_thinking_on_and_high_effort() -> None:
    """AC-1: the reflection request carries enable_thinking true and reasoning_effort high."""
    captured, entry = await _reflect()

    assert _template_kwargs(captured) == _THINKING_ON
    assert entry.rationale == "r", "the canned tool call was read as the reflection"


@pytest.mark.asyncio
async def test_the_bindings_mode_is_what_the_call_site_passes() -> None:
    """The control: another mode changes the wire, so the mode is read from the binding."""
    captured, _ = await _reflect(mode="worker")

    assert _template_kwargs(captured) == _THINKING_OFF


@pytest.mark.asyncio
async def test_reflection_takes_a_background_slot_on_the_local_deployment() -> None:
    """AC-2: the local call ranks as BACKGROUND, so owner chat is served first."""
    controller = _RecordingController()

    await _reflect(controller=controller)

    assert [(r["role"], r["priority"]) for r in controller.requests] == [
        (_DEPLOYMENT, InferencePriority.BACKGROUND)
    ]
    assert controller.requests[0]["timeout"] >= 120


@pytest.mark.asyncio
async def test_reflection_request_budget_is_above_the_measured_worst_case() -> None:
    """FRE-1902 measured a maximum of 104 s per reflection; the request budget stays above 150 s."""
    captured, _ = await _reflect()

    assert load_model_config().models[_DEPLOYMENT].default_timeout >= 150
    assert captured["timeout"].read >= 150
    assert captured["max_tokens"] >= 8192, "thinking counts toward max_tokens"
