"""The weekly purge runs at the next chance after a missed hour (FRE-1994)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from personal_agent.brainstem import scheduler as sched_mod
from personal_agent.brainstem.scheduler import (
    BrainstemScheduler,
    most_recent_purge_slot,
    purge_is_due,
)

# 2026-12-20 is a Sunday.
SUNDAY_0300 = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)


def test_slot_is_the_last_sunday_0300() -> None:
    """Slot is the last sunday 0300."""
    assert most_recent_purge_slot(SUNDAY_0300) == SUNDAY_0300
    assert most_recent_purge_slot(SUNDAY_0300 - timedelta(seconds=1)) == SUNDAY_0300 - timedelta(
        days=7
    )
    wednesday = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)
    assert most_recent_purge_slot(wednesday) == SUNDAY_0300


def test_purge_is_due_in_its_hour() -> None:
    """Purge is due in its hour."""
    previous = SUNDAY_0300 - timedelta(days=7)
    assert purge_is_due(previous, SUNDAY_0300 + timedelta(minutes=5))


def test_purge_runs_at_the_next_chance_when_the_hour_was_missed() -> None:
    """Purge runs at the next chance when the hour was missed."""
    previous = SUNDAY_0300 - timedelta(days=7)
    # The gateway was down on Sunday 03:00 and is back on Wednesday.
    assert purge_is_due(previous, datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc))
    # Also a Saturday: the old rule waited a full week.
    assert purge_is_due(previous, datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc))


def test_purge_runs_after_a_restart_because_no_run_is_known() -> None:
    """Purge runs after a restart because no run is known."""
    assert purge_is_due(None, datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc))


def test_purge_does_not_repeat_in_the_same_week() -> None:
    """Purge does not repeat in the same week."""
    assert not purge_is_due(SUNDAY_0300, SUNDAY_0300 + timedelta(hours=30))
    assert not purge_is_due(SUNDAY_0300, SUNDAY_0300 + timedelta(days=6, hours=23))
    assert purge_is_due(SUNDAY_0300, SUNDAY_0300 + timedelta(days=7))


class _FakeLifecycler:
    def __init__(self) -> None:
        self.purged: list[str] = []

    async def purge_expired_data(self, data_type: str) -> None:
        """Purge expired data."""
        self.purged.append(data_type)


@pytest.mark.asyncio
async def test_the_scheduler_purges_every_file_type_once_per_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler purges every file type once per slot."""
    scheduler = BrainstemScheduler()
    fake = _FakeLifecycler()
    scheduler.lifecycler = fake  # type: ignore[assignment]
    missed = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)

    await scheduler._run_weekly_purge_if_due(missed)
    assert set(fake.purged) == set(sched_mod.PURGE_DATA_TYPES)
    assert "graph_quality" in fake.purged and "file_logs" in fake.purged

    fake.purged.clear()
    await scheduler._run_weekly_purge_if_due(missed + timedelta(hours=1))
    assert fake.purged == []
