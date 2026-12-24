# ruff: noqa: D103
"""FRE-1988: the ``price_check`` tool compares the prices in use with the official sources.

The sources are the fixtures of ``tests/personal_agent/pricing_check`` (cut from the real answers
of 2026-12-24). No test reaches the network.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from personal_agent.config.setting_overrides import current_overrides, replace_overrides
from personal_agent.pricing_check.sources import load_plan
from personal_agent.telemetry import TraceContext
from personal_agent.tools import price_check
from personal_agent.tools.price_check import (
    PriceCheckError,
    price_check_executor,
    price_check_tool,
)

pytestmark = pytest.mark.asyncio

_FIXTURES = Path(__file__).parents[1] / "pricing_check" / "fixtures"
_PLAN = load_plan()
_BY_URL = {spec.url: name for name, spec in _PLAN.sources.items()}


async def _fetch(url: str, max_bytes: int) -> bytes:  # noqa: ARG001
    return next(_FIXTURES.glob(f"{_BY_URL[url]}.*")).read_bytes()


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(price_check, "fetch_bytes", _fetch)
    before = current_overrides()
    yield
    replace_overrides(before)


def _statuses(result: dict[str, object]) -> dict[str, str]:
    statuses = result["statuses"]
    assert isinstance(statuses, dict)
    return statuses


async def test_the_table_has_a_row_for_each_priced_model() -> None:
    result = await price_check_executor(ctx=TraceContext.new_trace())
    statuses = _statuses(result)
    assert set(statuses) == set(_PLAN.models)
    # The fixtures hold the prices of 2026-12-24. A later price edit of the catalog may differ.
    assert set(statuses.values()) <= {"same", "differs"}
    table = str(result["table"])
    assert table.startswith("| Model | In use | Official | Difference | Status |")
    assert result["to_change"] == []


async def test_an_id_that_the_list_no_longer_holds_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(url: str, max_bytes: int) -> bytes:
        body = await _fetch(url, max_bytes)
        # Whatever id the catalog names, the list no longer holds it.
        return re.sub(rb"deepseek-v4\.1-flash-\d+", b"deepseek-v4.1-flash-0000", body)

    monkeypatch.setattr(price_check, "fetch_bytes", fetch)
    result = await price_check_executor(ctx=TraceContext.new_trace())
    assert _statuses(result)["deepseek-v4.1-flash-scaleway"] == "id_gone"
    assert "does not hold the id" in str(result["table"])


async def test_a_price_that_the_owner_edited_is_the_price_in_use() -> None:
    # The owner stored a price of 3 per million tokens in the settings menu.
    replace_overrides({"deployment.claude_sonnet": {"input_cost_per_token": 3e-6}})
    result = await price_check_executor(ctx=TraceContext.new_trace())
    assert _statuses(result)["claude_sonnet"] == "differs"
    to_change = result["to_change"]
    assert isinstance(to_change, list)
    assert len(to_change) == 1
    assert "row deployment.claude_sonnet" in to_change[0]
    assert "Clear" in to_change[0]
    assert "claude_sonnet" in str(result["table"]).split("\n")[2]


async def test_a_source_that_does_not_answer_is_a_row_and_the_others_still_compare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(url: str, max_bytes: int) -> bytes:
        if _BY_URL[url] == "openai":
            raise httpx.ConnectError("no route")
        return await _fetch(url, max_bytes)

    monkeypatch.setattr(price_check, "fetch_bytes", fetch)
    statuses = _statuses(await price_check_executor(ctx=TraceContext.new_trace()))
    assert statuses["gpt-6.1-sol"] == "unreachable"
    assert statuses["claude_sonnet"] == "same"


async def test_an_unreadable_source_list_is_one_coded_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> None:
        raise OSError("no file")

    monkeypatch.setattr(price_check, "load_plan", broken)
    with pytest.raises(PriceCheckError) as raised:
        await price_check_executor(ctx=TraceContext.new_trace())
    assert raised.value.code == "unavailable"


async def test_the_tool_takes_no_argument_and_changes_nothing() -> None:
    assert price_check_tool.parameters == []
    assert price_check_tool.category == "read_only"
    assert price_check_tool.skill_provided
    assert not price_check_tool.requires_approval
