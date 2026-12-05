# ruff: noqa: D101, D102, D103
"""The highest price that a request of the broker can bill (FRE-1808 review, item C)."""

from __future__ import annotations

from decimal import Decimal

import litellm
import pytest

from personal_agent.config import load_model_config
from personal_agent.dev_broker.worst_case import worst_case_rates

_CATALOG = load_model_config().models


class TestTheCommittedModels:
    def test_sonnet_is_priced_at_the_five_minute_cache_write_of_its_map(self) -> None:
        # $2 in, 1.25x for a cache write. The one-hour write ($4) cannot be requested.
        assert worst_case_rates(_CATALOG["claude_sonnet"]) == (
            Decimal("0.0000025"),
            Decimal("0.00001"),
        )

    def test_sol_is_priced_at_the_tier_above_272000_prompt_tokens(self) -> None:
        # Input $2, $4 above 272k, and a cache write of $5 above 272k. Output $10, $15 above 272k.
        assert worst_case_rates(_CATALOG["gpt-6.1-sol"]) == (
            Decimal("0.000005"),
            Decimal("0.000015"),
        )

    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway"])
    def test_a_model_that_litellm_does_not_price_keeps_its_catalog_price(
        self, model_key: str
    ) -> None:
        entry = _CATALOG[model_key]

        assert worst_case_rates(entry) == (
            Decimal(str(entry.input_cost_per_token)),
            Decimal(str(entry.output_cost_per_token)),
        )

    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol"])
    def test_the_rates_are_never_below_the_catalog_price(self, model_key: str) -> None:
        entry = _CATALOG[model_key]
        input_rate, output_rate = worst_case_rates(entry)

        assert input_rate >= Decimal(str(entry.input_cost_per_token))
        assert output_rate >= Decimal(str(entry.output_cost_per_token))


class TestWhatCounts:
    @staticmethod
    def _rates_with(
        monkeypatch: pytest.MonkeyPatch, **extra: float | None
    ) -> tuple[Decimal, Decimal]:
        entry = _CATALOG["claude_sonnet"]
        monkeypatch.setitem(
            litellm.model_cost,
            entry.id,
            {"input_cost_per_token": 2e-06, "output_cost_per_token": 1e-05, **extra},
        )
        return worst_case_rates(entry)

    def test_a_tier_by_prompt_size_counts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(
            monkeypatch,
            input_cost_per_token_above_200k_tokens=4e-06,
            output_cost_per_token_above_200k_tokens=1.5e-05,
        )

        assert rates == (Decimal("0.000004"), Decimal("0.000015"))

    def test_a_cache_write_counts_as_input(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(monkeypatch, cache_creation_input_token_cost=2.5e-06)

        assert rates[0] == Decimal("0.0000025")

    def test_a_cache_read_does_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(monkeypatch, cache_read_input_token_cost=9e-06)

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
        rates = self._rates_with(monkeypatch, **{key: 9e-05})

        assert rates == (Decimal("0.000002"), Decimal("0.00001"))

    def test_an_unset_value_does_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rates = self._rates_with(monkeypatch, input_cost_per_token_above_200k_tokens=None)

        assert rates == (Decimal("0.000002"), Decimal("0.00001"))
