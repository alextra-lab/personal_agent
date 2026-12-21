"""Turn evidence contract primitives (ADR-0125 D3 items 5 and 6, plus D4 and D5).

The capture layer records a boolean and a count for memory recall
(``captains_log/capture.py``) and per-turn entity identities only in
``telemetry/compaction.py``, whose purpose is naming what a compaction *dropped*.
The system durably records which facts it discarded and not which facts it relied
on; this module supplies the missing half.

**The admission point**, defined once here and shared by both records, is the first
primary model call of a turn taken at its *provider-neutral wire form*::

    sanitise_messages([{"role": "system", "content": system_prompt}] + request_messages)[0]

which is the pair both LLM clients construct before dispatch
(``llm_client/client.py`` and ``llm_client/litellm_client.py`` perform the identical
prepend-then-sanitise pre-flight). Provider decoration downstream of that — the
Anthropic ``cache_control`` copy — is additive metadata and never removes content,
so the record does not vary by provider.

Admission is resolved **structurally**: identities are threaded from the renderer, the
inliner reports an explicit :class:`InlineOutcome`, and the wire form is checked for the
turn-context fence the executor itself writes. Nothing in the decision path searches
rendered prompt text for identifiers — ADR-0125 AC-3 rules that out, because rendered
content need not contain identifiers at all and identical text recurs across turns.

This module is deliberately free of ``personal_agent`` imports so the request gateway
can build candidate records without an import cycle.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TURN_CONTEXT_FENCE = "<turn_context>"
"""Opening fence the executor wraps per-turn volatile content in (ADR-0081 §D2).

Mirrors ``orchestrator/executor._TURN_CONTEXT_OPEN``. Duplicated rather than imported
to keep this module import-free; ``tests/personal_agent/captains_log/test_turn_evidence.py``
pins the two together.
"""

EVIDENCE_RECORD_KEYS: tuple[str, ...] = (
    "user_message",
    "assistant_response",
    "reasoning_trace",
    "tool_calls",
    "recalled_memory",
    "assembled_context",
    "identifiers",
    "model_and_params",
)
"""The eight records ADR-0125 D3 requires every turn to carry, in table order."""

_VOLATILE_TAIL_COMPONENTS: frozenset[str] = frozenset(
    {"skill_bodies", "artifact_builder_planning_note"}
)
"""Prompt components that ride the volatile block inlined into the user message.

They reach the model only when that block does, so the record filters them on the same
``block_reached_input`` rule ``skill_bodies`` already uses (FRE-1150). The assembler's own
component list is intentionally left alone: it describes what assembly produced, which is
what the ADR-0078 prompt identity means; only the *capture's* claim is narrowed to what
the model actually received.
"""

_MEMORY_COMPONENT = "memory_section"
"""The recalled-memory component. Since FRE-1360 it rides its own tool result, not the
fence, so the record filters it on ``memory_reached_input`` instead."""

_MAX_RECORDED_ASSERTION_CHARS = 2000
"""Bound on the recorded operator assertion (FRE-1150).

Generous against the ~450 chars the assertion renders to, but finite: it interpolates the
:Person name, and the capture must not become unbounded because a node holds a pathological
value.
"""


class EvidenceState(StrEnum):
    """Presence of one D3 evidence record on one turn.

    ``EMPTY`` and ``NOT_RECORDED`` are the distinction the contract exists to make:
    *"this turn called no tools"* must never be indistinguishable from *"this turn's
    tool calls were not recorded"*.
    """

    PRESENT = "present"
    EMPTY = "empty"
    NOT_RECORDED = "not_recorded"


class MemoryItemKind(StrEnum):
    """Kind of recalled item, which determines where its identity is read from."""

    ENTITY = "entity"
    EPISODE = "episode"
    SESSION = "session"
    # No producer emits this kind any more (FRE-1135 deleted the recall controller
    # that did). Kept as a member — not removed — because RecalledMemoryRecord.kind
    # is pydantic-validated on read: a historical TaskCapture persisted with
    # "kind": "session_fact" would fail validation and be silently discarded by
    # captains_log/capture.py's reconstruction path if this member were dropped.
    SESSION_FACT = "session_fact"
    STANCE = "stance"
    BEHAVIOURAL_STANCE = "behavioural_stance"
    UNKNOWN = "unknown"


class CandidateSource(StrEnum):
    """Which producer offered a candidate, which determines how admission resolves.

    ``MEMORY_CONTEXT`` items ride the turn's recalled-memory tool result (FRE-1360) and
    are subject to budget trimming, renderer caps, and that result reaching the wire. The sole member
    today, deliberately: a former second member, ``SESSION_FACT_SECTION``, resolved
    admission from a producer-supplied stamp instead of the wire form (FRE-1135) and
    was removed along with its producer. Any future source must resolve admission the
    same way ``MEMORY_CONTEXT`` does — grounded in ``rendered_identities`` /
    ``memory_reached_input`` — never from a bare flag.
    """

    MEMORY_CONTEXT = "memory_context"


class DropReason(StrEnum):
    """Why a recalled candidate did not reach the final serialized model input.

    The three original members describe losses *after* context assembly. The
    ``RECALL_*`` members (FRE-1060) describe losses *inside* the proactive recall path,
    which discards candidates before context assembly ever sees them — so before this
    they were not drops with a reason but absences from the population, and the record
    reported post-selection survivors as though they were everything recall offered.

    Each ``RECALL_*`` member maps 1:1 to one branch of
    ``memory.proactive.build_proactive_suggestions``. They are deliberately not folded
    together: which gate fired decides which remedy applies, and the melon turn was
    misdiagnosed precisely because one log line named a token budget when the ranked cap
    was the plausible cause and neither could be distinguished.
    """

    BUDGET_TRIMMED = "budget_trimmed"
    NOT_RENDERED = "not_rendered"
    ABSENT_FROM_FINAL_INPUT = "absent_from_final_input"

    # Proactive recall path gates (FRE-1060), in the order the path applies them. The
    # turn-id dedupe is deliberately absent: a duplicate row shares the kept row's
    # identity, so recording it here would state that a memory was dropped when that same
    # memory reached the model. A dedupe collapse is not a loss.
    #
    # RECALL_EMPTY_DESCRIPTION (FRE-1114) fires first, ahead of every other RECALL_*
    # gate: an entity with no description carries no usable content, so it must never
    # win the candidate-cap window, a mentioned-entity pin, the item cap, or the token
    # budget on relevance alone only to be filtered at the renderer with nothing left
    # to backfill the slot it burned.
    RECALL_EMPTY_DESCRIPTION = "recall_empty_description"
    # RECALL_RELEVANCE_BOUND (FRE-1477, ADR-0148 D4) fires next, ahead of the score
    # combination: a candidate with no entity overlap, no topic hit and an embedding term
    # below the calibrated bound carries no relevance evidence, and no amount of recency
    # may buy its admission. It is deliberately distinct from RECALL_SCORE_THRESHOLD --
    # that member says "the weighted sum came out low", which is a tuning question, while
    # this one says "the candidate was never relevant", which is a corpus question. Folding
    # them together would make a relevance rejection unreadable in the discard report.
    RECALL_RELEVANCE_BOUND = "recall_relevance_bound"
    # RECALL_RELEVANCE_UNAVAILABLE (FRE-1479, ADR-0148 D4) is the neighbouring but
    # different fact: RECALL_RELEVANCE_BOUND says "measured, and below the bound", while
    # this one says "never measured, or measured by something the bound does not
    # describe". A path in that condition has established nothing, so it may neither
    # admit the item nor report its absence -- D3's rule one level down.
    #
    # FRE-1545 adds the proactive path, for a candidate its reranker bound binds. It fires
    # on the broad-recall path when the reranker was disabled, when the response
    # omitted the item, when the call degraded to a passthrough whose scores are rank
    # order, and when a primary outage produced real scores from the *fallback* model,
    # whose scale the bound does not describe (FRE-695). Merging it into the bound member
    # would make a silently degraded reranker read as a corpus with nothing relevant in
    # it, which is the FRE-1170 pathology this separation exists to keep visible.
    RECALL_RELEVANCE_UNAVAILABLE = "recall_relevance_unavailable"
    RECALL_SCORE_THRESHOLD = "recall_score_threshold"
    RECALL_CANDIDATE_CAP = "recall_candidate_cap"
    RECALL_ITEM_CAP = "recall_item_cap"
    RECALL_SCORE_FLOOR = "recall_score_floor"
    RECALL_SCORE_GAP = "recall_score_gap"
    RECALL_ITEM_OVERSIZED = "recall_item_oversized"
    RECALL_TOKEN_BUDGET = "recall_token_budget"


class InlineOutcome(StrEnum):
    """What the volatile-block inliner did with the rendered block."""

    INLINED = "inlined"
    EMPTY_BLOCK = "empty_block"
    ALREADY_WRAPPED = "already_wrapped"
    NO_TARGET = "no_target"


def _text(value: object) -> str:
    """Return a stripped string for a scalar identity field, or ``""``."""
    if value is None:
        return ""
    return str(value).strip()


def mark_truncated(text: str, limit: int, *, unit: Literal["chars", "bytes"] = "chars") -> str:
    """Shorten ``text`` to ``limit``, embedding an explicit marker of what was cut.

    ADR-0125 D5 forbids silent truncation on any evidence path: content must be
    stored whole, or shortened with an explicit marker recording that it was
    shortened and by how much. This is that marker — the one shortening path
    ``scripts/check_evidence_truncation.py`` recognises as compliant, resolved
    by import binding rather than bare callee name, so a shadowed or unrelated
    function of the same name cannot suppress a real violation.

    Args:
        text: The text to shorten.
        limit: Maximum length in ``unit``. Text at or under this length is
            returned unchanged — no marker is appended for text that was never
            shortened.
        unit: ``"chars"`` counts Python string length; ``"bytes"`` counts
            UTF-8 encoded length, decoding the truncated head with
            ``errors="ignore"`` so a split multibyte sequence at the cut point
            never produces invalid output.

    Returns:
        ``text`` unchanged if it fits within ``limit``; otherwise the head of
        ``text`` plus a ``"...[truncated N <unit>]"`` marker naming exactly how
        much was cut.
    """
    if unit == "bytes":
        encoded = text.encode("utf-8")
        if len(encoded) <= limit:
            return text
        omitted = len(encoded) - limit
        head = encoded[:limit].decode("utf-8", errors="ignore")
        return f"{head}...[truncated {omitted} bytes]"

    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}...[truncated {omitted} chars]"


def memory_item_identity(item: object) -> tuple[MemoryItemKind, str]:
    """Return the kind and durable identity of one memory-context item.

    This is the single definition of identity for the evidence contract; every producer
    and every consumer resolves through it, so two capture surfaces cannot disagree about
    what an item is called. Entity identity is the *name* because the name is the property
    the knowledge graph merges entity nodes on, and is also what ``entity_id`` is set to
    (see ``memory/service.py``).

    Args:
        item: A memory-context item, normally a mapping. Non-mappings are tolerated.

    Returns:
        Tuple of (kind, identity). An unrecognised shape returns
        ``(MemoryItemKind.UNKNOWN, "")`` — the identity is never guessed, and an item
        whose identity is missing is still recorded rather than silently dropped.
    """
    if not isinstance(item, Mapping):
        return (MemoryItemKind.UNKNOWN, "")

    declared = _text(item.get("type")).lower()
    if declared == "entity":
        return (MemoryItemKind.ENTITY, _text(item.get("name")))
    if declared == "episode":
        return (
            MemoryItemKind.EPISODE,
            _text(item.get("conversation_id")) or _text(item.get("turn_id")),
        )
    if declared == "session":
        return (MemoryItemKind.SESSION, _text(item.get("session_id")))
    if declared == "session_fact":
        return (MemoryItemKind.SESSION_FACT, _text(item.get("source_turn")))
    if declared == "stance":
        # Namespaced, not the bare target name (ADR-0126 T1, FRE-1015): a stance and its
        # own target entity intentionally describe the same World concept, so a bare-name
        # identity would let one item's render satisfy the other's admission check in
        # the identity-inferred admission match (_positions_from_identities).
        target = _text(item.get("target"))
        return (MemoryItemKind.STANCE, f"stance:{target}" if target else "")
    if declared == "behavioural_stance":
        # Namespaced with its own prefix, distinct from "stance:" (ADR-0126 T2,
        # FRE-1017): a curated behavioural stance and a topic-scoped stance can
        # legitimately target the same World concept the same turn, and each must stay
        # independently admittable in the identity-inferred admission match.
        target = _text(item.get("target"))
        return (
            MemoryItemKind.BEHAVIOURAL_STANCE,
            f"behavioural_stance:{target}" if target else "",
        )

    # Undeclared shapes. The executor's entity-name-match recall path emits
    # ``conversation_id`` with no ``type`` key at all.
    for key, kind in (
        ("conversation_id", MemoryItemKind.EPISODE),
        ("turn_id", MemoryItemKind.EPISODE),
        ("session_id", MemoryItemKind.SESSION),
        ("name", MemoryItemKind.ENTITY),
    ):
        identity = _text(item.get(key))
        if identity:
            return (kind, identity)
    return (MemoryItemKind.UNKNOWN, "")


class RecallCandidateRecord(BaseModel):
    """One item recall offered for this turn, before admission is resolved.

    Attributes:
        kind: What the item is, per :func:`memory_item_identity`.
        identity: Durable identifier, empty when the producer supplied none.
        score: Relevance score where the producing path computes one, else None.
        source: Which producer offered it — decides how admission resolves.
        pre_drop_reason: Set when the producer itself discarded the candidate before
            context assembly (FRE-1060), naming the gate that removed it. Admission is
            then already decided and :func:`_resolve_admission` resolves it directly
            rather than testing it against the renderer — it never reached the renderer.
    """

    model_config = ConfigDict(frozen=True)

    kind: MemoryItemKind
    identity: str
    score: float | None = None
    source: CandidateSource = CandidateSource.MEMORY_CONTEXT
    pre_drop_reason: DropReason | None = None


class RecalledMemoryRecord(BaseModel):
    """One recalled item with its admission resolved against the final model input.

    Attributes:
        kind: What the item is.
        identity: Durable identifier, joinable to the claim record.
        score: Relevance score where one was computed.
        admitted: Whether the item reached the final serialized model input.
        drop_reason: Why it did not, when ``admitted`` is False; None otherwise.
    """

    model_config = ConfigDict(frozen=True)

    kind: MemoryItemKind
    identity: str
    score: float | None
    admitted: bool
    drop_reason: DropReason | None = None


class CandidatePopulation(StrEnum):
    """Whether a record's ``items`` name the population or only the survivors.

    The distinction the field exists to make (FRE-1060): a record holding five items,
    five admitted, is either a turn where recall genuinely offered five — or a turn where
    it offered twelve and seven were discarded before the record was built. Those are
    different facts and were indistinguishable, which made every conclusion drawn from an
    admission record a conclusion about survivors presented as one about recall.

    ``POST_SELECTION`` is the default so records written before FRE-1060 read back as
    what they truthfully are, rather than over-claiming completeness they never had.
    """

    OFFERED = "offered"
    POST_SELECTION = "post_selection"


class RecallAdmissionRecord(BaseModel):
    """D3 item 5 — what the turn actually relied on, and what it dropped.

    ``items`` holds **three groups in construction order**, and admission does not
    determine the grouping — a member of the first group can still be dropped, by the
    renderer or by the volatile block failing to land:

    1. the candidates that reached context assembly, in the order recall offered them
       (each may resolve to admitted or dropped);
    2. the candidates a producing path's own gates discarded, in their rank order;
    3. the session-fact candidates, which ride a system message rather than the memory
       block.

    So this is *not* one globally rank-ordered list and *not* admitted-first. Every item
    carries its ``score`` and the producing paths rank by score descending, so a reader
    needing true global rank recovers it by sorting; a reader wanting the admitted set must
    filter on ``admitted`` rather than take a prefix.

    Attributes:
        state: PRESENT when recall delivered at least one candidate into context assembly,
            EMPTY when it ran and delivered none. Deliberately **not** keyed on ``items``,
            which also holds producer discards — see :func:`build_turn_evidence`.
        candidate_count: Items recall offered — the population when
            ``candidate_population`` is OFFERED, the survivors when POST_SELECTION.
        admitted_count: Items that reached the final serialized model input. The dropped
            count is ``candidate_count - admitted_count``; no identity is ever recorded
            twice, so that arithmetic counts distinct memories.
        items: Every candidate, admitted or dropped. Never filtered.
        candidate_population: Whether ``items`` names every candidate the producing paths
            considered, or only those that survived their internal selection. OFFERED
            covers every *discard* those paths perform; it does not extend to a retrieval
            bound (a graph query's own ``top_k``), because a row never fetched cannot be
            named by a per-turn record at all.
        memory_state: The rendered ``MemoryStatus`` value (ADR-0148 D2, FRE-1478) — one of
            "populated", "nothing_relevant", "withheld" or "unavailable" — as a plain
            string rather than the enum, so this module stays free of a
            ``request_gateway`` import. Defaults to "unavailable", the weakest claim
            (D3), so a record built before this field existed reads back as the
            conservative state rather than an over-claim.
        memory_state_cause: The cause behind ``memory_state``, when one is known. The
            rendered vocabulary is deliberately four values; this is where the ADR's
            "more than four values are useful and harmless" recorded vocabulary lives —
            an arm failure and an unwired turn both render "unavailable" and must not
            collapse to the same cause here.
    """

    model_config = ConfigDict(frozen=True)

    state: EvidenceState
    candidate_count: int
    admitted_count: int
    items: list[RecalledMemoryRecord] = Field(default_factory=list)
    candidate_population: CandidatePopulation = CandidatePopulation.POST_SELECTION
    memory_state: str = "unavailable"
    memory_state_cause: str | None = None


class ContextMessageRecord(BaseModel):
    """One message of the final serialized model input, named rather than counted.

    Attributes:
        index: Position in the wire-form message list.
        role: OpenAI role.
        origin_trace_id: Trace of the turn that produced this message, when the message
            carries one. None for content synthesised inside the current turn — that
            content is recorded by the other evidence records rather than named here.
        timestamp: ISO timestamp the message was persisted with, when present.
        chars: Character length of the message's text content.
    """

    model_config = ConfigDict(frozen=True)

    index: int
    role: str
    origin_trace_id: str | None = None
    timestamp: str | None = None
    chars: int = 0


class AssembledContextRecord(BaseModel):
    """D3 item 6 — what the assembled context contained, at item-identity granularity.

    Deliberately *not* an extension of ``PROMPT_COMPONENT_TAXONOMY``: the finding this
    record answers is that category-level presence and absence is the wrong granularity,
    so a longer checklist of section names would not satisfy it. This names which
    conversation turns were in the window, which skill bodies were loaded, and which
    memory items were admitted.

    Attributes:
        state: PRESENT whenever the record was built.
        message_count: Messages in the final serialized model input.
        system_prompt_chars: Character length of the system prompt sent.
        conversation_slice: The window, message by message.
        skill_bodies: Names of the skill bodies loaded into the prompt.
        memory_identities: Identities of the memory items admitted.
        primary_call_index: Which primary call of the turn this describes — always the
            first, where context assembly's output is serialized.
        primary_call_count: How many primary calls the turn ultimately made. Stamped at
            capture time, since it is not knowable at the admission point. A reader needs
            it to interpret the record: it says plainly that this describes call 0 of N.
        prompt_component_ids: The prompt components that actually reached the model on
            this call, in assembly order (FRE-1150). Emitted to the logs since ADR-0078
            but absent from the capture, so the capture could not answer "what was in the
            prompt" at all. Volatile-tail components are filtered out when the block never
            reached the input, on the same rule and for the same reason as ``skill_bodies``.
        operator_identity: The name the operator component asserted, or None when no
            identity was resolved. Read from the same resolution the prompt used.
        operator_assertion: The operator stanza's identity claim and authority rule
            verbatim, bounded, or None. The capture stored only ``system_prompt_chars``,
            so a search of the corpus for any prompt string returned zero **by
            construction** — which is how "the stanza never rendered" became reachable
            from a correct reading. This is deliberately the assertion and not the whole
            stanza: it carries the entire mechanism while keeping the user's profile
            attributes (location, pronouns, role, languages) out of a text-indexed store.
    """

    model_config = ConfigDict(frozen=True)

    state: EvidenceState
    message_count: int
    system_prompt_chars: int
    conversation_slice: list[ContextMessageRecord] = Field(default_factory=list)
    skill_bodies: list[str] = Field(default_factory=list)
    memory_identities: list[str] = Field(default_factory=list)
    primary_call_index: int = 0
    primary_call_count: int = 1
    prompt_component_ids: list[str] = Field(default_factory=list)
    operator_identity: str | None = None
    operator_assertion: str | None = None

    @field_validator("operator_assertion")
    @classmethod
    def _bound_assertion(cls, value: str | None) -> str | None:
        """Bound the recorded assertion on the record itself, not at the caller.

        A cap enforced only in the builder is a cap any future writer can miss; making it
        a property of the model means the record cannot hold an unbounded value however
        it is constructed.
        """
        if value is None:
            return None
        return mark_truncated(value, _MAX_RECORDED_ASSERTION_CHARS)


class TurnEvidence(BaseModel):
    """Both D3 records for one turn, describing one named model call.

    Both halves are resolved against the same wire form so the record can never describe
    two different model calls.

    Attributes:
        recall: D3 item 5.
        assembled_context: D3 item 6, which also names the call both halves describe.
    """

    model_config = ConfigDict(frozen=True)

    recall: RecallAdmissionRecord
    assembled_context: AssembledContextRecord

    @property
    def primary_call_index(self) -> int:
        """Which primary call of the turn both records describe."""
        return self.assembled_context.primary_call_index

    @property
    def primary_call_count(self) -> int:
        """How many primary calls the turn made, when known."""
        return self.assembled_context.primary_call_count


def _content_chars(content: object) -> int:
    """Return the character length of a message content value.

    Handles the multimodal block list form without importing the LLM client, so this
    module stays dependency-free.

    Args:
        content: A message's ``content`` value — string, block list, or other.

    Returns:
        Character count of the text content, 0 when there is none.
    """
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, Sequence):
        total = 0
        for block in content:
            if isinstance(block, Mapping):
                total += len(_text(block.get("text")))
            elif isinstance(block, str):
                total += len(block)
        return total
    return len(str(content))


def _candidate_for(
    item: object,
    score: float | None,
    *,
    pre_drop_reason: DropReason | None = None,
) -> RecallCandidateRecord:
    """Build one candidate record from a memory-context item or a discarded payload.

    The single construction point for both builders below, so identity resolution and the
    record's shape cannot drift between the offered and the discarded halves of the same
    record — a divergence would put two different candidate shapes in one document.

    Args:
        item: A memory-context item or a producer payload of the same shape.
        score: Relevance score, or None where the producing path computed none.
        pre_drop_reason: The gate that already discarded this candidate, when one did.

    Returns:
        The candidate record.
    """
    kind, identity = memory_item_identity(item)
    return RecallCandidateRecord(
        kind=kind,
        identity=identity,
        score=score,
        source=CandidateSource.MEMORY_CONTEXT,
        pre_drop_reason=pre_drop_reason,
    )


def build_recall_candidates(
    memory_context: Sequence[object] | None,
    scores_by_identity: Mapping[str, float],
) -> tuple[RecallCandidateRecord, ...]:
    """Build candidate records for the memory items recall offered this turn.

    Called at context assembly, before budget trimming, so the candidates survive the
    drop that ``apply_budget`` performs and the drop becomes recordable.

    Args:
        memory_context: Memory-context items as assembled, or None.
        scores_by_identity: Relevance scores keyed by identity, for producing paths that
            compute one. Missing keys yield a None score rather than a fabricated value.

    Returns:
        One record per item, in assembly order. Empty when there is no memory context.
    """
    if not memory_context:
        return ()
    return tuple(
        _candidate_for(item, scores_by_identity.get(memory_item_identity(item)[1]))
        for item in memory_context
    )


def build_discarded_candidates(
    discards: Sequence[tuple[object, float | None, DropReason]],
) -> tuple[RecallCandidateRecord, ...]:
    """Build candidate records for items a producing path discarded (FRE-1060).

    The counterpart to :func:`build_recall_candidates`, for the candidates that never
    became memory context because the producer's own caps, budgets and thresholds removed
    them. Recording them is what turns a silent absence into a drop with a named gate.

    Takes plain triples rather than a producer's own model so this module stays free of
    ``personal_agent`` imports (see the module docstring) — the request gateway adapts its
    producer's shape at the call site.

    Args:
        discards: One ``(payload, score, reason)`` triple per discarded item. ``score`` is
            None where the gate fired before a score was computed, which is truthful
            rather than a fabricated zero.

    Returns:
        One record per discard, each carrying its ``pre_drop_reason`` so admission
        resolves directly. Empty when nothing was discarded.
    """
    return tuple(
        _candidate_for(payload, score, pre_drop_reason=reason)
        for payload, score, reason in discards
    )


def _wire_carries_volatile_fence(wire_messages: Sequence[object], user_message: str) -> bool:
    """Whether *this turn's* volatile fence survived into the final serialized input.

    Anchored on this turn's own user message, deliberately. The fence marker alone is
    not enough: prior turns' user messages carry fences of their own, persisted in
    session history, so a bare marker scan would let a previous turn's fence stand in
    for this one. A turn whose block was truncated away by the client's sanitiser
    (which can drop back to an earlier user turn when the persisted history holds an
    orphaned tool call) would then be recorded as having admitted memory it never sent.
    Over-claiming admission is the one failure this record must not have.

    Anchoring on the user's own text is a provenance check on a whole message, not the
    identifier-hunt through rendered content that ADR-0125 AC-3 rules out — the
    identities themselves still come from the renderer, never from this text.

    Attachment turns widen ``content`` to block form (a list of typed blocks); this
    joins the text of every ``type: text`` block (skipping image/document blocks,
    which carry no fence or user text) and runs the same anchor check against that
    joined text (FRE-1137 — the inliner's companion fix, otherwise this record would
    keep reading a fixed attachment turn as a drop forever).

    An image/document-only turn carries no user text to anchor on (``user_message``
    empty). For block-form content in that case, additionally require at least one
    non-text block in the candidate message before trusting it — without it, the scan
    could mistake an unrelated earlier fenced turn for the current (e.g. sanitiser-
    dropped) one and over-claim admission. This narrows, not eliminates, the
    empty-anchor gap: an earlier turn that is itself both fenced and still carries an
    attachment block remains indistinguishable, same as the dormant string-form case.

    Args:
        wire_messages: The final serialized message list.
        user_message: This turn's user message text.

    Returns:
        True when this turn's user message is present in the wire form and carries the
        fence. False when the user message cannot be located at all.
    """
    for message in reversed(wire_messages):
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, Mapping) and b.get("type") == "text"
            )
            if not user_message and not any(
                isinstance(b, Mapping) and b.get("type") != "text" for b in content
            ):
                continue
        else:
            continue
        if user_message and user_message not in text:
            continue
        return TURN_CONTEXT_FENCE in text
    return False


def _wire_carries_tool_result(wire_messages: Sequence[object], call_id: str | None) -> bool:
    """Whether this turn's harness tool result survived into the final serialized input.

    Anchored on the tool-call id, which carries this turn's trace id
    (:func:`~personal_agent.orchestrator.untrusted_channel.harness_call_id`), so a previous
    turn's memory result left in the history can never stand in for this one — the same
    provenance rule the fence check applies by anchoring on the user's own text. The
    sanitiser drops an orphaned tool result, so a result present in the wire form answers a
    call that is present too.

    Args:
        wire_messages: The final serialized message list.
        call_id: This turn's memory exchange id, or None when no exchange was appended.

    Returns:
        True when a ``role: "tool"`` message with this id is in the wire form.
    """
    if not call_id:
        return False
    return any(
        isinstance(message, Mapping)
        and message.get("role") == "tool"
        and message.get("tool_call_id") == call_id
        for message in wire_messages
    )


def _positions_from_identities(
    candidates: Sequence[RecallCandidateRecord], rendered_identities: Sequence[str]
) -> frozenset[int]:
    """Infer which candidates rendered from identity strings alone (first come, first served).

    A fallback for a caller that cannot say which candidate rendered. Rendered identities
    form a multiset: two candidates can share an identity (the empty identity, which every
    producer that supplied none yields, is shared by construction), and a plain membership
    test would admit every one of them once any single one rendered. Each rendered entry
    is therefore consumed by the **first** unresolved candidate of that identity, in
    candidate order.

    That is a guess, and it is right only when the renderer emitted the *first* of the
    same-identity candidates. The renderer does not promise that. It filters blank items
    and then applies its caps (FRE-1010), so it emits a subsequence, grouped by kind, and
    a blank earlier twin takes the slot of the later twin that rendered (FRE-1014). The
    identity strings carry no information that can tell the two apart. The executor
    therefore passes ``rendered_positions`` and does not use this function.

    Args:
        candidates: Every candidate, in the order ``build_turn_evidence`` received them.
        rendered_identities: Identities the renderer emitted.

    Returns:
        The indices into ``candidates`` that are taken to have rendered. Candidates that a
        producer already discarded never consume an entry: they never reached the renderer.
    """
    remaining: Counter[str] = Counter(rendered_identities)
    taken: set[int] = set()
    for index, candidate in enumerate(candidates):
        if candidate.pre_drop_reason is None and remaining[candidate.identity] > 0:
            remaining[candidate.identity] -= 1
            taken.add(index)
    return frozenset(taken)


def _resolve_admission(
    candidate: RecallCandidateRecord,
    *,
    memory_context_present: bool,
    rendered: bool,
    memory_reached_input: bool,
) -> RecalledMemoryRecord:
    """Resolve one candidate's disposition against the final serialized model input.

    ``rendered`` says whether *this candidate* reached the renderer's output. It is decided
    per candidate, by position (:func:`build_turn_evidence`), and never by a count that any
    candidate of the same identity can consume. Identity does not tell candidates apart:
    two can share one, and the renderer emits a subsequence of them (blank items are
    filtered before its caps apply), so the earlier of two twins may be the one that
    rendered nothing (FRE-1014).

    Args:
        candidate: The candidate to resolve.
        memory_context_present: Whether memory context survived budget trimming.
        rendered: Whether the renderer emitted this candidate.
        memory_reached_input: Whether this turn's recalled-memory tool result reached the
            wire form (FRE-1360).

    Returns:
        The candidate with its admission and drop reason resolved.
    """
    admitted: bool
    reason: DropReason | None

    if candidate.pre_drop_reason is not None:
        # Discarded by its own producer before context assembly (FRE-1060). Resolved
        # here without looking at ``rendered``: this candidate never reached the
        # renderer, so it cannot have rendered whatever position it holds.
        return RecalledMemoryRecord(
            kind=candidate.kind,
            identity=candidate.identity,
            score=candidate.score,
            admitted=False,
            drop_reason=candidate.pre_drop_reason,
        )

    if not memory_context_present:
        admitted, reason = False, DropReason.BUDGET_TRIMMED
    elif not rendered:
        admitted, reason = False, DropReason.NOT_RENDERED
    elif not memory_reached_input:
        admitted, reason = False, DropReason.ABSENT_FROM_FINAL_INPUT
    else:
        admitted, reason = True, None

    return RecalledMemoryRecord(
        kind=candidate.kind,
        identity=candidate.identity,
        score=candidate.score,
        admitted=admitted,
        drop_reason=reason,
    )


def build_turn_evidence(
    *,
    candidates: Sequence[RecallCandidateRecord],
    memory_context_present: bool,
    rendered_identities: Sequence[str],
    inline_outcome: InlineOutcome,
    wire_messages: Sequence[object],
    system_prompt: str,
    user_message: str = "",
    skill_bodies: Sequence[str],
    call_index: int,
    primary_call_count: int = 1,
    candidate_population: CandidatePopulation = CandidatePopulation.POST_SELECTION,
    prompt_component_ids: Sequence[str] = (),
    operator_identity: str | None = None,
    operator_assertion: str | None = None,
    memory_state: str = "unavailable",
    memory_state_cause: str | None = None,
    memory_result_call_id: str | None = None,
    rendered_positions: Collection[int] | None = None,
) -> TurnEvidence:
    """Build both D3 records for one turn from its final serialized model input.

    Args:
        candidates: Everything recall offered, including items the budget dropped.
        memory_context_present: Whether memory context survived budget trimming.
        rendered_identities: Identities the memory renderer actually emitted.
        inline_outcome: What the volatile-block inliner did.
        wire_messages: The final serialized message list (system message included).
        system_prompt: The system prompt sent on this call.
        user_message: This turn's user message, used to anchor the volatile block to
            this turn rather than to a fence a previous turn left in the history.
        skill_bodies: Names of the skill bodies loaded.
        call_index: Which primary call of the turn this describes.
        primary_call_count: Primary calls the turn made, when known.
        candidate_population: Whether ``candidates`` is the whole population the
            producing paths considered, or only their survivors. The caller knows this
            and the record must state it (FRE-1060); the default is the conservative
            claim, so a caller that does not pass it cannot over-claim completeness.
        prompt_component_ids: Components the assembler produced, in assembly order.
            Volatile-tail components are dropped from the record when the block never
            reached the model input.
        operator_identity: Name the operator component asserted, None when unresolved.
        operator_assertion: The operator stanza's identity claim and authority rule; the
            model bounds its length.
        memory_state: The rendered ``MemoryStatus`` value for this turn (ADR-0148 D2,
            FRE-1478), as a plain string. The default is the weakest claim, so a caller
            that does not pass it cannot over-claim completeness (D3).
        memory_state_cause: The cause behind ``memory_state``, when the caller has one —
            what the rendered vocabulary collapses and this record preserves.
        memory_result_call_id: The tool-call id of this turn's recalled-memory exchange
            (FRE-1360). Memory is admitted only when that tool result reached the wire.
            None — no exchange was appended — admits no memory.
        rendered_positions: Indices into ``candidates`` of the candidates the renderer
            emitted (FRE-1014). Identity cannot say which of two same-identity candidates
            rendered, because the renderer emits a subsequence of them, so a caller that
            knows passes this. The candidates that were offered to the renderer must then
            come first and in the renderer's input order, and the producer-discarded ones
            after them. None — a caller that cannot say — infers the positions from
            ``rendered_identities``: the first candidate of each identity takes each
            rendered entry (:func:`_positions_from_identities`). That inference is wrong
            exactly where a blank candidate precedes a rendered one of the same identity.

    Returns:
        A :class:`TurnEvidence` whose two halves describe the same model call.
    """
    rendered_set: frozenset[int] = (
        frozenset(rendered_positions)
        if rendered_positions is not None
        else _positions_from_identities(candidates, rendered_identities)
    )
    block_reached_input = inline_outcome is InlineOutcome.INLINED and _wire_carries_volatile_fence(
        wire_messages, user_message
    )
    # FRE-1360: recalled memory rides its own tool result, so its admission is that
    # result's arrival, never the fence's.
    memory_reached_input = _wire_carries_tool_result(wire_messages, memory_result_call_id)

    items = [
        _resolve_admission(
            candidate,
            memory_context_present=memory_context_present,
            rendered=index in rendered_set,
            memory_reached_input=memory_reached_input,
        )
        for index, candidate in enumerate(candidates)
    ]
    admitted_identities = [item.identity for item in items if item.admitted]

    # ``state`` is computed from the candidates that reached context assembly, NOT from
    # ``items`` (FRE-1060, on a confirmed code-review finding). The two were the same set
    # until this change added producer discards to ``items``; keying on ``items`` would
    # then make EMPTY effectively unreachable, because a turn that retrieved twelve rows
    # and discarded all twelve would read PRESENT. ``evidence_presence.recalled_memory``
    # inherits this field, and consumers filter it on EMPTY to enumerate turns where
    # recall delivered nothing to the model — exactly the melon-class failure. Keying on
    # the pre-drop candidates preserves that signal bit-for-bit while the discards stay
    # nameable in ``items``.
    delivered_any = any(c.pre_drop_reason is None for c in candidates)

    recall = RecallAdmissionRecord(
        state=EvidenceState.PRESENT if delivered_any else EvidenceState.EMPTY,
        candidate_count=len(items),
        admitted_count=len(admitted_identities),
        items=items,
        candidate_population=candidate_population,
        memory_state=memory_state,
        memory_state_cause=memory_state_cause,
    )

    slice_records = [
        ContextMessageRecord(
            index=index,
            role=_text(message.get("role")) if isinstance(message, Mapping) else "",
            origin_trace_id=(
                _text(message.get("trace_id")) or None if isinstance(message, Mapping) else None
            ),
            timestamp=(
                _text(message.get("timestamp")) or None if isinstance(message, Mapping) else None
            ),
            chars=_content_chars(message.get("content") if isinstance(message, Mapping) else None),
        )
        for index, message in enumerate(wire_messages)
    ]

    assembled = AssembledContextRecord(
        state=EvidenceState.PRESENT,
        message_count=len(slice_records),
        system_prompt_chars=len(system_prompt or ""),
        conversation_slice=slice_records,
        # Skill bodies ride the same volatile block as the memory section, so they are
        # gated on the same fact. Listing them when the block never landed would state
        # that the model was given skills it never saw — e.g. a vision turn, whose user
        # content is a block list rather than a string, which the inliner declines.
        skill_bodies=list(skill_bodies) if block_reached_input else [],
        memory_identities=admitted_identities,
        primary_call_index=call_index,
        primary_call_count=primary_call_count,
        prompt_component_ids=[
            c
            for c in prompt_component_ids
            if (c != _MEMORY_COMPONENT or memory_reached_input)
            and (block_reached_input or c not in _VOLATILE_TAIL_COMPONENTS)
        ],
        operator_identity=operator_identity,
        operator_assertion=operator_assertion,
    )

    return TurnEvidence(recall=recall, assembled_context=assembled)


def derive_evidence_presence(
    *,
    user_message: str,
    assistant_response: str | None,
    tool_results: Sequence[object],
    llm_call_count: int,
    turn_evidence: TurnEvidence | None,
    trace_id: str,
    session_id: str,
    user_id: object | None,
) -> dict[str, EvidenceState]:
    """State every one of the eight D3 records explicitly for this turn.

    ADR-0125 D3: an implicitly missing field is indistinguishable from a capture gap,
    which is precisely the failure the contract exists to prevent. Every key in
    :data:`EVIDENCE_RECORD_KEYS` is always present in the result.

    Args:
        user_message: The turn's user message.
        assistant_response: The turn's assistant response, if it produced one.
        tool_results: Recorded tool results for the turn.
        llm_call_count: Number of recorded model calls.
        turn_evidence: The built evidence record, or None when it was never built.
        trace_id: Turn trace identifier.
        session_id: Session identifier.
        user_id: Resolved user identity.

    Returns:
        Mapping of record key to its state. ``reasoning_trace`` is always
        ``NOT_RECORDED``: the capture model carries no reasoning field, and recording
        that gap explicitly is what makes it visible rather than assumed absent.
    """
    if turn_evidence is None:
        recalled = EvidenceState.NOT_RECORDED
        assembled = EvidenceState.NOT_RECORDED
    else:
        recalled = turn_evidence.recall.state
        assembled = turn_evidence.assembled_context.state

    identifiers = (
        EvidenceState.PRESENT
        if (_text(trace_id) and _text(session_id) and user_id is not None)
        else EvidenceState.NOT_RECORDED
    )

    return {
        "user_message": EvidenceState.PRESENT if _text(user_message) else EvidenceState.EMPTY,
        "assistant_response": (
            EvidenceState.PRESENT if _text(assistant_response) else EvidenceState.EMPTY
        ),
        "reasoning_trace": EvidenceState.NOT_RECORDED,
        "tool_calls": EvidenceState.PRESENT if tool_results else EvidenceState.EMPTY,
        "recalled_memory": recalled,
        "assembled_context": assembled,
        "identifiers": identifiers,
        "model_and_params": (EvidenceState.PRESENT if llm_call_count > 0 else EvidenceState.EMPTY),
    }


# ── The output side of the contract (ADR-0138, FRE-1282) ────────────────────────────


class GroundedSpanRecord(BaseModel):
    """One asserted span and what verification decided about it.

    Attributes:
        text: The span, citation markers removed and bounded.
        identifier: The citation identifier bound to it, or None when it carried none.
        outcome: The ``CheckOutcome`` member, as its string value. Kept as a plain string
            so this module — the evidence contract — does not depend on the grounding
            package, which depends on it.
        detail: The one-line reason, bounded.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    identifier: str | None
    outcome: str
    detail: str = ""

    @field_validator("text", "detail")
    @classmethod
    def _bound(cls, value: str) -> str:
        """Bound recorded text on the record itself, not at the caller."""
        return mark_truncated(value, _MAX_RECORDED_ASSERTION_CHARS)


class GroundingRecord(BaseModel):
    """What the turn **asserted**, and whether it was entitled to (ADR-0138).

    ADR-0125's contract records what recall *offered*, what was *admitted*, and why the
    rest *dropped* — the input side only. Nothing recorded what the turn asserted, which
    is the gap this closes: without it, "the model cited a source that did not support the
    claim" is not a question the corpus can be asked.

    The two failure families are counted **separately and deliberately**
    (ADR-0138 D3, FRE-1282 AC-6). ``unverifiable_count`` is a limit of our own normalizer;
    ``no_source_count`` is the turn genuinely having nothing to stand on. A wave of the
    first is a malfunction to fix, a wave of the second is the contract working — and a
    single blended counter would let either read as the other, which is precisely how "a
    wave of false refusals reads as honest not-knowing".

    Attributes:
        mode: The verification mode this turn ran under — ``off``, ``observe`` or
            ``enforce``. Recorded because a passing turn under ``observe`` and a passing
            turn under ``enforce`` are different facts.
        available: Whether verification ran at all. False means an extractor failure or a
            denied budget reservation, never that the turn verified cleanly.
        unavailable_reason: What prevented it, when it did not run.
        non_exempt_count: How many spans required a citation.
        passed_count: How many carried one that passed every gate.
        unverifiable_count: Failures our normalizer could not settle (AC-6).
        no_source_count: Failures where the turn had no admissible source (AC-6).
        source_not_entitled_count: How many of ``no_source_count`` failed specifically on
            entitlement (ADR-0138 D2, FRE-1299) rather than a missing or unresolved
            citation. A subset of ``no_source_count``, not a fourth failure family --
            the number that says whether ``enforce`` is safe to turn on for memory
            citations without hand-aggregating ``spans[].outcome``.
        degraded_extraction: Whether span extraction had to fail closed.
        entailment_checks: Inline D3(d) judge calls this turn made (ADR-0138, FRE-1286).
        entailment_latency_ms: What the inline entailment pass cost in wall-clock, or None
            when nothing escalated to it — which is the common turn.
        entailment_budget_exceeded: Whether that cost exceeded the configured budget.
            Recorded rather than acted on, so a latency regression on the entity-free
            predicate class is visible instead of being absorbed silently (FRE-1286 AC-5).
        attempts: Generation attempts this turn made under D4.
        retrieval_forced: Whether retrieval was forced before this generation. FRE-1285
            sets it; FRE-1284's metric excludes such turns from its denominator, since
            first-generation compliance measured under forcing measures the forcing.
        first_generation_compliant: Whether every non-exempt span passed on the first
            generation, with no D4 retry — FRE-1284's numerator.
        spans: The per-span verdicts.
    """

    model_config = ConfigDict(frozen=True)

    mode: str
    available: bool = True
    unavailable_reason: str | None = None
    non_exempt_count: int = 0
    passed_count: int = 0
    unverifiable_count: int = 0
    no_source_count: int = 0
    source_not_entitled_count: int = 0
    degraded_extraction: bool = False
    entailment_checks: int = 0
    entailment_latency_ms: float | None = None
    entailment_budget_exceeded: bool = False
    attempts: int = 1
    retrieval_forced: bool = False
    first_generation_compliant: bool = False
    spans: list[GroundedSpanRecord] = Field(default_factory=list)
