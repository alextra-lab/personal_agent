"""The one table of retention rules for the telemetry root (FRE-1994).

Every folder and every root file that a writer uses under ``telemetry/`` has a row here.
A row has a term or the words "kept on purpose", and a reason. A test
(``tests/test_telemetry/test_fre1994_retention_table.py``) reads the source and fails for
a writer whose folder has no row.

Four kinds of row:

* ``lifecycle``: ``DataLifecycleManager`` applies the term of the policy in
  ``telemetry/lifecycle.py``.
* ``follows_source``: the rule of another row decides (the archive).
* ``own_code``: the writer prunes its own folder.
* ``kept``: no term, on purpose. Code reads these files as state, or a person owns them.

The terms count from the age of the data (the mtime of the file). A term of a new or
repaired rule only counts and logs until ``telemetry_retention_delete_enabled`` is on.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from personal_agent.telemetry.lifecycle import RETENTION_POLICIES

Enforcement = Literal["lifecycle", "follows_source", "own_code", "kept"]


@dataclass(frozen=True)
class FolderRule:
    """One row of the table.

    Attributes:
        name: Path under the telemetry root. A folder, a root file or ``folder/part``.
        enforcement: Who applies the term, or ``kept``.
        reason: Why the term is what it is, or why nothing is deleted.
        policy_key: Key in ``RETENTION_POLICIES`` (``lifecycle`` rows only).
        patterns: File name patterns that the rule may delete (``lifecycle`` rows only).
            A state file in the same folder never matches.
        live_files: Names that the rule never touches, whatever the mtime.
        own_term_days: Term that the writer applies itself (``own_code`` rows only).
    """

    name: str
    enforcement: Enforcement
    reason: str
    policy_key: str | None = None
    patterns: tuple[str, ...] = ()
    live_files: tuple[str, ...] = ()
    own_term_days: int | None = None

    @property
    def term_days(self) -> int | None:
        """Days after which the data may go, or ``None`` when no term applies here."""
        if self.enforcement == "lifecycle" and self.policy_key:
            return int(RETENTION_POLICIES[self.policy_key].cold_duration.total_seconds() // 86400)
        if self.enforcement == "own_code":
            return self.own_term_days
        return None

    @property
    def top(self) -> str:
        """First path part: the folder or the root file."""
        return self.name.split("/")[0]


FOLDER_RULES: tuple[FolderRule, ...] = (
    # --- terms that DataLifecycleManager applies -------------------------------------
    FolderRule(
        "logs",
        "lifecycle",
        "Files of the JSON logger: the live file and the rotated files .1 to .5. "
        "The same events go to Elasticsearch, which has its own rules. The code that "
        "reads these files (telemetry/metrics.py) uses windows from seconds to this week "
        "and the events of one turn, so 7 days on disk are enough for it. The oldest "
        "rotated file goes first, so the chain .1 to .N stays whole. The rotation size "
        "cap (600 MB) stays as a second limit.",
        policy_key="file_logs",
        patterns=("*.jsonl", "*.jsonl.[0-9]*"),
        live_files=("current.jsonl",),
    ),
    FolderRule(
        "captains_log",
        "lifecycle",
        "Reflections CL-*.json. Archived after 14 days. The promotion and the dedup "
        "read the live files and the archive, so 180 days stay.",
        policy_key="captains_log_reflections",
        patterns=("CL-*.json",),
    ),
    FolderRule(
        "captains_log/captures",
        "lifecycle",
        "Task captures. Archived after 14 days. The Elasticsearch backfill resumes from a "
        "checkpoint by mtime, so it does not read old captures again. 90 days stay.",
        policy_key="captains_log_captures",
        patterns=("*.json",),
    ),
    FolderRule(
        "user_feedback",
        "lifecycle",
        "Audit lines of the turn ratings. Nothing reads them. The rating in Elasticsearch "
        "is the source and it has a 365 day rule, so the file follows it.",
        policy_key="user_feedback",
        patterns=("*.ndjson",),
    ),
    FolderRule(
        "graph_quality",
        "lifecycle",
        "Graph anomaly lines GQ-*.jsonl. No code reads them. A ticket text sends a person "
        "to the line, and a ticket is read within weeks, so 180 days stay.",
        policy_key="graph_quality",
        patterns=("GQ-*.jsonl",),
    ),
    FolderRule(
        "freshness_review",
        "lifecycle",
        "Weekly review lines FR-*.jsonl. No code reads them (the tier snapshot is a "
        "separate root file). A ticket text sends a person to the line, so 180 days stay.",
        policy_key="freshness_review",
        patterns=("FR-*.jsonl",),
    ),
    FolderRule(
        "context_quality",
        "lifecycle",
        "Incidents of compaction quality CQ-*.jsonl. The same record goes to the event "
        "bus. No code reads the file. 90 days is enough for a trend.",
        policy_key="context_quality",
        patterns=("CQ-*.jsonl",),
    ),
    FolderRule(
        "error_patterns",
        "lifecycle",
        "One file for each error fingerprint, rewritten at each scan, so the mtime is the "
        "last time that the error was seen. A deleted file only resets first_seen and "
        "scan_history of a pattern that has not recurred for 90 days.",
        policy_key="error_patterns",
        patterns=("EP-*.json",),
    ),
    FolderRule(
        "tool_result_digest",
        "lifecycle",
        "One line for each digest of a tool result, TRD-*.jsonl. High volume. No code reads "
        "the file. The same record goes to the event bus. 90 days stay.",
        policy_key="tool_result_digest",
        patterns=("TRD-*.jsonl",),
    ),
    FolderRule(
        "within_session_compression",
        "lifecycle",
        "One line for each compaction, WSC-*.jsonl. High volume. The compaction census "
        "reads Elasticsearch, not this file. 90 days stay.",
        policy_key="within_session_compression",
        patterns=("WSC-*.jsonl",),
    ),
    # --- a rule that another row decides ---------------------------------------------
    FolderRule(
        "archive",
        "follows_source",
        "Gzip copies of the rows above, in archive/<data type>/YYYY-MM/. The purge of "
        "each data type removes its archive too, by the age of the data in the archive.",
    ),
    # --- the writer prunes it ----------------------------------------------------------
    FolderRule(
        "prompt_debug",
        "own_code",
        "Captured model prompts. They may hold private text, so the writer deletes "
        "them after 7 days (telemetry/prompt_debug.py) and at each start. Not changed.",
        own_term_days=7,
    ),
    # --- kept on purpose ---------------------------------------------------------------
    FolderRule(
        "feedback_history",
        "kept",
        "Kept on purpose. suppressed_fingerprints.json and feedback_poller_state.json are "
        "state that code reads at each run. A term would reopen rejected proposals. The "
        "per-issue records have no reader, and FRE-314 owns their retention.",
    ),
    FolderRule(
        "security",
        "kept",
        "Kept on purpose. domain_blocklist.json and egress_novelty_seen.json are caches "
        "that the guards read at start. They are small and rewritten in place.",
    ),
    FolderRule(
        "evaluation",
        "kept",
        "Kept on purpose. Reports of evaluation runs. The owner reads and compares them, "
        "and some are committed baselines. Only the owner deletes them.",
    ),
    FolderRule(
        "captains_log/es_backfill_checkpoint.json",
        "kept",
        "Kept on purpose. State of the Elasticsearch backfill. Without it the backfill "
        "replays every capture.",
    ),
    FolderRule(
        "captains_log/archive",
        "kept",
        "Kept on purpose. The eval cleanup script moves evaluation entries here. It is a "
        "manual action of the owner, and the lifecycle job does not write here.",
    ),
    FolderRule(
        "prefix_start_record.json",
        "kept",
        "Kept on purpose. State: the last confirmed prefix hash for each deployment. One "
        "small file, rewritten in place.",
    ),
    FolderRule(
        "freshness_tier_snapshot.json",
        "kept",
        "Kept on purpose. State: the last tier counts of the freshness review. Read by "
        "the next review and by the insights engine. One small file, rewritten in place.",
    ),
    FolderRule(
        "TELEMETRY_OVERVIEW.md",
        "kept",
        "Kept on purpose. A document in the repository, not data.",
    ),
)


def covered_names() -> frozenset[str]:
    """Return the first path part of every row: the folders and root files that have a rule."""
    return frozenset(rule.top for rule in FOLDER_RULES)


def rule_for_policy(policy_key: str) -> FolderRule:
    """Return the lifecycle row of a data type.

    Args:
        policy_key: Key in ``RETENTION_POLICIES``.

    Returns:
        The row whose ``policy_key`` is ``policy_key``.

    Raises:
        KeyError: If no lifecycle row uses that key.
    """
    for rule in FOLDER_RULES:
        if rule.policy_key == policy_key:
            return rule
    raise KeyError(policy_key)
