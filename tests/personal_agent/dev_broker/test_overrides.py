# ruff: noqa: D101, D102, D103, D107
"""The broker reads the owner's price and cap edits through a view (FRE-1988).

The broker's role has no grant on ``settings_overrides``. Before this change its catalog price stayed
the file price after an edit in the settings menu, and the cost gate logged ``cost_gate_stored_caps_
unread`` at each start. These tests use a fake pool: the grant itself is checked in
``tests/migrations/test_0057_broker_override_view.py``.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import litellm
import pytest

from personal_agent.config import load_model_config
from personal_agent.config.setting_overrides import current_overrides, replace_overrides
from personal_agent.cost_gate.policy import read_stored_caps, read_stored_overrides
from personal_agent.dev_broker.overrides import PriceOverrides
from personal_agent.llm_client.pricing import price_map_entry, register_model_pricing

from .fakes import FakeClock

pytestmark = pytest.mark.asyncio

_KEY = "glm-5.3-scaleway"
_NOON = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
#: What the owner stores after an edit to EUR 9 per million input tokens (FRE-1733: only the fields
#: that differ from the file).
_PRICE_EDIT = {
    "parameter": f"deployment.{_KEY}",
    "value": json.dumps({"input_cost_per_token_eur": 9e-6}),
}
_CAP_EDIT = {"parameter": "cap.daily.primary", "value": json.dumps(1.5)}


class FakePool:
    """Answers ``fetch`` with the rows of the view. Records every query."""

    def __init__(self, rows: Sequence[dict[str, str]], error: Exception | None = None) -> None:
        self.rows = list(rows)
        self.error = error
        self.queries: list[tuple[str, Any]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        self.queries.append((sql, args))
        if self.error is not None:
            raise self.error
        return self.rows


@pytest.fixture(autouse=True)
def _keep_the_global_state() -> Iterator[None]:
    """Restore the process copy of the overrides and litellm's price table, also after a failure.

    ``PriceOverrides.refresh`` registers the edited price in litellm's global table. A test that
    leaves it there changes the answer of every later test that reads the table (FRE-1988 CI).
    """
    overrides = current_overrides()
    table = copy.deepcopy(litellm.model_cost)
    try:
        yield
    finally:
        replace_overrides(overrides)
        litellm.model_cost.clear()
        litellm.model_cost.update(table)


def _price(catalog: Any) -> Decimal:
    return Decimal(str(catalog[_KEY].input_cost_per_token))


async def test_an_edited_price_reaches_the_broker_catalog() -> None:
    file_price = _price(load_model_config().models)
    reader = PriceOverrides(FakePool([_PRICE_EDIT]), FakeClock(_NOON))
    catalog = await reader.catalog(load_model_config().models)
    assert _price(catalog) > file_price
    assert _price(catalog) != file_price
    # The reservation reads this price too.
    assert catalog[_KEY].input_cost_per_token_eur == pytest.approx(9e-6)


async def test_the_query_reads_the_view_and_never_the_table() -> None:
    pool = FakePool([_PRICE_EDIT, _CAP_EDIT])
    await PriceOverrides(pool, FakeClock(_NOON)).refresh()
    sql, patterns = pool.queries[0]
    assert "broker_overrides" in sql
    assert "settings_overrides" not in sql
    assert patterns == (["deployment.%", "cap.%"],)
    # Both families reach the process copy, so the cost gate sees the cap.
    assert current_overrides()["cap.daily.primary"] == 1.5


async def test_a_clear_removes_the_edit() -> None:
    pool = FakePool([_PRICE_EDIT])
    clock = FakeClock(_NOON)
    reader = PriceOverrides(pool, clock, max_age_seconds=30)
    file_price = _price(load_model_config().models)
    assert _price(await reader.catalog({})) != file_price
    pool.rows = []
    clock.current += timedelta(seconds=31)
    assert _price(await reader.catalog({})) == file_price


async def test_the_copy_is_read_again_only_after_the_interval() -> None:
    pool = FakePool([_PRICE_EDIT])
    clock = FakeClock(_NOON)
    reader = PriceOverrides(pool, clock, max_age_seconds=30)
    await reader.catalog({})
    clock.current += timedelta(seconds=29)
    await reader.catalog({})
    assert len(pool.queries) == 1
    clock.current += timedelta(seconds=2)
    await reader.catalog({})
    assert len(pool.queries) == 2


async def test_an_unreadable_view_keeps_the_file_catalog_and_does_not_retry_each_call() -> None:
    pool = FakePool([], error=asyncpg.InsufficientPrivilegeError("permission denied"))
    clock = FakeClock(_NOON)
    reader = PriceOverrides(pool, clock)
    fallback = load_model_config().models
    assert await reader.catalog(fallback) is fallback
    assert await reader.catalog(fallback) is fallback
    assert len(pool.queries) == 1


async def test_a_failed_read_keeps_the_last_good_prices() -> None:
    pool = FakePool([_PRICE_EDIT])
    clock = FakeClock(_NOON)
    reader = PriceOverrides(pool, clock, max_age_seconds=30)
    edited = _price(await reader.catalog({}))
    pool.error = asyncpg.PostgresConnectionError("down")
    clock.current += timedelta(seconds=31)
    assert _price(await reader.catalog({})) == edited


async def test_the_gate_reads_caps_from_the_relation_that_it_is_given() -> None:
    pool = FakePool([_CAP_EDIT])
    stored = await read_stored_caps(pool, relation="broker_overrides")
    assert stored == {"cap.daily.primary": 1.5}
    assert "FROM broker_overrides" in pool.queries[0][0]


async def test_a_relation_outside_the_list_never_reaches_the_sql() -> None:
    with pytest.raises(ValueError, match="unknown relation"):
        await read_stored_overrides(FakePool([]), ["cap."], relation="users; DROP TABLE x")


async def _reserved_with(rows: Sequence[dict[str, str]]) -> Decimal:
    from personal_agent.dev_broker.model_route import ModelRoute  # noqa: PLC0415

    from .test_model_route import _body, _post, _Setup  # noqa: PLC0415

    setup = _Setup(model_key=_KEY)
    setup.route = ModelRoute(
        config=setup.config,
        ledger=setup.ledger,
        dispatcher=setup.dispatcher,
        catalog=load_model_config().models,
        clock=setup.clock,
        overrides=PriceOverrides(FakePool(rows), setup.clock),
    )
    response = await _post(setup, {**_body(), "model": _KEY})
    assert response.status_code == 200, response.text
    return setup.ledger.reserved[0][0]


async def test_the_reservation_uses_the_edited_price() -> None:
    plain = await _reserved_with([])
    edited = await _reserved_with([_PRICE_EDIT])
    assert edited > plain


async def test_a_clear_puts_the_file_price_back_in_the_price_table() -> None:
    """The caveat of FRE-1733: after a Clear, the table must not keep the edited price."""
    key = "scaleway/glm-5.3"
    pool = FakePool([_PRICE_EDIT])
    clock = FakeClock(_NOON)
    reader = PriceOverrides(pool, clock, max_age_seconds=30)
    register_model_pricing(load_model_config())  # the broker does this at start
    file_price = float(price_map_entry(key)["input_cost_per_token"])  # type: ignore[index]
    await reader.catalog({})
    assert price_map_entry(key)["input_cost_per_token"] != file_price  # type: ignore[index]
    pool.rows = []
    clock.current += timedelta(seconds=31)
    await reader.catalog({})
    assert price_map_entry(key)["input_cost_per_token"] == file_price  # type: ignore[index]
