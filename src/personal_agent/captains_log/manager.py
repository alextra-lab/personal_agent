"""Captain's Log Manager for creating and managing agent reflection entries.

Extended by ADR-0030: fingerprint-based deduplication on write.
"""

import asyncio
import json as _json
import pathlib
import re
import subprocess
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from personal_agent.captains_log.archive import find_archived, restore_archived
from personal_agent.captains_log.es_indexer import schedule_es_index
from personal_agent.captains_log.models import (
    CaptainLogEntry,
    CaptainLogEntryType,
    TelemetryRef,
)
from personal_agent.captains_log.suppression import is_fingerprint_suppressed
from personal_agent.config import get_settings as _get_settings
from personal_agent.telemetry import CAPTAINS_LOG_ENTRY_CREATED, get_logger

log = get_logger(__name__)

# Captain's Log reflection index prefix (settings-driven for test/prod isolation — FRE-375)
_cl_settings = _get_settings()
REFLECTIONS_INDEX_PREFIX = f"{_cl_settings.captains_log_index_prefix}-reflections"

if TYPE_CHECKING:
    from personal_agent.telemetry.es_handler import ElasticsearchHandler


def _normalize_reflection_doc_for_es(doc: dict[str, object]) -> dict[str, object]:
    """Normalize reflection document field types for stable ES mappings.

    Elasticsearch cannot accept mixed numeric mappings for the same field in one
    index (e.g., `float` then `long`). We normalize `metrics_structured.value`
    integers to floats before indexing.
    """
    metrics = doc.get("metrics_structured")
    if not isinstance(metrics, list):
        return doc

    for metric in metrics:
        if not isinstance(metric, dict):
            continue
        value = metric.get("value")
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            metric["value"] = float(value)
    return doc


def _get_captains_log_dir() -> pathlib.Path:
    """Get the Captain's Log directory path.

    Returns:
        Path to telemetry/captains_log directory.
    """
    # Get project root and navigate to telemetry/captains_log
    project_root = pathlib.Path(__file__).parent.parent.parent.parent
    log_dir = project_root / "telemetry" / "captains_log"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def _has_fingerprint(data: Mapping[str, object], fingerprint: str) -> bool:
    """Return whether a stored entry's proposal carries ``fingerprint``."""
    pc = data.get("proposed_change")
    return isinstance(pc, dict) and pc.get("fingerprint") == fingerprint


def _generate_entry_id(date: datetime | None = None, trace_id: str | None = None) -> str:
    """Generate a unique entry ID with timestamp and optional trace tracking.

    Format: CL-YYYYMMDD-HHMMSS-<trace_prefix>-NNN
    - YYYYMMDD-HHMMSS: ISO timestamp for chronological sorting
    - trace_prefix: First 8 chars of trace_id for scenario grouping (optional)
    - NNN: Sequence number within same second

    Args:
        date: Optional datetime to use (defaults to now UTC).
        trace_id: Optional trace_id for scenario tracking (enables test comparison).

    Returns:
        Entry ID string.

    Examples:
        CL-20260117-170613-a9e965fb-001  (with trace_id for scenario grouping)
        CL-20260117-170613-001            (without trace_id)
    """
    if date is None:
        date = datetime.now(timezone.utc)

    # Format: YYYYMMDD-HHMMSS for sortable timestamp
    timestamp_str = date.strftime("%Y%m%d-%H%M%S")
    log_dir = _get_captains_log_dir()

    # Add trace prefix if provided (for scenario grouping/comparison)
    # Defensive: trace_id can be a coroutine if reflection runs in wrong context (e.g. to_thread).
    if trace_id is not None and not isinstance(trace_id, str):
        trace_id = None
    if trace_id and hasattr(trace_id, "__await__"):  # coroutine
        trace_id = None
    trace_prefix = f"{trace_id[:8]}-" if trace_id else ""

    # Find existing entries for this timestamp+trace combo
    pattern = re.compile(rf"CL-{timestamp_str}-{re.escape(trace_prefix)}(\d{{3}})")
    existing_numbers: list[int] = []

    if log_dir.exists():
        # Fixed: Look for .json files, not .yaml (bug causing all to be 001)
        for file in log_dir.glob(f"CL-{timestamp_str}-{trace_prefix}*.json"):
            match = pattern.match(file.stem)
            if match:
                existing_numbers.append(int(match.group(1)))

    # Get next sequence number
    if existing_numbers:
        next_num = max(existing_numbers) + 1
    else:
        next_num = 1

    return f"CL-{timestamp_str}-{trace_prefix}{next_num:03d}"


def _parse_first_seen(raw: object) -> datetime | None:
    """Parse a stored ``first_seen`` value into an aware datetime (FRE-1354).

    Stored entries hold an ISO string; comparing that to a live ``datetime`` via
    ``str()`` would compare ``"2026-07-07 00:00:00+00:00"`` against
    ``"2026-07-07T00:00:00+00:00"`` and order them by the separator character.

    Args:
        raw: The stored value, normally an ISO 8601 string.

    Returns:
        An aware datetime, or ``None`` when absent or unparseable.
    """
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _trace_id_from_entry(entry: CaptainLogEntry) -> str | None:
    """Extract the originating trace_id from a Captain's Log entry, if any.

    Args:
        entry: The Captain's Log entry to inspect.

    Returns:
        The first telemetry-ref trace_id when present and a string; ``None``
        otherwise (including when the field carries an unawaited coroutine
        from the dspy-in-to_thread reflection that FRE-1938 removed).
    """
    if not entry.telemetry_refs:
        return None
    raw = entry.telemetry_refs[0].trace_id
    if isinstance(raw, str) and not getattr(raw, "__await__", None):
        return raw
    return None


def _sanitize_filename(title: str) -> str:
    """Sanitize title for use in filename.

    Args:
        title: Entry title.

    Returns:
        Sanitized filename-safe string.
    """
    # Defensive: title can be non-string (e.g. coroutine); dspy in to_thread did this until FRE-1938.
    if not isinstance(title, str) or hasattr(title, "__await__"):
        title = "task"
    # Convert to lowercase, replace spaces and special chars with hyphens
    sanitized = re.sub(r"[^\w\s-]", "", title.lower())
    sanitized = re.sub(r"[-\s]+", "-", sanitized)
    # Limit length
    return sanitized[:50]


class CaptainLogManager:
    """Manager for Captain's Log entries.

    Handles creation, writing, and git committing of agent reflection entries.
    """

    _default_es_handler: "ElasticsearchHandler | None" = None

    @classmethod
    def set_default_es_handler(cls, es_handler: "ElasticsearchHandler | None") -> None:
        """Set default ES handler used by manager instances.

        Args:
            es_handler: Elasticsearch handler or None.
        """
        cls._default_es_handler = es_handler

    def __init__(
        self,
        log_dir: pathlib.Path | None = None,
        es_handler: "ElasticsearchHandler | None" = None,
    ):
        """Initialize Captain's Log Manager.

        Args:
            log_dir: Optional custom log directory (defaults to ../../docs/architecture_decisions/captains_log).
            es_handler: Optional Elasticsearch handler for reflection indexing.
        """
        self.log_dir = log_dir or _get_captains_log_dir()
        self.es_handler = es_handler or self.__class__._default_es_handler
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def _schedule_entry_created_event(
        self,
        entry: CaptainLogEntry,
        seen_count: int,
        is_merge: bool,
    ) -> None:
        """Schedule a fire-and-forget bus publish of CaptainLogEntryCreatedEvent.

        Follows the same async-from-sync pattern as ``schedule_es_index`` —
        uses ``asyncio.create_task`` when a loop is running; silently skips
        in CLI / test contexts with no loop.  Durable write must have already
        succeeded before this is called (ADR-0054 D4 ordering rule).

        Bus failure is logged and swallowed per ADR-0054 D6.

        Args:
            entry: The entry that was just durably written.
            seen_count: Current dedup count (1 for first write; ≥ 2 for merge).
            is_merge: True when this write was a dedup merge.
        """
        pc = entry.proposed_change
        fingerprint = pc.fingerprint if pc else None
        category = pc.category.value if pc and pc.category else None
        scope = pc.scope.value if pc and pc.scope else None

        trace_id: str | None = None
        if entry.telemetry_refs:
            raw = entry.telemetry_refs[0].trace_id
            if isinstance(raw, str):
                trace_id = raw

        entry_id = entry.entry_id or ""

        async def _publish() -> None:
            try:
                from personal_agent.events.bus import get_event_bus
                from personal_agent.events.models import (
                    STREAM_CAPTAIN_LOG_ENTRY_CREATED,
                    CaptainLogEntryCreatedEvent,
                )

                event = CaptainLogEntryCreatedEvent(
                    entry_id=entry_id,
                    entry_type=entry.type.value,
                    title=entry.title,
                    fingerprint=fingerprint,
                    seen_count=seen_count,
                    is_merge=is_merge,
                    category=category,
                    scope=scope,
                    trace_id=trace_id,
                )
                bus = get_event_bus()
                await bus.publish(STREAM_CAPTAIN_LOG_ENTRY_CREATED, event)
            except Exception as exc:
                log.warning(
                    "captain_log_entry_event_publish_failed",
                    entry_id=entry_id,
                    error=str(exc),
                    trace_id=trace_id,
                )

        try:
            asyncio.get_running_loop()
            asyncio.create_task(_publish())
        except RuntimeError:
            pass  # No running loop (CLI / tests without asyncio) — skip bus publish

    def save_entry(
        self,
        entry: CaptainLogEntry,
        es_handler: "ElasticsearchHandler | None" = None,
    ) -> pathlib.Path | None:
        """Save a Captain's Log entry to a JSON file.

        ADR-0030 dedup: if the entry has a proposed_change with a fingerprint,
        check for an existing entry (any status) that shares the same
        fingerprint. When found, merge (increment seen_count) instead of
        writing a new file.

        ADR-0040: if the fingerprint is under Linear rejection suppression,
        skip the write and return None.

        Args:
            entry: The entry to write.
            es_handler: Optional Elasticsearch handler override.

        Returns:
            Path to the written (or updated) file, or None if suppressed.

        Raises:
            OSError: If file cannot be written.
        """
        # --- ADR-0040: rejection suppression ---
        fingerprint = (
            entry.proposed_change.fingerprint
            if entry.proposed_change and entry.proposed_change.fingerprint
            else None
        )
        if fingerprint and is_fingerprint_suppressed(
            fingerprint, trace_id=_trace_id_from_entry(entry)
        ):
            log.info(
                "captains_log_proposal_suppressed",
                fingerprint=fingerprint,
                reason="rejected_via_feedback",
                trace_id=_trace_id_from_entry(entry),
            )
            return None

        # --- ADR-0030 / ADR-0040: fingerprint-based dedup ---
        if fingerprint:
            existing_path = self._find_entry_by_fingerprint(
                fingerprint, eval_mode=entry.eval_mode, trace_id=_trace_id_from_entry(entry)
            )
            if existing_path is not None:
                return self._merge_into_existing(existing_path, entry, es_handler)

        # --- Normal write path ---
        if not entry.entry_id:
            trace_id = None
            if entry.telemetry_refs and len(entry.telemetry_refs) > 0:
                raw = entry.telemetry_refs[0].trace_id
                # Defensive: avoid passing coroutine to _generate_entry_id (re.escape fails).
                if isinstance(raw, str) and not getattr(raw, "__await__", None):
                    trace_id = raw
            entry.entry_id = _generate_entry_id(entry.timestamp, trace_id=trace_id)

        title_slug = _sanitize_filename(entry.title)
        filename = f"{entry.entry_id}-{title_slug}.json"
        file_path = self.log_dir / filename

        json_content = entry.model_dump_json_pretty()
        file_path.write_text(json_content, encoding="utf-8")

        log.info(
            CAPTAINS_LOG_ENTRY_CREATED,
            entry_id=entry.entry_id,
            entry_type=entry.type.value,
            title=entry.title,
            file_path=str(file_path),
            trace_id=_trace_id_from_entry(entry),
        )

        if entry.type in {CaptainLogEntryType.REFLECTION, CaptainLogEntryType.CONFIG_PROPOSAL}:
            month_str = entry.timestamp.strftime("%Y-%m")
            index_name = f"{REFLECTIONS_INDEX_PREFIX}-{month_str}"
            doc = _normalize_reflection_doc_for_es(entry.model_dump(mode="json"))
            handler = es_handler or self.es_handler
            schedule_es_index(index_name, doc, es_handler=handler, doc_id=entry.entry_id)

        self._schedule_entry_created_event(entry, seen_count=1, is_merge=False)
        return file_path

    # ------------------------------------------------------------------
    # ADR-0030 dedup helpers
    # ------------------------------------------------------------------

    def _find_entry_by_fingerprint(
        self, fingerprint: str, *, eval_mode: bool = False, trace_id: str | None = None
    ) -> pathlib.Path | None:
        """Scan on-disk entries for a proposal with matching fingerprint (any status).

        ADR-0040: matches any status so promoted (APPROVED) entries still absorb
        duplicate reflections without creating a new promotable CL file.

        FRE-1608: only an entry of the same provenance matches. An eval sighting that
        merged into a production file raised its ``seen_count`` toward promotion, and a
        production sighting that merged into an eval file vanished, because promotion
        skips every ``eval_mode`` file.

        FRE-1609: on a live miss, the archive is searched too. The lifecycle job moves
        an entry older than 14 days to the archive, and a re-sighting of it created a
        fresh promotable entry. A matching archived entry is restored to the live
        directory, so the caller merges into it.

        Args:
            fingerprint: The fingerprint to match.
            eval_mode: Provenance of the incoming entry. Only files of the same
                provenance match.
            trace_id: Trace of the incoming entry, for the restore log.

        Returns:
            Path to the matching live file, or None.
        """
        for json_file in sorted(self.log_dir.glob("CL-*.json"), reverse=True):
            try:
                data = _json.loads(json_file.read_text(encoding="utf-8"))
            except Exception:
                continue

            if bool(data.get("eval_mode")) != eval_mode:
                continue

            if _has_fingerprint(data, fingerprint):
                return json_file

        archived = find_archived(
            self.log_dir,
            lambda data: (
                bool(data.get("eval_mode")) == eval_mode and _has_fingerprint(data, fingerprint)
            ),
            trace_id=trace_id,
        )
        if archived is not None:
            try:
                return restore_archived(archived, self.log_dir, trace_id=trace_id)
            except (OSError, EOFError) as exc:
                # Fail open: a failed restore must not drop the sighting. The new entry
                # it creates is the pre-FRE-1609 behaviour, and Guard 3 still links it.
                log.warning(
                    "captains_log_archive_restore_failed",
                    archive_file=str(archived),
                    fingerprint=fingerprint,
                    error=str(exc),
                    trace_id=trace_id,
                )
        return None

    def _merge_into_existing(
        self,
        existing_path: pathlib.Path,
        new_entry: CaptainLogEntry,
        es_handler: "ElasticsearchHandler | None" = None,
    ) -> pathlib.Path:
        """Increment seen_count on an existing entry instead of creating a duplicate.

        Also appends the new entry's entry_id (if set) to related_entry_ids and
        refreshes supporting_metrics if the new entry carries different ones.

        ADR-0105 D1: if the stored (existing) entry predates the ``source``
        discriminator and has none, but the incoming duplicate carries one,
        backfill it onto the stored entry — otherwise a merged legacy entry
        could stay source-less indefinitely even after every producer sets
        the field. An existing source is never overwritten.

        Args:
            existing_path: Path to the existing JSON file.
            new_entry: The incoming (duplicate) entry.
            es_handler: Optional Elasticsearch handler override.

        Returns:
            Path to the updated file.
        """
        data = _json.loads(existing_path.read_text(encoding="utf-8"))
        pc = data.get("proposed_change", {})

        # FRE-1354: a plain local increment silently discards sysgraph's authoritative
        # corroboration. A proposal seen 167 times whose local file sat at 1 became 2,
        # not 168, and still failed promotion's min_seen_count bar — so stamping the
        # canonical count upstream was worthless until this merge honoured it. Take
        # whichever is larger: the incoming count when it is authoritative, otherwise
        # the usual local +1.
        incoming_pc = new_entry.proposed_change
        incoming_seen = incoming_pc.seen_count if incoming_pc else 1
        pc["seen_count"] = max(pc.get("seen_count", 1) + 1, incoming_seen)

        # The group's original first_seen, not this sighting's — otherwise the age
        # criterion resets on every observation and a long-standing idea never ages.
        incoming_first_seen = incoming_pc.first_seen if incoming_pc else None
        if incoming_first_seen is not None:
            stored = _parse_first_seen(pc.get("first_seen"))
            if stored is None or incoming_first_seen < stored:
                pc["first_seen"] = incoming_first_seen.isoformat()

        if not pc.get("source") and new_entry.proposed_change and new_entry.proposed_change.source:
            pc["source"] = new_entry.proposed_change.source.value

        new_id = new_entry.entry_id or ""
        related = pc.get("related_entry_ids", [])
        if new_id and new_id not in related:
            related.append(new_id)
        pc["related_entry_ids"] = related

        data["proposed_change"] = pc

        # FRE-1340: a duplicate reflection's missing-skill signal must not vanish
        # into this merge — union it onto the stored entry rather than dropping it
        # (the merge otherwise only touches proposed_change fields).
        if new_entry.missing_skill_names:
            existing_names = data.get("missing_skill_names") or []
            for name in new_entry.missing_skill_names:
                if name not in existing_names:
                    existing_names.append(name)
            data["missing_skill_names"] = existing_names

        existing_path.write_text(_json.dumps(data, indent=2, default=str), encoding="utf-8")

        log.info(
            "captains_log_proposal_merged",
            existing_entry_id=data.get("entry_id"),
            fingerprint=pc.get("fingerprint"),
            seen_count=pc["seen_count"],
            trace_id=_trace_id_from_entry(new_entry),
        )

        # Re-index the updated doc
        existing_entry = CaptainLogEntry.model_validate(data)
        if existing_entry.type in {
            CaptainLogEntryType.REFLECTION,
            CaptainLogEntryType.CONFIG_PROPOSAL,
        }:
            month_str = existing_entry.timestamp.strftime("%Y-%m")
            index_name = f"{REFLECTIONS_INDEX_PREFIX}-{month_str}"
            doc = _normalize_reflection_doc_for_es(existing_entry.model_dump(mode="json"))
            handler = es_handler or self.es_handler
            schedule_es_index(index_name, doc, es_handler=handler, doc_id=existing_entry.entry_id)

        self._schedule_entry_created_event(
            existing_entry,
            seen_count=pc["seen_count"],
            is_merge=True,
        )
        return existing_path

    def write_entry(
        self,
        entry: CaptainLogEntry,
        es_handler: "ElasticsearchHandler | None" = None,
    ) -> pathlib.Path | None:
        """Write entry compatibility wrapper (delegates to save_entry)."""
        return self.save_entry(entry, es_handler=es_handler)

    def commit_to_git(
        self,
        entry_id: str,
        message: str | None = None,
        file_path: pathlib.Path | None = None,
        trace_id: str | None = None,
    ) -> bool:
        """Commit a Captain's Log entry to git.

        Args:
            entry_id: Entry ID to commit.
            message: Optional commit message (defaults to "Captain's Log: [title]").
            file_path: Optional path to entry file (will search if not provided).
            trace_id: Originating request trace_id for log correlation (ADR-0074 §I3).

        Returns:
            True if commit succeeded, False otherwise.
        """
        # Find file if not provided
        if file_path is None:
            matching_files = list(self.log_dir.glob(f"{entry_id}-*.json"))
            if not matching_files:
                log.warning(
                    "captains_log_file_not_found",
                    entry_id=entry_id,
                    log_dir=str(self.log_dir),
                    trace_id=trace_id,
                )
                return False
            file_path = matching_files[0]

        # Use default message if not provided
        if message is None:
            # Try to read title from file
            try:
                import json

                content = json.loads(file_path.read_text(encoding="utf-8"))
                title = content.get("title", entry_id)
                message = f"Captain's Log: {title}"
            except Exception as e:
                log.warning(
                    "captains_log_read_title_failed",
                    entry_id=entry_id,
                    error=str(e),
                    trace_id=trace_id,
                )
                message = f"Captain's Log: {entry_id}"

        # Check if we're in a git repository
        try:
            subprocess.run(
                ["git", "rev-parse", "--git-dir"],
                cwd=self.log_dir.parent.parent.parent,  # Project root
                capture_output=True,
                check=True,
                timeout=5,
            )
        except subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired:
            log.warning(
                "captains_log_git_not_available",
                entry_id=entry_id,
                reason="Not in git repository or git not available",
                trace_id=trace_id,
            )
            return False

        # Stage and commit
        try:
            # Stage the file
            subprocess.run(
                ["git", "add", str(file_path.relative_to(self.log_dir.parent.parent.parent))],
                cwd=self.log_dir.parent.parent.parent,
                check=True,
                timeout=5,
            )

            # Commit
            subprocess.run(
                ["git", "commit", "-m", message],
                cwd=self.log_dir.parent.parent.parent,
                check=True,
                timeout=5,
            )

            from personal_agent.telemetry import CAPTAINS_LOG_ENTRY_COMMITTED

            log.info(
                CAPTAINS_LOG_ENTRY_COMMITTED,
                entry_id=entry_id,
                commit_message=message,
                trace_id=trace_id,
            )
            return True

        except subprocess.CalledProcessError as e:
            log.warning(
                "captains_log_commit_failed",
                entry_id=entry_id,
                error=str(e),
                trace_id=trace_id,
            )
            return False
        except subprocess.TimeoutExpired:
            log.warning(
                "captains_log_commit_timeout",
                entry_id=entry_id,
                trace_id=trace_id,
            )
            return False

    def create_reflection_entry(
        self,
        title: str,
        rationale: str,
        trace_id: str | None = None,
        supporting_metrics: list[str] | None = None,
        auto_commit: bool = False,
    ) -> CaptainLogEntry:
        """Create and write a reflection entry.

        Convenience method for creating reflection entries after tasks.

        Args:
            title: Entry title.
            rationale: Reflection rationale.
            trace_id: Optional trace ID for telemetry reference.
            supporting_metrics: Optional list of supporting metrics.
            auto_commit: Whether to automatically commit to git.

        Returns:
            Created entry.
        """
        entry_id = _generate_entry_id(trace_id=trace_id)
        entry = CaptainLogEntry(
            entry_id=entry_id,
            type=CaptainLogEntryType.REFLECTION,
            title=title,
            rationale=rationale,
            proposed_change=None,
            supporting_metrics=supporting_metrics or [],
            metrics_structured=None,
            impact_assessment=None,
            reviewer_notes=None,
            experiment_design=None,
            expected_outcome=None,
            potential_implementation=None,
            telemetry_refs=[TelemetryRef(trace_id=trace_id, metric_name=None, value=None)]
            if trace_id
            else [],
        )

        file_path = self.write_entry(entry)

        if auto_commit and file_path is not None:
            self.commit_to_git(entry_id, file_path=file_path, trace_id=trace_id)

        return entry
