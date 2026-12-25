"""Data lifecycle retention policies (Phase 2.3).

Defines hot/warm/cold retention and archival settings per data type.
"""

from datetime import timedelta

from pydantic import BaseModel, Field


class RetentionPolicy(BaseModel):
    """Retention policy for a data type.

    Hot: keep locally, indexed. Warm: archive compressed. Cold: delete after.
    """

    name: str = Field(..., description="Human-readable policy name")
    hot_duration: timedelta = Field(..., description="Keep locally and indexed")
    warm_duration: timedelta = Field(..., description="Archive window (compressed)")
    cold_duration: timedelta = Field(..., description="Delete after this (0 = never delete)")
    archive_enabled: bool = Field(default=True, description="Whether to archive before purge")

    def should_purge(self, age: timedelta) -> bool:
        """Return True if data older than cold_duration should be purged.

        Args:
            age: Age of the data.

        Returns:
            True if age exceeds cold_duration. False if cold_duration is zero (never delete).
        """
        if self.cold_duration.total_seconds() <= 0:
            return False
        return age > self.cold_duration

    def should_archive(self, age: timedelta) -> bool:
        """Return True if data older than hot_duration should be archived.

        Args:
            age: Age of the data.

        Returns:
            True if archive_enabled and age exceeds hot_duration.
        """
        if not self.archive_enabled:
            return False
        return age > self.hot_duration


def _plain_term(name: str, *, days: int) -> RetentionPolicy:
    """Return a policy that deletes after ``days`` and does not archive."""
    term = timedelta(days=days)
    return RetentionPolicy(
        name=name,
        hot_duration=term,
        warm_duration=timedelta(0),
        cold_duration=term,
        archive_enabled=False,
    )


# Default policies (dev environment — 2 week archival)
RETENTION_POLICIES: dict[str, RetentionPolicy] = {
    "file_logs": RetentionPolicy(
        name="File Logs",
        hot_duration=timedelta(days=7),
        warm_duration=timedelta(days=14),
        cold_duration=timedelta(days=30),
    ),
    "captains_log_captures": RetentionPolicy(
        name="Task Captures",
        hot_duration=timedelta(days=14),
        warm_duration=timedelta(days=14),
        cold_duration=timedelta(days=90),
    ),
    "captains_log_reflections": RetentionPolicy(
        name="Reflections",
        hot_duration=timedelta(days=14),
        warm_duration=timedelta(days=14),
        cold_duration=timedelta(days=180),
    ),
    # FRE-1994: rules for the folders that had none. Each one only counts files until
    # ``telemetry_retention_delete_enabled`` is on. The folder, the reason and the readers
    # of each folder are in ``telemetry/retention_table.py``.
    "user_feedback": _plain_term("User Feedback Audit", days=365),
    "graph_quality": _plain_term("Graph Quality Anomalies", days=180),
    "freshness_review": _plain_term("Freshness Review", days=180),
    "context_quality": _plain_term("Context Quality Incidents", days=90),
    "error_patterns": _plain_term("Error Patterns", days=90),
    "tool_result_digest": _plain_term("Tool Result Digests", days=90),
    "within_session_compression": _plain_term("Within-Session Compression", days=90),
    "neo4j_graph": RetentionPolicy(
        name="Knowledge Graph",
        hot_duration=timedelta(days=365),
        warm_duration=timedelta(days=730),
        cold_duration=timedelta(days=0),  # Never delete
        archive_enabled=False,
    ),
}


#: Data types that the weekly purge visits. Every one is a file-based type.
PURGE_DATA_TYPES: tuple[str, ...] = (
    "file_logs",
    "captains_log_captures",
    "captains_log_reflections",
    "user_feedback",
    "graph_quality",
    "freshness_review",
    "context_quality",
    "error_patterns",
    "tool_result_digest",
    "within_session_compression",
)

#: Data types whose rule is new or repaired in FRE-1994. They count and log only, until
#: ``telemetry_retention_delete_enabled`` is on. The two Captain's Log types are not here:
#: their rule works today. Only the extra archive files that the data age adds are counted.
GATED_DATA_TYPES: frozenset[str] = frozenset(
    {
        "file_logs",
        "user_feedback",
        "graph_quality",
        "freshness_review",
        "context_quality",
        "error_patterns",
        "tool_result_digest",
        "within_session_compression",
    }
)
