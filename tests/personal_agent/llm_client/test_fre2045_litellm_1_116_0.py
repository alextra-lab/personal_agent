# ruff: noqa: D101, D102, D103
"""FRE-2045 — litellm 1.116.0: the map inside the package knows Claude Sonnet 5.6 and Opus 5.6.

Production sets ``LITELLM_LOCAL_MODEL_COST_MAP=True`` (FRE-1985), so the data INSIDE the
package is the only price list. The online list is not evidence. Without an entry, litellm
has no price for cache reads (Seshat then records them at the full input price, 20 times too
high) and does not know that the model refuses a forced tool choice.

AC-1: the bundled map holds both models with prices, cache-read prices and
      ``supports_forced_tool_use: false``.
The cost and the forced-choice checks below run on the bundled map, offline. Nothing is sent.
"""

from __future__ import annotations

import json
import tomllib
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from litellm import ModelResponse, completion_cost
from litellm.exceptions import UnsupportedParamsError
from litellm.litellm_core_utils.get_model_cost_map import GetModelCostMap
from litellm.types.utils import PromptTokensDetailsWrapper, Usage
from litellm.utils import get_optional_params

_ROOT = Path(__file__).resolve().parents[3]

# Official per-token prices of the two models (USD) as the 1.116.0 map states them.
_PRICES: dict[str, dict[str, float]] = {
    "claude-sonnet-5-6": {"input": 2e-06, "output": 1e-05, "cache_read": 1e-07},
    "claude-opus-5-6": {"input": 4e-06, "output": 2e-05, "cache_read": 2e-07},
}

_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_memory",
        "description": "Search stored memory.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}


def _bundled() -> dict[str, dict[str, Any]]:
    """The map that ships inside the installed package (no network)."""
    parsed: dict[str, dict[str, Any]] = json.loads(
        GetModelCostMap.read_local_model_cost_map_bytes()
    )
    return parsed


def test_the_pin_and_the_installed_package_agree() -> None:
    pin = next(
        dep
        for dep in tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
        if dep.startswith("litellm")
    )
    assert pin == f"litellm=={version('litellm')}"


@pytest.mark.parametrize("model", sorted(_PRICES))
class TestTheBundledMapHoldsTheModel:
    def test_it_has_prices_and_a_cache_read_price(self, model: str) -> None:
        row = _bundled()[model]
        expected = _PRICES[model]
        assert row["litellm_provider"] == "anthropic"
        assert row["input_cost_per_token"] == expected["input"]
        assert row["output_cost_per_token"] == expected["output"]
        assert row["cache_read_input_token_cost"] == expected["cache_read"]
        # The cache-read price is a fraction of the input price, not the input price.
        assert row["cache_read_input_token_cost"] < row["input_cost_per_token"]

    def test_it_says_the_model_refuses_a_forced_tool_choice(self, model: str) -> None:
        assert _bundled()[model]["supports_forced_tool_use"] is False

    def test_a_cache_read_costs_the_cache_read_price(self, model: str) -> None:
        """The cost by hand: 10,000 uncached, 90,000 cached, 1,000 output tokens."""
        uncached, cached, out = 10_000, 90_000, 1_000
        usage = Usage(
            prompt_tokens=uncached + cached,
            completion_tokens=out,
            total_tokens=uncached + cached + out,
            prompt_tokens_details=PromptTokensDetailsWrapper(cached_tokens=cached),
            cache_read_input_tokens=cached,
        )
        cost = completion_cost(
            completion_response=ModelResponse(model=model, usage=usage),
            model=f"anthropic/{model}",
        )
        price = _PRICES[model]
        by_hand = uncached * price["input"] + cached * price["cache_read"] + out * price["output"]
        assert cost == pytest.approx(by_hand)
        # At the full input price the same call would cost far more (the fault of a missing entry).
        at_full_price = (uncached + cached) * price["input"] + out * price["output"]
        assert cost < at_full_price / 3

    @pytest.mark.parametrize(
        "tool_choice",
        ["required", {"type": "function", "function": {"name": "search_memory"}}],
    )
    def test_litellm_refuses_a_forced_tool_choice_before_the_request_leaves(
        self, model: str, tool_choice: Any
    ) -> None:
        with pytest.raises(UnsupportedParamsError, match="does not support forced tool use"):
            get_optional_params(
                model=model,
                custom_llm_provider="anthropic",
                tools=[_TOOL],
                tool_choice=tool_choice,
            )

    def test_an_auto_tool_choice_is_accepted(self, model: str) -> None:
        shape = get_optional_params(
            model=model,
            custom_llm_provider="anthropic",
            tools=[_TOOL],
            tool_choice="auto",
        )
        assert shape["tool_choice"] == {"type": "auto"}
