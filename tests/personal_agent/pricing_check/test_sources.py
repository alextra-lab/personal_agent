# ruff: noqa: D103
"""The parsers of the official price sources (FRE-1988, pull request 1).

Each fixture is a short excerpt of the real answer of 2026-12-24. No test reaches the network.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from personal_agent.pricing_check.sources import (
    PARSERS,
    Reading,
    SourceError,
    parse_anthropic,
    parse_nextbit,
    parse_openai,
    parse_ovh,
    parse_scaleway,
    parse_voyage,
)

_FIXTURES = Path(__file__).parent / "fixtures"


def _read(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _price(table: dict[str, Reading], name: str) -> tuple[Decimal, Decimal | None, str]:
    row = table[name]
    return row.input, row.output, row.currency


def test_anthropic_reads_display_names_and_drops_footnote_marks() -> None:
    table = parse_anthropic(_read("anthropic.md"))
    assert _price(table, "Claude Sonnet 5") == (Decimal(2), Decimal(10), "USD")
    assert _price(table, "Claude Sonnet 5.5") == (Decimal(2), Decimal(10), "USD")
    assert _price(table, "Claude Sonnet 5.6") == (Decimal(2), Decimal(10), "USD")
    assert _price(table, "Claude Opus 5.6") == (Decimal(4), Decimal(20), "USD")
    assert _price(table, "Claude Haiku 5.5 (for prompts up to 100,000 tokens)")[:2] == (
        Decimal("0.10"),
        Decimal("0.50"),
    )
    assert table["Claude Haiku 5.5 (for prompts over 100,000 tokens)"].input == Decimal("0.50")


def test_anthropic_drops_a_link_in_the_name() -> None:
    assert "Claude Sonnet 4.5" in parse_anthropic(_read("anthropic.md"))


def test_openai_reads_only_the_standard_section() -> None:
    table = parse_openai(_read("openai.md"))
    assert _price(table, "gpt-6.1-sol") == (Decimal(2), Decimal(10), "USD")  # Fast: 4 / 20
    assert _price(table, "gpt-6.2-sol") == (Decimal(2), Decimal(10), "USD")  # Fast: 4 / 20
    assert _price(table, "gpt-5.4-mini")[:2] == (Decimal("0.75"), Decimal("4.5"))


def test_voyage_reads_the_reranker_by_exact_name() -> None:
    table = parse_voyage(_read("voyage.md"))
    assert _price(table, "rerank-3") == (Decimal("0.05"), None, "USD")
    assert table["rerank-3-lite"].input == Decimal("0.02")


def test_scaleway_reads_realtime_prices_and_the_status() -> None:
    table = parse_scaleway(_read("scaleway.json"))
    assert _price(table, "glm-5.3") == (Decimal("1.8"), Decimal("5.5"), "EUR")  # batch: 0.9
    assert "deepseek-v4.1-flash-1017" not in table
    assert table["deepseek-v4.1-flash-1214"].input == Decimal("0.6")
    assert table["glm-5.2"].status == "end_of_life"


def test_ovh_reads_units_of_1e8_euro_per_token() -> None:
    table = parse_ovh(_read("ovh.json"))
    assert _price(table, "Qwen3.8-27B") == (Decimal("0.4"), Decimal("2.7"), "EUR")
    assert _price(table, "Qwen3-Embedding-8B") == (Decimal("0.1"), None, "EUR")


def test_a_fault_in_the_row_of_another_model_does_not_fail_the_source() -> None:
    body = _read("ovh.json").replace(b'"price":270', b'"price":2.7')  # the output row of Qwen3.8
    assert parse_ovh(body, {"Qwen3-Embedding-8B"})["Qwen3-Embedding-8B"].input == Decimal("0.1")
    with pytest.raises(SourceError):
        parse_ovh(body, {"Qwen3.8-27B"})
    with pytest.raises(SourceError):
        parse_ovh(body)


def test_every_source_has_a_parser() -> None:
    assert set(PARSERS) == {
        "anthropic",
        "openai",
        "scaleway",
        "ovh",
        "voyage",
        "nextbit",
        "nextbit_general",
    }


def test_nextbit_reads_the_price_per_token_as_a_price_per_million() -> None:
    """FRE-2047: the list gives USD per token as text. The fixture is the answer of 2027-01-02."""
    table = parse_nextbit(_read("nextbit.json"))
    assert _price(table, "muse:glimmer-1.5") == (Decimal("0.27"), Decimal("1.08"), "USD")
    assert _price(table, "qwen:4-35b") == (Decimal("0.06"), Decimal("0.35"), "USD")
    assert "deepseek:v4.1-flash" not in table  # the EU list does not hold Flash
    general = parse_nextbit(_read("nextbit_general.json"))
    assert _price(general, "deepseek:v4.1-flash") == (Decimal("0.21"), Decimal("0.84"), "USD")


def _json(mutate: Callable[[dict[str, object]], None], name: str) -> bytes:
    data = json.loads(_read(name))
    mutate(data)
    return json.dumps(data).encode()


_NEGATIVES: list[tuple[str, Callable[[], object]]] = [
    (
        "anthropic header renamed",
        lambda: parse_anthropic(_read("anthropic.md").replace(b"Base input tokens", b"Input")),
    ),
    (
        "anthropic value not a number",
        lambda: parse_anthropic(_read("anthropic.md").replace(b"$2 / MTok", b"free", 1)),
    ),
    (
        "anthropic two rows with one name",
        lambda: parse_anthropic(
            _read("anthropic.md").replace(
                b"| Claude Sonnet 5.6",
                b"| Claude Sonnet 5 | $3 / MTok | | | | $9 / MTok |\n| Claude Sonnet 5.6",
                1,
            )
        ),
    ),
    (
        "openai no standard section",
        lambda: parse_openai(
            _read("openai.md").replace(b"### Standard pricing data", b"### Other")
        ),
    ),
    (
        "openai column renamed",
        lambda: parse_openai(_read("openai.md").replace(b"Short context input", b"Price in")),
    ),
    (
        "voyage column renamed",
        lambda: parse_voyage(_read("voyage.md").replace(b"Price per million tokens", b"Price")),
    ),
    ("voyage zero price", lambda: parse_voyage(_read("voyage.md").replace(b"$0.05", b"$0"))),
    ("scaleway not json", lambda: parse_scaleway(b"<html>")),
    (
        "scaleway page is short",
        lambda: parse_scaleway(_json(lambda d: d.update(total_count=999), "scaleway.json")),
    ),
    (
        "scaleway currency changed",
        lambda: parse_scaleway(_read("scaleway.json").replace(b'"EUR"', b'"USD"')),
    ),
    ("nextbit not json", lambda: parse_nextbit(b"<html>")),
    ("nextbit empty list", lambda: parse_nextbit(b'{"data": []}')),
    (
        "nextbit price field renamed",
        lambda: parse_nextbit(_read("nextbit.json").replace(b'"prompt"', b'"input"')),
    ),
    (
        "nextbit zero price",
        lambda: parse_nextbit(_read("nextbit.json").replace(b'"0.00000027"', b'"0"')),
    ),
    ("ovh not json", lambda: parse_ovh(b"[]")),
    (
        "ovh currency changed",
        lambda: parse_ovh(_json(lambda d: d.update(locale={"currencyCode": "USD"}), "ovh.json")),
    ),
    (
        "ovh price not a whole number",
        lambda: parse_ovh(_read("ovh.json").replace(b'"price":40', b'"price":40.5')),
    ),
]


@pytest.mark.parametrize(("label", "run"), _NEGATIVES, ids=[n for n, _ in _NEGATIVES])
def test_a_changed_form_is_refused(label: str, run: Callable[[], object]) -> None:
    with pytest.raises(SourceError) as caught:
        run()
    assert caught.value.kind == "form_changed", label
