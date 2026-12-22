"""Cost tracking service for API calls."""

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]

from personal_agent.config.settings import get_settings
from personal_agent.exceptions import MissingIdentityError
from personal_agent.telemetry import get_logger

log = get_logger(__name__)
settings = get_settings()

#: Sentinel session id for genuinely session-less background work (FRE-974) —
#: e.g. a Neo4j entity/claim embedding backfill or claim-assertion during
#: consolidation, which has a trace_id but never a live user session. Mirrors
#: the identical nil-UUID pattern already used for identity-less system work
#: on the ``user_id`` column (``captains_log/capture.py``, ``.../backfill.py``).
#: Callers pass this explicitly rather than ``None`` so real vendor spend is
#: attributed to "system", not silently dropped by the identity gate below.
SYSTEM_SESSION_ID = "00000000-0000-0000-0000-000000000000"


async def _publish_model_call_completed(
    *,
    trace_id: UUID,
    session_id: UUID,
    cost_usd: float,
    input_tokens: int,
    output_tokens: int,
    model_role: str | None,
) -> None:
    """Publish a best-effort live cost event for the ADR-0088 projector (FRE-513).

    ``record_api_call`` is the hard-enforced identity boundary every model call passes
    through — including sub-agents — so emitting here gives the live meter a
    topology-independent cost cadence (D3) without per-loop accumulation. Live-only: the
    durable ``api_costs`` row is the source of truth and a bus failure never affects it.

    Args:
        trace_id: Trace UUID of the request that produced this cost.
        session_id: Session UUID the request ran in.
        cost_usd: Cost of this single model call in USD.
        input_tokens: Prompt tokens billed for this call.
        output_tokens: Completion tokens billed for this call.
        model_role: Purpose / model role attributed to the call, when known.
    """
    try:
        from personal_agent.events import get_event_bus
        from personal_agent.events.models import (
            STREAM_TURN_OBSERVED,
            ModelCallCompletedEvent,
        )
        from personal_agent.observability.topology import current_topology

        await get_event_bus().publish(
            STREAM_TURN_OBSERVED,
            ModelCallCompletedEvent(
                trace_id=str(trace_id),
                session_id=str(session_id),
                cost_usd=float(cost_usd),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model_role=model_role,
                # ADR-0088 D7: stamp the active topology so a call made outside any
                # observe_topology surfaces as topology=None (an out-of-seam violation).
                topology=current_topology(),
            ),
            maxlen=settings.turn_observed_stream_maxlen,
        )
    except Exception:
        log.debug("model_call_completed_publish_failed", trace_id=str(trace_id))


class CostTrackerService:
    """Service for persisting API cost tracking to PostgreSQL."""

    def __init__(self) -> None:
        """Initialize cost tracker service."""
        self.pool: asyncpg.Pool | None = None
        self.db_url = _normalize_asyncpg_dsn(settings.database_url)
        # Serializes connect()/disconnect() (FRE-988 codex review): the shared
        # singleton can be entered concurrently by several coroutines (or, for
        # standalone scripts, without any FastAPI lifespan enforcing a single
        # startup connect), so a bare check-then-act on self.pool would let
        # concurrent first-connects race — each seeing pool=None and building
        # its own asyncpg pool, with a losing coroutine's failure handler able
        # to null out a winning coroutine's already-installed pool.
        self._connect_lock = asyncio.Lock()

    def _pool_is_usable(self) -> bool:
        """True if ``self.pool`` is set and not closed/closing."""
        return self.pool is not None and not self.pool.is_closing()

    async def connect(self) -> None:
        """Open the asyncpg connection pool.

        Idempotent while the pool is live: a second call while already
        connected is a no-op (FRE-988, mirrors ``RouteTraceLedger.connect``),
        so callers can call it on every use of the shared singleton
        (:func:`get_cost_tracker_service`) without churning a fresh pool per
        operation. Concurrent callers are serialized on an internal lock, so
        two coroutines racing to connect a still-empty pool build exactly one
        pool between them rather than two.

        A single dropped *connection* inside a live pool is not this method's
        concern — ``asyncpg`` replaces individual dead connections on the next
        ``acquire()`` internally, so a transient Postgres blip self-heals
        without help. What this guards against is the *pool object* itself
        going terminal (``close()``/``terminate()`` called on it, e.g. by
        something outside this class): ``is_closing()`` catches that case and
        rebuilds the pool, so the shared singleton can't wedge into a
        permanent no-op the way a one-shot per-call pool never could.
        """
        if self._pool_is_usable():
            return
        async with self._connect_lock:
            # Re-check under the lock: another coroutine may have already
            # (re)built the pool while this one was waiting for the lock.
            if self._pool_is_usable():
                return
            if self.pool is not None:
                log.warning("cost_tracker_pool_terminal_reconnecting")
                self.pool = None
            try:
                self.pool = await asyncpg.create_pool(
                    self.db_url,
                    min_size=1,
                    max_size=5,
                    command_timeout=10,
                )
                log.info("cost_tracker_connected", database="postgresql")
            except Exception as e:
                log.error("cost_tracker_connection_failed", error=str(e), exc_info=True)
                self.pool = None

    async def disconnect(self) -> None:
        """Disconnect from database."""
        async with self._connect_lock:
            if self.pool:
                await self.pool.close()
                self.pool = None
                log.info("cost_tracker_disconnected")

    async def record_api_call(
        self,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        trace_id: UUID,
        session_id: UUID,
        purpose: str | None = None,
        latency_ms: int | None = None,
        cache_read_input_tokens: int | None = None,
        cache_creation_input_tokens: int | None = None,
        cost_native: float | None = None,
        cost_currency: str | None = None,
    ) -> int | None:
        """Record an API call cost to the database.

        Args:
            provider: API provider (e.g., ``"anthropic"``, ``"openai"``).
            model: Canonical model identifier — must match the ``model`` field
                the same call emits on ``model_call_completed`` (ADR-0121 T4 /
                AC-8), e.g. ``"anthropic/claude-sonnet-4-6"``.
            input_tokens: Number of input tokens.
            output_tokens: Number of output tokens.
            cost_usd: Cost in USD.  For Anthropic, this reflects cache-tier
                pricing via ``litellm.completion_cost()`` — cache reads at
                ~0.1× and cache creation at ~1.25× the standard input rate.
            trace_id: Trace UUID of the request that produced this cost.
                Required by ADR-0074 (FRE-376) — the cost row must be
                attributable to the originating request.
            session_id: Session UUID the request ran in. Also required by
                ADR-0074 so cost rows roll up to a session.
            purpose: Optional purpose (``"user_request"``, ``"second_brain"``,
                ``"entity_extraction"`` …).
            latency_ms: Wall-clock time of the API round-trip in milliseconds.
            cache_read_input_tokens: Anthropic cache-read tokens (FRE-437).
                ``None`` for non-Anthropic providers or calls without caching.
            cache_creation_input_tokens: Anthropic cache-creation tokens
                (FRE-437). ``None`` for non-Anthropic providers.
            cost_native: The amount the vendor billed, in ``cost_currency``
                (FRE-899). Set only for a vendor that bills outside USD, such as
                the EUR embedders; ``cost_usd`` is that amount converted at
                write time. ``None`` means the call was billed in USD.
            cost_currency: ISO 4217 code of ``cost_native``, such as ``"EUR"``.
                Pass it together with ``cost_native``. A row with neither names
                no FRE-899 column, so chat rows need no migration to be written.

        Returns:
            ID of inserted record, or ``None`` if the pool is unavailable or
            the underlying INSERT failed.

        Raises:
            MissingIdentityError: If ``trace_id`` or ``session_id`` is ``None``.
                ADR-0074 makes identity load-bearing; silently inserting NULL
                produced 4,077 unattributable rows in production before this
                contract was tightened.
        """
        if trace_id is None or session_id is None:
            raise MissingIdentityError(
                f"record_api_call requires trace_id and session_id "
                f"(got trace_id={trace_id!r}, session_id={session_id!r})"
            )

        if not self.pool:
            log.warning(
                "cost_tracker_not_connected",
                provider=provider,
                trace_id=str(trace_id),
            )
            return None

        try:
            async with self.pool.acquire() as conn:
                row_args = (
                    datetime.now(timezone.utc),
                    provider,
                    model,
                    input_tokens,
                    output_tokens,
                    Decimal(str(cost_usd)),  # Convert to Decimal for precision
                    cache_read_input_tokens,
                    cache_creation_input_tokens,
                    trace_id,
                    session_id,
                    purpose,
                    latency_ms,
                )
                if cost_native is None or cost_currency is None:
                    record_id = await conn.fetchval(
                        """
                        INSERT INTO api_costs (
                            timestamp, provider, model,
                            input_tokens, output_tokens, cost_usd,
                            cache_read_input_tokens, cache_creation_input_tokens,
                            trace_id, session_id, purpose, latency_ms
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                        RETURNING id
                        """,
                        *row_args,
                    )
                else:
                    # FRE-899: needs migration 0049 (cost_native, cost_currency).
                    record_id = await conn.fetchval(
                        """
                        INSERT INTO api_costs (
                            timestamp, provider, model,
                            input_tokens, output_tokens, cost_usd,
                            cache_read_input_tokens, cache_creation_input_tokens,
                            trace_id, session_id, purpose, latency_ms,
                            cost_native, cost_currency
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
                        RETURNING id
                        """,
                        *row_args,
                        Decimal(str(cost_native)),
                        cost_currency,
                    )

                # FRE-989: ``purpose`` (the budget role) and ``info`` level are
                # both load-bearing. Without the field, Elasticsearch recorded
                # what a call cost but not which role spent it, so a role-level
                # cost question was unanswerable from ES by construction — the
                # attribution existed only in the Postgres column. At ``debug``
                # a ledger record also ships unevenly, which is not a property a
                # ledger may have. Postgres ``api_costs`` remains the
                # authoritative store; this makes the ES mirror usable.
                log.info(
                    "api_cost_recorded",
                    provider=provider,
                    model=model,
                    purpose=purpose,
                    cost_usd=cost_usd,
                    record_id=record_id,
                    trace_id=str(trace_id),
                    session_id=str(session_id),
                    cache_read_input_tokens=cache_read_input_tokens,
                    cache_creation_input_tokens=cache_creation_input_tokens,
                )

            # Connection released before the (best-effort, live-only) bus publish.
            await _publish_model_call_completed(
                trace_id=trace_id,
                session_id=session_id,
                cost_usd=cost_usd,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model_role=purpose,
            )
            return cast(int | None, record_id)

        except Exception as e:
            log.error(
                "cost_recording_failed",
                error=str(e),
                exc_info=True,
                provider=provider,
                trace_id=str(trace_id),
            )
            return None

    async def get_total_cost(self, provider: str | None = None) -> float:
        """Get total API costs across all time.

        Args:
            provider: Optional provider filter

        Returns:
            Total cost in USD
        """
        if not self.pool:
            return 0.0

        try:
            async with self.pool.acquire() as conn:
                if provider:
                    result = await conn.fetchval(
                        "SELECT COALESCE(SUM(cost_usd), 0) FROM api_costs WHERE provider = $1",
                        provider,
                    )
                else:
                    result = await conn.fetchval("SELECT COALESCE(SUM(cost_usd), 0) FROM api_costs")

                return float(result) if result else 0.0

        except Exception as e:
            log.error("total_cost_fetch_failed", error=str(e), exc_info=True)
            return 0.0

    async def get_weekly_cost(self, provider: str | None = None, weeks: int = 1) -> float:
        """Get API costs for the last N weeks.

        Args:
            provider: Optional provider filter
            weeks: Number of weeks to look back (default: 1)

        Returns:
            Cost in USD for the specified period
        """
        if not self.pool:
            return 0.0

        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=7 * weeks)

            async with self.pool.acquire() as conn:
                if provider:
                    result = await conn.fetchval(
                        """
                        SELECT COALESCE(SUM(cost_usd), 0)
                        FROM api_costs
                        WHERE provider = $1 AND timestamp >= $2
                        """,
                        provider,
                        cutoff,
                    )
                else:
                    result = await conn.fetchval(
                        """
                        SELECT COALESCE(SUM(cost_usd), 0)
                        FROM api_costs
                        WHERE timestamp >= $1
                        """,
                        cutoff,
                    )

                return float(result) if result else 0.0

        except Exception as e:
            log.error("weekly_cost_fetch_failed", error=str(e), exc_info=True)
            return 0.0

    async def get_cost_since(self, providers: Sequence[str], since: datetime) -> float:
        """Sum the ``api_costs`` of some providers from a point in time (FRE-1768).

        One ``SUM`` over the timestamp-indexed table. It opens no pool: without a live pool
        (no cost row was written in this process) it returns 0.0.

        Args:
            providers: The ``provider`` values to count, such as ``("exa", "brave")``.
            since: The start of the window, timezone-aware.

        Returns:
            The total in USD, or 0.0 when there is no pool or the query fails.
        """
        if not self._pool_is_usable() or self.pool is None:
            return 0.0
        try:
            async with self.pool.acquire() as conn:
                result = await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(cost_usd), 0)
                    FROM api_costs
                    WHERE provider = ANY($1::text[]) AND timestamp >= $2
                    """,
                    list(providers),
                    since,
                )
            return float(result) if result else 0.0
        except Exception as e:
            log.error("cost_since_fetch_failed", error=str(e), exc_info=True)
            return 0.0

    async def get_cost_summary(self, provider: str | None = None) -> dict[str, Any]:
        """Get comprehensive cost summary.

        Args:
            provider: Optional provider filter

        Returns:
            Dict with total, weekly, and monthly costs
        """
        total = await self.get_total_cost(provider)
        weekly = await self.get_weekly_cost(provider, weeks=1)
        monthly = await self.get_weekly_cost(provider, weeks=4)

        return {
            "total_cost_usd": total,
            "weekly_cost_usd": weekly,
            "monthly_cost_usd": monthly,
            "provider": provider if provider else "all",
        }

    async def _get_cost_breakdown_by(
        self,
        dimension: Literal["purpose", "model"],
        days: int = 7,
        provider: str | None = None,
    ) -> dict[str, float]:
        """Get cost breakdown grouped by ``dimension`` for the last N days.

        Shared by :meth:`get_cost_by_purpose` and :meth:`get_cost_by_model` so
        the pool-guard / cutoff / provider-filter / error-handling shape has one
        definition. ``dimension`` is restricted to a fixed literal set (never
        caller-supplied free text) since it is interpolated as a column/alias
        name, which ``asyncpg`` parameter placeholders cannot bind.

        Args:
            dimension: Column to group by — ``"purpose"`` or ``"model"``.
            days: Number of days to look back
            provider: Optional provider filter

        Returns:
            Dict mapping the dimension's value to cost in USD
        """
        if not self.pool:
            return {}

        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)

            async with self.pool.acquire() as conn:
                if provider:
                    rows = await conn.fetch(
                        f"""
                        SELECT {dimension}, SUM(cost_usd) as cost
                        FROM api_costs
                        WHERE provider = $1 AND timestamp >= $2
                        GROUP BY {dimension}
                        """,
                        provider,
                        cutoff,
                    )
                else:
                    rows = await conn.fetch(
                        f"""
                        SELECT {dimension}, SUM(cost_usd) as cost
                        FROM api_costs
                        WHERE timestamp >= $1
                        GROUP BY {dimension}
                        """,
                        cutoff,
                    )

                return {row[dimension] or "unknown": float(row["cost"]) for row in rows}

        except Exception as e:
            log.error(f"{dimension}_cost_fetch_failed", error=str(e), exc_info=True)
            return {}

    async def get_cost_by_purpose(
        self, days: int = 7, provider: str | None = None
    ) -> dict[str, float]:
        """Get cost breakdown by purpose for the last N days.

        Args:
            days: Number of days to look back
            provider: Optional provider filter

        Returns:
            Dict mapping purpose to cost in USD
        """
        return await self._get_cost_breakdown_by("purpose", days, provider)

    async def get_cost_by_model(
        self, days: int = 7, provider: str | None = None
    ) -> dict[str, float]:
        """Get cost breakdown by model for the last N days (ADR-0121 T4 / AC-8).

        The dimension ADR-0121 replaces per-profile cost dashboards with: spend
        attributable to the model that actually incurred it, rather than a
        two-valued execution profile.

        Args:
            days: Number of days to look back
            provider: Optional provider filter

        Returns:
            Dict mapping model to cost in USD
        """
        return await self._get_cost_breakdown_by("model", days, provider)


def vendor_usage_cost_usd(provider: str, model: str, usage: dict[str, Any]) -> float:
    """Price the ``usage`` of one vendor reply with the pinned litellm registry (FRE-899).

    Lives here because the provider SDKs are confined to ``llm_client/`` (ADR-0141). A tool that
    calls a vendor outside ``LiteLLMClient`` asks this function for the cost.

    Args:
        provider: The litellm provider key, such as ``"perplexity"``.
        model: The vendor model id, such as ``"sonar"``.
        usage: A litellm-shaped ``usage`` dict (``prompt_tokens``, ``completion_tokens``,
            and the vendor fields the registry knows).

    Returns:
        The cost in USD.

    Raises:
        Exception: Whatever litellm raises for an unknown model or an unusable ``usage``.
            The caller decides whether to skip the row.
    """
    import litellm  # noqa: PLC0415 - heavy import, needed only on this path

    return float(
        litellm.completion_cost(
            completion_response={"model": model, "choices": [], "usage": usage},
            model=model,
            custom_llm_provider=provider,
        )
    )


async def record_vendor_cost(
    *,
    provider: str,
    model: str,
    tokens: int,
    cost_usd: float,
    trace_id: str | None,
    session_id: str | None,
    purpose: str,
    latency_ms: int | None = None,
    output_tokens: int = 0,
    cost_native: float | None = None,
    cost_currency: str | None = None,
) -> None:
    """Best-effort record a paid call made outside ``LiteLLMClient`` (FRE-974).

    Originally for the OVH-embedding / Voyage-reranker cost paths; FRE-989
    widened it to every non-``LiteLLMClient`` paid path. The cloud dspy channel of the
    background reflection used it until FRE-1938 moved that call onto the client. What they share is more
    varied identity availability than the chat path
    (:meth:`CostTrackerService.record_api_call` raises
    :class:`MissingIdentityError` on a missing ``trace_id``/``session_id``).
    Genuinely session-less background work should pass :data:`SYSTEM_SESSION_ID`
    explicitly rather than rely on this function to paper over a dropped identity —
    the gate here is a fail-safe for unexpected/malformed input, not the normal path
    for known session-less work.

    Never raises: a cost-recording failure must never break the call it is
    attached to.

    Args:
        provider: ADR-0121 catalog provider key (``"ovh"``, ``"voyage"``,
            ``"anthropic"``).
        model: Vendor model id (e.g. ``"Qwen3-Embedding-8B"``, ``"rerank-2.5"``).
        tokens: Input/prompt tokens billed for this call, per the vendor's own
            accounting. Recorded as ``input_tokens``.
        cost_usd: Cost of this call in USD.
        trace_id: Request/consolidation trace id. Skips recording if ``None``
            or not a valid UUID.
        session_id: Session id, or :data:`SYSTEM_SESSION_ID` for background
            work. Skips recording if ``None`` or not a valid UUID.
        purpose: Budget role / purpose tag (``"embedding"``, ``"reranker"``,
            ``"captains_log"``) — the column that makes spend attributable
            per role (FRE-989).
        latency_ms: Wall-clock latency of the vendor call in milliseconds.
        output_tokens: Completion tokens, for generative paths. Zero for
            embedding and rerank calls, which produce no completion.
        cost_native: The amount the vendor billed, in ``cost_currency`` (FRE-899,
            ADR-0120 T0). Pass it only for a vendor that bills outside USD. The
            caller converts it to ``cost_usd`` at write time; the row keeps both,
            so the ledger can be restated when the rate changes.
        cost_currency: ISO 4217 code of ``cost_native`` (``"EUR"``).
    """
    if not trace_id or not session_id:
        log.debug(
            "vendor_cost_unattributed",
            provider=provider,
            model=model,
            reason="missing_identity",
            trace_id=trace_id,
            session_id=session_id,
        )
        return

    try:
        trace_uuid = UUID(trace_id)
        session_uuid = UUID(session_id)
    except ValueError:
        log.debug(
            "vendor_cost_unattributed",
            provider=provider,
            model=model,
            reason="invalid_identity",
            trace_id=trace_id,
            session_id=session_id,
        )
        return

    tracker = get_cost_tracker_service()
    try:
        await tracker.connect()
        await tracker.record_api_call(
            provider=provider,
            model=model,
            input_tokens=tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            trace_id=trace_uuid,
            session_id=session_uuid,
            purpose=purpose,
            latency_ms=latency_ms,
            cost_native=cost_native,
            cost_currency=cost_currency,
        )
    except Exception as exc:
        log.warning(
            "vendor_cost_recording_failed",
            provider=provider,
            error=str(exc),
            trace_id=trace_id,
            session_id=session_id,
        )


def _normalize_asyncpg_dsn(database_url: str) -> str:
    """Normalize SQLAlchemy-style URLs to asyncpg-compatible DSNs.

    Args:
        database_url: Raw database URL from app settings.

    Returns:
        DSN accepted by asyncpg.
    """
    if database_url.startswith("postgresql+asyncpg://"):
        return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    if database_url.startswith("postgres+asyncpg://"):
        return database_url.replace("postgres+asyncpg://", "postgres://", 1)
    return database_url


# Module-level singleton (FRE-988): one pooled connection held for the process's
# lifetime instead of a fresh asyncpg pool opened and closed around every priced
# call. Mirrors the cost-gate / route-trace-ledger accessor pattern.
cost_tracker_service = CostTrackerService()


def get_cost_tracker_service() -> CostTrackerService:
    """Return the process-wide cost-tracker singleton."""
    return cost_tracker_service
