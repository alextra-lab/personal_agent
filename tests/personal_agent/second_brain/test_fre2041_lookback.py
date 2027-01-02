"""FRE-2041: a pass reads the captures of a long outage, and the oldest one is not starved.

The Mac can be off for days. Its captures have no Turn, so they stay open. The scheduler reads the
last ``_CONSOLIDATION_LOOKBACK_DAYS`` days, and the consolidator picks the newest open captures of
the window first. These tests write real capture files in day folders and stub only the stores.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.brainstem.scheduler import _CONSOLIDATION_LOOKBACK_DAYS
from personal_agent.captains_log.capture import TaskCapture
from personal_agent.second_brain.consolidator import SecondBrainConsolidator

_USER = uuid.UUID(int=7)


def _write(root: Path, n: int, days_ago: int) -> str:
    """Write the capture ``n`` in the day folder of ``days_ago`` days ago; return its trace id."""
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    capture = TaskCapture(
        trace_id=str(uuid.UUID(int=n)),
        timestamp=when,
        user_message=f"Question number {n}?",
        assistant_response="An answer.",
        session_id=str(uuid.UUID(int=10_000 + n)),
        tools_used=[],
        duration_ms=1,
        outcome="completed",
        user_id=_USER,
    )
    day = root / when.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"{capture.trace_id}.json"
    path.write_text(capture.model_dump_json())
    os.utime(path, (when.timestamp(), when.timestamp()))
    return capture.trace_id


class _Store:
    """A memory service that knows its Turns, and a consolidator that records what it extracts."""

    def __init__(self, turns: set[str]) -> None:
        self.turns = turns
        self.processed: list[str] = []
        service = MagicMock()
        service.connected = True
        service.turn_exists = AsyncMock(side_effect=lambda tid, **_: tid in self.turns)
        service.existing_turn_ids = AsyncMock(
            side_effect=lambda ids, **_: {i for i in ids if i in self.turns}
        )
        service.get_promotion_candidates = AsyncMock(return_value=[])
        self.service = service
        self.consolidator = SecondBrainConsolidator(memory_service=service)
        self.consolidator._consolidate_sessions = AsyncMock(return_value=0)  # type: ignore[method-assign]

        async def process(capture: TaskCapture, **_: Any) -> dict[str, Any]:
            self.turns.add(capture.trace_id)
            self.processed.append(capture.trace_id)
            return {"turns_created": 1}

        self.consolidator._process_capture = process  # type: ignore[method-assign]

    async def run(self, root: Path, *, days: int, limit: int = 50) -> list[str]:
        self.processed = []
        with (
            patch("personal_agent.captains_log.capture._get_captures_dir", return_value=root),
            patch("personal_agent.second_brain.consolidator.get_event_bus") as bus,
        ):
            bus.return_value.publish = AsyncMock()
            await self.consolidator.consolidate_recent_captures(days=days, limit=limit)
        return list(self.processed)


def test_the_lookback_covers_a_long_outage() -> None:
    """A capture of 10 days ago is inside the window; so is one of 29 days."""
    assert _CONSOLIDATION_LOOKBACK_DAYS >= 30


@pytest.mark.asyncio
async def test_a_capture_of_ten_days_ago_is_read_after_an_outage(tmp_path: Path) -> None:
    """The window of the scheduler reaches it; the old window of 7 days did not."""
    old = _write(tmp_path, 1, days_ago=10)
    recent = _write(tmp_path, 2, days_ago=1)

    assert await _Store(set()).run(tmp_path, days=7) == [recent]  # the old behaviour: 10 days lost
    got = await _Store(set()).run(tmp_path, days=_CONSOLIDATION_LOOKBACK_DAYS)
    assert sorted(got) == sorted([old, recent])


@pytest.mark.asyncio
async def test_the_limit_does_not_starve_the_oldest_capture_of_the_window(tmp_path: Path) -> None:
    """Many consolidated captures are newer than the open one: it is still reached, at the limit.

    The window holds 20 captures with a Turn (newer) and 3 open ones (the oldest, 25 days ago).
    With a limit of 2 the open ones come in two runs, newest first, and no read is above the limit.
    """
    consolidated = {_write(tmp_path, n, days_ago=1 + n % 5) for n in range(20)}
    open_ids = [_write(tmp_path, 100 + n, days_ago=25) for n in range(3)]
    store = _Store(set(consolidated))

    first = await store.run(tmp_path, days=_CONSOLIDATION_LOOKBACK_DAYS, limit=2)
    second = await store.run(tmp_path, days=_CONSOLIDATION_LOOKBACK_DAYS, limit=2)
    third = await store.run(tmp_path, days=_CONSOLIDATION_LOOKBACK_DAYS, limit=2)

    assert (len(first), len(second), len(third)) == (2, 1, 0)
    assert sorted(first + second) == sorted(open_ids)
    # One Turn-id query per run covers the window; a per-capture query runs only for the captures
    # that the run extracts (2 + 1), not for the 20 that have a Turn.
    assert store.service.existing_turn_ids.await_count == 3
    assert store.service.turn_exists.await_count == 3


@pytest.mark.asyncio
async def test_a_window_of_consolidated_captures_parses_no_file(tmp_path: Path) -> None:
    """Steady state: every capture has a Turn. A run extracts nothing and asks one query per 500."""
    ids = {_write(tmp_path, n, days_ago=n % 29) for n in range(120)}
    store = _Store(set(ids))

    with patch(
        "personal_agent.second_brain.consolidator.read_capture_file",
        side_effect=AssertionError("a consolidated capture must not be parsed"),
    ):
        assert await store.run(tmp_path, days=_CONSOLIDATION_LOOKBACK_DAYS, limit=50) == []

    assert store.service.existing_turn_ids.await_count == 1
