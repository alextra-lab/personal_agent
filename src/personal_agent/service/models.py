"""Data models for service layer."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from personal_agent.config.seshat_effort import EffortLevel
from personal_agent.llm_client.message_content import MessageContent
from personal_agent.memory.models import ConversationVisibility


class Base(DeclarativeBase):
    """SQLAlchemy declarative base for all ORM models."""


# ============================================================================
# User Identity (inbound CF Access identity — ADR-0064)
# ============================================================================


class UserModel(Base):
    """SQLAlchemy model for the users table.

    Populated automatically on first authenticated request via CF Access.
    user_id is the durable FK used for ownership; email may be updated if
    the CF Access email changes.
    """

    __tablename__ = "users"

    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ============================================================================
# Pydantic Models (API/Validation)
# ============================================================================


class SessionCreate(BaseModel):
    """Request to create a new session."""

    channel: str | None = None
    mode: str = "NORMAL"
    metadata: dict[str, Any] = Field(default_factory=dict)
    # ADR-0157 D2: the level the new session stores; None stores default_level explicitly.
    seshat_effort: EffortLevel | None = None
    # FRE-674: the value of the new conversation; None stores 'private'.
    visibility: ConversationVisibility | None = None


class SessionUpdate(BaseModel):
    """Request to update session."""

    mode: str | None = None
    channel: str | None = None
    metadata: dict[str, Any] | None = None
    messages: list[dict[str, Any]] | None = None


class SessionSelectionUpdate(BaseModel):
    """Request to change a session's server-owned model selection (ADR-0121 §4).

    The canonical write path for the model picker that replaces the Path pill.
    ``role`` must be an ``open`` role and ``deployment_key`` a valid,
    kind-compatible catalog entry — rejected server-side otherwise (§6).
    """

    role: str = "primary"
    deployment_key: str


class SessionEffortUpdate(BaseModel):
    """Request to change a session's Seshat effort level (ADR-0157 D2).

    The level is one of the three presets. Any other value is refused with 422 before the
    session is read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    seshat_effort: EffortLevel


class SettingOverrideUpdate(BaseModel):
    """Request to store a settings override (FRE-1722). The endpoint validates the value."""

    model_config = ConfigDict(frozen=True)

    parameter: str
    value: JsonValue


class ConstraintPreferenceUpdate(BaseModel):
    """Request to set a standing constraint governance preference (ADR-0076).

    ``preferred_action`` must be the literal ``always_pause`` or a valid stable
    ``action_id`` for the named constraint; the endpoint validates it against
    the action-ID registry.
    """

    constraint_name: str
    preferred_action: str


class LocationPreferenceUpdate(BaseModel):
    """Request to update location consent and client coordinates (FRE-230).

    Latitude/longitude are bounded to valid WGS84 ranges so malformed input is
    rejected at the API boundary before it can reach the Neo4j ``point()`` call.
    """

    consent_enabled: bool | None = None
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    timezone: str | None = None


class SessionResponse(BaseModel):
    """Session data returned by API."""

    session_id: UUID
    created_at: datetime
    last_active_at: datetime
    mode: str
    channel: str | None
    metadata: dict[str, Any] = Field(validation_alias="metadata_", serialization_alias="metadata")
    messages: list[dict[str, Any]]
    primary_model_at_creation: str | None = None
    model_config_path: str | None = None
    # ADR-0098 D4/D6 (FRE-860) — retention soft-prune tombstone. Non-null
    # means messages were cleared by the retention sweep; without this a
    # purged session is indistinguishable from a genuinely empty/new one.
    purged_at: datetime | None = None

    class Config:  # noqa: D106
        """Pydantic configuration."""

        from_attributes = True


class Message(BaseModel):
    """A single message in conversation."""

    role: str  # 'user', 'assistant', 'system', 'tool'
    content: MessageContent
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)


# ============================================================================
# Metrics Models
# ============================================================================


class MetricWrite(BaseModel):
    """Request to write a metric."""

    metric_name: str
    metric_value: float
    unit: str | None = None
    trace_id: UUID | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class MetricQuery(BaseModel):
    """Query parameters for metrics."""

    metric_name: str | None = None
    trace_id: UUID | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    limit: int = 1000


class MetricResponse(BaseModel):
    """Single metric response."""

    id: int
    timestamp: datetime
    trace_id: UUID | None
    metric_name: str
    metric_value: float
    unit: str | None
    tags: dict[str, str]

    class Config:  # noqa: D106
        """Pydantic configuration."""

        from_attributes = True


class MetricStats(BaseModel):
    """Statistical summary of metrics."""

    metric_name: str
    count: int
    min_value: float
    max_value: float
    avg_value: float
    p50_value: float | None = None
    p95_value: float | None = None


# ============================================================================
# SQLAlchemy Models (Database)
# ============================================================================


class SessionModel(Base):
    """SQLAlchemy model for sessions table."""

    __tablename__ = "sessions"

    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="NORMAL")
    channel: Mapped[str | None] = mapped_column(String(50), nullable=True)
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB, default=dict)
    messages: Mapped[list[Any] | None] = mapped_column(JSONB, default=list)
    # ADR-0074 (FRE-376) — row-level model attribution. NULL on historical
    # rows; populated for every new session by SessionRepository.create.
    primary_model_at_creation: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_config_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # ADR-0079 (FRE-416) — server-authoritative execution profile. Explicit
    # stored value ('local' | 'cloud'); never a silent request-time fallback.
    execution_profile: Mapped[str] = mapped_column(
        String(50), nullable=False, default="local", server_default="local"
    )
    # ADR-0098 D4/D6 (FRE-860) — retention soft-prune tombstone. NULL = not yet
    # purged; set by the scheduled retention sweep, cleared on resume (any
    # write to messages via append_message/update).
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # FRE-1040 / ADR-0075 — per-session allocator for session_events.seq. The
    # transport client dispatches only a contiguous run per session, so the
    # numbers cannot come from a sequence shared across sessions.
    last_event_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # ADR-0156 A5.4 (FRE-1595) — skill-provided tools revealed in this session. Written only
    # by SessionRepository.add_revealed_tools; SessionUpdate has no field for it.
    revealed_tools: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )
    # ADR-0157 D2 (FRE-1622) — the session's Seshat effort level. Every creation path
    # writes it explicitly; the server default only backfills pre-migration rows. The
    # database checks the three values (ck_sessions_seshat_effort).
    seshat_effort: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="standard"
    )
    # FRE-674 — the value of the conversation: 'private' (default) or 'group'. Written once, at
    # creation; no update model has a field for it. The database checks the two values
    # (ck_sessions_visibility).
    visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default="private", server_default="private"
    )


class MetricModel(Base):
    """SQLAlchemy model for metrics table."""

    __tablename__ = "metrics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trace_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    metric_name: Mapped[str] = mapped_column(String(100), nullable=False)
    metric_value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    tags: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=dict)


# ============================================================================
# Cost Check Gate (ADR-0065 — FRE-303)
#
# ORM views over the gate's four tables. The gate primitive itself
# (cost_gate/) uses raw asyncpg for the SELECT … FOR UPDATE hot-path —
# matches the cost_tracker.py raw-pool pattern. These ORM models exist for
# consumers that need to read or write attempts (FRE-307 telemetry) and for
# admin / audit tooling.
# ============================================================================


class BudgetPolicyModel(Base):
    """SQLAlchemy model for the budget_policies table.

    Layered cap definitions keyed by (user_id, time_window, provider, role).
    v1 only populates the unscoped (user_id NULL, provider NULL) rows;
    columns exist from day 1 so v2 per-user / per-provider caps drop in
    without migration.
    """

    __tablename__ = "budget_policies"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    time_window: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    cap_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "time_window",
            "provider",
            "role",
            name="budget_policies_user_id_time_window_provider_role_key",
        ),
    )


class BudgetCounterModel(Base):
    """SQLAlchemy model for the budget_counters table.

    The row that ``SELECT … FOR UPDATE`` locks during reservation. ``window_start``
    is normalised to UTC midnight (daily) or UTC Monday midnight (weekly) so
    windows roll automatically without a cron job.
    """

    __tablename__ = "budget_counters"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    time_window: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    running_total: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "time_window",
            "provider",
            "role",
            "window_start",
            name="budget_counters_user_id_time_window_provider_role_window_start_key",
        ),
    )


class BudgetReservationModel(Base):
    """SQLAlchemy model for the budget_reservations table.

    Status enum: ``active`` | ``committed`` | ``refunded`` | ``expired``.
    ``expires_at`` is ``created_at + 90s``; the reaper sweeps active rows past
    their TTL on a 30s cadence and refunds them to the counter.
    """

    __tablename__ = "budget_reservations"

    reservation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    counter_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("budget_counters.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False)
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trace_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    session_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    task_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # Every budget_counters id that reserve() incremented (migration 0036, FRE-1690).
    # NULL on rows written before the migration.
    counter_ids: Mapped[list[int] | None] = mapped_column(ARRAY(BigInteger), nullable=True)


# ============================================================================
# Artifact substrate (ADR-0069 / FRE-227)
#
# Metadata canon for every byte-string parked in R2. Bytes live in R2 keyed
# by r2_key; this table is the source of truth for ownership, type, and
# (for notes) the pgvector embedding used by notes_search. The vector
# column is intentionally omitted from the ORM model — embedding writes and
# vector-distance reads happen via raw SQL through ``text()`` so the ORM
# never touches the ``vector(1024)`` type.
# ============================================================================


class ArtifactModel(Base):
    """SQLAlchemy view over the artifacts table.

    Used by the gateway's ``/internal/artifacts/{id}`` resolve endpoint and
    by future metadata-only consumers. Writes happen via raw SQL elsewhere
    because they include the pgvector embedding column.
    """

    __tablename__ = "artifacts"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    session_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.session_id"),
        nullable=True,
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    r2_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # tags TEXT[] and embedding vector(1024) are managed at the SQL layer.
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # FRE-369: TRUE while the browser upload is in-flight; FALSE once /complete fires.
    upload_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


# ============================================================================
# WebSocket session event buffer (ADR-0075 / FRE-388)
#
# Durable, Postgres-sequenced buffer for AG-UI transport events.
# On reconnect the client sends last_seq; server replays seq > last_seq.
# ============================================================================


class SessionEventModel(Base):
    """SQLAlchemy model for the session_events table."""

    __tablename__ = "session_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.session_id"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="session_events_session_id_seq_key"),
    )


class UserConstraintPreferenceModel(Base):
    """SQLAlchemy model for the user_constraint_preferences table (ADR-0076).

    Standing per-user preferences for harness constraint pauses. A missing row
    for a (user, constraint) pair means ``always_pause``. ``preferred_action``
    holds a stable ``action_id`` (e.g. ``continue_10``) or the literal
    ``always_pause`` — never a display label.
    """

    __tablename__ = "user_constraint_preferences"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    constraint_name: Mapped[str] = mapped_column(Text, primary_key=True)
    preferred_action: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now
    )
    source_session_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)


class SettingsOverrideModel(Base):
    """SQLAlchemy model for the settings_overrides table (FRE-1722).

    One row is one parameter that the owner edited. The row wins over the config file. Removing
    it restores the file value. ``parameter`` is the settings menu row name.
    """

    __tablename__ = "settings_overrides"

    parameter: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SettingsEditAuditModel(Base):
    """SQLAlchemy model for the settings_edit_audit table (FRE-1722).

    One row for each accepted edit and each Clear, of an override or a saved choice.
    ``changed_by`` has no foreign key, so a record outlives its user row.
    """

    __tablename__ = "settings_edit_audit"

    audit_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    changed_by: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    parameter: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    old_value: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True)
    new_value: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True)


class SessionModelSelectionModel(Base):
    """SQLAlchemy model for the session_model_selections table (ADR-0121 §4 / FRE-917).

    Session-scoped model selection state — the server-authoritative store that
    replaces the execution-profile "Path" as the source of truth for which model
    a role runs (ADR-0079's invariants inherited verbatim). One row per
    ``(session_id, role)`` naming a deployment key from the catalog.

    In T2 only ``role='primary'`` is populated (the sole standing user-selectable
    role); the table is keyed generally so per-build (``artifact_builder``,
    ADR-0122) and orchestrator-chosen roles can layer in later. A missing row for
    a role means "resolve through the role's configured binding default" — the
    fail-closed default the guardrail (ADR-0121 §6) falls back to.

    Ownership is enforced through the session, not a column here: the write API
    resolves the CF-Access user, scopes the session read to that ``user_id``
    (404 on mismatch), then upserts — so a bearer token cannot mutate another
    user's selection. ``ON DELETE CASCADE`` ties rows to the session lifecycle.
    """

    __tablename__ = "session_model_selections"

    session_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[str] = mapped_column(Text, primary_key=True)
    deployment_key: Mapped[str] = mapped_column(Text, nullable=False)
    # server_default mirrors init.sql / migration 0020's ``DEFAULT NOW()`` so a
    # table created by ``Base.metadata.create_all`` (init_db on startup) carries
    # the same DDL default. Without it, if the app boots before the migration
    # runs, ``create_all`` makes the columns NOT NULL with no server default and
    # the migration's ``CREATE TABLE IF NOT EXISTS`` no-ops — then its backfill
    # INSERT (which omits these columns) would raise a NOT NULL violation.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )


class SessionToolExchangeModel(Base):
    """SQLAlchemy model for the session_tool_exchanges table (FRE-1990).

    One row for each turn of a session that used a tool whose result a later turn may read.
    ``messages`` holds whole pairs only: an assistant message with its tool calls and the tool
    messages that answer them. ``evicted_at`` is set when the history limit first replaced the
    results of the row by a short stub. The row goes with its session (ON DELETE CASCADE).
    """

    __tablename__ = "session_tool_exchanges"

    session_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )
    messages: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    evicted_calls: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )


class ConsolidationAttemptModel(Base):
    """SQLAlchemy model for the consolidation_attempts table.

    Per-attempt telemetry for entity-extraction / promotion retries (D6).
    ``outcome`` enum: ``success`` | ``budget_denied`` | ``model_error`` |
    ``extraction_returned_fallback`` | ``transient_failure`` | ``dead_letter``.
    ``denial_reason`` is set when ``outcome='budget_denied'``: ``cap_exceeded``
    | ``policy_violation`` | ``reservation_failed`` | ``provider_error``.
    """

    __tablename__ = "consolidation_attempts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trace_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    denial_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "trace_id",
            "attempt_number",
            "role",
            name="consolidation_attempts_trace_id_attempt_number_role_key",
        ),
    )


class KgStatModel(Base):
    """SQLAlchemy model for the kg_stats table.

    Daily Neo4j -> Postgres projection of KG freshness/health metrics
    (FRE-1210 T6.1 / ADR-0042 / FRE-161). One row per (observed_at,
    metric_name, dimension). See migrations/0026_kg_stats.sql for the full
    column-width and uniqueness rationale.
    """

    __tablename__ = "kg_stats"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # server_default mirrors init.sql / migration 0026's ``DEFAULT NOW()`` --
    # see SessionModelSelectionModel's created_at/updated_at comment above for
    # why this matters if the app boots and calls create_all before the
    # migration has run.
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )
    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)
    dimension: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metric_value: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "observed_at",
            "metric_name",
            "dimension",
            name="kg_stats_observed_at_metric_name_dimension_key",
            postgresql_nulls_not_distinct=True,
        ),
    )


class GroundingComplianceObservationModel(Base):
    """SQLAlchemy model for the grounding_compliance_observations table.

    One row per **unconfounded** turn (ADR-0138 D5 / FRE-1284): verification ran, the turn
    contained at least one non-exempt span, and retrieval was not forced before generation.
    Pre-forced turns are absent by construction rather than filtered on read — a turn that
    followed a grounding retry was generated with its failures pointed out, so scoring it
    measures the enforcement rather than the model, and a stored pre-forced row is a row
    that could later be counted by mistake. Since ADR-0151 D5 only a retry marks a turn as
    forced; heavy enforcement no longer supplies sources before generation.

    See migrations/0029_grounding_compliance_observations.sql for the full rationale.
    """

    __tablename__ = "grounding_compliance_observations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # server_default mirrors init.sql / migration 0029's ``DEFAULT NOW()`` -- see
    # SessionModelSelectionModel's created_at comment for why this matters if the app
    # boots and calls create_all before the migration has run. The writer always passes
    # an explicit value: this is the *verification* instant, and the write is
    # backgrounded, so letting the default stand would record insertion lag as turn age
    # and weaken exactly the staleness guarantee the column feeds.
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )
    # The catalog deployment key that actually answered, never the role name: an
    # attachment-routed turn resolves to a different model than its role, and crediting
    # one model's turns to another buys a promotion with someone else's compliance.
    model_key: Mapped[str] = mapped_column(String(255), nullable=False)
    compliant: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # UNIQUE: one observation per turn. `_record_grounding` has a single call site and
    # only attempt 1 is ever eligible, so a second row for a trace is a defect rather
    # than a legitimate second observation -- and the writer's ON CONFLICT DO NOTHING
    # makes a replay idempotent instead of inflating the numerator.
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)


class GroundingEnforcementStateModel(Base):
    """SQLAlchemy model for the grounding_enforcement_state table.

    ADR-0138 D5's enforcement selection (FRE-1285). One row per model catalog key.

    Selection remains keyed on the computed rate -- ``level`` is recomputed from the rate
    every turn and this row never overrides it. What is stored is what the rate cannot
    say: which level held when a reading lands inside the hysteresis band, and *when* the
    model was demoted, which is the only fact no later turn can reconstruct from the
    observations.

    See migrations/0030_grounding_enforcement_state.sql for the concurrency guard and for
    why the write is awaited rather than backgrounded.
    """

    __tablename__ = "grounding_enforcement_state"

    # The catalog deployment key, matching grounding_compliance_observations.model_key.
    # Primary key rather than a surrogate id: there is exactly one standing state per
    # model, and a table that could hold two is a table where a reader has to guess.
    model_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    # NULL means NEVER demoted -- not "demoted long ago". D5 gives the cooldown to a
    # demoted model, so a model that has never been light serves none.
    demoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The optimistic guard's comparison column: a write whose updated_at is not newer
    # than the stored one is discarded, so a slow turn holding a stale reading cannot
    # reset a cooldown a faster turn just stamped.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=datetime.now, server_default=func.now()
    )
