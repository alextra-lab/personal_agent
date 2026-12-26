"""Seshat Memory Protocol -- abstract memory interface.

Defines the contract that all memory implementations must satisfy.
The first implementation wraps the existing MemoryService.

See: docs/specs/COGNITIVE_ARCHITECTURE_REDESIGN_v2.md Section 5.4
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from personal_agent.memory.proactive_types import ProactiveMemorySuggestions


class MemoryType(Enum):
    """Six memory types with different lifecycles.

    Each type maps to a distinct storage and retrieval strategy:

    Attributes:
        WORKING: Short-lived context for the current conversation turn.
        EPISODIC: Timestamped interaction records (who said what, when).
        SEMANTIC: Extracted facts, entities, and relationships.
        PROCEDURAL: Learned patterns and tool-usage strategies.
        PROFILE: Long-lived user preferences and traits.
        DERIVED: Computed summaries and aggregations.
    """

    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    PROFILE = "profile"
    DERIVED = "derived"


class RecallScope(Enum):
    """Filter for which memory types to search.

    WORKING and PROFILE are excluded: working memory is ephemeral
    (not searchable), and profile data is always implicitly included.

    Attributes:
        ALL: Search across all memory types.
        EPISODIC: Search only episodic memories.
        SEMANTIC: Search only semantic memories.
        PROCEDURAL: Search only procedural memories.
        DERIVED: Search only derived memories.
    """

    ALL = "all"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    DERIVED = "derived"


@dataclass(frozen=True)
class Episode:
    """A single interaction episode.

    Wraps TurnNode + context for storage in the episodic memory layer.

    Args:
        turn_id: Unique identifier (typically the trace_id).
        session_id: Session this episode belongs to.
        timestamp: When the episode occurred.
        user_message: What the user said.
        assistant_response: What the agent replied (None if not yet generated).
        tools_used: Tool names invoked during this episode.
        entities: Entity names extracted from the episode.
    """

    turn_id: str
    session_id: str
    timestamp: datetime
    user_message: str
    assistant_response: str | None
    tools_used: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MemoryRecallQuery:
    """Query parameters for memory recall.

    Evolves the existing MemoryQuery with memory type filtering.

    Args:
        entity_names: Filter by entity names.
        entity_types: Filter by entity types.
        memory_types: Which memory scopes to search (default: all).
        recency_days: Only return memories from the last N days (None = no limit).
            Under relevance-bounded / multi-path recall (ADR-0100 / ADR-0104) this is
            DEMOTED to a ranking weight on the automatic path — recall stays invariant
            to it (ADR-0100 AC-1a). An explicit hard time window is preserved only for
            time-scoped tool queries via ``MemoryQuery.hard_recency_days`` (FRE-658).
        limit: Maximum results to return.
        query_text: Free-text query for relevance scoring.
        user_id: Authenticated user UUID for visibility scoping (FRE-229).
        authenticated: Whether the request is from an authenticated user (FRE-229).
    """

    entity_names: list[str] = field(default_factory=list)
    entity_types: list[str] = field(default_factory=list)
    memory_types: list[RecallScope] = field(default_factory=lambda: [RecallScope.ALL])
    recency_days: int | None = 30
    limit: int = 10
    query_text: str | None = None
    # FRE-229: visibility scoping fields
    user_id: UUID | None = None
    authenticated: bool = False


@dataclass(frozen=True)
class MemoryRecallResult:
    """Result of a memory recall query.

    Args:
        episodes: Matched episodic memories as dicts (heterogeneous data).
        entities: Matched entity information as dicts (heterogeneous data).
        relevance_scores: Per-result relevance scores keyed by ID.
        arms_failed: Recall arms, or resolution steps, that did not run to completion
            (ADR-0148 D1, FRE-1476). Empty means the path ran to completion — which is
            what makes absence reachable, so it must never be assumed. Without this the
            caller cannot tell a failed recall from an empty one, and both arrive as an
            empty ``entities``.
        relevance_scored: Whether the reranking branch produced this result (ADR-0148 D4,
            FRE-1480). The admission bound is measured on reranker scores and describes
            only a reranked set, so a consumer must be able to tell which it holds.
            Defaults False, so a path that says nothing is never read as having been
            scored.
    """

    episodes: list[dict[str, Any]]
    entities: list[dict[str, Any]]
    relevance_scores: dict[str, float] = field(default_factory=dict)
    arms_failed: tuple[str, ...] = ()
    relevance_scored: bool = False


@dataclass(frozen=True)
class BroadRecallResult:
    """Result of a broad recall query ("what have I asked about?").

    Args:
        entities_by_type: Entities grouped by type.
        recent_sessions: Recent session summaries.
        total_entity_count: Total entities in memory.
        arms_failed: Recall arms, or resolution steps, that did not run to completion
            (ADR-0148 D1, FRE-1476). See :class:`MemoryRecallResult`.
        relevance_scored: Whether the component whose calibrated bound governs this path
            -- the reranker -- ran at all (ADR-0148 D4, FRE-1479).

            False on the ADR-0100 single-path branch, which is reached when
            ``multipath_recall_enabled`` is off and which never reranks *by design*
            rather than by degradation. The broad-recall bound is measured on reranker
            scores, so it describes nothing about that path, and applying it there would
            reject every entity on the strength of a number that never saw them. Distinct
            from a per-item ``relevance_score`` of None, which means the reranker ran and
            did not score *that item* -- there the bound does bind, and the item is not
            admitted.
    """

    entities_by_type: dict[str, list[dict[str, Any]]]
    recent_sessions: list[dict[str, Any]]
    total_entity_count: int
    arms_failed: tuple[str, ...] = ()
    relevance_scored: bool = False


@dataclass(frozen=True)
class EntityResolutionResult:
    """Names the graph resolved from a message, or why resolution did not complete (FRE-1481).

    ``resolve_message_entities`` used to return a bare ``list[str]``, so an empty list was
    the same value for "the graph names nothing in this message" and "resolution failed" —
    the ADR-0148 D1 collapse this type closes, mirroring ``ProactiveMemorySuggestions.failed``.

    Args:
        names: Mentioned entity names, best-first, in the backend's own casing.
        failed: Whether resolution did not run to completion (ADR-0148 D1).
        failure_cause: Short machine-readable cause when ``failed``, for the evidence record.
    """

    names: list[str]
    failed: bool = False
    failure_cause: str | None = None


@runtime_checkable
class MemoryProtocol(Protocol):
    """Abstract memory interface -- the Seshat contract.

    All memory access goes through this protocol. Implementations
    can be swapped (Neo4j, Graphiti, AgentDB) without changing
    consuming code.

    Slice 1 implements: recall, recall_broad, store_episode.
    Remaining methods are stubs until Slice 2/3.
    """

    async def recall(
        self,
        query: MemoryRecallQuery,
        trace_id: str,
        session_id: str | None = None,
    ) -> MemoryRecallResult:
        """Query memory for relevant episodes and entities.

        Args:
            query: Structured recall query with filters and limits.
            trace_id: Trace identifier for observability.
            session_id: The turn's session id, carried to any model call recall makes
                so its cost row can be written (FRE-1775). None for a system path.

        Returns:
            MemoryRecallResult containing matched episodes and entities.
        """
        ...

    async def recall_broad(
        self,
        entity_types: list[str] | None,
        recency_days: int,
        limit: int,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
        query_text: str | None = None,
        session_id: str | None = None,
    ) -> BroadRecallResult:
        """Broad recall for open-ended memory queries.

        Args:
            entity_types: Filter by entity types (None = all types).
            recency_days: Only include memories from last N days.
            limit: Maximum entities per type to return.
            trace_id: Trace identifier for observability.
            user_id: Optional user UUID for scoped recall.
            authenticated: Whether the caller is authenticated.
            query_text: Optional original query text (ADR-0100 FRE-654). When
                provided and relevance-bounded recall is enabled, the broad path
                surfaces vector-relevant entities across all time, not just within
                the recency window. None reproduces legacy behaviour.
            session_id: The turn's session id, carried to any model call recall makes
                so its cost row can be written (FRE-1775). None for a system path.

        Returns:
            BroadRecallResult with entities grouped by type and recent sessions.
        """
        ...

    async def store_episode(self, episode: Episode, trace_id: str) -> str:
        """Store a new episode in episodic memory.

        Args:
            episode: The interaction episode to persist.
            trace_id: Trace identifier for observability.

        Returns:
            The episode ID assigned by the storage backend.
        """
        ...

    # TODO(Slice 3): Align to spec signature: promote(episode_id, to_type, ctx)
    async def promote(
        self,
        entity_name: str,
        confidence: float,
        source_turn_ids: list[str],
        trace_id: str,
    ) -> bool:
        """Promote an entity to semantic memory.

        Args:
            entity_name: Entity name to promote.
            confidence: Confidence score for the semantic fact.
            source_turn_ids: Turn IDs supporting this promotion.
            trace_id: Trace identifier for observability.

        Returns:
            True if promoted successfully.
        """
        ...

    async def is_connected(self) -> bool:
        """Check if the memory backend is reachable.

        Returns:
            True if the backend is healthy and accepting requests.
        """
        ...

    async def suggest_relevant(
        self,
        user_message: str,
        session_entity_names: list[str],
        session_topic_hint: str | None,
        current_session_id: str,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
        mentioned_entity_names: Sequence[str] | None = None,
    ) -> ProactiveMemorySuggestions:
        """Rank cross-session memories for proactive context injection (ADR-0039).

        Args:
            user_message: Current user message (embedded for similarity).
            session_entity_names: Entities already associated with this session (names).
            session_topic_hint: Optional short topic proxy (e.g. recent user text).
            current_session_id: Session ID for the current conversation.
            trace_id: Trace identifier for observability.
            user_id: Optional user UUID for scoped recall.
            authenticated: Whether the caller is authenticated.
            current_session_id: Active session id (exclude same-session turns).
            trace_id: Request trace for logging.
            mentioned_entity_names: Graph-resolved entity names the message literally
                mentions (FRE-1041 resolver output). Drives the FRE-1062
                mentioned-entity admission pin; None or empty pins nothing.

        Returns:
            Scored, budget-trimmed candidates. On failure, implementations return empty.
        """
        ...

    async def resolve_message_entities(
        self,
        message: str,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> EntityResolutionResult:
        """Return known entity names the message literally mentions (FRE-1041).

        The entity-hint source for recall. Implementations ask the backend which of the
        entities it already holds are named in the message, rather than guessing which
        words look like entity names — so lowercase subjects are visible, and a name the
        backend does not hold can never be emitted as an entity hint.

        Args:
            message: The verbatim user message.
            trace_id: Trace identifier for observability.
            user_id: Optional user UUID for scoped recall.
            authenticated: Whether the caller is authenticated.

        Returns:
            The resolved names, best-first, in the backend's own casing, or the failure
            that kept resolution from completing (ADR-0148 D1, FRE-1481) — an empty
            ``names`` list on its own no longer means "resolution failed."
        """
        ...

    async def get_current_stances(
        self,
        targets: list[str],
        trace_id: str,
        authenticated: bool = False,
        user_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Current-only, batched Stance retrieval (ADR-0126 T1/T2).

        Two independent callers pass ``targets`` here: topic-scoped push enrichment
        (T1, entity names the recall path already selected) and the standing
        behavioural profile (T2, a fixed owner-curated set, unrelated to recall).
        Neither caller's identity changes this method's contract -- it is a pure
        batched lookup by target name either way.

        Args:
            targets: Entity names to look up. Either entity names already selected by
                this turn's recall (T1), or a fixed curated set (T2).
            trace_id: Trace identifier for observability.
            authenticated: Whether the caller is authenticated.
            user_id: The caller (FRE-674): a stance belongs to the user who asserted it.

        Returns:
            One dict per target carrying a current stance (``target``, ``affect``,
            ``mastery``, ``asserted_by`` -- FRE-1299, "user" or "agent").
        """
        ...
