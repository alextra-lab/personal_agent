"""Data models for memory graph."""

from datetime import datetime
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from personal_agent.memory.session_digest import SessionDigest
from personal_agent.memory.weight import KnowledgeWeight


class Visibility(str, Enum):
    """Memory node visibility scope (FRE-229 / ADR-0064 §D6).

    Stored as a plain string property on Neo4j nodes for cheap WHERE filtering.
    FRE-674: every writer marks a conversation (Turn, Session) ``private:<user_id>``; no
    writer gives ``group`` by itself. ``group`` stays readable on purpose (the owner's rule:
    a user reads ``group``, ``public`` and their own private nodes). A node with NO mark is
    not readable by anyone: a missing mark is a fault, not a permission.

    Attributes:
        PUBLIC: Visible to everyone, including unauthenticated CLI paths.
        GROUP: Visible to all CF Access authenticated users (the household/family).
        PRIVATE: Visible only to the owning user; serialized as "private:<user_id>".
    """

    PUBLIC = "public"
    GROUP = "group"
    PRIVATE = "private"


# The mark of a node that nobody can read: a write with no known user, and a turn that has no
# session. No caller has this id, and it never equals the empty id of an unauthenticated caller.
UNOWNED_MARK = "private:none"
_NIL_UUID = "00000000-0000-0000-0000-000000000000"


# The value that belongs to one conversation (FRE-674). A new conversation is ``private``; its
# user may choose ``group`` before the first message. After that the value is fixed.
ConversationVisibility = Literal["private", "group"]
DEFAULT_CONVERSATION_VISIBILITY: ConversationVisibility = "private"


def conversation_mark(visibility: str | None, user_id: UUID | str | None) -> str:
    """Return the graph mark of a conversation (FRE-674).

    Args:
        visibility: ``private`` or ``group``. ``None`` or any other value is ``private``
            (a missing value is never a permission).
        user_id: The user of the conversation.

    Returns:
        ``group`` when the conversation is shared and the user is known, ``private:<user_id>``
        for a private conversation, and :data:`UNOWNED_MARK` when the user is not known (the
        node is then readable by nobody, also in a group conversation).
    """
    mark = private_marker(user_id)
    if mark == UNOWNED_MARK:
        return mark
    return "group" if visibility == "group" else mark


def private_marker(user_id: UUID | str | None) -> str:
    """Return the visibility mark of a node that belongs to one user (FRE-674).

    Args:
        user_id: The user of the conversation. ``None``, an empty value and the nil UUID (the
            id that an old capture file without a user gets) are an unknown user.

    Returns:
        ``private:<user_id>``, or :data:`UNOWNED_MARK` when the user is not known (the node is
        then readable by nobody).
    """
    text = str(user_id).strip() if user_id is not None else ""
    if not text or text == _NIL_UUID:
        return UNOWNED_MARK
    return f"private:{text}"


class Entity(BaseModel):
    """An entity extracted from conversations."""

    name: str
    entity_type: str  # "Person", "Place", "Topic", "Concept", etc.
    description: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    embedding: list[float] | None = None
    coordinates: tuple[float, float] | None = None  # (latitude, longitude)
    geocoded: bool = False
    # Access tracking (FRE-161: KG Freshness)
    last_accessed_at: datetime | None = None
    access_count: int = 0
    last_access_context: str | None = (
        None  # "search", "context_assembly", "consolidation", "suggest_relevant", "tool_call"
    )
    first_accessed_at: datetime | None = None
    # D5: Knowledge confidence metadata (ADR-0047)
    weight: KnowledgeWeight = Field(default_factory=KnowledgeWeight)
    # FRE-229: visibility scope
    visibility: str = Visibility.PUBLIC
    # ADR-0115 D2: subject/ownership class, written as the Neo4j property `class`
    # (mirrors Claim.knowledge_class). None for callers outside the extraction
    # pipeline (e.g. gateway store_fact) that never classify the fact.
    knowledge_class: Literal["World", "Personal"] | None = None


class Relationship(BaseModel):
    """A relationship between entities or conversations."""

    source_id: str
    target_id: str
    relationship_type: str  # "DISCUSSES", "PART_OF", "SIMILAR_TO", "HAPPENED_BEFORE", etc.
    weight: float = Field(default=1.0, ge=0.0, le=1.0)
    properties: dict[str, Any] = Field(default_factory=dict)
    # Access tracking (FRE-161: KG Freshness)
    last_accessed_at: datetime | None = None
    access_count: int = 0
    last_access_context: str | None = (
        None  # "search", "context_assembly", "consolidation", "suggest_relevant", "tool_call"
    )
    first_accessed_at: datetime | None = None
    # FRE-229: visibility scope
    visibility: str = Visibility.PUBLIC


class Stance(BaseModel):
    """The owner's affect toward / mastery of a World concept (ADR-0098 D2).

    A Stance is a native ``HAS_STANCE`` edge inside Core — the owner ``:Person``
    (``is_owner=true``) to a World ``:Entity`` — never an entity or a description
    clause. It is provenance-bearing and temporally valid, so a changed stance
    supersedes the prior one (superseded ≠ deleted); supersession is keyed on the
    ``(owner, target)`` pair.

    Attributes:
        target: Name of the World concept the stance is about (an existing
            ``:Entity``; also emitted in the extractor's ``entities`` array).
        affect: Short sentiment/preference phrase ("loves the hybrid powertrain");
            empty when the stance is purely a mastery/skill level.
        mastery: Skill/learning level in [0.0, 1.0], or None for a pure preference.
        review_due: Spaced-repetition next-review time; None until a scheduler
            sets it (Stance lifecycle is ADR-0098 D4, out of this ticket's scope).
        trace_id: Originating capture's trace_id (provenance).
        session_id: Originating capture's session_id (provenance).
        source_type: Origin channel; "conversation" for extracted stances.
        asserted_by: Co-authorship (ADR-0098 D6, extended to Stance by FRE-1299) — "user"
            when the owner's own words ground the ``affect`` text, "agent" otherwise.
            Derived in Python from the captured turn, never self-reported by the
            extractor. Defaults to "agent", the untrusted tier.
        observed_at: Turn time — the authoritative bitemporal ordering axis.
        extracted_at: Wall-clock when extraction ran (forensics only).
    """

    model_config = ConfigDict(frozen=True)

    target: str
    affect: str = ""
    mastery: float | None = Field(default=None, ge=0.0, le=1.0)
    review_due: datetime | None = None
    trace_id: str | None = None
    session_id: str | None = None
    source_type: str = "conversation"
    asserted_by: str = "agent"
    observed_at: datetime
    extracted_at: datetime | None = None


class Claim(BaseModel):
    """A first-class, provenance-bearing, temporally-valid durable fact (ADR-0098 D2).

    Replaces first-write-wins for durable knowledge: a Claim's value can change.
    Stored as a ``:Claim`` node hung off the owner via ``HAS_FACT``. This ticket
    (FRE-638) feeds Personal situational facts; the model is class-agnostic so
    World facts can migrate onto it later.

    Attributes:
        content: The fact as one self-contained declarative sentence.
        knowledge_class: One of "Personal"/"World"/"Stance"/"System" (ADR-0098 D1);
            "Personal" for the situational facts this ticket wires.
        facet: Normalized slot key for the fact (e.g. "lease_end_date"), so
            supersession can group same-slot claims deterministically (FRE-712);
            "" when the extractor names none (falls back to embedding matching).
        update_kind: The extractor's contradiction signal — "new"/"correction"/
            "evolution" (FRE-712) — driving the correction-vs-evolution supersession
            label instead of a confidence-delta guess. Defaults to "new".
        confidence: Confidence in [0.0, 1.0], derived from the source channel *and*
            ``asserted_by`` (FRE-1020); the weight the correction path adjudicates on.
        trace_id: Originating capture's trace_id (provenance).
        session_id: Originating capture's session_id (provenance).
        source_type: Origin channel; "conversation" for extracted claims.
        asserted_by: Co-authorship (ADR-0098 D6) — "user" when the owner asserted the
            fact themselves, "agent" when the assistant asserted or inferred it. A
            *different axis* from ``source_type``, which records only the channel:
            every extracted claim arrives by conversation, so the channel cannot
            express who asserted it. Derived in Python from the captured turn, never
            self-reported by the extractor (ADR-0098 AC-9). Defaults to "agent" — the
            untrusted tier, equal to the pre-FRE-1020 constant.
        observed_at: Turn time — the authoritative bitemporal ordering axis
            (``valid_from`` is set from this at write time).
        extracted_at: Wall-clock when extraction ran (forensics only).
    """

    model_config = ConfigDict(frozen=True)

    content: str
    knowledge_class: str = "Personal"
    facet: str = ""
    update_kind: str = "new"
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    trace_id: str | None = None
    session_id: str | None = None
    source_type: str = "conversation"
    asserted_by: str = "agent"
    observed_at: datetime
    extracted_at: datetime | None = None


class RecalledPlace(BaseModel):
    """Where and when a recalled turn took place, as stored with the turn (FRE-1884).

    Read from the ``OCCURRED_AT`` edge of the turn. A field is ``None`` when the graph holds
    no value. The coordinates are private (FRE-230): they are excluded from ``model_dump``
    and from ``repr``, so they reach neither an API answer nor a log record.

    Args:
        town: Town name, or ``None``.
        country: Country name, or ``None``.
        local_time: Time of the turn in its own zone (ISO 8601 with offset), or ``None``.
        timezone: IANA zone that the request carried, or ``None``.
        latitude: Latitude of the place node. Private.
        longitude: Longitude of the place node. Private.
    """

    model_config = ConfigDict(frozen=True)

    town: str | None = None
    country: str | None = None
    local_time: str | None = None
    timezone: str | None = None
    latitude: float | None = Field(default=None, exclude=True, repr=False)
    longitude: float | None = Field(default=None, exclude=True, repr=False)


class TurnNode(BaseModel):
    """A single turn (one user message + one assistant response) in the memory graph.

    Stored with the Neo4j label ``Turn``. The ``turn_id`` equals the ``trace_id``
    for the originating request and is used as the deduplication key.
    """

    turn_id: str = Field(
        validation_alias=AliasChoices("turn_id", "conversation_id")
    )  # UUID as string — equals trace_id
    trace_id: str | None = None
    session_id: str | None = None
    sequence_number: int = 0  # Position within the session (1-indexed)
    timestamp: datetime
    summary: str | None = None
    user_message: str
    assistant_response: str | None = None
    key_entities: list[str] = Field(default_factory=list)
    properties: dict[str, Any] = Field(default_factory=dict)
    # FRE-229: visibility scope
    visibility: str = Visibility.PUBLIC
    # FRE-1884: where and when the turn took place. Filled by recall, not by the writer.
    place: RecalledPlace | None = None

    @property
    def conversation_id(self) -> str:
        """Backward-compatible alias for legacy callers/tests."""
        return self.turn_id

    @property
    def place_text_fields(self) -> dict[str, str]:
        """The stored town, country and local time of the turn, for text. Empty when none.

        Never holds a coordinate.
        """
        if self.place is None:
            return {}
        fields = {
            "town": self.place.town,
            "country": self.place.country,
            "local_time": self.place.local_time,
        }
        return {key: value for key, value in fields.items() if value}


# Backward-compatibility alias — remove once all callers use TurnNode
ConversationNode = TurnNode


class SessionNode(BaseModel):
    """A session grouping an ordered sequence of turns.

    Stored with the Neo4j label ``Session``. One Session per unique
    ``session_id`` in the captured turns.
    """

    session_id: str  # UUID as string — matches TurnNode.session_id
    started_at: datetime  # Timestamp of the first turn
    ended_at: datetime  # Timestamp of the last turn
    turn_count: int = 0
    dominant_entities: list[str] = Field(default_factory=list)
    # ADR-0124 (FRE-947): the FRE-347 prose summary. NO LONGER WRITTEN — superseded
    # by session_label + session_digest. Historical rows keep their value
    # deliberately: they are the only pre-correction corpus, and the minimum-turns
    # floor applies only to sessions summarised after ADR-0124 Phase 0 shipped,
    # discriminated by summary_generated_at. Read for legacy display only.
    session_summary: str | None = None
    # ADR-0124 D3 — the two artifacts, stored independently. The label is useful in
    # states where the digest is not: absent under the single-turn floor, and
    # withheld after a generation failure.
    session_label: str | None = None
    session_digest: SessionDigest | None = None
    # ADR-0124 D1 — derived freshness. Dirty is
    # `summary_generated_at IS NULL OR summary_generated_at < ended_at`; there is no
    # summary_dirty column, no revision counter and no Postgres migration, because
    # the lifecycle state lives in the same substrate as the artifact it describes.
    #
    # It means PROJECTION FRESHNESS, not "a digest exists": a session deliberately
    # skipped under the minimum-turns floor is a *completed* projection with an empty
    # result, so it advances. Only a failure leaves it behind.
    summary_generated_at: datetime | None = None
    # ADR-0124 terminal-failure rule. A session is excluded from the population
    # checks only when it carries BOTH a stored reason and an attempt count at or
    # above the retry limit — and only for a deterministic reason, since a budget
    # denial is transient by nature and never terminal.
    summary_failure_reason: str | None = None
    summary_attempt_count: int = 0
    # FRE-229: visibility scope
    visibility: str = Visibility.PUBLIC


class EntityNode(BaseModel):
    """An entity node in the graph."""

    entity_id: str
    name: str
    entity_type: str
    description: str | None = None
    interest_weight: float = Field(default=0.0, ge=0.0, le=1.0)  # How often user mentions this
    first_seen: datetime
    last_seen: datetime
    # FRE-1918: False when the node stored no ``first_seen`` / ``last_seen`` and the two
    # fields above hold the read time as a stand-in. Nothing may show them as a date then.
    dates_stored: bool = True
    mention_count: int = 0
    properties: dict[str, Any] = Field(default_factory=dict)
    # FRE-229: visibility scope
    visibility: str = Visibility.PUBLIC
    # ADR-0098 Amendment A6 / FRE-1347: the terminus of this entity's provenance chain.
    # 'provenanced' means a SOURCED_FROM edge reaches an external :Source; 'none' means it
    # doesn't (default -- the safe, fail-closed value when a caller hasn't threaded the
    # property through its Cypher).
    provenance_state: str = "none"
    # The distinct referents (URLs/document ids) of every :Source this entity is SOURCED_FROM,
    # when provenance_state == 'provenanced'. Empty when not threaded or not provenanced.
    source_referents: list[str] = Field(default_factory=list)
    # create_entity stamps USER_STATED_EXTRACTOR_SENTINEL here for a gateway store_fact
    # write (user-provided, no extraction); every other write path stamps a real model
    # identifier or a different sentinel. The entitlement gate (_entity_entitlement_of)
    # matches the sentinel exactly -- None (this field's default, and what a legacy or
    # not-yet-threaded read looks like) denies, it does not grant USER_STATED. Neo4j has
    # no persisted null, so "never set" and "explicitly None" are indistinguishable on
    # read, which is exactly why the check is a positive sentinel match, not an
    # absence check (ADR-0098 Amendment A6 / FRE-1347).
    extractor_model: str | None = None


class MemoryQuery(BaseModel):
    """Query parameters for memory retrieval."""

    entity_names: list[str] = Field(default_factory=list)
    entity_types: list[str] = Field(default_factory=list)
    relationship_types: list[str] = Field(default_factory=list)
    conversation_ids: list[str] = Field(default_factory=list)
    trace_ids: list[str] = Field(default_factory=list)
    max_depth: int = Field(default=3, ge=1, le=10)
    limit: int = Field(default=10, ge=1, le=100)
    min_interest_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    recency_days: int | None = None  # Only return conversations from last N days
    # FRE-658: an explicit caller-supplied HARD time window that survives the
    # ADR-0100 / ADR-0104 de-gate. None = no hard window (the automatic path, which
    # stays invariant to recency_days under the flags — ADR-0100 AC-1a); an int
    # re-applies a hard time bound on the de-gated recall paths (set only by the
    # memory_search tool when the caller passes an explicit positive recency_days).
    hard_recency_days: int | None = None
    # FRE-229: visibility scoping (chokepoint filter)
    user_id: UUID | None = None
    authenticated: bool = False


class RelevanceValue(BaseModel):
    """One item's relevance score and the component that produced it (ADR-0148 D4).

    The two travel together because a bound is calibrated against one component's score
    space and says nothing about another's -- FRE-695 measured reranker scales as
    "arbitrary and not comparable across arms". A score with no named producer cannot be
    compared against a bound at all, so the pair is the unit rather than the number.

    Attributes:
        score: The value the scorer produced, in that scorer's own space.
        model: The model identifier that produced it, as the serving configuration names
            it. Never a synthesised or defaulted name -- an unattributed score is not a
            relevance value, and the producer omits the pair entirely in that case.
    """

    model_config = ConfigDict(frozen=True)

    score: float
    model: str


class MemoryQueryResult(BaseModel):
    """Result of a memory query."""

    conversations: list[TurnNode] = Field(default_factory=list)
    entities: list[EntityNode] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)
    relevance_scores: dict[str, float] = Field(default_factory=dict)  # turn_id -> score
    relevance_values: dict[str, RelevanceValue] = Field(
        default_factory=dict,
        description=(
            "The relevance value of each scored item, for the admission boundary to gate "
            "on (ADR-0148 D4, FRE-1480). Distinct from `relevance_scores`, which stays "
            "the fused-rank sort key the service contract already publishes -- the two "
            "are different facts, and rank order is not a relevance measure. Keyed "
            "`entity:<name>` / `turn:<turn_id>`: `EntityNode.entity_id` is the entity's "
            "name and a turn's identity is its id, so the two spaces are not disjoint "
            "and an unnamespaced key would let one kind take another's provenance. An "
            "item no model scored is absent rather than present with a default."
        ),
    )
    relevance_scored: bool = Field(
        default=False,
        description=(
            "Whether the reranking branch produced this result (ADR-0148 D4, FRE-1480). "
            "False on every early return and on the legacy single-path branch, which "
            "never reranks -- a bound measured on reranker scores describes only a "
            "reranked set, so the consumer must be able to tell which it has. Defaults "
            "False so a path that says nothing cannot be read as having been scored."
        ),
    )
    arms_failed: list[str] = Field(
        default_factory=list,
        description=(
            "Recall arms, or resolution steps, that did not run to completion "
            "(ADR-0148 D1, FRE-1476). Empty conversations and entities are the same "
            "value for an honest empty recall and for a swallowed failure; this "
            "separates them."
        ),
    )
