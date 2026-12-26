"""Adapter wrapping MemoryService to satisfy MemoryProtocol.

This is the Slice 1 implementation -- wraps the existing MemoryService
without adding new capabilities. Enables protocol-based consumption
while the underlying service remains unchanged.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import structlog

from personal_agent.events import AccessContext
from personal_agent.memory.embeddings import generate_embedding
from personal_agent.memory.models import MemoryQuery, MemoryQueryResult
from personal_agent.memory.proactive import build_proactive_suggestions, score_proactive_relevance
from personal_agent.memory.proactive_types import ProactiveMemorySuggestions
from personal_agent.memory.protocol import (
    BroadRecallResult,
    EntityResolutionResult,
    Episode,
    MemoryRecallQuery,
    MemoryRecallResult,
)
from personal_agent.memory.service import MemoryService, relevance_value_key

log = structlog.get_logger(__name__)
logger = log  # alias used by earlier methods


def _relevance_fields(result: MemoryQueryResult, kind: str, identity: str) -> dict[str, object]:
    """The relevance fields for one recalled item, or nothing when it was never scored.

    ADR-0148 D4 (FRE-1480). Returns an **empty mapping** for an unscored item rather than
    ``{"relevance_score": None}``: the admission boundary distinguishes "no relevance value
    was established" from "a value was established and it is low", and the two license
    different conclusions -- ``UNAVAILABLE`` against ``NOTHING_RELEVANT``. A key present
    with a null value blurs exactly that line.

    The field names match the broad-recall path's (FRE-1479) so one verdict predicate reads
    both paths' items.

    Args:
        result: The service result carrying the namespaced relevance values.
        kind: ``"turn"`` or ``"entity"``.
        identity: The item's identity within that kind.

    Returns:
        ``{"relevance_score": float, "relevance_model": str}``, or an empty mapping.
    """
    value = result.relevance_values.get(relevance_value_key(kind, identity))
    if value is None:
        return {}
    return {"relevance_score": value.score, "relevance_model": value.model}


class MemoryServiceAdapter:
    """Adapts MemoryService to the MemoryProtocol interface.

    Args:
        service: The existing MemoryService instance.
    """

    def __init__(self, service: MemoryService) -> None:
        """Initialize with the existing MemoryService instance."""
        self._service = service

    async def recall(
        self,
        query: MemoryRecallQuery,
        trace_id: str,
        session_id: str | None = None,
    ) -> MemoryRecallResult:
        """Query memory by converting protocol types to service types.

        Args:
            query: Protocol-level recall query.
            trace_id: Request trace identifier.
            session_id: The turn's session id (FRE-1775); the multi-query arm's
                paraphrase model call needs it to write its cost row.

        Returns:
            Recall result with episodes, entities, and relevance scores.
        """
        service_query = MemoryQuery(
            entity_names=query.entity_names,
            entity_types=query.entity_types,
            recency_days=query.recency_days,
            limit=query.limit,
            user_id=query.user_id,
            authenticated=query.authenticated,
        )
        result = await self._service.query_memory(
            service_query,
            feedback_key=trace_id,
            query_text=query.query_text,
            access_context=AccessContext.CONTEXT_ASSEMBLY,
            trace_id=trace_id,
            session_id=session_id,
            user_id=query.user_id,
            authenticated=query.authenticated,
        )
        return MemoryRecallResult(
            episodes=[
                {
                    "turn_id": c.turn_id,
                    "session_id": c.session_id,
                    "timestamp": c.timestamp.isoformat() if c.timestamp else None,
                    "summary": c.summary,
                    "user_message": c.user_message,
                    "assistant_response": c.assistant_response,
                    "key_entities": c.key_entities,
                    # FRE-1480 (ADR-0148 D4): the relevance value the admission boundary
                    # gates on, in the same two field names the broad-recall path already
                    # carries (FRE-1479), so one predicate reads both.
                    **_relevance_fields(result, "turn", c.turn_id),
                    # FRE-1884: where and when the turn took place, only when stored.
                    **({"place": c.place_text_fields} if c.place_text_fields else {}),
                }
                for c in result.conversations
            ],
            entities=[
                {
                    "entity_id": e.entity_id,
                    "name": e.name,
                    "entity_type": e.entity_type,
                    "description": e.description,
                    "mention_count": e.mention_count,
                    # FRE-1918: the stored dates. An entity read without them says so
                    # (``dates_stored``), so the default "now" never reads as a date.
                    "first_seen": e.first_seen.isoformat() if e.dates_stored else None,
                    "last_seen": e.last_seen.isoformat() if e.dates_stored else None,
                    **_relevance_fields(result, "entity", e.entity_id),
                }
                for e in result.entities
            ],
            relevance_scores=result.relevance_scores,
            # FRE-1476: carried so the assembler can tell a failed recall from an empty
            # one. Both arrive here as empty lists.
            arms_failed=tuple(result.arms_failed),
            relevance_scored=result.relevance_scored,
        )

    async def recall_broad(
        self,
        entity_types: list[str] | None,
        recency_days: int,
        limit: int,
        trace_id: str,
        user_id: "UUID | None" = None,
        authenticated: bool = False,
        query_text: str | None = None,
        session_id: str | None = None,
    ) -> BroadRecallResult:
        """Broad recall delegating to query_memory_broad().

        Args:
            entity_types: Filter by entity types (None = all).
            recency_days: Lookback window in days.
            limit: Maximum entities to return.
            trace_id: Request trace identifier.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).
            query_text: Optional original query text threaded to the relevance-bounded
                broad path (ADR-0100 FRE-654). None reproduces legacy behaviour.
            session_id: The turn's session id (FRE-1775); the multi-query arm's
                paraphrase model call needs it to write its cost row.

        Returns:
            Broad recall result with entities grouped by type.
        """
        raw = await self._service.query_memory_broad(
            entity_types=entity_types,
            recency_days=recency_days,
            limit=limit,
            access_context=AccessContext.CONTEXT_ASSEMBLY,
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            authenticated=authenticated,
            query_text=query_text,
        )
        entities = raw.get("entities", [])
        entities_by_type: dict[str, list[dict[str, object]]] = {}
        for entity in entities:
            entity_type = entity.get("type", "Unknown")
            entities_by_type.setdefault(entity_type, []).append(entity)
        return BroadRecallResult(
            entities_by_type=entities_by_type,
            recent_sessions=raw.get("sessions", []),
            total_entity_count=len(entities),
            # FRE-1476: see recall() above.
            arms_failed=tuple(raw.get("arms_failed", ())),
            # FRE-1479: False unless the reranking branch produced this set, including on
            # every early-return payload — nothing was scored on those either.
            relevance_scored=bool(raw.get("relevance_scored", False)),
        )

    async def store_episode(self, episode: Episode, trace_id: str) -> str:
        """Store a new episode as a TurnNode in Neo4j.

        Replaces Slice 1 stub. Deduplicates by turn_id, creates a TurnNode
        via the existing create_conversation() method.

        Args:
            episode: The episode to store.
            trace_id: Request trace identifier.

        Returns:
            The episode's turn_id.
        """
        from personal_agent.memory.models import TurnNode

        # Dedup check
        if hasattr(self._service, "turn_exists"):
            exists = await self._service.turn_exists(episode.turn_id, trace_id=trace_id)
            if exists:
                logger.debug(
                    "store_episode_dedup_skip",
                    turn_id=episode.turn_id,
                    trace_id=trace_id,
                )
                return episode.turn_id

        turn = TurnNode(
            turn_id=episode.turn_id,
            trace_id=trace_id,
            session_id=episode.session_id,
            timestamp=episode.timestamp,
            user_message=episode.user_message,
            assistant_response=episode.assistant_response,
            key_entities=episode.entities,
        )

        try:
            # Episode doesn't carry user identity (pre-FRE-213 design; Slice 1 stub).
            # store_episode is unused in production — only the consolidator path
            # writes Turns at runtime, and that path always provides user_id.
            await self._service.create_conversation(turn)
        except Exception:
            logger.warning(
                "store_episode_create_failed",
                turn_id=episode.turn_id,
                trace_id=trace_id,
                exc_info=True,
            )
            raise

        logger.info(
            "store_episode_created",
            turn_id=episode.turn_id,
            session_id=episode.session_id,
            trace_id=trace_id,
        )
        return episode.turn_id

    async def promote(
        self,
        entity_name: str,
        confidence: float,
        source_turn_ids: list[str],
        trace_id: str,
    ) -> bool:
        """Promote an entity to semantic memory via the service.

        Args:
            entity_name: Entity to promote.
            confidence: Confidence score.
            source_turn_ids: Supporting turn IDs.
            trace_id: Request trace identifier.

        Returns:
            True if promoted successfully.
        """
        try:
            return await self._service.promote_entity(
                entity_name=entity_name,
                confidence=confidence,
                source_turn_ids=source_turn_ids,
                trace_id=trace_id,
            )
        except Exception:
            logger.warning(
                "promote_adapter_failed",
                entity_name=entity_name,
                trace_id=trace_id,
                exc_info=True,
            )
            return False

    async def is_connected(self) -> bool:
        """Check if the underlying Neo4j driver is available.

        Returns:
            True if the driver is initialized.
        """
        return self._service.driver is not None

    async def resolve_message_entities(
        self,
        message: str,
        trace_id: str,
        user_id: UUID | None = None,
        authenticated: bool = False,
    ) -> EntityResolutionResult:
        """Return graph entity names the message literally mentions (FRE-1041).

        Args:
            message: The verbatim user message.
            trace_id: Request trace identifier for log correlation.
            user_id: Authenticated user UUID for visibility scoping (FRE-229).
            authenticated: Whether the request carries a verified identity (FRE-229).

        Returns:
            The resolved names, best-first, or the failure that kept resolution from
            completing (ADR-0148 D1, FRE-1481) — the entity hint is an enrichment, so
            a failure degrades recall rather than failing the turn, but it must still
            be reported rather than read as "the graph names nothing here."
        """
        try:
            names = await self._service.resolve_message_entity_names(
                message,
                trace_id=trace_id,
                user_id=user_id,
                authenticated=authenticated,
            )
        except Exception:
            log.exception("resolve_message_entities_failed", trace_id=trace_id)
            return EntityResolutionResult(
                names=[], failed=True, failure_cause="entity_resolution_failed"
            )
        return EntityResolutionResult(names=names)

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
        """Proactive ranked memory for context injection (ADR-0039; FRE-1062 pins)."""
        log.info(
            "proactive_memory_suggest_start",
            trace_id=trace_id,
            user_message_length=len(user_message or ""),
            session_id=current_session_id or "",
        )
        try:
            t0 = time.perf_counter()
            embedding = await generate_embedding(
                user_message,
                mode="query",
                trace_id=trace_id,
                session_id=current_session_id or None,
            )
            emb_ms = (time.perf_counter() - t0) * 1000.0
            if not any(x != 0.0 for x in embedding):
                log.info(
                    "proactive_memory_suggest_empty",
                    trace_id=trace_id,
                    reason="zero_embedding",
                )
                # FRE-1476: a zero vector is the shape an embedder failure takes —
                # generate_embedding catches every provider exception and returns one
                # rather than raising. This path retrieved nothing because it could not
                # ask, which is not the same as asking and finding nothing.
                return ProactiveMemorySuggestions(
                    candidates=[],
                    query_embedding_ms=emb_ms,
                    failed=True,
                    failure_cause="zero_embedding",
                )

            db_entities = await self._service.fetch_session_discussed_entity_names(
                current_session_id,
                user_id=user_id,
                authenticated=authenticated,
                trace_id=trace_id,
            )
            merged = set(session_entity_names) | set(db_entities)

            try:
                raw = await self._service.suggest_proactive_raw(
                    embedding,
                    current_session_id,
                    trace_id,
                    user_id=user_id,
                    authenticated=authenticated,
                    query_text=user_message,
                )
            except Exception:
                log.exception("proactive_raw_query_failed", trace_id=trace_id)
                # FRE-1481: a narrow catch here, rather than letting this fall to the
                # broad `except Exception` below, preserves the site-specific cause
                # (ADR-0148 D1: "the cause of a failed retrieval is known at the arm,
                # for one stack frame, and is then discarded"). The outer catch's
                # generic "proactive_recall_failed" still covers every other failure
                # in this function.
                return ProactiveMemorySuggestions(
                    candidates=[],
                    query_embedding_ms=emb_ms,
                    failed=True,
                    failure_cause="proactive_raw_query_failed",
                )
            if not raw:
                log.info(
                    "proactive_memory_suggest_empty",
                    trace_id=trace_id,
                    reason="no_raw_rows",
                )
                return ProactiveMemorySuggestions(candidates=[], query_embedding_ms=emb_ms)

            # ADR-0148 D4 (FRE-1545): the reranker score is the proactive relevance value.
            # Computed here, where the query and the rows are both in hand, so the
            # selection logic below stays synchronous. No call when the gate is unarmed.
            relevance = await score_proactive_relevance(
                raw,
                user_message,
                trace_id=trace_id,
                session_id=current_session_id or None,
            )
            suggestions = build_proactive_suggestions(
                raw,
                merged,
                session_topic_hint,
                trace_id,
                emb_ms,
                mentioned_entity_names=mentioned_entity_names,
                relevance=relevance,
            )
            if not suggestions.candidates:
                log.info(
                    "proactive_memory_suggest_empty",
                    trace_id=trace_id,
                    reason="filtered_or_budget",
                    raw_row_count=len(raw),
                )
            else:
                log.info(
                    "proactive_memory_suggest_complete",
                    trace_id=trace_id,
                    candidate_count=len(suggestions.candidates),
                    raw_row_count=len(raw),
                    query_embedding_ms=emb_ms,
                )
            return suggestions
        except Exception:
            log.exception("proactive_memory_suggest_failed", trace_id=trace_id)
            # FRE-1476: reported rather than swallowed. This return was previously
            # identical to an honest empty result, so a failed proactive path let the
            # turn claim absence.
            return ProactiveMemorySuggestions(
                candidates=[],
                query_embedding_ms=None,
                failed=True,
                failure_cause="proactive_recall_failed",
            )

    async def get_current_stances(
        self,
        targets: list[str],
        trace_id: str,
        authenticated: bool = False,
        user_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate to MemoryService's current-only batched stance query (ADR-0126 T1/T2).

        Args:
            targets: Entity names to look up -- either entity names already selected by
                this turn's recall (T1), or a fixed curated set (T2).
            trace_id: Request trace identifier.
            authenticated: Whether the caller is authenticated.
            user_id: The caller (FRE-674): a stance belongs to the user who asserted it.

        Returns:
            One dict per target carrying a current stance (`target`, `affect`, `mastery`,
            `asserted_by` -- FRE-1299, "user" or "agent").
        """
        return await self._service.query_current_stances(
            targets, authenticated=authenticated, user_id=user_id, trace_id=trace_id
        )
