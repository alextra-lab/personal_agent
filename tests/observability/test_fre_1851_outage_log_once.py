"""FRE-1851: a monitor that finds no Elasticsearch client says so once per outage, not per tick."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.observability import outage_latch
from personal_agent.observability.cache_erosion.scheduler_runner import (
    run_scheduled_cache_erosion_probe,
)
from personal_agent.observability.delivery_ratio.scheduler_runner import (
    run_scheduled_delivery_ratio_probe,
)
from personal_agent.observability.schema_reference.scheduler_runner import (
    run_scheduled_schema_reference_check,
)
from tests._helpers.log_capture import capture_log_records

_CE = "personal_agent.observability.cache_erosion.scheduler_runner"
_DR = "personal_agent.observability.delivery_ratio.scheduler_runner"
_SR = "personal_agent.observability.schema_reference.scheduler_runner"


def _with_client_cache_erosion() -> Any:
    report = MagicMock(any_eroded=False, results=[])
    return (
        patch(f"{_CE}.compute_erosion_report", new=AsyncMock(return_value=report)),
        patch(f"{_CE}.write_result", new=AsyncMock()),
    )


def _with_client_delivery_ratio() -> Any:
    return (patch(f"{_DR}._open_pg_conn", new=AsyncMock(return_value=None)),)


def _with_client_schema_reference() -> Any:
    return (
        patch(f"{_SR}._open_pg_conn", new=AsyncMock(return_value=None)),
        patch(f"{_SR}._open_neo4j_driver", return_value=None),
        patch(f"{_SR}._close", new=AsyncMock()),
        patch(f"{_SR}.create_guarded_http_client", return_value=MagicMock()),
        patch(f"{_SR}.load_reference", side_effect=OSError("unreadable")),
        patch(f"{_SR}.write_result", new=AsyncMock()),
    )


_CASES: list[tuple[str, Callable[..., Any], str, Callable[[], Any]]] = [
    (
        "cache_erosion",
        run_scheduled_cache_erosion_probe,
        "cache_erosion_probe_skipped_no_es_client",
        _with_client_cache_erosion,
    ),
    (
        "delivery_ratio",
        run_scheduled_delivery_ratio_probe,
        "delivery_ratio_probe_skipped_no_es_client",
        _with_client_delivery_ratio,
    ),
    (
        "schema_reference",
        run_scheduled_schema_reference_check,
        "schema_reference_check_skipped_no_es_client",
        _with_client_schema_reference,
    ),
]


async def _run(runner: Callable[..., Any], client: Any) -> None:
    await runner(es_client=client)


def _count(records: list[Any], event: str) -> int:
    return [r.get("event") for r in records].count(event)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "runner", "event", "with_client"), _CASES)
class TestOneLinePerOutage:
    """Each runner warns on the first tick without a client, then stays quiet."""

    async def test_ticks_in_one_outage_log_one_line(
        self, name: str, runner: Callable[..., Any], event: str, with_client: Callable[[], Any]
    ) -> None:
        """Ticks in one outage log one line."""
        with capture_log_records() as records:
            for _ in range(5):
                await _run(runner, None)
        assert _count(records, event) == 1

    async def test_the_line_comes_back_in_the_next_outage(
        self, name: str, runner: Callable[..., Any], event: str, with_client: Callable[[], Any]
    ) -> None:
        """The line comes back in the next outage."""
        patches = with_client()
        with capture_log_records() as records:
            await _run(runner, None)
            await _run(runner, None)
            # Elasticsearch is back: a tick with a client ends the outage.
            from contextlib import ExitStack

            with ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                await _run(runner, MagicMock())
            await _run(runner, None)
            await _run(runner, None)
        assert _count(records, event) == 2


class TestLatch:
    """The latch itself."""

    def test_first_miss_is_true_once_until_present(self) -> None:
        """First miss is true once until present."""
        assert outage_latch.first_miss("e") is True
        assert outage_latch.first_miss("e") is False
        outage_latch.present("e")
        assert outage_latch.first_miss("e") is True

    def test_events_do_not_share_a_latch(self) -> None:
        """Events do not share a latch."""
        assert outage_latch.first_miss("a") is True
        assert outage_latch.first_miss("b") is True
