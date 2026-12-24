"""D3: Compaction logging for the context pipeline (ADR-0047).

Provides a structured CompactionRecord dataclass and log_compaction() emitter.
Records are emitted to Elasticsearch via the structlog pipeline whenever context
compaction is triggered by the budget stage.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import structlog

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class CompactionRecord:
    """Structured record of a context compaction event.

    Emitted to Elasticsearch via structlog whenever compaction is triggered.

    Attributes:
        trace_id: Request trace identifier.
        session_id: Client session identifier.
        timestamp: UTC time of compaction event.
        trigger: What caused compaction.
        tier_affected: Which context tier was compacted.
        tokens_before: Token count before compaction.
        tokens_after: Token count after compaction.
        tokens_removed: Tokens removed (tokens_before - tokens_after).
        strategy: Compaction strategy applied.
        content_summary: Short human-readable description of what was removed.
        entities_preserved: Entity IDs / names kept after compaction.
        entities_dropped: Entity IDs / names removed by compaction.
    """

    trace_id: str
    session_id: str
    timestamp: datetime
    trigger: Literal["budget_exceeded", "tier_rebalance", "manual"]
    tier_affected: Literal["near", "episodic", "long_term"]
    tokens_before: int
    tokens_after: int
    tokens_removed: int
    strategy: Literal["summarize", "truncate", "drop_oldest"]
    content_summary: str
    entities_preserved: tuple[str, ...]  # tuple for frozen dataclass compatibility
    entities_dropped: tuple[str, ...]


def log_compaction(record: CompactionRecord) -> None:
    """Emit a compaction record to the structured log (Elasticsearch sink).

    Args:
        record: The compaction event to log.
    """
    log.info(
        "context.compaction",
        trace_id=record.trace_id,
        session_id=record.session_id,
        trigger=record.trigger,
        tier_affected=record.tier_affected,
        tokens_before=record.tokens_before,
        tokens_after=record.tokens_after,
        tokens_removed=record.tokens_removed,
        strategy=record.strategy,
        content_summary=record.content_summary,
        entities_preserved=list(record.entities_preserved),
        entities_dropped=list(record.entities_dropped),
    )
