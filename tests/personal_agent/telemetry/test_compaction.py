"""Tests for CompactionRecord and compaction logging (ADR-0047 D3)."""

from __future__ import annotations

import pytest
import structlog.testing
from datetime import datetime, timezone

from personal_agent.telemetry.compaction import (
    CompactionRecord,
    log_compaction,
)


def test_compaction_record_creation() -> None:
    """CompactionRecord fields are correctly stored and accessible."""
    record = CompactionRecord(
        trace_id="test-trace",
        session_id="test-session",
        timestamp=datetime.now(timezone.utc),
        trigger="budget_exceeded",
        tier_affected="near",
        tokens_before=4000,
        tokens_after=2000,
        tokens_removed=2000,
        strategy="truncate",
        content_summary="Truncated 10 messages",
        entities_preserved=("entity-1", "entity-2"),
        entities_dropped=("entity-3",),
    )
    assert record.tokens_removed == record.tokens_before - record.tokens_after
    assert "entity-1" in record.entities_preserved
    assert "entity-3" in record.entities_dropped


def test_compaction_record_is_frozen() -> None:
    """CompactionRecord is immutable (frozen dataclass)."""
    record = CompactionRecord(
        trace_id="test",
        session_id="test",
        timestamp=datetime.now(timezone.utc),
        trigger="manual",
        tier_affected="episodic",
        tokens_before=100,
        tokens_after=50,
        tokens_removed=50,
        strategy="drop_oldest",
        content_summary="test",
        entities_preserved=(),
        entities_dropped=(),
    )
    with pytest.raises(Exception):  # frozen dataclass raises FrozenInstanceError
        record.trace_id = "changed"  # type: ignore[misc]


def test_log_compaction_emits_the_dropped_entities() -> None:
    """log_compaction emits one ``context.compaction`` event that names kept and dropped entities."""
    record = CompactionRecord(
        trace_id="trace-001",
        session_id="session-emit-test",
        timestamp=datetime.now(timezone.utc),
        trigger="budget_exceeded",
        tier_affected="episodic",
        tokens_before=3000,
        tokens_after=1500,
        tokens_removed=1500,
        strategy="drop_oldest",
        content_summary="Dropped memory context",
        entities_preserved=("entity-kept",),
        entities_dropped=("entity-gone", "entity-also-gone"),
    )
    with structlog.testing.capture_logs() as captured:
        log_compaction(record)

    events = [e for e in captured if e["event"] == "context.compaction"]
    assert len(events) == 1
    assert events[0]["entities_dropped"] == ["entity-gone", "entity-also-gone"]
    assert events[0]["entities_preserved"] == ["entity-kept"]
