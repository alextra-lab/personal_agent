"""FRE-1928: the artifact builder asks a local thinking model for its ``builder`` mode.

The mode keeps the reasoning from using the page's output limit. These tests read the real
catalog, so a change to ``config/models.yaml`` that drops the mode or raises its effort fails
here and not in a live build.
"""

from __future__ import annotations

import pytest

from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.llm_client.litellm_client import declared_chat_template_kwargs
from personal_agent.llm_client.models import (
    Dialect,
    ModelConfig,
    ModelDefinition,
    ModeSpec,
    Placement,
    ProviderDefinition,
)
from personal_agent.orchestrator import constraint_options as co


def test_the_local_qwen4_declares_the_builder_mode_at_low_effort() -> None:
    """The real catalog gives the local Qwen4 a builder mode: thinking on, effort low."""
    definition = load_model_config().models["qwen4-35b-a3b"]
    assert co.artifact_builder_mode(definition) == "builder"
    assert definition.modes["builder"].enable_thinking is True
    assert definition.modes["builder"].reasoning_effort == "low"


@pytest.mark.parametrize("key", ["gpt-6.1-sol", "claude_sonnet_5_5", "claude_haiku_5_5"])
def test_a_cloud_builder_asks_for_no_mode(key: str) -> None:
    """A cloud builder keeps the default mode that FRE-1691 measured."""
    assert co.artifact_builder_mode(load_model_config().models[key]) is None


def test_the_builder_client_sends_effort_low_on_the_wire_for_qwen4() -> None:
    """The client built for the builder carries the ``low`` effort, in the Qwen4 template form."""
    client = get_llm_client_for_key(
        "qwen4-35b-a3b",
        budget_role="artifact_builder",
        mode=co.artifact_builder_mode(load_model_config().models["qwen4-35b-a3b"]),
    )
    assert client.model_def is not None
    mode = client.model_def.resolve_mode()
    assert declared_chat_template_kwargs(Dialect.LLAMACPP_QWEN4, mode) == {
        "preserve_thinking": False,
        "enable_thinking": True,
        "reasoning_effort": "low",
    }


@pytest.mark.asyncio
async def test_the_builder_mode_puts_the_reasoning_bound_on_the_wire() -> None:
    """The reasoning has its own hard bound: the request carries ``thinking_budget_tokens``.

    The Qwen4 server ended the reasoning at 299, 994 and 2,021 tokens for a bound of 300, 1000
    and 2048 (measured on FRE-1928), so the page keeps the rest of ``max_tokens``.
    """
    from tests.personal_agent.llm_client.wire_harness import send_mode

    catalog = load_model_config()
    body = await send_mode(catalog, "qwen4-35b-a3b", "builder")
    assert body["thinking_budget_tokens"] == 2048
    assert body["max_tokens"] - body["thinking_budget_tokens"] >= 14000
    # No other mode sends the field: the bound is the builder's, not the primary's.
    for other in ("default", "fast", "deep", "worker"):
        assert "thinking_budget_tokens" not in await send_mode(catalog, "qwen4-35b-a3b", other)


def _local_catalog(dialect: Dialect, mode: ModeSpec) -> ModelConfig:
    """A one-deployment local catalog whose only mode is ``mode``."""
    return ModelConfig(
        providers={
            "slm_local": ProviderDefinition(
                base_url="http://localhost:1/v1",
                auth_env=None,
                placement=Placement.LOCAL,
                max_concurrency=3,
                dialect=dialect,
            )
        },
        models={
            "m": ModelDefinition(
                id="vendor/m",
                provider="slm_local",
                dialect=dialect,
                context_length=131072,
                max_concurrency=3,
                default_timeout=600,
                default_mode="default",
                modes={"default": mode},
            )
        },
    )


def test_the_qwen4_dialect_accepts_the_reasoning_bound() -> None:
    """A ``llamacpp_qwen4`` mode may declare ``thinking_budget_tokens``."""
    _local_catalog(
        Dialect.LLAMACPP_QWEN4,
        ModeSpec(enable_thinking=True, reasoning_effort="low", thinking_budget_tokens=2048),
    )


def test_the_older_local_dialect_refuses_the_reasoning_bound() -> None:
    """The ``llamacpp_qwen`` server ignored the field (FRE-1430 F2): a mode must not declare it."""
    with pytest.raises(ValueError, match="thinking_budget_tokens"):
        _local_catalog(Dialect.LLAMACPP_QWEN, ModeSpec(thinking_budget_tokens=2048))
