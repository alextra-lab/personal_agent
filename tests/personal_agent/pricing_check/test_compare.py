# ruff: noqa: D103
"""The compare of the price in use with the official price (FRE-1988, pull request 1)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

import pytest

from personal_agent.config.model_loader import file_model_config
from personal_agent.pricing_check.compare import (
    InUse,
    PriceRow,
    check_prices,
    in_use_prices,
    render_table,
)
from personal_agent.pricing_check.sources import load_plan

_FIXTURES = Path(__file__).parent / "fixtures"
_PLAN = load_plan()
_FILES = {
    "anthropic": "anthropic.md",
    "openai": "openai.md",
    "scaleway": "scaleway.json",
    "ovh": "ovh.json",
    "voyage": "voyage.md",
}


def _usd(model_id: str, i: str, o: str | None = None) -> InUse:
    return InUse(model_id, "USD", Decimal(i), Decimal(o) if o else None)


def _eur(model_id: str, i: str, o: str | None = None) -> InUse:
    return InUse(model_id, "EUR", Decimal(i), Decimal(o) if o else None)


_IN_USE: dict[str, InUse] = {
    "claude_sonnet": _usd("claude-sonnet-5", "2", "10"),
    "claude_sonnet_5_6": _usd("claude-sonnet-5-6", "2", "10"),
    "claude_opus_5_6": _usd("claude-opus-5-6", "4", "20"),
    "claude_haiku_5_5": _usd("claude-haiku-5-5", "0.1", "0.5"),
    "gpt-5.4-mini": _usd("gpt-5.4-mini", "0.75", "4.5"),
    "gpt-6-luna": _usd("gpt-6-luna", "0.1", "0.5"),
    "gpt-6.1-sol": _usd("gpt-6.1-sol", "2", "10"),
    "gpt-6.2-sol": _usd("gpt-6.2-sol", "2", "10"),
    "glm-5.3-scaleway": _eur("glm-5.3", "1.8", "5.5"),
    "deepseek-v4.1-flash-scaleway": _eur("deepseek-v4.1-flash-1017", "0.6", "1.8"),
    "embedding": _eur("Qwen3-Embedding-8B", "0.1"),
    "reranker": _usd("rerank-3", "0.05"),
}


def _served(**replace: bytes | Exception) -> Mapping[str, bytes | Exception]:
    """The answer of each URL: the fixture, or what a test puts in its place."""
    return {
        _PLAN.sources[name].url: replace.get(name, (_FIXTURES / file).read_bytes())
        for name, file in _FILES.items()
    }


def _check(served: Mapping[str, bytes | Exception]) -> dict[str, PriceRow]:
    async def fetch(url: str, max_bytes: int) -> bytes:
        answer = served[url]
        if isinstance(answer, Exception):
            raise answer
        assert len(answer) <= max_bytes
        return answer

    rows = asyncio.run(check_prices(_IN_USE, _PLAN, fetch=fetch, read_at="2026-12-24"))
    return {row.key: row for row in rows}


def _openai(old: str, new: str) -> bytes:
    text = (_FIXTURES / "openai.md").read_text()
    assert text.count(old) == 1
    return text.replace(old, new).encode()


def test_a_price_that_matches_reads_as_same() -> None:
    rows = _check(_served())
    assert {k: r.status for k, r in rows.items() if r.status != "same"} == {
        "deepseek-v4.1-flash-scaleway": "id_gone"
    }
    assert rows["glm-5.3-scaleway"].currency == "EUR"
    assert rows["gpt-6.1-sol"].read_at == "2026-12-24"


def test_a_changed_price_is_marked_and_a_small_one_is_not() -> None:
    big = _check(_served(openai=_openai("| gpt-6.1-sol | $2.00 |", "| gpt-6.1-sol | $2.50 |")))
    row = big["gpt-6.1-sol"]
    assert (row.status, row.above_10_percent) == ("differs", True)
    assert row.difference_percent == {"input": Decimal("25"), "output": Decimal("0")}
    small = _check(_served(openai=_openai("| gpt-6.1-sol | $2.00 |", "| gpt-6.1-sol | $2.10 |")))
    assert (small["gpt-6.1-sol"].status, small["gpt-6.1-sol"].above_10_percent) == (
        "differs",
        False,
    )


def test_an_id_that_the_list_does_not_hold_is_reported() -> None:
    row = _check(_served())["deepseek-v4.1-flash-scaleway"]
    assert row.status == "id_gone"
    assert "deepseek-v4.1-flash-1017" in row.detail
    assert row.official is None


def test_an_id_that_the_list_marks_end_of_life_is_reported() -> None:
    text = (_FIXTURES / "scaleway.json").read_bytes().replace(b'"preview"', b'"end_of_life"')
    row = _check(_served(scaleway=text))["glm-5.3-scaleway"]
    assert row.status == "id_gone"


def test_a_source_that_fails_leaves_the_other_sources_alone() -> None:
    rows = _check(_served(scaleway=TimeoutError("slow")))
    assert rows["glm-5.3-scaleway"].status == "unreachable"
    assert "did not answer" in rows["glm-5.3-scaleway"].detail
    assert rows["gpt-6.1-sol"].status == "same"
    assert rows["claude_sonnet"].status == "same"


def test_a_changed_form_names_the_source() -> None:
    rows = _check(_served(anthropic=b"<html>moved</html>"))
    assert {rows[k].status for k in ("claude_sonnet", "claude_haiku_5_5")} == {"form_changed"}
    assert "changed its form" in rows["claude_sonnet"].detail
    assert rows["gpt-5.4-mini"].status == "same"


def test_the_table_marks_a_difference_above_10_percent() -> None:
    rows = _check(_served(openai=_openai("| gpt-6.1-sol | $2.00 |", "| gpt-6.1-sol | $2.50 |")))
    table = render_table(list(rows.values()))
    line = next(x for x in table.splitlines() if "gpt-6.1-sol" in x)
    assert "2 / 10" in line and "2.5 / 10" in line and "+25" in line and "!" in line
    assert "id gone" in next(x for x in table.splitlines() if "deepseek" in x)


def test_a_row_serialises_to_json_text() -> None:
    import json

    data = _check(_served())["glm-5.3-scaleway"].as_dict()
    assert json.loads(json.dumps(data))["official"] == {"input": "1.8", "output": "5.5"}


def test_every_priced_deployment_has_a_source_and_no_source_is_unused() -> None:
    config = file_model_config()
    assert set(in_use_prices(config)) == set(_PLAN.models)


def test_the_catalog_prices_in_the_billing_currency() -> None:
    in_use = in_use_prices(file_model_config())
    assert in_use["glm-5.3-scaleway"].currency == "EUR"
    assert in_use["claude_sonnet"].currency == "USD"
    assert in_use["embedding"].output is None


@pytest.mark.parametrize("name", sorted(_PLAN.sources))
def test_a_source_url_is_https_with_no_credential(name: str) -> None:
    url = _PLAN.sources[name].url
    assert url.startswith("https://") and "@" not in url and "key" not in url.lower()


def test_the_ovh_embedding_keeps_its_price_check() -> None:
    """FRE-2049 AC-3: the chat entry left the `ovh` source, the embedding is still read from it."""
    assert _PLAN.models["embedding"].source == "ovh"
    row = _check(_served())["embedding"]
    assert row.status == "same"
    assert "qwen3.8-27b-ovh" not in _PLAN.models
