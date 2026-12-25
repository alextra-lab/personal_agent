"""Count of the files and bytes of each folder under the telemetry root (FRE-1994).

The report holds numbers and folder names only. It names no file and prints no content.
It writes nothing and it deletes nothing. Run it before the owner turns on
``telemetry_retention_delete_enabled``::

    python -m personal_agent.telemetry.retention_report [--root DIR] [--json]

The default root is the parent of ``AGENT_LOG_DIR`` (``/app/telemetry`` in the gateway).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from personal_agent.telemetry import lifecycle_manager as lm
from personal_agent.telemetry.lifecycle import GATED_DATA_TYPES, RETENTION_POLICIES
from personal_agent.telemetry.retention_table import FOLDER_RULES, FolderRule, covered_names


@dataclass(frozen=True)
class FolderStat:
    """Count of one folder (or root file) of the table.

    Attributes:
        name: Folder or root file name under the telemetry root.
        rule: Short text of the rule: a term in days, or the kind of the row.
        files: Number of files in the folder.
        bytes: Total size of those files.
        delete_now_files: Files past their term that the next purge deletes with the
            setting as it is now.
        delete_now_bytes: Total size of those files.
        wait_files: Files past their term that the purge only counts. They go when the
            setting is on.
        wait_bytes: Total size of those files.

    Archive files of the same data type are included in the four counts.
    """

    name: str
    rule: str
    files: int
    bytes: int
    delete_now_files: int
    delete_now_bytes: int
    wait_files: int
    wait_bytes: int


@dataclass(frozen=True)
class Report:
    """The whole report.

    Attributes:
        deletion_enabled: Value of ``telemetry_retention_delete_enabled``.
        folders: One entry for each name in the table.
        unlisted: Folders or files on disk with no row: ``name -> (files, bytes)``.
    """

    deletion_enabled: bool
    folders: tuple[FolderStat, ...]
    unlisted: dict[str, tuple[int, int]]


def _tree_size(path: Path) -> tuple[int, int]:
    """Return (file count, bytes) of a file or of a folder tree."""
    if path.is_file():
        return 1, path.stat().st_size
    files = 0
    size = 0
    if path.is_dir():
        for f in path.rglob("*"):
            try:
                if f.is_file():
                    files += 1
                    size += f.stat().st_size
            except OSError:
                continue
    return files, size


def _past_term(
    root: Path, rule: FolderRule, now: datetime, delete_on: bool
) -> tuple[int, int, int, int]:
    """Return (delete files, delete bytes, wait files, wait bytes) of a lifecycle row.

    The decision is the one that ``purge_expired_data`` takes, for the folder and the archive.
    """
    assert rule.policy_key is not None
    key = rule.policy_key
    cutoff = now - RETENTION_POLICIES[key].cold_duration
    gated = key in GATED_DATA_TYPES
    counts = {"delete": [0, 0], "wait": [0, 0]}
    for path, mtime in lm._iter_files(key, root / rule.name):
        decision = lm._purge_decision(
            expired=mtime < cutoff, works_today=True, gated=gated, delete_on=delete_on
        )
        if decision != "keep":
            counts[decision][0] += 1
            counts[decision][1] += lm._sizes([path])[0]
    archive_dir = root / "archive" / key
    if archive_dir.exists():
        for gz in archive_dir.rglob("*.gz"):
            try:
                archive_time = datetime.fromtimestamp(gz.stat().st_mtime, tz=timezone.utc)
                decision = lm._purge_decision(
                    expired=lm._archive_data_time(gz) < cutoff,
                    works_today=archive_time < cutoff,
                    gated=gated,
                    delete_on=delete_on,
                )
                if decision != "keep":
                    counts[decision][0] += 1
                    counts[decision][1] += gz.stat().st_size
            except OSError:
                continue
    return counts["delete"][0], counts["delete"][1], counts["wait"][0], counts["wait"][1]


def build_report(root: Path, now: datetime | None = None) -> Report:
    """Count each folder of the table under ``root``. Reads only sizes and times.

    Args:
        root: The telemetry root.
        now: The instant to count terms from (default: now).

    Returns:
        The report.
    """
    when = now or datetime.now(timezone.utc)
    deletion_enabled = lm._deletion_enabled()
    stats: list[FolderStat] = []
    for name in dict.fromkeys(rule.top for rule in FOLDER_RULES):
        rows = [r for r in FOLDER_RULES if r.top == name]
        files, size = _tree_size(root / name)
        totals = [0, 0, 0, 0]
        terms: list[str] = []
        for row in rows:
            if row.enforcement == "lifecycle" and row.policy_key:
                for index, value in enumerate(_past_term(root, row, when, deletion_enabled)):
                    totals[index] += value
                terms.append(f"{row.term_days}d")
            elif row.enforcement == "own_code":
                terms.append(f"{row.term_days}d by the writer")
            elif row.enforcement == "follows_source":
                terms.append("follows the source")
            else:
                terms.append("kept on purpose")
        stats.append(
            FolderStat(
                name=name,
                rule=", ".join(dict.fromkeys(terms)),
                files=files,
                bytes=size,
                delete_now_files=totals[0],
                delete_now_bytes=totals[1],
                wait_files=totals[2],
                wait_bytes=totals[3],
            )
        )
    unlisted: dict[str, tuple[int, int]] = {}
    known = covered_names()
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.name not in known:
                unlisted[entry.name] = _tree_size(entry)
    return Report(deletion_enabled=deletion_enabled, folders=tuple(stats), unlisted=unlisted)


def render_report(report: Report) -> str:
    """Return the report as text. It holds folder names and numbers only."""
    state = "ON" if report.deletion_enabled else "OFF"
    lines = [
        f"telemetry_retention_delete_enabled: {state}",
        (
            "deletion is on: the new rules move and delete files."
            if report.deletion_enabled
            else "deletion is off: the new rules only count. The 'waits' columns hold what they "
            "would delete after the setting is on."
        ),
        "",
        f"{'folder':<30} {'rule':<40} {'files':>8} {'bytes':>14} "
        f"{'deletes':>8} {'del bytes':>12} {'waits':>8} {'wait bytes':>12}",
    ]
    for f in report.folders:
        lines.append(
            f"{f.name:<30} {f.rule[:40]:<40} {f.files:>8} {f.bytes:>14} "
            f"{f.delete_now_files:>8} {f.delete_now_bytes:>12} {f.wait_files:>8} {f.wait_bytes:>12}"
        )
    if report.unlisted:
        lines += ["", "No row in the table (add a row, or ask why the folder exists):"]
        for name, (files, size) in report.unlisted.items():
            lines.append(f"{name:<30} {'':<40} {files:>8} {size:>14}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Write the report to standard output.

    Args:
        argv: Command line arguments (default: ``sys.argv``).

    Returns:
        Exit code 0.
    """
    parser = argparse.ArgumentParser(description="Count files and bytes of each telemetry folder.")
    parser.add_argument("--root", type=Path, default=None, help="telemetry root")
    parser.add_argument("--json", action="store_true", help="write JSON")
    args = parser.parse_args(argv)
    root: Path = args.root if args.root is not None else lm._telemetry_root()
    report = build_report(root)
    text = json.dumps(asdict(report), indent=2) if args.json else render_report(report)
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
