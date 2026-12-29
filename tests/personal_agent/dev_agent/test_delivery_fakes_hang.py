"""FRE-2032: a seeded crash point that is never reached fails the test in seconds, not never."""

from __future__ import annotations

import pytest

from .delivery_fakes import Hang


@pytest.mark.asyncio
async def test_a_crash_point_that_is_never_reached_times_out() -> None:
    hang = Hang()
    hang.at = "after_row_insert"
    with pytest.raises(TimeoutError):
        await hang.wait_reached(timeout=0.05)


@pytest.mark.asyncio
async def test_a_crash_point_that_is_reached_returns() -> None:
    hang = Hang()
    hang.at = "after_row_insert"
    hang.reached.set()
    await hang.wait_reached(timeout=0.05)


def test_the_crash_test_waits_through_the_helper_with_a_limit() -> None:
    from pathlib import Path  # noqa: PLC0415

    source = (Path(__file__).parent / "test_delivery_integration.py").read_text()
    assert "hang.reached.wait()" not in source
    assert "hang.wait_reached()" in source
