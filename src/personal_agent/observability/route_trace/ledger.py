"""Route-trace ledger durable write/read service (FRE-452 / ADR-0088 D6 sink 1).

The ledger is the **direct durable write** of the ADR-0088 observability contract: a
synchronous, bus-independent Postgres write (D8 — durability never depends on the bus).
It writes the seam-neutral :class:`RouteTraceRow` DTO (never an ``ExecutionContext``), so
the future ``observe_topology`` seam reuses this writer unchanged.

Identity is enforced per ADR-0074: a row without ``trace_id``/``session_id`` raises
:class:`MissingIdentityError` before any SQL runs, mirroring ``CostTrackerService``.

**Privacy:** ``user_message_preview`` is the only raw-stimulus field and is populated only
when the ``route_trace_store_preview`` gate is enabled (default off). When stored it lands
in Postgres and therefore in DB backups, replicas, and any pg log that echoes statements —
treat enabling the gate as widening the PII exposure surface accordingly. By default only a
SHA-256 pointer + counts are kept; the full stimulus stays in ``agent-captains-captures-*``
joinable by ``trace_id``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.config import settings
from personal_agent.exceptions import MissingIdentityError
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from personal_agent.observability.route_trace.types import (
    OrchestrationEvent,
    PlannerDecision,
    PlannerFailureReason,
    PlannerGateReason,
    RouteTraceRow,
)

log = structlog.get_logger(__name__)

# Column order shared by INSERT and SELECT round-trip. ``id``/``created_at`` defaults are
# handled by the table; ``created_at`` is written explicitly for deterministic read-back.
_INSERT_SQL = """
    INSERT INTO route_traces (
        trace_id, session_id, task_id, created_at, schema_version,
        user_message_chars, message_count, user_message_sha256, user_message_preview,
        task_type, complexity, intent_confidence, decomposition_strategy,
        decomposition_reason, degraded_stages, mode, channel, gateway_label,
        model_role, routing_history,
        tool_iteration_count, tools_used, skills_loaded,
        sub_agent_count, sub_agents, expansion_strategy,
        delegate_result_passed_to_synthesis,
        orchestration_event, pedagogical_outcomes, final_reply_chars,
        latency_total_ms, latency_breakdown,
        cost_live_usd, cost_authoritative_usd, cost_reconciled,
        input_tokens, output_tokens,
        fallback_triggered, error_type, error_class,
        effective_tool_iteration_ceiling, constraint_resolutions,
        planner_decision, planner_failure_reason, planner_deployment, planner_mode,
        planner_reasoning_chars, planner_duration_ms,
        planner_prompt_tokens, planner_completion_tokens, planner_input_chars,
        planner_gate_reason, conversation_history_chars, expansion_budget,
        synthesis_appended, first_token_ms,
        seshat_effort, primary_mode
    ) VALUES (
        $1, $2, $3, $4, $5,
        $6, $7, $8, $9,
        $10, $11, $12, $13,
        $14, $15, $16, $17, $18,
        $19, $20::jsonb,
        $21, $22, $23,
        $24, $25::jsonb, $26,
        $27,
        $28, $29::jsonb, $30,
        $31, $32::jsonb,
        $33, $34, $35,
        $36, $37,
        $38, $39, $40,
        $41, $42::jsonb,
        $43, $44, $45, $46,
        $47, $48,
        $49, $50, $51::jsonb,
        $52, $53, $54,
        $55, $56,
        $57, $58
    )
    ON CONFLICT (trace_id, task_id) DO NOTHING
"""

# All rows for a trace (FRE-517): the turn-level row (task_id NULL) first, then per-topology
# segment rows in chronological order. NULLS FIRST would sort segments by UUID lexically, not by
# time — ``(task_id IS NOT NULL)`` puts the NULL row first and keeps segments ``created_at``-ordered.
_SELECT_SQL = (
    "SELECT * FROM route_traces WHERE trace_id = $1 "
    "ORDER BY (task_id IS NOT NULL), created_at ASC, task_id ASC"
)

# Turn-level dashboards stay turn-level (FRE-517): ``task_id IS NULL`` excludes segment rows so
# the FRE-514 session view keeps one row per turn (a no-op for pre-FRE-517 data).
_SELECT_BY_SESSION_SQL = (
    "SELECT * FROM route_traces WHERE session_id = $1 AND task_id IS NULL "
    "ORDER BY created_at DESC LIMIT $2"
)

#: A viewer of the rows: the user who reads and whether that user is the deployment owner (FRE-2007).
#: A route-trace row has no ``user_id``. Its session says whose turn it was.
Viewer = tuple[UUID, bool]


def _viewer_sql(viewer: Viewer | None, param: int) -> str | None:
    """Return the SQL predicate that keeps the rows of one viewer (FRE-2007).

    A user reads the rows of the sessions that the user owns. The owner also reads the rows with
    no session and the rows of a session that no user owns (system rows). Nobody reads the rows of
    a session that another user owns.

    Args:
        viewer: The user and the owner flag, or ``None`` for a caller with no person behind it
            (server to server), which reads every row.
        param: The number of the SQL parameter that holds the user id.

    Returns:
        The predicate, or ``None`` when every row is allowed.
    """
    if viewer is None:
        return None
    if viewer[1]:
        return (
            f"(session_id IS NULL OR session_id NOT IN "
            f"(SELECT session_id FROM sessions WHERE user_id <> ${param}))"
        )
    return f"session_id IN (SELECT session_id FROM sessions WHERE user_id = ${param})"


# Deterministic "label-lie candidate" predicate (FRE-514): the gateway-declared expansion
# plan disagrees with what orchestration actually did — the "lying gateway label" gap
# (FRE-452). It is a *candidate* heuristic, not an authoritative classifier. Kept
# orthogonal to ``fallback_triggered`` (that path carries its own distinct
# ``orchestration_event`` value, so it never overlaps these clauses). Composed only from
# fixed identifiers/literals — no user input is interpolated, so it is injection-safe.
_LABEL_LIE_SQL = (
    "("
    "(decomposition_strategy IS NOT NULL AND decomposition_strategy <> 'single' "
    "AND orchestration_event = 'primary_handled') "
    "OR "
    "(decomposition_strategy = 'single' AND orchestration_event IN "
    "('delegate_called', 'delegate_result_used', 'delegate_result_discarded'))"
    ") "
    # ADR-0154 D6 / ADR-0152 D4: a planner that declined or failed returned the turn to the
    # tool loop on purpose, so the HYBRID label it was routed under is not a lie.
    # COALESCE keeps the exclusion two-valued: ``NULL IN (...)`` is NULL, and ``AND NOT NULL``
    # would drop every row that has no planner decision.
    "AND NOT (COALESCE(decomposition_reason, '') = 'planner_asked' "
    "AND COALESCE(planner_decision, '') IN ('declined', 'failed'))"
)


# ADR-0154 D6 (FRE-1512): the one post-insert write. Turn-level row only; first write wins.
_SET_FIRST_TOKEN_SQL = (
    "UPDATE route_traces SET first_token_ms = $2 "
    "WHERE trace_id = $1 AND task_id IS NULL AND first_token_ms IS NULL RETURNING *"
)


class RouteTraceLedger:
    """Postgres-backed durable store for per-turn route-trace rows."""

    def __init__(self) -> None:
        """Initialise the ledger (no connection until :meth:`connect`)."""
        self.pool: asyncpg.Pool | None = None
        self.db_url = _normalize_asyncpg_dsn(settings.database_url)

    async def connect(self) -> None:
        """Open the asyncpg connection pool (non-fatal on failure, mirrors cost tracker).

        Idempotent: a second call while already connected is a no-op, so a double-connect
        (e.g. the standalone gateway lifespan plus the main-service lifespan) cannot leak
        the first pool.
        """
        if self.pool is not None:
            return
        try:
            self.pool = await asyncpg.create_pool(
                self.db_url, min_size=1, max_size=5, command_timeout=10
            )
            log.info("route_trace_ledger_connected", database="postgresql")
        except Exception as e:
            log.error("route_trace_ledger_connection_failed", error=str(e), exc_info=True)
            self.pool = None

    async def disconnect(self) -> None:
        """Close the connection pool."""
        if self.pool:
            await self.pool.close()
            self.pool = None
            log.info("route_trace_ledger_disconnected")

    async def fetch_session_costs_by_trace(self, session_id: str) -> dict[str, float]:
        """Return ``{trace_id_str: SUM(cost_usd)}`` from ``api_costs`` for a session.

        Groups by ``trace_id`` so the projector can build its idempotent
        ``dict[trace_id, cost]`` without a bare ``SUM`` that would hide per-trace
        overwrite semantics (ADR-0092 §D2/§D4).

        Args:
            session_id: The session UUID as a string.

        Returns:
            Mapping of trace-id strings to their summed cost; empty on any failure.
        """
        if not self.pool:
            return {}
        try:
            sid = UUID(session_id)
        except ValueError:
            return {}
        rows = await self.pool.fetch(
            "SELECT trace_id, COALESCE(SUM(cost_usd), 0) AS cost "
            "FROM api_costs WHERE session_id = $1 GROUP BY trace_id",
            sid,
        )
        return {str(r["trace_id"]): float(r["cost"]) for r in rows}

    async def fetch_authoritative_cost(self, trace_id: UUID) -> tuple[float, int, int]:
        """Return ``SUM(cost_usd, input_tokens, output_tokens)`` from ``api_costs``.

        This is the ADR-0088 D3 authoritative cost for the turn (source of truth), read
        directly from the identity-enforced ``api_costs`` ledger.

        Args:
            trace_id: The turn trace identifier to aggregate.

        Returns:
            ``(cost_usd, input_tokens, output_tokens)``; zeros when no rows or no pool.
        """
        if not self.pool:
            return (0.0, 0, 0)
        row = await self.pool.fetchrow(
            """
            SELECT COALESCE(SUM(cost_usd), 0) AS cost,
                   COALESCE(SUM(input_tokens), 0) AS in_tok,
                   COALESCE(SUM(output_tokens), 0) AS out_tok
            FROM api_costs WHERE trace_id = $1
            """,
            trace_id,
        )
        if row is None:
            return (0.0, 0, 0)
        return (float(row["cost"]), int(row["in_tok"]), int(row["out_tok"]))

    async def write(self, row: RouteTraceRow) -> None:
        """Persist a route-trace row (idempotent on ``(trace_id, task_id)``).

        The conflict key is ``(trace_id, task_id)`` with ``NULLS NOT DISTINCT`` (ADR-0088
        seam): the turn-level write carries ``task_id=None`` and de-duplicates per turn,
        while future per-topology rows de-duplicate per ``(trace_id, task_id)``.

        Args:
            row: The fully-assembled route-trace DTO.

        Raises:
            MissingIdentityError: If ``trace_id`` or ``session_id`` is ``None`` (ADR-0074).
        """
        if row.trace_id is None or row.session_id is None:
            raise MissingIdentityError(
                f"route-trace write requires trace_id and session_id "
                f"(got trace_id={row.trace_id!r}, session_id={row.session_id!r})"
            )
        if not self.pool:
            log.warning("route_trace_ledger_not_connected", trace_id=str(row.trace_id))
            return

        ped = (
            None if row.pedagogical_outcomes is None else json.dumps(list(row.pedagogical_outcomes))
        )
        async with self.pool.acquire() as conn:
            await conn.execute(
                _INSERT_SQL,
                row.trace_id,
                row.session_id,
                row.task_id,
                row.created_at,
                row.schema_version,
                row.user_message_chars,
                row.message_count,
                row.user_message_sha256,
                row.user_message_preview,
                row.task_type,
                row.complexity,
                row.intent_confidence,
                row.decomposition_strategy,
                row.decomposition_reason,
                list(row.degraded_stages),
                row.mode,
                row.channel,
                row.gateway_label,
                row.model_role,
                json.dumps(list(row.routing_history)),
                row.tool_iteration_count,
                list(row.tools_used),
                list(row.skills_loaded),
                row.sub_agent_count,
                json.dumps(list(row.sub_agents)),
                row.expansion_strategy,
                row.delegate_result_passed_to_synthesis,
                row.orchestration_event,
                ped,
                row.final_reply_chars,
                row.latency_total_ms,
                json.dumps(row.latency_breakdown) if row.latency_breakdown is not None else None,
                Decimal(str(row.cost_live_usd)),
                Decimal(str(row.cost_authoritative_usd)),
                row.cost_reconciled,
                row.input_tokens,
                row.output_tokens,
                row.fallback_triggered,
                row.error_type,
                row.error_class,
                row.effective_tool_iteration_ceiling,
                json.dumps(list(row.constraint_resolutions)),
                row.planner_decision,
                row.planner_failure_reason,
                row.planner_deployment,
                row.planner_mode,
                row.planner_reasoning_chars,
                row.planner_duration_ms,
                row.planner_prompt_tokens,
                row.planner_completion_tokens,
                (
                    json.dumps(dict(row.planner_input_chars))
                    if row.planner_input_chars is not None
                    else None
                ),
                row.planner_gate_reason,
                row.conversation_history_chars,
                row.expansion_budget,
                row.synthesis_appended,
                row.first_token_ms,
                row.seshat_effort,
                row.primary_mode,
            )
        log.debug(
            "route_trace_written",
            trace_id=str(row.trace_id),
            session_id=str(row.session_id),
            orchestration_event=row.orchestration_event,
            gateway_label=row.gateway_label,
        )

    async def set_first_token_ms(
        self, trace_id: UUID, first_token_ms: float
    ) -> RouteTraceRow | None:
        """Record the turn's time to first token on its turn-level row (ADR-0154 D6).

        The seam writes the row before the reply is pushed to the user, so the value
        arrives afterwards. The first write wins: a row that already carries a value is
        left alone.

        Args:
            trace_id: The turn trace identifier.
            first_token_ms: Request receipt to the first user-visible push, in ms.

        Returns:
            The updated row, or ``None`` when no turn-level row needed the update (the
            seam write failed, the row already had a value, or the ledger is not
            connected).
        """
        if not self.pool:
            return None
        record = await self.pool.fetchrow(_SET_FIRST_TOKEN_SQL, trace_id, first_token_ms)
        return None if record is None else _row_from_record(record)

    async def get_by_trace_id(
        self, trace_id: UUID, *, viewer: Viewer | None = None
    ) -> list[RouteTraceRow]:
        """Read all route-trace rows for a ``trace_id`` — turn-level + segments (FRE-517).

        Generalizes the FRE-452 one-row-per-trace read to the ADR-0088 per-topology fan-out:
        a trace returns its turn-level row (``task_id`` NULL) first, then one segment row per
        sub-agent (``task_id`` set), in chronological order.

        Args:
            trace_id: The turn trace identifier.
            viewer: The user who reads (FRE-2007), or ``None`` for a caller with no person.

        Returns:
            All rows for the trace (turn-level first), or an empty list when absent/unconnected.
        """
        if not self.pool:
            return []
        predicate = _viewer_sql(viewer, 2)
        if predicate is None or viewer is None:
            records = await self.pool.fetch(_SELECT_SQL, trace_id)
        else:
            sql = _SELECT_SQL.replace(" ORDER BY", f" AND {predicate} ORDER BY", 1)
            records = await self.pool.fetch(sql, trace_id, viewer[0])
        return [_row_from_record(r) for r in records]

    async def list_by_session_id(
        self, session_id: UUID, limit: int = 50, *, viewer: Viewer | None = None
    ) -> list[RouteTraceRow]:
        """Read a session's route-trace rows, newest first (FRE-514).

        Args:
            session_id: The owning session identifier.
            limit: Maximum number of rows to return (caller is responsible for clamping).
            viewer: The user who reads (FRE-2007), or ``None`` for a caller with no person.

        Returns:
            Route-trace rows ordered by ``created_at`` descending; empty when no rows or
            no pool.
        """
        if not self.pool:
            return []
        predicate = _viewer_sql(viewer, 3)
        if predicate is None or viewer is None:
            records = await self.pool.fetch(_SELECT_BY_SESSION_SQL, session_id, limit)
        else:
            sql = _SELECT_BY_SESSION_SQL.replace(" ORDER BY", f" AND {predicate} ORDER BY", 1)
            records = await self.pool.fetch(sql, session_id, limit, viewer[0])
        return [_row_from_record(r) for r in records]

    async def list_recent(
        self,
        *,
        limit: int = 50,
        label_lie: bool = False,
        fallback_triggered: bool = False,
        not_reconciled: bool = False,
        viewer: Viewer | None = None,
    ) -> list[RouteTraceRow]:
        """Read the most recent route-trace rows, with optional boundary filters (FRE-514).

        The three filters make the deterministic-shell boundary queryable and compose with
        ``AND`` when more than one is set:

        - ``fallback_triggered``: ``fallback_triggered = TRUE`` (exact column).
        - ``not_reconciled``: ``cost_reconciled = FALSE`` (exact column).
        - ``label_lie``: the gateway-declared expansion plan disagrees with the actual
          orchestration event (:data:`_LABEL_LIE_SQL` — a *candidate* heuristic).

        Args:
            limit: Maximum number of rows to return (caller is responsible for clamping).
            label_lie: When ``True``, restrict to label-lie candidates.
            fallback_triggered: When ``True``, restrict to turns that escalated to the primary.
            not_reconciled: When ``True``, restrict to turns whose live/authoritative cost
                disagreed.
            viewer: The user who reads (FRE-2007), or ``None`` for a caller with no person.

        Returns:
            Route-trace rows ordered by ``created_at`` descending; empty when no rows or
            no pool.
        """
        if not self.pool:
            return []
        # Turn-level only (FRE-517): segment rows (task_id set) never surface in the recent
        # dashboard. Always present, so the remaining filters compose onto it with AND.
        clauses: list[str] = ["task_id IS NULL"]
        if fallback_triggered:
            clauses.append("fallback_triggered = TRUE")
        if not_reconciled:
            clauses.append("cost_reconciled = FALSE")
        if label_lie:
            clauses.append(_LABEL_LIE_SQL)
        predicate = _viewer_sql(viewer, 2)
        if predicate is not None:
            clauses.append(predicate)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # Only fixed module-level fragments are interpolated; ``limit`` is a bound param.
        sql = f"SELECT * FROM route_traces{where} ORDER BY created_at DESC LIMIT $1"
        args: list[object] = [limit]
        if predicate is not None and viewer is not None:
            args.append(viewer[0])
        records = await self.pool.fetch(sql, *args)
        return [_row_from_record(r) for r in records]


def _loads(value: Any) -> Any:
    """Decode a JSONB column (asyncpg returns it as ``str``) into Python, else passthrough."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def _row_from_record(record: asyncpg.Record) -> RouteTraceRow:
    """Reconstruct a :class:`RouteTraceRow` from a Postgres record."""
    routing_history = _loads(record["routing_history"]) or []
    sub_agents = _loads(record["sub_agents"]) or []
    latency_breakdown = _loads(record["latency_breakdown"])
    ped = _loads(record["pedagogical_outcomes"])
    constraint_resolutions = _loads(record["constraint_resolutions"]) or []
    planner_input_chars = _loads(record["planner_input_chars"])
    return RouteTraceRow(
        trace_id=record["trace_id"],
        session_id=record["session_id"],
        task_id=record["task_id"],
        created_at=record["created_at"],
        schema_version=record["schema_version"],
        user_message_chars=record["user_message_chars"],
        message_count=record["message_count"],
        user_message_sha256=record["user_message_sha256"],
        user_message_preview=record["user_message_preview"],
        task_type=record["task_type"],
        complexity=record["complexity"],
        intent_confidence=record["intent_confidence"],
        decomposition_strategy=record["decomposition_strategy"],
        decomposition_reason=record["decomposition_reason"],
        degraded_stages=tuple(record["degraded_stages"] or ()),
        mode=record["mode"],
        channel=record["channel"],
        gateway_label=record["gateway_label"],
        model_role=record["model_role"],
        routing_history=tuple(routing_history),
        tool_iteration_count=record["tool_iteration_count"],
        tools_used=tuple(record["tools_used"] or ()),
        skills_loaded=tuple(record["skills_loaded"] or ()),
        sub_agent_count=record["sub_agent_count"],
        sub_agents=tuple(sub_agents),
        expansion_strategy=record["expansion_strategy"],
        delegate_result_passed_to_synthesis=record["delegate_result_passed_to_synthesis"],
        orchestration_event=cast(OrchestrationEvent, record["orchestration_event"]),
        pedagogical_outcomes=None if ped is None else tuple(ped),
        final_reply_chars=record["final_reply_chars"],
        latency_total_ms=record["latency_total_ms"],
        latency_breakdown=latency_breakdown,
        cost_live_usd=float(record["cost_live_usd"]),
        cost_authoritative_usd=float(record["cost_authoritative_usd"]),
        cost_reconciled=record["cost_reconciled"],
        input_tokens=record["input_tokens"],
        output_tokens=record["output_tokens"],
        fallback_triggered=record["fallback_triggered"],
        error_type=record["error_type"],
        error_class=record["error_class"],
        effective_tool_iteration_ceiling=record["effective_tool_iteration_ceiling"],
        constraint_resolutions=tuple(constraint_resolutions),
        planner_decision=cast(PlannerDecision | None, record["planner_decision"]),
        planner_failure_reason=cast(PlannerFailureReason | None, record["planner_failure_reason"]),
        planner_deployment=record["planner_deployment"],
        planner_mode=record["planner_mode"],
        planner_reasoning_chars=record["planner_reasoning_chars"],
        planner_duration_ms=record["planner_duration_ms"],
        planner_prompt_tokens=record["planner_prompt_tokens"],
        planner_completion_tokens=record["planner_completion_tokens"],
        planner_input_chars=planner_input_chars,
        planner_gate_reason=cast(PlannerGateReason | None, record["planner_gate_reason"]),
        conversation_history_chars=record["conversation_history_chars"],
        expansion_budget=record["expansion_budget"],
        synthesis_appended=record["synthesis_appended"],
        first_token_ms=record["first_token_ms"],
        seshat_effort=record["seshat_effort"],
        primary_mode=record["primary_mode"],
    )


# Module-level singleton, mirroring the cost-tracker / cost-gate accessor pattern.
route_trace_ledger = RouteTraceLedger()


def get_route_trace_ledger() -> RouteTraceLedger:
    """Return the process-wide route-trace ledger singleton."""
    return route_trace_ledger
