"""Shared fixtures for the observability tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from personal_agent.observability import outage_latch


@pytest.fixture(autouse=True)
def _reset_outage_latch() -> Iterator[None]:
    """Give each test a latch with no outage on record (FRE-1851)."""
    outage_latch.reset()
    yield
    outage_latch.reset()
