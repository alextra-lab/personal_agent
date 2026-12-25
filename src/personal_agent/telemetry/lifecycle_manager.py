"""Data lifecycle manager: retention, archival, purge, and disk monitoring (Phase 2.3)."""

import asyncio
import fnmatch
import gzip
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from personal_agent.config.settings import get_settings
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.events import (
    LIFECYCLE_ARCHIVE,
    LIFECYCLE_DISK_ALERT,
    LIFECYCLE_DISK_CHECK,
    LIFECYCLE_PURGE,
    LIFECYCLE_REPORT,
)
from personal_agent.telemetry.lifecycle import (
    GATED_DATA_TYPES,
    PURGE_DATA_TYPES,
    RETENTION_POLICIES,
)
from personal_agent.telemetry.retention_table import rule_for_policy

log = get_logger(__name__)


@dataclass
class DiskUsageReport:
    """Result of disk usage check."""

    path: str
    total_bytes: int
    used_bytes: int
    used_percent: float
    alert: bool


@dataclass
class ArchiveResult:
    """Result of archiving old data."""

    data_type: str
    archived_count: int
    archived_bytes: int
    errors: list[str] = field(default_factory=list)
    would_archive_count: int = 0  # counted and not moved: the delete setting is off
    would_archive_bytes: int = 0


@dataclass
class PurgeResult:
    """Result of purging expired data."""

    data_type: str
    purged_count: int
    freed_bytes: int
    errors: list[str] = field(default_factory=list)
    would_purge_count: int = 0  # counted and not deleted: the delete setting is off
    would_purge_bytes: int = 0


@dataclass
class LifecycleReport:
    """Data lifecycle status report (read-only; does not perform archive/purge)."""

    disk_reports: list[DiskUsageReport]
    would_archive: dict[str, int]  # Count of files that would be archived per data_type
    would_purge: dict[str, int]  # Count of files that would be purged per data_type
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _telemetry_root() -> Path:
    """Return resolved telemetry root (parent of log_dir)."""
    return get_settings().log_dir.parent


def _file_logs_dir() -> Path:
    return get_settings().log_dir


def _captains_log_dir() -> Path:
    return _telemetry_root() / "captains_log"


def _captures_dir() -> Path:
    return _captains_log_dir() / "captures"


def _archive_base() -> Path:
    return _telemetry_root() / "archive"


def _deletion_enabled() -> bool:
    """Return True when a new or repaired rule may move or delete files (FRE-1994)."""
    return bool(get_settings().telemetry_retention_delete_enabled)


def _paths_for_data_type(data_type: str) -> Path | None:
    """Return the directory path for a data type, or None if not file-based."""
    if data_type == "file_logs":
        return _file_logs_dir()
    if data_type == "captains_log_captures":
        return _captures_dir()
    if data_type == "captains_log_reflections":
        return _captains_log_dir()
    if data_type in PURGE_DATA_TYPES:
        return _telemetry_root() / rule_for_policy(data_type).name
    return None


def _iter_matching(
    path: Path, patterns: tuple[str, ...], live_files: tuple[str, ...]
) -> list[tuple[Path, datetime]]:
    """Return (file_path, mtime) for files under path whose name matches a pattern.

    A name in ``live_files`` never matches, whatever its mtime.
    """
    out: list[tuple[Path, datetime]] = []
    if not path.exists():
        return out
    for f in path.rglob("*"):
        if not f.is_file() or f.name in live_files:
            continue
        if any(fnmatch.fnmatchcase(f.name, pat) for pat in patterns):
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            out.append((f, mtime))
    return out


def _iter_file_logs(path: Path) -> list[tuple[Path, datetime]]:
    """Yield (file_path, mtime_datetime) for log files under path.

    Rotated files (``current.jsonl.1`` to ``.5``) count. The live file never does.
    """
    rule = rule_for_policy("file_logs")
    return _iter_matching(path, rule.patterns, rule.live_files)


def _iter_captures(path: Path) -> list[tuple[Path, datetime]]:
    """Yield (file_path, mtime) for capture JSON files (including in date subdirs)."""
    out: list[tuple[Path, datetime]] = []
    if not path.exists():
        return out
    for f in path.rglob("*.json"):
        if f.is_file():
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            out.append((f, mtime))
    return out


def _iter_reflections(path: Path) -> list[tuple[Path, datetime]]:
    """Yield (file_path, mtime) for CL-*.json in captains_log root (not in captures/)."""
    out: list[tuple[Path, datetime]] = []
    if not path.exists():
        return out
    for f in path.glob("CL-*.json"):
        if f.is_file():
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            out.append((f, mtime))
    return out


def _iter_files(data_type: str, path: Path) -> list[tuple[Path, datetime]]:
    """Return list of (path, mtime) for files to consider for lifecycle."""
    if data_type == "file_logs":
        return _iter_file_logs(path)
    if data_type == "captains_log_captures":
        return _iter_captures(path)
    if data_type == "captains_log_reflections":
        return _iter_reflections(path)
    if data_type in PURGE_DATA_TYPES:
        rule = rule_for_policy(data_type)
        return _iter_matching(path, rule.patterns, rule.live_files)
    return []


def _purge_decision(
    *, expired: bool, works_today: bool, gated: bool, delete_on: bool
) -> Literal["keep", "delete", "wait"]:
    """Decide what the purge does with one file (FRE-1994).

    Args:
        expired: The file is past its term by the age of its data.
        works_today: The rule of the old code would delete it too.
        gated: The data type is new or repaired (``GATED_DATA_TYPES``).
        delete_on: ``telemetry_retention_delete_enabled`` is on.

    Returns:
        ``keep`` (inside the term), ``delete``, or ``wait`` (counted, deleted only when
        the setting is on).
    """
    if not expired:
        return "keep"
    if delete_on or (works_today and not gated):
        return "delete"
    return "wait"


def _sizes(paths: list[Path]) -> list[int]:
    """Return the size of each file. A file that is gone counts as 0."""
    out: list[int] = []
    for p in paths:
        try:
            out.append(p.stat().st_size)
        except OSError:
            out.append(0)
    return out


def _compress_and_move(src: Path, dest: Path) -> int:
    """Compress src with gzip into dest, then remove src. Returns bytes of src.

    The gzip header holds the mtime of ``src``: it is the age of the data. The mtime of
    ``dest`` stays the time of the archive run.
    """
    stat = src.stat()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as f_in, open(dest, "wb") as raw_out:
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=raw_out, mtime=int(stat.st_mtime)
        ) as f_out:
            shutil.copyfileobj(f_in, f_out)
    src.unlink()
    return stat.st_size


def _unique_archive_path(dest: Path, mtime: datetime) -> Path:
    """Return ``dest``, or a name with the source time when ``dest`` exists.

    Rotated logs reuse the names ``current.jsonl.1`` to ``.5``. Two archives of the same
    name in one month must not overwrite each other.
    """
    if not dest.exists():
        return dest
    stamp = int(mtime.timestamp())
    candidate = dest.with_name(f"{dest.name.removesuffix('.gz')}.{stamp}.gz")
    counter = 1
    while candidate.exists():
        candidate = dest.with_name(f"{dest.name.removesuffix('.gz')}.{stamp}-{counter}.gz")
        counter += 1
    return candidate


def _gzip_header_time(path: Path) -> datetime | None:
    """Return the mtime in the gzip header, or None when it is missing or not valid."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(10)
    except OSError:
        return None
    if len(header) < 10 or header[:2] != b"\x1f\x8b":
        return None
    stamp = int.from_bytes(header[4:8], "little")
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp, tz=timezone.utc)


def _month_end(path: Path) -> datetime | None:
    """Return the end of the ``YYYY-MM`` folder that holds an archive file, or None."""
    try:
        start = datetime.strptime(path.parent.name, "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return start.replace(year=year, month=month)


def _archive_data_time(path: Path) -> datetime:
    """Return the age basis of an archive file: the time of its data (FRE-1994).

    A new archive holds the mtime of its source in the gzip header. An older archive holds
    the time of the archive run, so the end of its ``YYYY-MM`` month is used: the month is
    the month of the data. The result is never later than the mtime of the file. The error
    is in the direction of keeping data.
    """
    file_time = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    candidates = [file_time]
    header = _gzip_header_time(path)
    if header is not None:
        candidates.append(header)
    month_end = _month_end(path)
    if month_end is not None and (header is None or header >= month_end):
        candidates.append(month_end)
    return min(candidates)


class DataLifecycleManager:
    """Manages data retention, archival, and cleanup with telemetry for all operations."""

    async def check_disk_usage(self) -> list[DiskUsageReport]:
        """Check disk usage for telemetry and key data paths.

        Returns:
            List of disk usage reports. Emits LIFECYCLE_DISK_CHECK and LIFECYCLE_DISK_ALERT.
        """
        settings = get_settings()
        reports: list[DiskUsageReport] = []
        telemetry_path = _telemetry_root()

        def _stat(path: Path) -> tuple[int, int]:
            total = 0
            used = 0
            if not path.exists():
                return 0, 0
            try:
                stat = shutil.disk_usage(path)
                total = stat.total
                used = stat.used
            except OSError:
                pass
            return total, used

        total, used = await asyncio.to_thread(_stat, telemetry_path)
        used_pct = (used / total * 100.0) if total else 0.0
        alert = used_pct >= settings.disk_usage_alert_percent
        report = DiskUsageReport(
            path=str(telemetry_path),
            total_bytes=total,
            used_bytes=used,
            used_percent=used_pct,
            alert=alert,
        )
        reports.append(report)

        log.info(
            LIFECYCLE_DISK_CHECK,
            path=str(telemetry_path),
            used_percent=round(used_pct, 2),
            total_bytes=total,
            used_bytes=used,
            alert=alert,
        )
        if alert:
            log.warning(
                LIFECYCLE_DISK_ALERT,
                path=str(telemetry_path),
                used_percent=round(used_pct, 2),
                threshold=settings.disk_usage_alert_percent,
            )
        return reports

    async def archive_old_data(self, data_type: str) -> ArchiveResult:
        """Archive data older than hot_duration (compress and move to archive).

        A data type in ``GATED_DATA_TYPES`` only counts the files (``would_archive_*``)
        until ``telemetry_retention_delete_enabled`` is on (FRE-1994).

        Args:
            data_type: A key of ``RETENTION_POLICIES`` with a file-based folder.

        Returns:
            ArchiveResult with counts and any errors. Emits LIFECYCLE_ARCHIVE.
        """
        policy = RETENTION_POLICIES.get(data_type)
        if not policy or not policy.archive_enabled:
            log.info(
                LIFECYCLE_ARCHIVE, data_type=data_type, skipped=True, reason="archive_disabled"
            )
            return ArchiveResult(data_type=data_type, archived_count=0, archived_bytes=0)

        path = _paths_for_data_type(data_type)
        if not path:
            return ArchiveResult(data_type=data_type, archived_count=0, archived_bytes=0)

        now = datetime.now(timezone.utc)
        cutoff = now - policy.hot_duration
        files = _iter_files(data_type, path)
        to_archive = [(p, m) for p, m in files if m < cutoff]
        archive_dir = _archive_base() / data_type

        if data_type in GATED_DATA_TYPES and not _deletion_enabled():
            would_bytes = sum(await asyncio.to_thread(_sizes, [p for p, _ in to_archive]))
            log.info(
                LIFECYCLE_ARCHIVE,
                data_type=data_type,
                dry_run=True,
                would_archive_count=len(to_archive),
                would_archive_bytes=would_bytes,
            )
            return ArchiveResult(
                data_type=data_type,
                archived_count=0,
                archived_bytes=0,
                would_archive_count=len(to_archive),
                would_archive_bytes=would_bytes,
            )

        archived_count = 0
        archived_bytes = 0
        errors: list[str] = []

        for file_path, mtime in to_archive:
            try:
                # Preserve relative structure under archive/data_type/YYYY-MM/
                date_prefix = mtime.strftime("%Y-%m")
                rel = file_path.relative_to(path)
                archive_path = archive_dir / date_prefix / f"{rel}.gz"
                if data_type == "file_logs":
                    archive_path = _unique_archive_path(archive_path, mtime)
                size = await asyncio.to_thread(_compress_and_move, file_path, archive_path)
                archived_count += 1
                archived_bytes += size
            except Exception as e:
                errors.append(f"{file_path}: {e}")

        log.info(
            LIFECYCLE_ARCHIVE,
            data_type=data_type,
            archived_count=archived_count,
            archived_bytes=archived_bytes,
            errors_count=len(errors),
        )
        return ArchiveResult(
            data_type=data_type,
            archived_count=archived_count,
            archived_bytes=archived_bytes,
            errors=errors,
        )

    async def purge_expired_data(self, data_type: str) -> PurgeResult:
        """Delete data older than cold_duration (files or archive).

        A data type in ``GATED_DATA_TYPES`` only counts the files (``would_purge_*``)
        until ``telemetry_retention_delete_enabled`` is on (FRE-1994). For the other
        types, an archive file goes by the time of the archive run as before. The files
        that only the age of the data adds are counted, and deleted when the setting is on.

        Args:
            data_type: A key of ``RETENTION_POLICIES`` with a file-based folder.

        Returns:
            PurgeResult. Emits LIFECYCLE_PURGE.
        """
        policy = RETENTION_POLICIES.get(data_type)
        if not policy or policy.cold_duration.total_seconds() <= 0:
            return PurgeResult(data_type=data_type, purged_count=0, freed_bytes=0)

        path = _paths_for_data_type(data_type)
        if not path:
            return PurgeResult(data_type=data_type, purged_count=0, freed_bytes=0)

        now = datetime.now(timezone.utc)
        cutoff = now - policy.cold_duration
        files = _iter_files(data_type, path)
        to_purge = [(p, m) for p, m in files if m < cutoff]
        gated = data_type in GATED_DATA_TYPES
        delete_on = _deletion_enabled()
        purged_count = 0
        freed_bytes = 0
        would_count = 0
        would_bytes = 0
        errors: list[str] = []

        def _unlink(p: Path) -> int:
            try:
                size = p.stat().st_size
                p.unlink()
                return size
            except OSError as e:
                raise RuntimeError(str(e)) from e

        def _size(p: Path) -> int:
            try:
                return p.stat().st_size
            except OSError:
                return 0

        for file_path, _ in to_purge:
            try:
                decision = _purge_decision(
                    expired=True, works_today=True, gated=gated, delete_on=delete_on
                )
                if decision == "wait":
                    would_count += 1
                    would_bytes += await asyncio.to_thread(_size, file_path)
                    continue
                size = await asyncio.to_thread(_unlink, file_path)
                purged_count += 1
                freed_bytes += size
            except Exception as e:
                errors.append(f"{file_path}: {e}")

        # Purge old archives for this data type. The age is the age of the data. The
        # rule of the old code (the time of the archive run) keeps working for a type
        # that is not gated: the data age adds files, and these only count until the
        # setting is on.
        archive_dir = _archive_base() / data_type
        if archive_dir.exists():
            for archive_file in archive_dir.rglob("*.gz"):
                try:
                    data_time = await asyncio.to_thread(_archive_data_time, archive_file)
                    archive_time = datetime.fromtimestamp(
                        archive_file.stat().st_mtime, tz=timezone.utc
                    )
                    decision = _purge_decision(
                        expired=data_time < cutoff,
                        works_today=archive_time < cutoff,
                        gated=gated,
                        delete_on=delete_on,
                    )
                    if decision == "keep":
                        continue
                    if decision == "delete":
                        size = await asyncio.to_thread(_unlink, archive_file)
                        purged_count += 1
                        freed_bytes += size
                    else:
                        would_count += 1
                        would_bytes += await asyncio.to_thread(_size, archive_file)
                except Exception as e:
                    errors.append(f"{archive_file}: {e}")

        log.info(
            LIFECYCLE_PURGE,
            data_type=data_type,
            purged_count=purged_count,
            freed_bytes=freed_bytes,
            errors_count=len(errors),
            dry_run=bool(would_count) or (gated and not delete_on),
            would_purge_count=would_count,
            would_purge_bytes=would_bytes,
        )
        return PurgeResult(
            data_type=data_type,
            purged_count=purged_count,
            freed_bytes=freed_bytes,
            errors=errors,
            would_purge_count=would_count,
            would_purge_bytes=would_bytes,
        )

    def _count_would_archive(self, data_type: str) -> int:
        """Return number of files that would be archived for data_type."""
        policy = RETENTION_POLICIES.get(data_type)
        if not policy or not policy.archive_enabled:
            return 0
        path = _paths_for_data_type(data_type)
        if not path:
            return 0
        now = datetime.now(timezone.utc)
        cutoff = now - policy.hot_duration
        files = _iter_files(data_type, path)
        return sum(1 for _, m in files if m < cutoff)

    def _count_would_purge(self, data_type: str) -> int:
        """Return number of files that would be purged for data_type."""
        policy = RETENTION_POLICIES.get(data_type)
        if not policy or policy.cold_duration.total_seconds() <= 0:
            return 0
        path = _paths_for_data_type(data_type)
        if not path:
            return 0
        now = datetime.now(timezone.utc)
        cutoff = now - policy.cold_duration
        files = _iter_files(data_type, path)
        return sum(1 for _, m in files if m < cutoff)

    async def generate_report(self) -> LifecycleReport:
        """Generate a data lifecycle status report (read-only: disk + would-archive/purge counts).

        Returns:
            LifecycleReport. Emits LIFECYCLE_REPORT.
        """
        disk_reports = await self.check_disk_usage()
        would_archive: dict[str, int] = {}
        would_purge: dict[str, int] = {}
        for data_type in PURGE_DATA_TYPES:
            would_archive[data_type] = self._count_would_archive(data_type)
            would_purge[data_type] = self._count_would_purge(data_type)

        report = LifecycleReport(
            disk_reports=disk_reports,
            would_archive=would_archive,
            would_purge=would_purge,
        )
        log.info(
            LIFECYCLE_REPORT,
            generated_at=report.generated_at.isoformat(),
            disk_alerts=sum(1 for r in disk_reports if r.alert),
            would_archive_total=sum(would_archive.values()),
            would_purge_total=sum(would_purge.values()),
        )
        return report
