"""FRE-2031: the settings of the rounds. A blank daily limit is no limit; the cap has the bounds 1 to 12."""

# ruff: noqa: D103

from __future__ import annotations

import pytest
from pydantic import ValidationError

from personal_agent.config.settings import AppConfig


def test_the_default_has_no_daily_limit_and_a_cap_of_12() -> None:
    fields = AppConfig.model_fields
    assert fields["fact_check_daily_usd_per_user"].default is None
    assert fields["fact_check_searches_per_answer"].default == 12
    assert fields["fact_check_min_relevance"].default == "act"


@pytest.mark.parametrize("blank", ["", " ", "  "])
def test_a_blank_value_of_the_daily_limit_is_no_limit(blank: str) -> None:
    assert AppConfig(fact_check_daily_usd_per_user=blank).fact_check_daily_usd_per_user is None  # type: ignore[arg-type]


def test_a_number_is_a_limit_and_a_negative_one_is_refused() -> None:
    assert AppConfig(fact_check_daily_usd_per_user="0.5").fact_check_daily_usd_per_user == 0.5  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        AppConfig(fact_check_daily_usd_per_user=-1.0)


def test_the_blank_environment_variable_starts_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FACT_CHECK_DAILY_USD_PER_USER", "")
    assert AppConfig().fact_check_daily_usd_per_user is None


@pytest.mark.parametrize("value", [0, 13])
def test_the_cap_is_between_1_and_12(value: int) -> None:
    with pytest.raises(ValidationError):
        AppConfig(fact_check_searches_per_answer=value)
    assert AppConfig(fact_check_searches_per_answer=12).fact_check_searches_per_answer == 12
