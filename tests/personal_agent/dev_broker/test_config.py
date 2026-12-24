# ruff: noqa: D102
"""The broker configuration (ADR-0159 D5.10, D5.12, D5.13; FRE-1683)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from personal_agent.config import load_model_config
from personal_agent.cost_gate.gate import RESERVATION_TTL_SECONDS
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.worst_case import worst_case_rates
from personal_agent.llm_client.models import Placement


@pytest.fixture(scope="module")
def config() -> BrokerConfig:
    """The committed config."""
    return load_broker_config()


class TestCommittedConfig:
    def test_caps_are_the_owners_numbers(self, config: BrokerConfig) -> None:
        """A1.1 (owner, 2026-12-05): a job starts at USD 5 and grows in steps of USD 5. The month
        ceiling stays EUR 30."""
        assert config.job_cap_usd == Decimal("5.00")
        assert config.budget_step_usd == Decimal("5.00")
        assert config.month_cap_eur == Decimal("30.00")
        # FRE-1927: the one rate of config/fx/eur_usd.yaml (ECB, 2026-11), so USD 33.1905.
        assert config.month_cap_usd == Decimal("30.00") * Decimal("1.10635")

    def test_the_file_holds_no_rate_of_its_own(self) -> None:
        assert not hasattr(BrokerConfig, "eur_to_usd")
        assert "eur_to_usd" not in BrokerConfig.model_fields

    def test_call_limit_ends_before_the_cost_gate_ttl(self, config: BrokerConfig) -> None:
        assert config.call_timeout_seconds == 150
        assert config.local_call_timeout_seconds == 720
        assert config.local_max_output_tokens == 32768
        assert config.local_prompt_window_tokens == 80000
        assert config.local_max_concurrent_calls == 1
        assert config.call_timeout_seconds < RESERVATION_TTL_SECONDS

    def test_boundary_guard_covers_a_whole_call_and_its_settle(self, config: BrokerConfig) -> None:
        assert config.boundary_guard_seconds >= config.call_timeout_seconds + 10

    def test_default_model_is_qwen4_on_the_owners_mac(self, config: BrokerConfig) -> None:
        # FRE-1864 (owner, 2026-12-16): the build model is Qwen4 on the Mac, at no cost per call.
        # The paid routes (FRE-1808) stay on the card.
        assert config.default_model == "qwen4-35b-a3b"
        assert config.default_model in config.models

    def test_the_owners_three_models_deepseek_and_qwen4_are_routes(
        self, config: BrokerConfig
    ) -> None:
        assert set(config.models) == {
            "qwen4-35b-a3b",
            "glm-5.3-scaleway",
            "claude_sonnet",
            "gpt-6.1-sol",
            "deepseek-v4.1-flash-scaleway",
        }

    def test_every_model_is_a_priced_catalog_entry_of_a_known_provider(
        self, config: BrokerConfig
    ) -> None:
        """A cloud route has a price. The one local route (Qwen4) has none and costs nothing."""
        model_config = load_model_config()
        catalog = model_config.models
        providers = {key: catalog[key].provider for key in config.models}
        assert providers == {
            "qwen4-35b-a3b": "slm_local",
            "glm-5.3-scaleway": "scaleway",
            "deepseek-v4.1-flash-scaleway": "scaleway",
            "claude_sonnet": "anthropic",
            "gpt-6.1-sol": "openai",
        }
        for key in config.models:
            entry = catalog[key]
            if model_config.placement_of(key) is Placement.LOCAL:
                assert key == "qwen4-35b-a3b"
                continue
            assert entry.input_cost_per_token and entry.input_cost_per_token > 0, key
            assert entry.output_cost_per_token and entry.output_cost_per_token > 0, key

    def test_the_smallest_call_of_each_route_is_a_small_part_of_the_job_cap(
        self, config: BrokerConfig
    ) -> None:
        """A route whose smallest call nearly fills the cap would stop a job at its first call."""
        catalog = load_model_config().models
        for key in config.models:
            entry = catalog[key]
            if key == "qwen4-35b-a3b":
                continue  # no price: its worst case is 0
            input_rate, output_rate = worst_case_rates(entry, config.prompt_overhead_tokens)
            smallest = (
                Decimal(config.prompt_overhead_tokens) * input_rate
                + Decimal(config.max_output_tokens) * output_rate
            )
            assert smallest < config.job_cap_usd / 10, key

    def test_listeners_use_two_ports(self, config: BrokerConfig) -> None:
        assert config.model_port != config.control_port

    def test_the_card_offers_qwen4_first_and_the_four_paid_models_after_it(
        self, config: BrokerConfig
    ) -> None:
        """FRE-1824, FRE-1833, FRE-1864: Qwen4 is the default, so it is first; the paid ones stay."""
        assert [(c.model, c.label) for c in config.card_models] == [
            ("qwen4-35b-a3b", "Qwen4 35B-A3B (Mac)"),
            ("glm-5.3-scaleway", "GLM-5.3"),
            ("claude_sonnet", "Sonnet 5"),
            ("gpt-6.1-sol", "GPT-6.1 Sol"),
            ("deepseek-v4.1-flash-scaleway", "DeepSeek V4.1 Flash"),
        ]
        assert config.card_models[0].model == config.default_model


class TestValidation:
    def _base(self) -> dict[str, object]:
        return load_broker_config().model_dump()

    def test_a_call_limit_too_close_to_the_ttl_is_refused(self) -> None:
        data = self._base()
        data["call_timeout_seconds"] = RESERVATION_TTL_SECONDS - 5
        with pytest.raises(ValidationError, match="TTL"):
            BrokerConfig.model_validate(data)

    def test_a_guard_shorter_than_a_call_is_refused(self) -> None:
        data = self._base()
        data["boundary_guard_seconds"] = data["call_timeout_seconds"]
        with pytest.raises(ValidationError, match="boundary_guard_seconds"):
            BrokerConfig.model_validate(data)

    def test_a_default_model_outside_the_list_is_refused(self) -> None:
        data = self._base()
        data["default_model"] = "qwen3.8-27b"
        with pytest.raises(ValidationError, match="default_model"):
            BrokerConfig.model_validate(data)

    def test_a_card_model_outside_the_routes_is_refused(self) -> None:
        data = self._base()
        data["card_models"] = [{"model": "qwen3.8-27b", "label": "Qwen"}, *data["card_models"]]  # type: ignore[misc]
        with pytest.raises(ValidationError, match="card_models"):
            BrokerConfig.model_validate(data)

    def test_a_default_model_that_the_card_does_not_offer_is_refused(self) -> None:
        data = self._base()
        data["card_models"] = [
            c
            for c in data["card_models"]
            if c["model"] != data["default_model"]  # type: ignore[index, union-attr]
        ]
        with pytest.raises(ValidationError, match="default_model"):
            BrokerConfig.model_validate(data)

    def test_a_model_listed_twice_on_the_card_is_refused(self) -> None:
        data = self._base()
        data["card_models"] = [*data["card_models"], data["card_models"][0]]  # type: ignore[index, list-item]
        with pytest.raises(ValidationError, match="twice"):
            BrokerConfig.model_validate(data)

    def test_the_config_is_frozen(self) -> None:
        config = load_broker_config()
        with pytest.raises(ValidationError):
            config.job_cap_usd = Decimal("100")  # type: ignore[misc]
