"""Stage 6+7: Context Assembly and Budget.

Assembles the final message list for the LLM from:
- Session history
- Seshat memory (via MemoryProtocol adapter)
- User message

In Slice 1, skill loading and budget trimming are deferred.
The budget stage is a pass-through that counts tokens.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import structlog

from personal_agent.captains_log.turn_evidence import (
    CandidatePopulation,
    DropReason,
    build_discarded_candidates,
    build_recall_candidates,
    mark_truncated,
    memory_item_identity,
)
from personal_agent.config import settings
from personal_agent.config.calibration import (
    BROAD_RECALL_RELEVANCE_BOUND_FILE,
    ENTITY_MATCH_RELEVANCE_BOUND_FILE,
    calibrated_reranker_model,
)
from personal_agent.llm_client.message_content import get_text_content
from personal_agent.memory.protocol import BroadRecallResult, MemoryProtocol, MemoryRecallQuery
from personal_agent.memory.relevance_gate import relevance_verdict
from personal_agent.probe_context import is_probe_turn
from personal_agent.request_gateway.memory_status import (
    PROBE_TURN_CAUSE,
    MemoryStatusReport,
    RecallOutcome,
    RecallStageReport,
    classify_recall_admission,
)
from personal_agent.request_gateway.types import (
    AssembledContext,
    IntentResult,
    TaskType,
)
from personal_agent.telemetry.events import MEMORY_RECALL_FAILED

logger = structlog.get_logger(__name__)

ProactiveDiscards = tuple[tuple[dict[str, Any], float | None, DropReason], ...]
"""Candidates a producing path's own gates removed: (payload, score, gate) per item.

Plain triples rather than ``ProactiveMemoryDiscard`` because
``captains_log.turn_evidence`` is deliberately free of ``personal_agent`` imports, so the
adaptation from the producer's model happens here (FRE-1060). The score is None where the
gate fired before one was computed.
"""


@dataclass(frozen=True)
class RecallDiscardReport:
    """What a producing path discarded, and whether that account is complete (FRE-1060).

    The two travel together because they are only meaningful together: naming discards is
    worthless if a reader cannot tell whether the naming was exhaustive, and claiming
    completeness is a lie if the path did not report its drops. An earlier revision
    stamped the completeness claim unconditionally at the assembler, which asserted it for
    the broad-recall and entity-match paths that truncate silently — the exact over-claim
    the claim was introduced to prevent (confirmed code-review finding).

    Attributes:
        discards: Every candidate a gate removed, or empty when the path reported none.
        population: OFFERED only when this path accounts for every candidate it
            discarded. Defaults to POST_SELECTION so a path that says nothing cannot
            accidentally claim completeness.
    """

    discards: ProactiveDiscards = ()
    population: CandidatePopulation = CandidatePopulation.POST_SELECTION


def _arms_cause(arms_failed: Sequence[str]) -> str | None:
    """Name the arms a producing path could not run, or None when it ran to completion.

    Args:
        arms_failed: Arm and resolution-step names the path reported.

    Returns:
        A short machine-readable cause for the evidence record, or None.
    """
    return f"recall_arms_failed:{','.join(arms_failed)}" if arms_failed else None


#: Cause recorded when a path could not establish relevance for at least one candidate.
RELEVANCE_UNAVAILABLE_CAUSE = "recall_relevance_unavailable"


def _unavailable_cause(discards: ProactiveDiscards) -> str | None:
    """Name the no-relevance-value condition, when any candidate hit it (ADR-0148 D4).

    A ``RECALL_RELEVANCE_UNAVAILABLE`` drop means the path could not measure that
    candidate at all -- the reranker was off, the call degraded to a passthrough whose
    "scores" are rank order, a fallback model answered on a scale the bound does not
    describe, or the response simply omitted that index. D4's rule is that such a path
    "has not established relevance, so it may not admit on the strength of order alone,
    and it equally may not claim absence".

    **One such drop is enough, whatever else the turn admitted.** ADR-0148 D2 states the
    precedence as "fixed and total": ``UNAVAILABLE`` outranks everything, "if any arm
    failed to run to completion, the turn did not establish what exists, whatever else
    happened", and "a partially degraded recall is therefore UNAVAILABLE, never
    NOTHING_RELEVANT". An earlier revision required that nothing was admitted, which let a
    rerank response that scored one item and omitted another compose POPULATED -- a turn
    presenting partial evidence as though the record were complete (codex plan-review).

    A candidate that was measured and fell *below* the bound is a different fact and is
    deliberately not named here: relevance was established for it, so the turn may still
    compose NOTHING_RELEVANT.

    Args:
        discards: The candidates a path's gates removed.

    Returns:
        The cause, or None when every candidate the path dropped was measured.
    """
    unavailable = any(
        reason is DropReason.RECALL_RELEVANCE_UNAVAILABLE for _, _, reason in discards
    )
    return RELEVANCE_UNAVAILABLE_CAUSE if unavailable else None


def _stage_report(failure_cause: str | None) -> RecallStageReport:
    """Build this path's stage report from whatever cause it accumulated (FRE-1476).

    COMPLETED is claimed only where no stage below reported a failure. That claim is what
    makes NOTHING_RELEVANT reachable, so it is never the fallback for silence.

    Args:
        failure_cause: The cause a stage reported, or None if none did.

    Returns:
        A FAILED report carrying the cause, or a COMPLETED one.
    """
    if failure_cause:
        return RecallStageReport(RecallOutcome.FAILED, failure_cause)
    return RecallStageReport(RecallOutcome.COMPLETED)


def _session_topic_hint(session_messages: Sequence[dict[str, Any]]) -> str | None:
    """Build a short topic proxy from recent user turns (ADR-0039 MVP)."""
    parts: list[str] = []
    for m in session_messages:
        if m.get("role") == "user" and m.get("content"):
            text = get_text_content(m["content"])
            if text:
                parts.append(text)
    if not parts:
        return None
    return " ".join(parts[-3:])[:800]


def _freshness_score_modifier(last_accessed_at: datetime | None) -> float:
    """Compute a freshness multiplier for relevance scoring (D4, ADR-0047).

    Applies a +10 % boost for recently accessed entities (within 7 days) and
    a -15 % penalty for stale entities (90+ days since last access).  No
    adjustment is applied when ``last_accessed_at`` is not available.

    Args:
        last_accessed_at: UTC datetime of last access, or None if unknown.

    Returns:
        Multiplier in the range [0.85, 1.10].  Returns 1.0 when no data.
    """
    if last_accessed_at is None:
        return 1.0

    now = datetime.now(timezone.utc)
    # Ensure the stored datetime is timezone-aware before computing delta
    if last_accessed_at.tzinfo is None:
        last_accessed_at = last_accessed_at.replace(tzinfo=timezone.utc)

    days_since_access = (now - last_accessed_at).days
    if days_since_access <= 7:
        return 1.10  # +10 % for recently accessed
    if days_since_access >= 90:
        return 0.85  # -15 % for stale
    return 1.0


def _calibrated_reranker_model(filename: str | None = None) -> str | None:
    """The reranker one path's configured bound was calibrated against (FRE-1479/1480).

    Delegates to :func:`personal_agent.config.calibration.calibrated_reranker_model`
    (FRE-1545 moved the cached read there so the proactive path shares it). The name stays
    here because the gate call sites and their tests bind to it.

    Args:
        filename: The path's committed artifact filename. None reads the broad-recall
            artifact, which is what every pre-FRE-1480 caller meant.

    Returns:
        The calibrated model identifier, or None when no artifact stands behind the
        configured bound.
    """
    return calibrated_reranker_model(filename or BROAD_RECALL_RELEVANCE_BOUND_FILE)


def _relevance_verdict(
    item: dict[str, Any],
    *,
    bound: float | None,
    gate_enabled: bool,
    calibrated_model: str | None,
) -> DropReason | None:
    """Decide whether a path's relevance gate rejects one item (ADR-0148 D4).

    The obligation D4 states is that every item entering ``memory_context`` carries a
    relevance value, and that an item below its path's calibrated bound is not admitted
    whatever any non-relevance signal says. For both reranker-scored paths the relevance
    value is the reranker's score: FRE-1479 plumbed it to the broad-recall boundary, and
    FRE-1480 to the entity-match one.

    **One predicate, parameterised, rather than one copy per path** (FRE-1480). ADR-0148 D4
    states one rule for every path — what differs between them is the bound, the flag and
    the calibrated component, and those are data. A second copy would become a second rule
    the moment either changed, which is the argument FRE-1479's own harness made when it
    imported ``choose_bound`` rather than copying it.

    The predicate itself is :func:`personal_agent.memory.relevance_gate.relevance_verdict`
    (FRE-1545 moved it there so the proactive path, inside ``memory``, applies the same
    rule). This wrapper reads the score and its producer off a recall payload.

    Args:
        item: One entity or episode payload from a recall result.
        bound: This path's calibrated bound, or None when no calibration is in force.
        gate_enabled: Whether this path's gate is armed.
        calibrated_model: The reranker the configured bound was calibrated against, or
            None when no calibration is in force.

    Returns:
        The drop reason, or None when the item is admitted.
    """
    return relevance_verdict(
        item.get("relevance_score"),
        item.get("relevance_model"),
        bound=bound,
        gate_enabled=gate_enabled,
        calibrated_model=calibrated_model,
    )


def _format_broad_recall_context(
    broad: BroadRecallResult,
) -> tuple[list[dict[str, Any]], dict[str, float], ProactiveDiscards]:
    """Format broad recall result as memory context for the LLM, gating on relevance.

    D4 (ADR-0047): when ``last_accessed_at`` is present on an entity dict,
    a ``freshness_modifier`` field is included so downstream consumers can
    apply the score adjustment.  The modifier itself does not reorder the
    returned list — that is left to the caller's ranking step.

    ADR-0148 D4 (FRE-1479): this is the admission boundary for the broad-recall path, so
    the relevance gate binds here rather than in the recall core. The core's contract is
    untouched — ``memory/service.py`` still "never applies a score threshold to the fused
    or reranked set — the reranker orders, it does not gate" (ADR-0103 §4, ADR-0104 AC-5).
    Ordering stays the core's job; the turn-level admission decision belongs here.

    ``recent_sessions`` are not gated. The reranker never scored a session summary row —
    they come from a separate Cypher read (``service.py:5980``) and carry no relevance
    value of any kind — so gating them on a bound calibrated over entity and turn
    documents would be applying a number to a population it never measured. Stated as a
    limit rather than silently widened.

    Args:
        broad: The broad recall result from Seshat.

    Returns:
        Tuple of (formatted memory context items, admitted relevance scores keyed by item
        identity, the candidates the relevance gate removed).

        The score rides a **sibling map**, never the rendered item — FRE-1004's pattern on
        the proactive path, and what ADR-0148 D6 requires: "a rendered item carries no
        score and no band". Before this the broad path returned an empty mapping because
        it computed no score at all (ADR-0125 D3 item 5); it now has one to report.

        The third element feeds ``RecallDiscardReport`` so a relevance rejection is
        readable in the turn-evidence record, and so the two rejection kinds stay
        distinguishable there.
    """
    context: list[dict[str, Any]] = []
    scores: dict[str, float] = {}
    discards: list[tuple[dict[str, Any], float | None, DropReason]] = []
    calibrated_model = _calibrated_reranker_model()

    # The bound is measured on reranker scores, so it describes only a result the reranker
    # produced. `relevance_scored` is False on the ADR-0100 single-path branch, which never
    # reranks by design rather than by degradation — gating it would reject every entity on
    # the strength of a number that never saw them, which is the same error as applying an
    # entity-document bound to turn documents. Reported once per turn rather than silently,
    # because a path this bound cannot govern is a fact about the deployment.
    if not broad.relevance_scored:
        logger.warning(
            "broad_recall_relevance_bound_not_applicable",
            reason="multipath_recall_disabled",
            gate_armed=bool(
                settings.broad_recall_relevance_bound is not None
                and settings.broad_recall_relevance_gate_enabled
            ),
            entity_count=broad.total_entity_count,
        )

    for entity_type, entities in broad.entities_by_type.items():
        for entity in entities:
            verdict = (
                _relevance_verdict(
                    entity,
                    bound=settings.broad_recall_relevance_bound,
                    gate_enabled=settings.broad_recall_relevance_gate_enabled,
                    calibrated_model=calibrated_model,
                )
                if broad.relevance_scored
                else None
            )
            if verdict is not None:
                raw_score = entity.get("relevance_score")
                discards.append(
                    (
                        dict(entity),
                        float(raw_score) if isinstance(raw_score, (int, float)) else None,
                        verdict,
                    )
                )
                continue
            # D4: derive freshness modifier from ADR-0042 access-tracking field
            raw_ts = entity.get("last_accessed_at")
            last_accessed_at: datetime | None = None
            if isinstance(raw_ts, datetime):
                last_accessed_at = raw_ts
            elif isinstance(raw_ts, str):
                try:
                    last_accessed_at = datetime.fromisoformat(raw_ts)
                except ValueError:
                    last_accessed_at = None

            freshness_mod = _freshness_score_modifier(last_accessed_at)

            payload = {
                "type": "entity",
                "entity_type": entity_type,
                "name": entity.get("name", "unknown"),
                "description": entity.get("description"),
                "mention_count": entity.get("mention_count", 0),
                # FRE-1918: stored dates; absent stays absent.
                "first_seen": entity.get("first_seen"),
                "last_seen": entity.get("last_seen"),
                # D4: freshness modifier for downstream relevance scoring
                "freshness_modifier": freshness_mod,
            }
            context.append(payload)
            admitted_score = entity.get("relevance_score")
            if isinstance(admitted_score, (int, float)) and not isinstance(admitted_score, bool):
                if identity := memory_item_identity(payload)[1]:
                    scores[identity] = float(admitted_score)

    for session in broad.recent_sessions:
        context.append(
            {
                "type": "session",
                "session_id": session.get("session_id"),
                "summary": session.get("session_summary"),
                "dominant_entities": session.get("dominant_entities", []),
            }
        )

    return context, scores, tuple(discards)


def _entity_names_from_memory_context(memory_context: list[dict[str, Any]]) -> list[str]:
    """Order-preserving, deduplicated entity names from a memory-context list (ADR-0126 T1).

    Order matters: stance rendering must follow the same relevance order recall already
    established, not an independent re-sort -- enrichment must never become a second,
    unstated ranking decision (the one thing ADR-0126 forbids).
    """
    seen: dict[str, None] = {}
    for item in memory_context:
        if item.get("type") == "entity":
            name = item.get("name")
            if name:
                seen.setdefault(name, None)
    return list(seen)


def _stance_context_items(
    entity_names: list[str], stances: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build ``{"type": "stance", ...}`` items in ``entity_names`` order (ADR-0126 T1).

    ``stances`` (from ``get_current_stances``) has no guaranteed order -- re-keyed by
    target and walked in ``entity_names``'s order so a stance never renders in an order
    recall did not establish.

    Args:
        entity_names: The recalled entity names, in recall order.
        stances: Current-stance rows from ``MemoryProtocol.get_current_stances``.

    Returns:
        One ``{"type": "stance", "target": ..., "affect": ..., "asserted_by": ...}`` dict
        per entity that has a current stance, in ``entity_names`` order. ``asserted_by``
        (FRE-1299) is canonicalized by exact match, not merely carried through, so an
        absent or off-vocabulary row value still denies entitlement. An entity with no
        stance contributes nothing.
    """
    by_target = {s.get("target", ""): s for s in stances}
    return [
        {
            "type": "stance",
            "target": name,
            "affect": by_target[name].get("affect", ""),
            "asserted_by": "user" if by_target[name].get("asserted_by") == "user" else "agent",
        }
        for name in entity_names
        if name in by_target
    ]


CURATED_BEHAVIOURAL_STANCE_TARGETS: tuple[str, ...] = (
    "Artifact",
    "Plain text responses",
    "production transactions",
    "Health Issues",
)
"""Owner-curated standing-behavioural Stance targets (ADR-0126 D2/D3, T2).

Read-time facet, not a stored field or classifier (ADR-0125 D7): each name is an
ordinary :Entity node, no different from any topic-scoped stance target. Revising
this set takes effect on the next turn -- no migration, no write-path change.
Bounded to at most 12 entries by ADR-0126 AC-7; raising that bound requires amending
the ADR. Order is the injection order -- this list IS the ranking, there is no recall
selection to preserve (unlike _entity_names_from_memory_context's order, which must
match recall's).
"""


def _behavioural_stance_context_items(stances: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build ``{"type": "behavioural_stance", ...}`` items in curated-set order (ADR-0126 T2).

    Unlike ``_stance_context_items`` (T1), order comes from
    ``CURATED_BEHAVIOURAL_STANCE_TARGETS`` itself, not from any recall order -- this
    layer has no recall selection to preserve.

    Args:
        stances: Current-stance rows from ``MemoryProtocol.get_current_stances``,
            queried against the curated target list.

    Returns:
        One ``{"type": "behavioural_stance", "target": ..., "affect": ..., "asserted_by":
        ...}`` dict per curated target that has a current stance, in curated-set order.
        ``asserted_by`` (FRE-1299) is canonicalized by exact match, same as
        :func:`_stance_context_items`. A curated target with no current stance
        contributes nothing.
    """
    by_target = {s.get("target", ""): s for s in stances}
    return [
        {
            "type": "behavioural_stance",
            "target": target,
            "affect": by_target[target].get("affect", ""),
            "asserted_by": "user" if by_target[target].get("asserted_by") == "user" else "agent",
        }
        for target in CURATED_BEHAVIOURAL_STANCE_TARGETS
        if target in by_target
    ]


async def _inject_behavioural_stances(
    memory_context: list[dict[str, Any]] | None,
    memory_adapter: MemoryProtocol,
    trace_id: str,
    authenticated: bool,
    user_id: UUID | None = None,
) -> list[dict[str, Any]] | None:
    """Push the curated standing-behavioural Stance set into context, every turn (ADR-0126 T2, D2).

    Independent of what the recall path selected -- unlike ``_enrich_with_stances``'s
    topic-scoped enrichment, this never reads ``memory_context`` for its targets and
    runs even when ``memory_context`` is ``None`` (nothing else was recalled this
    turn), because a standing behavioural preference must be present before the
    behaviour it governs occurs, not only when its own topic happens to come up
    (ADR-0126 D2's motivating case).

    Fails closed: a stance-layer fault omits the layer for this turn rather than
    failing it.

    Args:
        memory_context: The turn's memory-context list so far, or None if nothing was
            recalled. Not mutated in place when None -- a new list is returned
            instead, so the no-op paths below can return the original object
            unchanged.
        memory_adapter: Seshat protocol adapter.
        trace_id: Request trace identifier.
        authenticated: Whether the request carries a verified identity. Unauthenticated
            requests never fetch stance (mirrors ``_enrich_with_stances``).
        user_id: The caller (FRE-674): the stances are the caller's own.

    Returns:
        ``memory_context`` with the curated behavioural items appended (a new list if
        it was ``None`` and at least one was fetched), or unchanged otherwise.
    """
    if not authenticated:
        return memory_context
    try:
        stances = await memory_adapter.get_current_stances(
            list(CURATED_BEHAVIOURAL_STANCE_TARGETS),
            trace_id=trace_id,
            authenticated=authenticated,
            user_id=user_id,
        )
    except Exception:
        logger.exception("behavioural_stance_injection_failed", trace_id=trace_id)
        return memory_context
    items = _behavioural_stance_context_items(stances)
    if not items:
        return memory_context
    result = memory_context if memory_context is not None else []
    result.extend(items)
    return result


async def _enrich_with_stances(
    memory_context: list[dict[str, Any]],
    memory_adapter: MemoryProtocol,
    trace_id: str,
    authenticated: bool,
    user_id: UUID | None = None,
) -> None:
    """Push each recalled entity's current stance into ``memory_context`` (ADR-0126 T1).

    Enrichment on a selection recall has already made -- not a new relevance decision.
    Mutates ``memory_context`` in place. Fails closed: a stance-layer fault omits
    enrichment for this turn rather than failing it -- ``MemoryProtocol`` is an interface,
    so a swapped implementation is not guaranteed to fail closed internally the way
    ``MemoryService`` does.

    Args:
        memory_context: The turn's assembled memory items, mutated in place.
        memory_adapter: Seshat protocol adapter.
        trace_id: Request trace identifier.
        authenticated: Whether the request carries a verified identity. Stance is
            personal-preference data with no visibility gate of its own (mirrors
            ``MemoryService.query_stance_history``'s fail-closed default), so an
            unauthenticated request never fetches it.
        user_id: The caller (FRE-674): the stances are the caller's own.
    """
    if not memory_context or not authenticated:
        return
    entity_names = _entity_names_from_memory_context(memory_context)
    if not entity_names:
        return
    try:
        stances = await memory_adapter.get_current_stances(
            entity_names, trace_id=trace_id, authenticated=authenticated, user_id=user_id
        )
        memory_context.extend(_stance_context_items(entity_names, stances))
    except Exception:
        logger.exception("stance_enrichment_failed", trace_id=trace_id)
        return


async def _mark_corrected_episodes(
    memory_context: list[dict[str, Any]], user_id: UUID | None, trace_id: str
) -> None:
    """Add ``user_correction`` to each recalled episode of a turn that the user corrected (FRE-2016).

    The renderer shows the sentence after the old text. The read is one query for all episodes, it
    reads the rows of ``user_id`` only, and it fails open.

    Args:
        memory_context: The turn's memory items. Changed in place.
        user_id: The caller, or ``None`` (nothing is marked).
        trace_id: Request trace identifier.
    """
    from personal_agent.fact_check.memory_mark import (  # noqa: PLC0415
        corrections_by_turn,
        mark_sentence,
    )

    episodes = {
        str(item["conversation_id"]): item
        for item in memory_context
        if item.get("type") == "episode" and item.get("conversation_id")
    }
    for turn_id, entries in (
        await corrections_by_turn(user_id, episodes, trace_id=trace_id)
    ).items():
        episodes[turn_id]["user_correction"] = mark_sentence(entries)


async def _query_memory_for_intent(
    intent: IntentResult,
    user_message: str,
    memory_adapter: MemoryProtocol,
    trace_id: str,
    session_id: str,
    session_messages: Sequence[dict[str, Any]],
    user_id: UUID | None = None,
    authenticated: bool = False,
) -> tuple[list[dict[str, Any]] | None, dict[str, float], RecallDiscardReport, RecallStageReport]:
    """Query memory based on intent type.

    Args:
        intent: Classified intent result.
        user_message: The user's message.
        memory_adapter: Seshat protocol adapter.
        trace_id: Request trace identifier.
        session_id: Current session id for proactive retrieval.
        session_messages: Session history for topic proxy extraction.
        user_id: Authenticated user UUID for visibility scoping (FRE-229).
        authenticated: Whether the request carries a verified identity (FRE-229).

    Returns:
        Tuple of (memory context list or None, relevance scores keyed by item
        identity, discard report, stage report).

        **All three paths now supply a real relevance value, and each means something
        different by it.** Proactive returns its combined score (FRE-1004). Broad recall
        and entity match both return the serving reranker's score for every item they
        admit, plumbed to the boundary by FRE-1479 and FRE-1480 respectively — where the
        set was reranked at all. A path that established no relevance value returns no
        score for that item rather than a fabricated or defaulted one, and says so through
        the stage report below.

        An earlier revision of this paragraph said the broad-recall path "computes none
        and returns an empty mapping" (ADR-0125 D3 item 5). That was true when it was
        written and is now stale in both halves: FRE-1479 gave broad recall the reranker's
        score, and FRE-1480 replaced entity match's fused-rank map — ``(total - position)
        / total``, rank order rather than relevance — with the same reranker score.

        The fourth element is a :class:`RecallStageReport` (FRE-1476, ADR-0148 D1). It is
        COMPLETED only where this function has positive evidence the path ran to
        completion, and FAILED wherever a path, or an arm beneath it, reported that it did
        not. The caller composes it into the turn's status, where a report of anything but
        COMPLETED yields UNAVAILABLE — so a path that never reports cannot make the turn
        claim absence (D3).

        The third element is a :class:`RecallDiscardReport` (FRE-1060). Its ``discards``
        are populated whenever the proactive path ran, **including when it emitted
        nothing** — see the fall-through below — so the evidence record names the drops
        rather than reporting an absence. Its ``population`` is OFFERED **only** on the
        proactive-success path: every other path here truncates without reporting what it
        cut (broad recall via ``limit``, entity match via ``entity_names[:5]`` and
        ``limit=5``, and ``recall`` again internally), so claiming completeness for them
        would make the flag assert exactly the survivors-as-population reading it exists
        to prevent.
    """
    # Bound before the try so the exception handler below can still return whatever the
    # proactive path had already discarded (FRE-1060, confirmed code-review finding): a
    # downstream failure must not silently convert twelve named drops into "recall offered
    # nothing", which is the absence-vs-drop confusion this ticket closes and would fire on
    # exactly the turns most likely to be investigated.
    discards: ProactiveDiscards = ()
    # FRE-1476: bound before the try for the same reason `discards` is — the handler
    # below must report a failure, not a completed run that happened to find nothing.
    # FRE-1481: a list, not a single cause, so a resolution failure and a subsequent
    # proactive failure both survive rather than the second silently overwriting the
    # first — the evidence record should name every stage that failed, not just the
    # last one to report (`_arms_cause` one function above joins the same way).
    failure_causes: list[str] = []
    try:
        if not await memory_adapter.is_connected():
            logger.warning("memory_unavailable", trace_id=trace_id)
            return (
                None,
                {},
                RecallDiscardReport(),
                RecallStageReport(RecallOutcome.FAILED, "memory_not_connected"),
            )

        if intent.task_type == TaskType.MEMORY_RECALL:
            broad = await memory_adapter.recall_broad(
                entity_types=None,
                recency_days=90,
                limit=20,
                trace_id=trace_id,
                user_id=user_id,
                authenticated=authenticated,
                query_text=user_message,
                session_id=session_id,
            )
            # POST_SELECTION: recall_broad bounds its own read with `limit` and reports
            # nothing about what that cut. FRE-1479 adds the relevance gate's own drops to
            # the report — they are named, but the population still is not complete, so
            # the flag stays POST_SELECTION.
            broad_context, broad_scores, broad_discards = _format_broad_recall_context(broad)
            return (
                broad_context,
                broad_scores,
                RecallDiscardReport(broad_discards),
                # FRE-1480 fold-in: FRE-1479 routed its RECALL_RELEVANCE_UNAVAILABLE drops
                # into the discard report and stopped there, so a broad turn whose reranker
                # was silent still composed NOTHING_RELEVANT -- the false-absence claim its
                # own AC-4 named and D4 forbids. The same rule now binds both paths, since
                # leaving them to answer D4's no-score question differently would be worse
                # than the divergence this closes.
                _stage_report(
                    _arms_cause(broad.arms_failed)
                    or (None if broad.relevance_scored else RELEVANCE_UNAVAILABLE_CAUSE)
                    or _unavailable_cause(broad_discards)
                ),
            )

        # FRE-1041: both consumers below share one graph-anchored resolution. The
        # capitalisation heuristic this replaces could not see a lowercase subject, so
        # the entity path was never entered for most of what the owner actually
        # discusses; and it emitted sentence-initial stopwords ("What", "Only") as
        # entity names. Asking the graph which of its entities the message names fixes
        # both directions at once, and cannot invent a name the graph does not hold.
        resolution = await memory_adapter.resolve_message_entities(
            user_message,
            trace_id=trace_id,
            user_id=user_id,
            authenticated=authenticated,
        )
        entity_names = resolution.names
        # FRE-1481: held across the fall-through exactly as the proactive failure below
        # is — a resolution failure cannot be rescued into a completed run by whatever
        # runs after it, since neither proactive nor entity-match can establish what the
        # unresolved names would have gated.
        if resolution.failed:
            failure_causes.append(resolution.failure_cause or "entity_resolution_failed")

        # FRE-1060: populated *before* the emptiness test below, so the discards survive
        # the fall-through. A turn where every proactive candidate was discarded is exactly
        # the turn whose record most needs to name them, and binding this inside the
        # `if suggestions.candidates` arm would lose them precisely there. (The name is
        # bound above the `try` so the exception handler can return it too.)
        if settings.proactive_memory_enabled:
            suggestions = await memory_adapter.suggest_relevant(
                user_message=user_message,
                session_entity_names=list(entity_names),
                session_topic_hint=_session_topic_hint(session_messages),
                current_session_id=session_id,
                trace_id=trace_id,
                user_id=user_id,
                authenticated=authenticated,
                # FRE-1062: the same resolved names, but as *literal mentions* — the
                # session_entity_names copy above is merged with DB session entities
                # into the overlap subscore, while this one drives the admission pin.
                mentioned_entity_names=entity_names,
            )
            discards = tuple(
                (d.payload, d.relevance_score, d.drop_reason) for d in suggestions.discarded
            )
            # FRE-1476: held across the fall-through below. A proactive path that failed
            # cannot be rescued into a completed run by the entity-match path that follows
            # it — the turn still did not establish what the proactive population held.
            if suggestions.failed:
                failure_causes.append(suggestions.failure_cause or "proactive_recall_failed")
            # ADR-0148 D4 (FRE-1545): a proactive candidate the reranker gate could not
            # measure leaves the path unable to say what its population held. Held across
            # the fall-through like a failure, so every return below composes UNAVAILABLE
            # -- a fully discarded proactive result must not read as NOTHING_RELEVANT.
            if unavailable := _unavailable_cause(discards):
                failure_causes.append(unavailable)
            if suggestions.candidates:
                # FRE-1004: the payload is returned unchanged — the score rides a
                # sibling map rather than the item, so nothing the model sees or the
                # budget counts changes. Before this, relevance_score died here.
                scores = {
                    identity: c.relevance_score
                    for c in suggestions.candidates
                    if (identity := memory_item_identity(c.payload)[1])
                }
                # The only OFFERED claim in this function: the proactive path is the one
                # producer that accounts for every candidate its gates removed.
                return (
                    [c.payload for c in suggestions.candidates],
                    scores,
                    RecallDiscardReport(discards, CandidatePopulation.OFFERED),
                    _stage_report(",".join(failure_causes) if failure_causes else None),
                )

        # Entity-name matching for analysis and other task types (Slice 2). Reached
        # whenever proactive is disabled or returned no candidates, where the resolved
        # names are the sole gate on entity recall. The control flow here is unchanged —
        # only the discard report rides along, so a fully-discarded proactive result still
        # falls through to this path exactly as before. POST_SELECTION from here down:
        # `entity_names[:5]` and `limit=5` below both truncate without reporting what they
        # cut, and `recall` truncates again internally, so the record must not claim its
        # population is complete even though the proactive drops it carries are named.
        if not entity_names:
            return (
                None,
                {},
                RecallDiscardReport(discards),
                _stage_report(",".join(failure_causes) if failure_causes else None),
            )

        query = MemoryRecallQuery(
            entity_names=entity_names[:5],
            recency_days=30,
            limit=5,
            query_text=user_message,
            user_id=user_id,
            authenticated=authenticated,
        )
        # FRE-1775: the session id reaches the multi-query arm's paraphrase model call,
        # which writes no cost row without it.
        result = await memory_adapter.recall(query, trace_id=trace_id, session_id=session_id)
        context: list[dict[str, Any]] = []
        # ADR-0148 D4 (FRE-1480): this is the admission boundary for the entity-match path.
        # Before this it admitted on name resolution plus a 30-day window and computed no
        # relevance value at all, while its episodes carried `(total - position) / total`
        # -- fused rank wearing the score field. Both are now gated on the reranker's own
        # score, which the core already produced and `_multipath_query_memory` discarded.
        entity_scores: dict[str, float] = {}
        entity_discards: list[tuple[dict[str, Any], float | None, DropReason]] = []
        calibrated = _calibrated_reranker_model(ENTITY_MATCH_RELEVANCE_BOUND_FILE)
        # The bound is measured on reranker scores, so it describes only a reranked result.
        # The legacy single-path branch never reranks, by design rather than by degradation
        # -- gating it would reject every item on the strength of a number that never saw
        # them (FRE-1479's reasoning, kept). It establishes no relevance value either, so
        # D4's no-score rule applies and the turn is UNAVAILABLE: admitted, but not a
        # record the model may treat as complete.
        if not result.relevance_scored:
            logger.warning(
                "entity_match_relevance_bound_not_applicable",
                reason="multipath_recall_disabled",
                gate_armed=bool(
                    settings.entity_match_relevance_bound is not None
                    and settings.entity_match_relevance_gate_enabled
                ),
                entity_count=len(result.entities),
                episode_count=len(result.episodes),
                trace_id=trace_id,
            )

        def _admit(payload: dict[str, Any], raw: dict[str, Any]) -> bool:
            """Gate one item, recording its score or its drop. True when admitted."""
            verdict = (
                _relevance_verdict(
                    raw,
                    bound=settings.entity_match_relevance_bound,
                    gate_enabled=settings.entity_match_relevance_gate_enabled,
                    calibrated_model=calibrated,
                )
                if result.relevance_scored
                else None
            )
            raw_score = raw.get("relevance_score")
            numeric = (
                float(raw_score)
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
                else None
            )
            if verdict is not None:
                entity_discards.append((dict(raw), numeric, verdict))
                return False
            # The score rides a sibling map, never the rendered item -- ADR-0148 D6: "a
            # rendered item carries no score and no band" (FRE-1004's pattern).
            if numeric is not None and (identity := memory_item_identity(payload)[1]):
                entity_scores[identity] = numeric
            return True

        for entity in result.entities:
            # D4: derive freshness modifier from ADR-0042 access-tracking field
            raw_ts = entity.get("last_accessed_at")
            ent_last_accessed: datetime | None = None
            if isinstance(raw_ts, datetime):
                ent_last_accessed = raw_ts
            elif isinstance(raw_ts, str):
                try:
                    ent_last_accessed = datetime.fromisoformat(raw_ts)
                except ValueError:
                    ent_last_accessed = None

            entity_payload = {
                "type": "entity",
                "name": entity.get("name", "unknown"),
                "entity_type": entity.get("entity_type"),
                "description": entity.get("description"),
                "mention_count": entity.get("mention_count", 0),
                # FRE-1918: stored dates; absent stays absent.
                "first_seen": entity.get("first_seen"),
                "last_seen": entity.get("last_seen"),
                # D4: freshness modifier for downstream relevance scoring
                "freshness_modifier": _freshness_score_modifier(ent_last_accessed),
            }
            if _admit(entity_payload, entity):
                context.append(entity_payload)
        for ep in result.episodes:
            episode_payload = {
                "type": "episode",
                # FRE-1004: the episode's durable identity. The adapter supplies it
                # (protocol_adapter builds episodes with ``turn_id``) and this dict
                # dropped it, so every episode on this path was anonymous — and this
                # is the default path, since proactive_memory_enabled defaults False.
                # Without it the evidence record cannot name which episode was used,
                # and two episodes in one turn are indistinguishable.
                "conversation_id": ep.get("turn_id"),
                "user_message": ep.get("user_message"),
                # ADR-0125 D5: the "worst instance" — a digest-less episode
                # carries no assistant text on this shape at all (the episode
                # payload proactive.py builds has no assistant_response field;
                # restoring that is a separate, deeper gap than this marker fix).
                # 800 chars clears the re-derived p99 user-message length (400,
                # measured 2026-07-27 against agent-captains-captures-*, N=1864)
                # with margin, so this is a safety cap, not the dominant case.
                "summary": ep.get("summary") or mark_truncated(ep.get("user_message", ""), 800),
                "key_entities": ep.get("key_entities", []),
                # FRE-1918: the episode's own stored time.
                "timestamp": ep.get("timestamp"),
            }
            if ep.get("place"):
                # FRE-1884: the stored town and local time of the turn, only when they exist.
                episode_payload["place"] = ep["place"]
            if _admit(episode_payload, ep):
                context.append(episode_payload)
        # FRE-1480: the sibling map now carries each admitted item's **relevance value**,
        # not `result.relevance_scores`. That map holds the fused-rank sort key
        # `(total - position) / total`, which is rank order rather than a relevance
        # measure, and handing it on as the turn's scores is precisely what made this
        # path's evidence record read as though relevance had been established.
        return (
            (context if context else None),
            entity_scores,
            RecallDiscardReport((*discards, *entity_discards)),
            _stage_report(
                (",".join(failure_causes) if failure_causes else None)
                or _arms_cause(result.arms_failed)
                # D4's no-score rule. An unreranked set establishes no relevance value at
                # all, so the turn is UNAVAILABLE even though its items are admitted.
                or (None if result.relevance_scored else RELEVANCE_UNAVAILABLE_CAUSE)
                or _unavailable_cause(tuple(entity_discards))
            ),
        )

    except Exception:
        logger.exception("memory_query_failed", trace_id=trace_id)
        # `discards` is carried, not dropped: the proactive gates may already have removed
        # candidates before whatever failed here, and discarding that account would record
        # "recall offered nothing" for a turn that retrieved and gated a full population.
        return (
            None,
            {},
            RecallDiscardReport(discards),
            RecallStageReport(RecallOutcome.FAILED, "memory_query_failed"),
        )


async def assemble_context(
    user_message: str,
    session_messages: Sequence[dict[str, Any]],
    intent: IntentResult,
    memory_adapter: MemoryProtocol | None,
    trace_id: str,
    session_id: str = "",
    user_id: UUID | None = None,
    authenticated: bool = False,
) -> AssembledContext:
    """Assemble the full context for the primary agent.

    Combines session history, memory enrichment, and user message
    into a final message list. In Slice 1, skill loading and
    budget trimming are stubs.

    Args:
        user_message: The current user message.
        session_messages: Prior conversation history (OpenAI format).
        intent: Classified intent from Stage 4.
        memory_adapter: Seshat protocol adapter (None if unavailable).
        trace_id: Request trace identifier.
        session_id: Client session id for proactive memory session scoping.
        user_id: Authenticated user UUID for visibility scoping (FRE-229).
        authenticated: Whether the request carries a verified identity (FRE-229).

    Returns:
        AssembledContext with messages and metadata.
    """
    messages: list[dict[str, Any]] = []
    memory_context: list[dict[str, Any]] | None = None
    memory_scores: dict[str, float] = {}
    discard_report = RecallDiscardReport()
    # FRE-1476: no adapter means memory was never wired for this turn. The outcome stays
    # the default NOT_REPORTED, and a report that says nothing composes UNAVAILABLE
    # (ADR-0148 D3) — never absence, and never a status read off the item count.
    # FRE-1478: the cause is named so the turn-evidence record can tell this apart from
    # an arm that ran and failed (ADR-0148 D1) — both compose UNAVAILABLE, but the two
    # causes must not collapse into one value in the record.
    recall_report = RecallStageReport(cause="memory_not_wired")

    # Include session history
    messages.extend(session_messages)

    if memory_adapter is not None and is_probe_turn():
        # FRE-1886: a probe turn reads no memory. No query runs here, so the owner's facts cannot
        # reach the prompt. The cause names the skip, and the status composes UNAVAILABLE
        # (ADR-0148 D3), never "memory holds nothing". FRE-1895: the renderer keys on this
        # cause to say "not read by design" in place of "could not be reached".
        logger.info("context_memory_skipped_probe_turn", trace_id=trace_id)
        recall_report = RecallStageReport(cause=PROBE_TURN_CAUSE)
    # Query memory if adapter is available
    elif memory_adapter is not None:
        (
            memory_context,
            memory_scores,
            discard_report,
            recall_report,
        ) = await _query_memory_for_intent(
            intent=intent,
            user_message=user_message,
            memory_adapter=memory_adapter,
            trace_id=trace_id,
            session_id=session_id,
            session_messages=session_messages,
            user_id=user_id,
            authenticated=authenticated,
        )
        if memory_context is not None:
            await _enrich_with_stances(
                memory_context, memory_adapter, trace_id, authenticated, user_id
            )
        memory_context = await _inject_behavioural_stances(
            memory_context, memory_adapter, trace_id, authenticated, user_id
        )
        if memory_context:
            await _mark_corrected_episodes(memory_context, user_id, trace_id)

    # Add the current user message
    messages.append({"role": "user", "content": user_message})

    # Slice 1: simple token estimation (word count * 1.3)
    total_text = " ".join(get_text_content(m.get("content", "")) for m in messages)
    estimated_tokens = int(len(total_text.split()) * 1.3)

    logger.debug(
        "context_assembled",
        message_count=len(messages),
        has_memory=memory_context is not None,
        estimated_tokens=estimated_tokens,
        task_type=intent.task_type.value,
        trace_id=trace_id,
    )

    # ADR-0125 D3 item 5 (FRE-1004): record what recall offered *before* Stage 7 can
    # drop it.
    # FRE-1060: the candidates recall's own gates discarded ride here too. Without them
    # the record named only the survivors and reported them as the population — on the
    # melon turn, five of twelve. Two groups in construction order — offered, discarded —
    # each internally rank-ordered; every item carries its score, so global rank stays
    # recoverable by sorting. The completeness claim comes from the producing path, never
    # asserted here: only that path knows whether it reported its own drops.
    recall_candidates = (
        *build_recall_candidates(memory_context, memory_scores),
        *build_discarded_candidates(discard_report.discards),
    )

    # ADR-0148 D1/D2 (FRE-1476): classified *after* enrichment and stance injection, so
    # the count is of the list the renderer will actually be handed. The classifier is
    # what scopes the status to the recall layer — the standing behavioural stances
    # injected just above are in `memory_context` and are deliberately not counted, since
    # counting them would read POPULATED on nearly every authenticated turn.
    memory_status = MemoryStatusReport(
        recall=recall_report,
        admission=classify_recall_admission(memory_context),
    )
    # FRE-1120: one event per turn whose recall failed, so a failed recall is countable
    # without reading the evidence record. A real empty recall (NOTHING_RELEVANT) emits none.
    if recall_report.outcome is RecallOutcome.FAILED:
        logger.warning(MEMORY_RECALL_FAILED, trace_id=trace_id, cause=recall_report.cause)

    return AssembledContext(
        messages=messages,
        memory_context=memory_context,
        tool_definitions=None,  # Populated by executor's existing tool logic
        token_count=estimated_tokens,
        trimmed=False,  # Slice 1: no budget trimming
        recall_candidates=recall_candidates,
        candidate_population=discard_report.population,
        memory_status=memory_status,
    )
