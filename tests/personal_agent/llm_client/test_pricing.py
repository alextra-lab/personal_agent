"""FRE-691 / ADR-0101 §8b AC-11: config-owned cloud pricing + non-zero metering.

These tests assert the *outcome* — that after registering our config pricing,
the commit-cost path reconciles a non-zero cost whose token basis includes image
tokens — rather than asserting a specific ``litellm.model_cost`` dict key (litellm
folds a prefixed registration onto the bare key).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import litellm
import pytest
from litellm import ModelResponse, Usage

from personal_agent.config import load_model_config
from personal_agent.llm_client.cost_estimator import actual_cost_for_response
from personal_agent.llm_client.models import ModelConfig, ModelDefinition
from personal_agent.llm_client.pricing import register_model_pricing

# A pricing pair distinct from litellm's shipped values so the assertions prove
# *our* config drove the number, not litellm's coincidental registry entry.
_INPUT_PRICE = 0.000009
_OUTPUT_PRICE = 0.000045
_MODEL = "anthropic/claude-sonnet-4-6"


def _priced_config() -> ModelConfig:
    """A ModelConfig with one priced cloud Claude entry."""
    return ModelConfig(
        models={
            "claude_sonnet": ModelDefinition(
                id="claude-sonnet-4-6",
                provider="anthropic",
                provider_type="cloud",
                max_tokens=32768,
                context_length=200000,
                max_concurrency=10,
                default_timeout=180,
                supports_vision=True,
                input_cost_per_token=_INPUT_PRICE,
                output_cost_per_token=_OUTPUT_PRICE,
            )
        },
    )


def _response(model: str, prompt_tokens: int, completion_tokens: int) -> ModelResponse:
    return ModelResponse(
        model=model,
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def test_register_model_pricing_makes_commit_use_our_price() -> None:
    """AC-11(a): the model definition's pricing drives the reconciled cost."""
    count = register_model_pricing(_priced_config())
    assert count == 1

    cost = actual_cost_for_response(
        response=_response("claude-sonnet-4-6", 1000, 500), model=_MODEL
    )
    expected = Decimal(1000) * Decimal(str(_INPUT_PRICE)) + Decimal(500) * Decimal(
        str(_OUTPUT_PRICE)
    )
    assert cost == pytest.approx(expected, rel=1e-6)
    assert cost > 0


def test_cloud_image_turn_commits_nonzero_with_image_basis() -> None:
    """AC-11(b): committed cost is non-zero and scales with image tokens.

    The image tokens land in ``usage.prompt_tokens`` (as Anthropic counts them),
    so a turn carrying an image commits strictly more than a text-only turn — the
    committed basis is not text-only.
    """
    register_model_pricing(_priced_config())

    cost_text = actual_cost_for_response(
        response=_response("claude-sonnet-4-6", 200, 50), model=_MODEL
    )
    cost_image = actual_cost_for_response(
        response=_response("claude-sonnet-4-6", 200 + 1600, 50), model=_MODEL
    )

    assert cost_image > 0
    # The +1600 image tokens add exactly 1600 × input price to the committed cost.
    assert cost_image - cost_text == pytest.approx(
        Decimal(1600) * Decimal(str(_INPUT_PRICE)), rel=1e-6
    )


def test_dated_response_model_still_commits_nonzero() -> None:
    """Codex High-2: an unmapped dated response id must not silently commit $0.

    litellm.completion_cost raises when it must derive an unknown dated id from the
    response; passing the known request model (plus the config-pricing fallback)
    keeps the committed cost non-zero with an image-inclusive basis.
    """
    register_model_pricing(_priced_config())

    cost = actual_cost_for_response(
        response=_response("claude-sonnet-4-6-20990101", 1800, 100), model=_MODEL
    )
    expected = Decimal(1800) * Decimal(str(_INPUT_PRICE)) + Decimal(100) * Decimal(
        str(_OUTPUT_PRICE)
    )
    assert cost == pytest.approx(expected, rel=1e-6)
    assert cost > 0


@pytest.mark.parametrize("config_path", [Path("config/models.yaml")])
@pytest.mark.parametrize("claude_key", ["claude_sonnet", "claude_haiku_5_5"])
def test_claude_cloud_document_pricing_present(claude_key: str, config_path: Path) -> None:
    """ADR-0102 T2 / AC-10 (pricing-present half): cloud Claude carries per-token pricing.

    A document turn (native PDF block or scanned-page rasterization, ADR-0102 §3) bills
    as ordinary input/output tokens on the same rate as a text/image turn — so the cost
    gate can price it only if the cost matrix already carries pricing for these roles.
    Red-before-green guard: asserts presence (not None), independent of whichever
    litellm-shipped default happens to exist for the bare id.
    """
    config = load_model_config(config_path)
    definition = config.models[claude_key]

    assert definition.input_cost_per_token is not None, (
        f"{claude_key} must carry config-owned input_cost_per_token in {config_path}"
    )
    assert definition.output_cost_per_token is not None, (
        f"{claude_key} must carry config-owned output_cost_per_token in {config_path}"
    )


@pytest.mark.parametrize("gpt_key", ["gpt-5.4-mini"])  # nano retired (FRE-916)
def test_gpt_cloud_ids_reconcile_config_price(gpt_key: str) -> None:
    """FRE-742: the deployed gpt-5.4 entries commit our config price, not litellm's ship.

    Loads the real ``config/models.yaml``, registers its pricing, and asserts
    the reconciled commit-cost for each gpt id equals the config-declared per-token
    rate × usage — non-zero and deterministic, so a future litellm registry drift
    on those ids cannot silently meter them at $0 (cf. FRE-734).
    """
    config = load_model_config(Path("config/models.yaml"))
    definition = config.models[gpt_key]

    # Red-before-green guard: the config must actually own the price (not None),
    # independent of whatever litellm happens to ship for the bare id.
    assert definition.input_cost_per_token is not None, (
        f"{gpt_key} must carry config-owned input_cost_per_token"
    )
    assert definition.output_cost_per_token is not None

    register_model_pricing(config)

    model = f"{definition.provider}/{definition.id}"
    cost = actual_cost_for_response(response=_response(definition.id, 1000, 500), model=model)
    expected = Decimal(1000) * Decimal(str(definition.input_cost_per_token)) + Decimal(
        500
    ) * Decimal(str(definition.output_cost_per_token))
    assert cost == pytest.approx(expected, rel=1e-6)
    assert cost > 0


def test_claude_sonnet_registers_two_ten_per_mtok() -> None:
    """FRE-1624 AC-1: the registered claude-sonnet-5 price is the official $2 / $10 per MTok.

    Loads the real ``config/models.yaml``, registers its pricing, and asks litellm for the
    cost of one million tokens each way. The config owns this rate: a stale $3 / $15 made
    the cost gate record about 1.43x the real Sonnet spend.
    """
    register_model_pricing(load_model_config(Path("config/models.yaml")))

    input_cost, output_cost = litellm.cost_per_token(
        model="anthropic/claude-sonnet-5",
        prompt_tokens=1_000_000,
        completion_tokens=1_000_000,
    )

    assert (input_cost, output_cost) == pytest.approx((2.0, 10.0))
