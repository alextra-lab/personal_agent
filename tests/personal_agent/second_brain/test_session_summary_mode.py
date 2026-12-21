"""FRE-1907 AC-1: the ``session_summary`` binding's mode reaches the wire.

``_call_model`` used to build its client with no ``mode``, so the factory kept the
catalog ``default_mode``. For ``qwen4-35b-a3b`` that is thinking on, effort high, which
FRE-1902 did not measure. The binding says ``mode: worker`` (thinking off). These tests
dispatch the real ``_call_model`` and read the request that reaches ``litellm.acompletion``.
"""

# ruff: noqa: D103

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from tests._helpers.litellm_capability import pinned_litellm_capabilities
from tests.personal_agent.llm_client.test_worker_mode_dispatch_per_dialect import (
    _apply,
    _dispatch_stack,
)

from personal_agent.config import get_settings, load_model_config, resolve_role_model_key
from personal_agent.config.selection import _current_selection
from personal_agent.llm_client.concurrency import (
    InferencePriority,
    get_inference_concurrency_controller,
)
from personal_agent.second_brain import session_summary as ss


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    token = _current_selection.set({})
    try:
        with pinned_litellm_capabilities():
            yield
    finally:
        _current_selection.reset(token)


async def _dispatch(*, structured_output: bool) -> dict[str, Any]:
    """Run the real ``_call_model`` for the bound role; return the litellm kwargs."""
    role_name = resolve_role_model_key("session_summary")
    provider = load_model_config().models[role_name].provider
    captured: dict[str, Any] = {}
    stack = _dispatch_stack(captured, streaming=True)
    settings = get_settings().model_copy(
        update={"session_digest_structured_output": structured_output}
    )
    controller = get_inference_concurrency_controller()
    with (
        _apply(stack),
        patch("personal_agent.second_brain.session_summary.get_settings", return_value=settings),
        patch.object(controller, "request_slot", wraps=controller.request_slot) as slot,
    ):
        await ss._call_model(
            "prompt", role_name=role_name, provider=provider, session_id="sess-fre1907"
        )
    captured["_slot_kwargs"] = slot.call_args.kwargs
    return captured


def test_the_binding_is_local_qwen4_in_worker_mode() -> None:
    binding = load_model_config().roles["session_summary"]
    assert (binding.deployment, binding.mode) == ("qwen4-35b-a3b", "worker")


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_output", [True, False])
async def test_the_request_turns_thinking_off_with_worker_samplers(
    structured_output: bool,
) -> None:
    captured = await _dispatch(structured_output=structured_output)

    assert captured["extra_body"]["chat_template_kwargs"] == {
        "preserve_thinking": False,
        "enable_thinking": False,
    }
    worker = load_model_config().models["qwen4-35b-a3b"].modes["worker"]
    assert captured["temperature"] == worker.temperature == 0.7
    assert captured["top_p"] == worker.top_p == 0.8
    assert worker.presence_penalty == 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_output", [True, False])
async def test_the_call_takes_its_slot_at_background_priority(structured_output: bool) -> None:
    """A summary must not rank with owner chat for a slot on the model server."""
    slot = (await _dispatch(structured_output=structured_output))["_slot_kwargs"]

    assert slot["priority"] is InferencePriority.BACKGROUND
    assert slot["timeout"] == 120.0


@pytest.mark.asyncio
async def test_the_local_branch_also_honours_the_binding_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``provider=None`` takes the second branch; it must not drop the mode either."""
    role_name = resolve_role_model_key("session_summary")
    captured: dict[str, Any] = {}
    with _apply(_dispatch_stack(captured, streaming=True)):
        await ss._call_model("prompt", role_name=role_name, provider=None, session_id="s")

    assert captured["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
