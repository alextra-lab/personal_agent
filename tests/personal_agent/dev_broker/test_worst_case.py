# ruff: noqa: D101, D102, D103
"""The highest price that a call can bill, by the prompt bound (FRE-1808 review C; FRE-1810).

litellm 1.116.0 picks a prompt-size tier in its Rust price engine (``litellm/cost``; on 1.106.0 it was
``_get_token_base_cost`` in ``litellm_core_utils/llm_cost_calc/utils.py``). It compares ``usage.prompt_tokens`` with N and
applies the tier of ``input_cost_per_token_above_<N>k_tokens`` when the count is ABOVE N, not at N.
Only for xAI is it at or above N. These tests pin the reservation to that rule, and one of them
runs litellm's own cost function on both sides of the 272,000 boundary of ``gpt-6.1-sol``.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_UP, Decimal

import litellm
import pytest
from litellm import ModelResponse
from litellm.cost.shared.rate_keys import uses_inclusive_token_thresholds
from litellm.types.utils import PromptTokensDetailsWrapper, Usage

from personal_agent.config import load_model_config
from personal_agent.dev_broker.worst_case import tier_is_inclusive, worst_case_rates

_CATALOG = load_model_config().models

#: A prompt bound above every tier of every model.
_ABOVE_ALL = 10_000_000
_LOW_SOL = (Decimal("0.0000025"), Decimal("0.00001"))
_HIGH_SOL = (Decimal("0.000005"), Decimal("0.000015"))
_MAX_OUTPUT = 8192


class TestTheCommittedModels:
    @pytest.mark.parametrize("bound", [1, 272_001, _ABOVE_ALL])
    def test_sonnet_is_priced_at_the_five_minute_cache_write_of_its_map(self, bound: int) -> None:
        # $2 in, 1.25x for a cache write. The one-hour write ($4) cannot be requested. Sonnet 5
        # has no prompt-size tier, so its rates do not depend on the bound.
        assert worst_case_rates(_CATALOG["claude_sonnet"], bound) == (
            Decimal("0.0000025"),
            Decimal("0.00001"),
        )

    @pytest.mark.parametrize(
        ("bound", "rates"),
        [
            (1, _LOW_SOL),
            (1024, _LOW_SOL),
            # litellm bills the tier only when the prompt is ABOVE 272,000 tokens.
            (272_000, _LOW_SOL),
            (272_001, _HIGH_SOL),
            (_ABOVE_ALL, _HIGH_SOL),
        ],
    )
    def test_sol_is_priced_at_the_tiers_that_its_bound_reaches(
        self, bound: int, rates: tuple[Decimal, Decimal]
    ) -> None:
        # Up to 272,000: a cache write $2.50, output $10. Above: a cache write $5, output $15.
        assert worst_case_rates(_CATALOG["gpt-6.1-sol"], bound) == rates

    @pytest.mark.parametrize("bound", [1, _ABOVE_ALL])
    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway"])
    def test_a_model_that_litellm_does_not_price_keeps_its_catalog_price(
        self, model_key: str, bound: int
    ) -> None:
        entry = _CATALOG[model_key]

        assert worst_case_rates(entry, bound) == (
            Decimal(str(entry.input_cost_per_token)),
            Decimal(str(entry.output_cost_per_token)),
        )

    @pytest.mark.parametrize("bound", [1, 272_000, 272_001])
    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol"])
    def test_the_rates_are_never_below_the_catalog_price(self, model_key: str, bound: int) -> None:
        entry = _CATALOG[model_key]
        input_rate, output_rate = worst_case_rates(entry, bound)

        assert input_rate >= Decimal(str(entry.input_cost_per_token))
        assert output_rate >= Decimal(str(entry.output_cost_per_token))


class TestTheReservationCoversWhatLitellmSettles:
    """AC-2: litellm's own cost, at the highest tier that a call of this size allows."""

    @staticmethod
    def _highest_settled_cost(model_key: str, prompt_tokens: int) -> Decimal:
        """All input as five-minute cache writes, the full output, priced by litellm."""
        entry = _CATALOG[model_key]
        usage = Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=_MAX_OUTPUT,
            total_tokens=prompt_tokens + _MAX_OUTPUT,
        )
        usage.prompt_tokens_details = PromptTokensDetailsWrapper(
            cache_creation_tokens=prompt_tokens
        )
        response = ModelResponse(model=entry.id, usage=usage)
        cost = litellm.completion_cost(
            completion_response=response, model=f"{entry.provider}/{entry.id}"
        )
        assert cost > 0
        # Rounded to the micro-dollar, as actual_cost_for_response rounds a settled cost.
        return Decimal(str(cost)).quantize(Decimal("0.000001"))

    @pytest.mark.parametrize("prompt_tokens", [1, 1024, 271_999, 272_000, 272_001, 500_000])
    @pytest.mark.parametrize("model_key", ["claude_sonnet", "gpt-6.1-sol"])
    def test_the_reservation_covers_the_settled_cost_on_both_sides_of_the_tier(
        self, model_key: str, prompt_tokens: int
    ) -> None:
        input_rate, output_rate = worst_case_rates(_CATALOG[model_key], prompt_tokens)
        # The route rounds a reservation up to the micro-dollar.
        reserved = (
            Decimal(prompt_tokens) * input_rate + Decimal(_MAX_OUTPUT) * output_rate
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)

        settled = self._highest_settled_cost(model_key, prompt_tokens)

        assert reserved >= settled
        # And it is no more than the cost of the tier that litellm picks, apart from litellm's
        # rounding to the micro-dollar. The old rule reserved about twice this for a small Sol call.
        assert reserved - settled <= Decimal("0.000001")

    def test_the_boundary_is_the_one_that_litellm_uses(self) -> None:
        # The off-by-one this guards: at 272,000 litellm bills the lower tier, at 272,001 the upper.
        at = self._highest_settled_cost("gpt-6.1-sol", 272_000)
        above = self._highest_settled_cost("gpt-6.1-sol", 272_001)

        assert at == Decimal("272000") * _LOW_SOL[0] + Decimal(_MAX_OUTPUT) * _LOW_SOL[1]
        assert above == Decimal("272001") * _HIGH_SOL[0] + Decimal(_MAX_OUTPUT) * _HIGH_SOL[1]


class TestWhatCounts:
    @staticmethod
    def _rates_with(
        monkeypatch: pytest.MonkeyPatch,
        bound: int,
        extra: Mapping[str, float | None],
        *,
        provider: str | None = None,
    ) -> tuple[Decimal, Decimal]:
        entry = _CATALOG["claude_sonnet"]
        if provider is not None:
            entry = entry.model_copy(update={"provider": provider})
        monkeypatch.setitem(
            litellm.model_cost,
            entry.id,
            {"input_cost_per_token": 2e-06, "output_cost_per_token": 1e-05, **extra},
        )
        return worst_case_rates(entry, bound)

    _TIER_200K = {
        "input_cost_per_token_above_200k_tokens": 4e-06,
        "output_cost_per_token_above_200k_tokens": 1.5e-05,
    }

    def test_a_tier_counts_when_the_bound_is_above_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rates = self._rates_with(monkeypatch, 200_001, self._TIER_200K)

        assert rates == (Decimal("0.000004"), Decimal("0.000015"))

    @pytest.mark.parametrize("bound", [1, 199_999, 200_000])
    def test_a_tier_does_not_count_when_the_bound_is_at_or_below_it(
        self, monkeypatch: pytest.MonkeyPatch, bound: int
    ) -> None:
        rates = self._rates_with(monkeypatch, bound, self._TIER_200K)

        assert rates == (Decimal("0.000002"), Decimal("0.00001"))

    def test_a_cache_write_tier_counts_as_input(self, monkeypatch: pytest.MonkeyPatch) -> None:
        extra = {**self._TIER_200K, "cache_creation_input_token_cost_above_200k_tokens": 7e-06}

        assert self._rates_with(monkeypatch, 200_001, extra)[0] == Decimal("0.000007")
        assert self._rates_with(monkeypatch, 200_000, extra)[0] == Decimal("0.000002")

    def test_every_tier_that_the_bound_reaches_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        extra = {
            **self._TIER_200K,
            "input_cost_per_token_above_128k_tokens": 3e-06,
            "output_cost_per_token_above_128k_tokens": 1.2e-05,
        }

        # Only the 128k tier is reachable: a call of 150,000 tokens cannot bill the 200k tier.
        assert self._rates_with(monkeypatch, 150_000, extra) == (
            Decimal("0.000003"),
            Decimal("0.000012"),
        )
        assert self._rates_with(monkeypatch, 200_001, extra) == (
            Decimal("0.000004"),
            Decimal("0.000015"),
        )

    def test_a_tier_with_no_input_price_is_not_a_tier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # litellm finds a tier through its input key only. An output price alone is never applied.
        for extra in (
            {"output_cost_per_token_above_200k_tokens": 1.5e-05},
            {
                "input_cost_per_token_above_200k_tokens": None,
                "output_cost_per_token_above_200k_tokens": 1.5e-05,
            },
        ):
            assert self._rates_with(monkeypatch, _ABOVE_ALL, extra) == (
                Decimal("0.000002"),
                Decimal("0.00001"),
            )

    def test_a_tier_at_or_above_counts_for_the_provider_that_litellm_bills_that_way(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        at = self._rates_with(monkeypatch, 200_000, self._TIER_200K, provider="xai")
        below = self._rates_with(monkeypatch, 199_999, self._TIER_200K, provider="xai")

        assert at == (Decimal("0.000004"), Decimal("0.000015"))
        assert below == (Decimal("0.000002"), Decimal("0.00001"))

    @pytest.mark.parametrize(
        "provider",
        ["xai", "openai", "anthropic", "scaleway", "azure", "gemini", "vertex_ai", None],
    )
    def test_the_inclusive_providers_are_the_ones_of_litellm(self, provider: str | None) -> None:
        assert tier_is_inclusive(provider) is uses_inclusive_token_thresholds(provider)

    def test_a_cache_write_counts_as_input(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(monkeypatch, 1, {"cache_creation_input_token_cost": 2.5e-06})

        assert rates[0] == Decimal("0.0000025")

    def test_a_cache_read_does_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(
            monkeypatch,
            _ABOVE_ALL,
            {
                "cache_read_input_token_cost": 9e-06,
                "cache_read_input_token_cost_above_200k_tokens": 9e-06,
            },
        )

        assert rates[0] == Decimal("0.000002")

    @pytest.mark.parametrize(
        "key",
        [
            # A request of the broker names no service tier, no batch and no extended cache TTL.
            "input_cost_per_token_priority",
            "input_cost_per_token_flex",
            "input_cost_per_token_batches",
            "input_cost_per_token_ultrafast",
            "cache_creation_input_token_cost_above_1hr",
            "cache_creation_input_token_cost_above_12hr",
            "cache_creation_input_token_cost_above_12hr_above_272k_tokens",
            "input_cost_per_token_above_272k_tokens_priority",
            "input_cost_per_second",
        ],
    )
    def test_a_price_that_the_broker_cannot_request_does_not_count(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        # The bound is above every tier, so only the key itself can keep the rate out.
        rates = self._rates_with(monkeypatch, _ABOVE_ALL, {key: 9e-05})

        assert rates == (Decimal("0.000002"), Decimal("0.00001"))

    def test_an_unset_value_does_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(
            monkeypatch, _ABOVE_ALL, {"input_cost_per_token_above_200k_tokens": None}
        )

        assert rates == (Decimal("0.000002"), Decimal("0.00001"))
