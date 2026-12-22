"""FRE-1907 AC-1: the ``session_summary`` call site passes its binding's mode, and it reaches the wire.

``_call_model`` used to build its client with no ``mode``, so the factory kept the
catalog ``default_mode``. For ``qwen4-35b-a3b`` that is thinking on, effort high, which
FRE-1902 did not measure. FRE-1920: which deployment and mode the binding names is stated in
``catalog_snapshot_golden.json``. The wire tests take a local Qwen4 deployment in ``worker`` mode
(thinking off) as an input, because that wire is a property of Qwen4 and not of the binding.
These tests dispatch the real ``_call_model`` and read the request that reaches
``litellm.acompletion``.
"""

# ruff: noqa: D103

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from tests._helpers.litellm_capability import pinned_litellm_capabilities
from tests.personal_agent.llm_client.test_worker_mode_dispatch_per_dialect import (
    _apply,
    _dispatch_stack,
)

from personal_agent.config import get_settings, load_model_config, resolve_role_model_key
from personal_agent.captains_log import reflection
from personal_agent.config.selection import _current_selection
from personal_agent.llm_client.concurrency import (
    InferencePriority,
    get_inference_concurrency_controller,
)
from personal_agent.llm_client.models import RoleBinding
from personal_agent.second_brain import session_summary as ss


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    token = _current_selection.set({})
    try:
        with pinned_litellm_capabilities():
            yield
    finally:
        _current_selection.reset(token)


# A local Qwen4 deployment in its worker mode, used as an input (see the module docstring).
_LOCAL_QWEN4 = "qwen4-35b-a3b"


async def _dispatch(*, structured_output: bool, deployment: str | None = None) -> dict[str, Any]:
    """Run the real ``_call_model``; return the litellm kwargs.

    Args:
        structured_output: The ``session_digest_structured_output`` setting.
        deployment: A deployment key to call, in ``worker`` mode, or ``None`` for the bound
            role's own key and mode.
    """
    role_name = deployment or resolve_role_model_key("session_summary")
    provider = load_model_config().models[role_name].provider
    captured: dict[str, Any] = {}
    stack = _dispatch_stack(captured, streaming=True)
    settings = get_settings().model_copy(
        update={"session_digest_structured_output": structured_output}
    )
    controller = get_inference_concurrency_controller()
    with ExitStack() as extra:
        if deployment is not None:
            extra.enter_context(patch.object(ss, "_binding_mode", return_value="worker"))
        with (
            _apply(stack),
            patch(
                "personal_agent.second_brain.session_summary.get_settings", return_value=settings
            ),
            patch.object(controller, "request_slot", wraps=controller.request_slot) as slot,
        ):
            await ss._call_model(
                "prompt", role_name=role_name, provider=provider, session_id="sess-fre1907"
            )
    captured["_slot_kwargs"] = slot.call_args.kwargs
    return captured


def test_each_producer_reads_the_mode_of_its_own_role() -> None:
    """FRE-947 bug class: ``session_summary`` and ``captains_log`` have separate bindings.

    The two roles get different modes here, so a producer that read the other role's binding
    would return the wrong one.
    """
    config = MagicMock()
    config.roles = {
        "captains_log": RoleBinding(deployment="x", mode="default"),
        "session_summary": RoleBinding(deployment="x", mode="worker"),
    }
    with (
        patch("personal_agent.config.load_model_config", return_value=config),
        patch.object(ss, "load_model_config", return_value=config),
    ):
        assert ss._binding_mode() == "worker"
        assert reflection._binding_mode() == "default"


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_output", [True, False])
async def test_the_request_turns_thinking_off_with_worker_samplers(
    structured_output: bool,
) -> None:
    captured = await _dispatch(structured_output=structured_output, deployment=_LOCAL_QWEN4)

    assert captured["extra_body"]["chat_template_kwargs"] == {
        "preserve_thinking": False,
        "enable_thinking": False,
    }
    worker = load_model_config().models[_LOCAL_QWEN4].modes["worker"]
    assert captured["temperature"] == worker.temperature
    assert captured["top_p"] == worker.top_p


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
    captured: dict[str, Any] = {}
    with (
        _apply(_dispatch_stack(captured, streaming=True)),
        patch.object(ss, "_binding_mode", return_value="worker"),
    ):
        await ss._call_model("prompt", role_name=_LOCAL_QWEN4, provider=None, session_id="s")

    assert captured["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
