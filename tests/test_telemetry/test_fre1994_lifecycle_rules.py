"""Rules for every kind of stored file (FRE-1994).

Every test writes only to ``tmp_path``. A repaired or new rule only counts until the
setting ``telemetry_retention_delete_enabled`` is on.
"""

from __future__ import annotations

import gzip
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from personal_agent.telemetry import lifecycle_manager as lm
from personal_agent.telemetry.lifecycle_manager import DataLifecycleManager

DAY = 86400.0


def _make(path: Path, age_days: float, content: str = "{}\n") -> Path:
    """Write a file and set its mtime to ``age_days`` ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    stamp = time.time() - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A telemetry root in tmp_path, with the delete setting off."""
    monkeypatch.setattr(lm, "_telemetry_root", lambda: tmp_path)
    monkeypatch.setattr(lm, "_file_logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(lm, "_deletion_enabled", lambda: False)
    return tmp_path


@pytest.fixture
def deletion_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deletion on."""
    monkeypatch.setattr(lm, "_deletion_enabled", lambda: True)


# --- AC-3: rotated log files count; the live file never goes -----------------------------


def test_rotated_log_files_count_as_log_files(root: Path) -> None:
    """Rotated log files count as log files."""
    logs = root / "logs"
    _make(logs / "current.jsonl", 0)
    for n in range(1, 6):
        _make(logs / f"current.jsonl.{n}", 10 * n)
    _make(logs / "notes.txt", 100)
    names = {p.name for p, _ in lm._iter_file_logs(logs)}
    assert names == {f"current.jsonl.{n}" for n in range(1, 6)}


def test_the_live_log_file_is_never_listed_even_with_an_old_mtime(root: Path) -> None:
    """The live log file is never listed even with an old mtime."""
    logs = root / "logs"
    _make(logs / "current.jsonl", 400)
    assert lm._iter_file_logs(logs) == []


@pytest.mark.asyncio
async def test_old_rotated_logs_are_only_counted_with_the_setting_off(root: Path) -> None:
    """Old rotated logs are only counted with the setting off."""
    logs = root / "logs"
    live = _make(logs / "current.jsonl", 400, "L" * 10)
    rotated = _make(logs / "current.jsonl.3", 40, "R" * 100)
    manager = DataLifecycleManager()

    archived = await manager.archive_old_data("file_logs")
    assert archived.archived_count == 0
    assert archived.would_archive_count == 1
    assert archived.would_archive_bytes == 100
    purged = await manager.purge_expired_data("file_logs")
    assert purged.purged_count == 0
    assert purged.would_purge_count == 1
    assert purged.would_purge_bytes == 100
    assert rotated.exists() and live.exists()
    assert not (root / "archive").exists()


@pytest.mark.asyncio
async def test_old_rotated_logs_are_archived_then_purged_with_the_setting_on(
    root: Path, deletion_on: None
) -> None:
    """Old rotated logs are archived then purged with the setting on."""
    logs = root / "logs"
    live = _make(logs / "current.jsonl", 400)
    rotated = _make(logs / "current.jsonl.3", 8)
    manager = DataLifecycleManager()

    archived = await manager.archive_old_data("file_logs")
    assert archived.archived_count == 1
    assert not rotated.exists()
    assert live.exists()
    assert len(list((root / "archive" / "file_logs").rglob("*.gz"))) == 1

    old = _make(logs / "current.jsonl.5", 40)
    purged = await manager.purge_expired_data("file_logs")
    assert purged.purged_count >= 1
    assert not old.exists()
    assert live.exists()


@pytest.mark.asyncio
async def test_two_archives_of_the_same_rotated_name_both_survive(
    root: Path, deletion_on: None
) -> None:
    """Rotation reuses ``.3``. The second archive must not overwrite the first."""
    logs = root / "logs"
    manager = DataLifecycleManager()
    _make(logs / "current.jsonl.3", 9, "first\n")
    await manager.archive_old_data("file_logs")
    _make(logs / "current.jsonl.3", 8, "second\n")
    await manager.archive_old_data("file_logs")
    archives = sorted((root / "archive" / "file_logs").rglob("*.gz"))
    assert len(archives) == 2
    texts = {gzip.open(a, "rt").read() for a in archives}
    assert texts == {"first\n", "second\n"}


# --- AC-4: the age of an archive comes from its data -------------------------------------


@pytest.mark.asyncio
async def test_new_archive_keeps_the_age_of_its_data(root: Path) -> None:
    """New archive keeps the age of its data."""
    capture = _make(root / "captains_log" / "captures" / "2026-01-01" / "c.json", 150)
    manager = DataLifecycleManager()
    result = await manager.archive_old_data("captains_log_captures")
    assert result.archived_count == 1 and not capture.exists()
    (archive,) = (root / "archive" / "captains_log_captures").rglob("*.gz")
    data_time = lm._archive_data_time(archive)
    assert abs((datetime.now(timezone.utc) - data_time).days - 150) <= 1
    # The file itself carries the time of the archive run.
    assert time.time() - archive.stat().st_mtime < 60


def _legacy_archive(
    root: Path, data_age_days: int, archive_age_days: int, name: str = "x.json.gz"
) -> Path:
    """An archive as the old code wrote it: the gzip header and mtime hold the archive time."""
    month = (datetime.now(timezone.utc) - timedelta(days=data_age_days)).strftime("%Y-%m")
    path = root / "archive" / "captains_log_captures" / month / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as fh:
        fh.write(b"{}")
    stamp = time.time() - archive_age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def test_a_legacy_archive_takes_the_end_of_its_month_as_data_time(root: Path) -> None:
    """A legacy archive takes the end of its month as data time."""
    path = _legacy_archive(root, data_age_days=150, archive_age_days=10)
    data_time = lm._archive_data_time(path)
    age = datetime.now(timezone.utc) - data_time
    # The month is 150 days old: the end of that month is 119 to 150 days ago.
    assert timedelta(days=118) < age < timedelta(days=151)


@pytest.mark.asyncio
async def test_archive_purge_keeps_the_old_rule_and_only_counts_the_added_files(
    root: Path,
) -> None:
    """With the setting off: delete by archive time as before, count what data time adds."""
    works_today = _legacy_archive(root, data_age_days=200, archive_age_days=95, name="a.json.gz")
    added_by_repair = _legacy_archive(
        root, data_age_days=150, archive_age_days=10, name="b.json.gz"
    )
    young = _legacy_archive(root, data_age_days=5, archive_age_days=5, name="c.json.gz")

    result = await DataLifecycleManager().purge_expired_data("captains_log_captures")

    assert not works_today.exists(), "the rule that works today must keep working"
    assert added_by_repair.exists(), "the added deletion is only counted"
    assert young.exists()
    assert result.purged_count == 1
    assert result.would_purge_count == 1


@pytest.mark.asyncio
async def test_archive_purge_uses_data_time_with_the_setting_on(
    root: Path, deletion_on: None
) -> None:
    """Archive purge uses data time with the setting on."""
    added_by_repair = _legacy_archive(root, data_age_days=150, archive_age_days=10)
    result = await DataLifecycleManager().purge_expired_data("captains_log_captures")
    assert not added_by_repair.exists()
    assert result.purged_count == 1


# --- AC-2 and AC-6: new folders have a rule that only counts until the setting ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data_type", "relative", "keep_relative"),
    [
        ("user_feedback", "user_feedback/2025-01-01.ndjson", "user_feedback/notes.txt"),
        ("graph_quality", "graph_quality/GQ-2025-01-01.jsonl", "graph_quality/other.txt"),
        ("freshness_review", "freshness_review/FR-2025-W01.jsonl", "freshness_review/x.txt"),
        ("context_quality", "context_quality/CQ-2025-01-01.jsonl", "context_quality/x.txt"),
        ("error_patterns", "error_patterns/EP-abc.json", "error_patterns/x.txt"),
        (
            "tool_result_digest",
            "tool_result_digest/TRD-2025-01-01.jsonl",
            "tool_result_digest/x.txt",
        ),
        (
            "within_session_compression",
            "within_session_compression/WSC-2025-01-01.jsonl",
            "within_session_compression/x.txt",
        ),
    ],
)
async def test_new_folder_rule_counts_then_deletes(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    data_type: str,
    relative: str,
    keep_relative: str,
) -> None:
    """New folder rule counts then deletes."""
    old = _make(root / relative, 800, "x" * 50)
    fresh = _make(root / relative.replace("2025", "2099").replace("abc", "new"), 0)
    other = _make(root / keep_relative, 800)
    manager = DataLifecycleManager()

    counted = await manager.purge_expired_data(data_type)
    assert counted.purged_count == 0
    assert counted.would_purge_count == 1
    assert counted.would_purge_bytes == 50
    assert old.exists()

    monkeypatch.setattr(lm, "_deletion_enabled", lambda: True)
    done = await manager.purge_expired_data(data_type)
    assert done.purged_count == 1
    assert done.freed_bytes == 50
    assert not old.exists()
    assert fresh.exists(), "a file inside the term stays"
    assert other.exists(), "a file that no pattern names stays"


# --- AC-6: the count of each folder, with no content -----------------------------------


def test_report_counts_each_folder_and_names_no_file(root: Path) -> None:
    """Report counts each folder and names no file."""
    from personal_agent.telemetry.retention_report import build_report, render_report

    _make(root / "graph_quality" / "GQ-SECRETNAME-1.jsonl", 800, "x" * 40)
    _make(root / "graph_quality" / "GQ-SECRETNAME-2.jsonl", 1, "x" * 10)
    _make(root / "logs" / "current.jsonl", 0, "y" * 5)
    _make(root / "surprise_folder" / "a.bin", 1, "z" * 7)
    report = build_report(root)
    by_name = {row.name: row for row in report.folders}
    assert by_name["graph_quality"].files == 2
    assert by_name["graph_quality"].bytes == 50
    # A new rule with the setting off: the file is counted and it waits.
    assert (by_name["graph_quality"].wait_files, by_name["graph_quality"].wait_bytes) == (1, 40)
    assert by_name["graph_quality"].delete_now_files == 0
    assert by_name["logs"].files == 1
    assert report.unlisted == {"surprise_folder": (1, 7)}
    text = render_report(report)
    assert "graph_quality" in text
    assert "SECRETNAME" not in text
    assert "current.jsonl" not in text
    assert "deletion is off" in text


def test_report_writes_nothing(root: Path) -> None:
    """Report writes nothing."""
    from personal_agent.telemetry.retention_report import build_report

    _make(root / "graph_quality" / "GQ-1.jsonl", 800)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    build_report(root)
    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert before == after


def test_report_separates_what_deletes_now_from_what_waits(root: Path) -> None:
    """A Captain's Log archive splits in two: the old rule deletes, the data age waits."""
    from personal_agent.telemetry.retention_report import build_report

    _legacy_archive(root, data_age_days=200, archive_age_days=95, name="a.json.gz")
    _legacy_archive(root, data_age_days=150, archive_age_days=10, name="b.json.gz")
    _legacy_archive(root, data_age_days=5, archive_age_days=5, name="c.json.gz")
    row = {r.name: r for r in build_report(root).folders}["captains_log"]
    assert row.delete_now_files == 1
    assert row.wait_files == 1
    assert row.wait_bytes > 0
