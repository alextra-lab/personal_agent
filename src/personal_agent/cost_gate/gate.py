"""Atomic Postgres-backed cost reservation gate (ADR-0065 D1).

Replaces the read-then-execute advisory check in ``LiteLLMClient`` with a
transactional reserve / commit / refund lifecycle:

1. ``reserve(role, amount)`` opens a transaction, ``SELECT … FOR UPDATE``
   locks every cap row that applies to ``role`` (including the synthetic
   ``_total`` rows), checks each ``running_total + amount <= cap_usd``,
   raises ``BudgetDenied`` on any failure, otherwise increments every locked
   counter and writes a ``budget_reservations`` row with a 90s TTL.
2. ``commit(reservation_id, actual_cost)`` settles the difference between
   estimate and actual on every counter the reservation incremented and
   marks the row ``committed``.
3. ``refund(reservation_id)`` decrements every counter by the original
   estimate and marks the row ``refunded``. Idempotent.
4. The reaper (separate module) sweeps stale ``active`` rows past their TTL
   on a 30s cadence, refunding them — catches caller crashes between
   reserve and commit.

The gate uses raw asyncpg (mirroring ``cost_tracker.py``) because the hot
path is a single transaction with multiple ``SELECT … FOR UPDATE`` locks
and a bulk ``UPDATE`` — SQLAlchemy ORM adds overhead without benefit at
this layer.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.config.setting_overrides import current_overrides, replace_overrides
from personal_agent.cost_gate.policy import apply_budget_overrides, read_stored_caps
from personal_agent.cost_gate.types import (
    BudgetConfig,
    BudgetDenied,
    CapEntry,
    DenialReason,
    ReservationId,
    ReservationStatus,
    TimeWindow,
)
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from personal_agent.probe_context import is_probe_turn

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import JsonValue

log = structlog.get_logger(__name__)

# Reservations live for 180 seconds. The reaper sweeps every 30s, so a crashed
# caller's headroom returns within ≤210s. A call that outlives the TTL is still
# charged: ``commit()`` settles an ``expired`` reservation by adding the full
# actual cost (FRE-1681).
RESERVATION_TTL_SECONDS = 180

#: The cap role of the automated test identity (FRE-1886). It is a cap-only role: it is not in
#: ``budget.yaml``'s ``roles`` and not in the role map, because no caller bills a lane with it.
#: Every reservation made in a probe context counts against it, besides the caller's own lane.
PROBE_CAP_ROLE = "probe"


class CostGate:
    """Atomic cost reservation primitive.

    One instance is constructed at app startup, ``connect()``-ed, and shared
    across every paid LLM call site. The reaper task uses the same instance.
    """

    def __init__(
        self, config: BudgetConfig, db_url: str, *, overrides_relation: str = "settings_overrides"
    ) -> None:
        """Initialise the gate.

        Args:
            config: Loaded ``BudgetConfig`` (caps and per-role behaviour), as
                the file states it. See :attr:`config` for the stored caps.
            db_url: Database URL — accepted in either SQLAlchemy or asyncpg
                form; normalised internally.
            overrides_relation: Where ``connect`` reads the stored caps. The broker's role has no
                grant on the table, so it passes ``broker_overrides`` (FRE-1988).
        """
        self.file_config = config
        self._applied_overrides: Mapping[str, JsonValue] = current_overrides()
        self._config = apply_budget_overrides(config, self._applied_overrides)
        self.db_url = _normalize_asyncpg_dsn(db_url)
        self.pool: asyncpg.Pool | None = None
        self._overrides_relation = overrides_relation

    @property
    def config(self) -> BudgetConfig:
        """Return the config to enforce: the file, with the stored rows applied (FRE-1723, FRE-1724).

        ``replace_overrides`` makes a new mapping for each edit, so an edit reaches the next
        reservation, and a reservation pays only an identity check.
        """
        overrides = current_overrides()
        if overrides is not self._applied_overrides:
            self._config = apply_budget_overrides(self.file_config, overrides)
            self._applied_overrides = overrides
        return self._config

    async def connect(self) -> None:
        """Open the asyncpg pool. Call once at app startup."""
        self.pool = await asyncpg.create_pool(
            self.db_url,
            min_size=1,
            max_size=10,
            command_timeout=10,
        )
        log.info("cost_gate_connected")
        await self._add_stored_caps()

    async def _add_stored_caps(self) -> None:
        """Add the stored caps to the process copy, so that a script's gate enforces them too.

        A gate in a script runs in a process that never loads the overrides at startup, and it
        shares the counters with the gateway. A failure logs a warning, and the file caps apply.
        """
        try:
            stored = await read_stored_caps(self.pool, relation=self._overrides_relation)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "cost_gate_stored_caps_unread", error=str(exc), error_type=type(exc).__name__
            )
            return
        if stored:
            replace_overrides({**current_overrides(), **stored})
            log.info("cost_gate_stored_caps_loaded", parameters=sorted(stored))

    async def disconnect(self) -> None:
        """Close the asyncpg pool. Call once at app shutdown."""
        if self.pool is not None:
            await self.pool.close()
            self.pool = None
            log.info("cost_gate_disconnected")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def reserve(
        self,
        role: str,
        amount: Decimal,
        *,
        trace_id: UUID | None = None,
        user_id: UUID | None = None,
        provider: str | None = None,
        session_id: UUID | None = None,
        task_id: UUID | None = None,
    ) -> ReservationId:
        """Reserve ``amount`` against every applicable cap, atomically.

        Args:
            role: Caller's budget role (e.g. ``main_inference``,
                ``entity_extraction``). Must appear as a ``role`` field on
                at least one cap entry, otherwise the call is approved
                trivially (no caps = unlimited).
            amount: Estimated cost in USD. Must be positive; zero amounts
                are accepted and produce a no-op reservation row for
                audit symmetry.
            trace_id: Originating chat trace; recorded on the reservation
                row for audit joins.
            user_id: Reserved for v2 per-user policy. v1 is always ``None``.
            provider: Reserved for v2 per-provider policy. v1 is always
                ``None``.
            session_id: Originating session; recorded on the reservation row
                for ADR-0074 §I3/§8c joinability (FRE-693).
            task_id: Sub-agent task identifier, ``None`` at the turn level
                (mirrors the ``route_traces`` convention — no sub-agent call
                site threads a real value here yet).

        Returns:
            ``ReservationId`` (UUID) — pass to ``commit()`` or ``refund()``
            once the LLM call settles.

        Raises:
            BudgetDenied: If any matching cap would be exceeded. The
                exception payload identifies the most-restrictive denying
                cap so callers can render a useful failure surface.
            RuntimeError: If ``connect()`` was not called first.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before reserve()")

        if amount < 0:
            raise ValueError(f"reservation amount must be non-negative, got {amount}")

        caps = self.config.caps_for(role)
        if is_probe_turn():
            # FRE-1886: the probe cap is a hard reservation on every model call made in a probe
            # context, a background or sub-agent call included. It sits here, in the one place
            # that reserves, so a new call site cannot forget it.
            caps = [*caps, *self._probe_caps_or_deny(provider)]
        if not caps:
            log.debug(
                "cost_gate_reserve_no_caps", role=role, trace_id=str(trace_id) if trace_id else None
            )

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                counters = await self._lock_counters(
                    conn,
                    caps=caps,
                    user_id=user_id,
                    provider=provider,
                )

                for cap, _counter_id, running_total in counters:
                    new_total = running_total + amount
                    if new_total > cap.cap_usd:
                        # Pick the denial that's most informative: this row
                        # is the one that tripped — re-raise inside the
                        # transaction so the lock is dropped on rollback.
                        raise BudgetDenied(
                            role=cap.role,
                            time_window=cap.time_window,
                            current_spend=running_total,
                            cap=cap.cap_usd,
                            window_resets_at=_window_resets_at(cap.time_window),
                            denial_reason=DenialReason.CAP_EXCEEDED.value,
                            provider=provider,
                        )

                # All caps approve — increment every locked counter.
                for _, counter_id, _ in counters:
                    await conn.execute(
                        """
                        UPDATE budget_counters
                           SET running_total = running_total + $1,
                               updated_at = NOW()
                         WHERE id = $2
                        """,
                        amount,
                        counter_id,
                    )

                # The reservation row references one counter (any one is
                # fine — the reservation_id keys the audit trail) and stores
                # every counter it incremented in ``counter_ids``; commit,
                # refund and the reaper adjust exactly those rows, never the
                # rows of whatever window is current at settle time (FRE-1690).
                counter_ids = [counter_id for _, counter_id, _ in counters]
                ref_counter_id = counters[0][1] if counters else None
                if ref_counter_id is None:
                    # No caps at all — write a synthetic reservation row
                    # against a placeholder counter so commit/refund have
                    # something to look up. A role in outside_total_roles
                    # (dev_agent, ADR-0159 A1 Q1) with no cap of its own
                    # reaches it by design. Otherwise v1 always has at least
                    # the _total weekly cap, so this is a test-only branch.
                    if role in self.config.outside_total_roles:
                        log.debug(
                            "cost_gate_reserve_outside_total",
                            role=role,
                            trace_id=str(trace_id) if trace_id else None,
                        )
                    else:
                        log.warning(
                            "cost_gate_reserve_uncapped",
                            role=role,
                            amount_usd=float(amount),
                            trace_id=str(trace_id) if trace_id else None,
                        )
                    return await self._insert_uncapped_reservation(
                        conn,
                        role=role,
                        amount=amount,
                        trace_id=trace_id,
                        session_id=session_id,
                        task_id=task_id,
                    )

                row = await conn.fetchrow(
                    """
                    INSERT INTO budget_reservations (
                        counter_id, role, amount_usd, status,
                        created_at, expires_at, trace_id, session_id, task_id,
                        counter_ids
                    )
                    VALUES ($1, $2, $3, $4, NOW(), NOW() + ($5 || ' seconds')::interval,
                            $6, $7, $8, $9)
                    RETURNING reservation_id
                    """,
                    ref_counter_id,
                    role,
                    amount,
                    ReservationStatus.ACTIVE.value,
                    str(RESERVATION_TTL_SECONDS),
                    trace_id,
                    session_id,
                    task_id,
                    counter_ids,
                )

        reservation_id: UUID = row["reservation_id"]
        log.info(
            "cost_gate_reserved",
            role=role,
            amount_usd=float(amount),
            reservation_id=str(reservation_id),
            trace_id=str(trace_id) if trace_id else None,
            session_id=str(session_id) if session_id else None,
            task_id=str(task_id) if task_id else None,
            cap_count=len(counters),
        )
        return reservation_id

    def _probe_caps_or_deny(self, provider: str | None) -> list[CapEntry]:
        """Return the probe caps, or deny when none is configured (FRE-1886).

        A missing cap must close the door, not open it: without a ``probe`` cap in the deployed
        ``budget.yaml`` (a gitignored file), no cap would mean no limit.

        Args:
            provider: Provider scope for the denial payload.

        Returns:
            The cap entries of the ``probe`` role.

        Raises:
            BudgetDenied: When ``budget.yaml`` holds no ``probe`` cap.
        """
        probe_caps = [cap for cap in self.config.caps if cap.role == PROBE_CAP_ROLE]
        if not probe_caps:
            log.error("cost_gate_probe_cap_missing")
            raise BudgetDenied(
                role=PROBE_CAP_ROLE,
                time_window=TimeWindow.DAILY.value,
                current_spend=Decimal(0),
                cap=Decimal(0),
                window_resets_at=_window_resets_at(TimeWindow.DAILY.value),
                denial_reason=DenialReason.POLICY_VIOLATION.value,
                provider=provider,
            )
        return probe_caps

    async def probe_cap_spent(self) -> bool:
        """Return whether a probe turn may not start: a probe cap is spent or missing (FRE-1886).

        Read-only: it takes no lock and reserves nothing. A turn that starts below the cap can
        still be refused later, on a model call whose reservation would pass the cap.

        Returns:
            ``True`` when no ``probe`` cap exists, or any probe counter has reached its cap.

        Raises:
            RuntimeError: If ``connect()`` was not called first.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before probe_cap_spent()")
        caps = [cap for cap in self.config.caps if cap.role == PROBE_CAP_ROLE]
        if not caps:
            return True
        async with self.pool.acquire() as conn:
            for cap in caps:
                running_total = await conn.fetchval(
                    """
                    SELECT running_total FROM budget_counters
                     WHERE user_id IS NULL
                       AND time_window = $1
                       AND provider IS NULL
                       AND role = $2
                       AND window_start = $3
                    """,
                    cap.time_window,
                    cap.role,
                    _window_start(cap.time_window),
                )
                if (running_total or Decimal(0)) >= cap.cap_usd:
                    return True
        return False

    async def commit(
        self,
        reservation_id: ReservationId,
        actual_cost: Decimal,
        *,
        trace_id: UUID | str | None = None,
        session_id: UUID | str | None = None,
    ) -> None:
        """Settle a reservation with the actual post-call cost.

        Adjusts every counter the reservation incremented by
        ``(actual_cost - amount_usd)`` — negative when actual < estimate,
        which is the common case (refunds the over-estimate). The
        reservation row is marked ``committed``.

        A reservation the reaper already expired (the call ran longer than
        ``RESERVATION_TTL_SECONDS``) is settled too: the reaper took the
        estimate off the counters, so the full ``actual_cost`` is added back.
        The cost is real and is never denied (FRE-1681).

        Args:
            reservation_id: The UUID returned from ``reserve()``.
            actual_cost: Actual USD cost from ``litellm.completion_cost()``.
                Must be non-negative.
            trace_id: Originating chat trace; threaded through for log
                correlation (ADR-0074 §I3). The trace is already recorded on
                the reservation row at ``reserve()`` time, so this is purely
                an observability hook.
            session_id: Originating session; threaded through for log
                correlation only (ADR-0074 §8c, FRE-693) — already recorded
                on the reservation row at ``reserve()`` time.

        Raises:
            ValueError: If ``actual_cost`` is negative or the reservation is
                neither ``active`` nor ``expired`` (already committed /
                refunded).
            RuntimeError: If ``connect()`` was not called first.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before commit()")
        if actual_cost < 0:
            raise ValueError(f"actual_cost must be non-negative, got {actual_cost}")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT role, amount_usd, status, counter_ids
                      FROM budget_reservations
                     WHERE reservation_id = $1
                       FOR UPDATE
                    """,
                    reservation_id,
                )
                if row is None:
                    raise ValueError(f"unknown reservation {reservation_id}")
                status: str = row["status"]
                if status not in (ReservationStatus.ACTIVE.value, ReservationStatus.EXPIRED.value):
                    raise ValueError(
                        f"reservation {reservation_id} is {status}, expected active or expired"
                    )

                role: str = row["role"]
                reserved: Decimal = row["amount_usd"]
                # An expired reservation no longer holds its estimate (the
                # reaper freed it), so the whole actual cost is charged.
                late = status == ReservationStatus.EXPIRED.value
                delta: Decimal = actual_cost if late else actual_cost - reserved

                if delta != 0:
                    counter_ids = await self._settle_counter_ids(conn, row)
                    for cid in counter_ids:
                        await conn.execute(
                            """
                            UPDATE budget_counters
                               SET running_total = running_total + $1,
                                   updated_at = NOW()
                             WHERE id = $2
                            """,
                            delta,
                            cid,
                        )

                await conn.execute(
                    """
                    UPDATE budget_reservations
                       SET status = $1,
                           actual_cost_usd = $2,
                           settled_at = NOW()
                     WHERE reservation_id = $3
                    """,
                    ReservationStatus.COMMITTED.value,
                    actual_cost,
                    reservation_id,
                )

        log.info(
            "cost_gate_committed_late" if late else "cost_gate_committed",
            reservation_id=str(reservation_id),
            role=role,
            actual_cost_usd=float(actual_cost),
            reserved_usd=float(reserved),
            delta_usd=float(delta),
            trace_id=str(trace_id) if trace_id else None,
            session_id=str(session_id) if session_id else None,
        )

    async def refund(
        self,
        reservation_id: ReservationId,
        *,
        trace_id: UUID | str | None = None,
    ) -> None:
        """Refund a reservation in full.

        Decrements every counter the reservation incremented by the full
        ``amount_usd`` and marks the reservation ``refunded``.

        Idempotent: refunding an already-``refunded`` or ``expired``
        reservation is a no-op (logged at debug). Refunding a ``committed``
        reservation is treated as an error — the actual cost is already on
        the books.

        Args:
            reservation_id: The UUID returned from ``reserve()``.
            trace_id: Originating chat trace; threaded through for log
                correlation (ADR-0074 §I3). The trace is already recorded on
                the reservation row at ``reserve()`` time, so this is purely
                an observability hook.

        Raises:
            ValueError: If the reservation is unknown or already committed.
            RuntimeError: If ``connect()`` was not called first.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before refund()")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT role, amount_usd, status, counter_ids
                      FROM budget_reservations
                     WHERE reservation_id = $1
                       FOR UPDATE
                    """,
                    reservation_id,
                )
                if row is None:
                    raise ValueError(f"unknown reservation {reservation_id}")

                status: str = row["status"]
                if status == ReservationStatus.COMMITTED.value:
                    raise ValueError(
                        f"reservation {reservation_id} already committed; cannot refund"
                    )
                if status in (ReservationStatus.REFUNDED.value, ReservationStatus.EXPIRED.value):
                    log.debug(
                        "cost_gate_refund_noop",
                        reservation_id=str(reservation_id),
                        status=status,
                        trace_id=str(trace_id) if trace_id else None,
                    )
                    return

                role: str = row["role"]
                amount: Decimal = row["amount_usd"]

                counter_ids = await self._settle_counter_ids(conn, row)
                for cid in counter_ids:
                    await conn.execute(
                        """
                        UPDATE budget_counters
                           SET running_total = running_total - $1,
                               updated_at = NOW()
                         WHERE id = $2
                        """,
                        amount,
                        cid,
                    )

                await conn.execute(
                    """
                    UPDATE budget_reservations
                       SET status = $1,
                           settled_at = NOW()
                     WHERE reservation_id = $2
                    """,
                    ReservationStatus.REFUNDED.value,
                    reservation_id,
                )

        log.info(
            "cost_gate_refunded",
            reservation_id=str(reservation_id),
            role=role,
            amount_usd=float(amount),
            trace_id=str(trace_id) if trace_id else None,
        )

    async def reap_stale(self) -> int:
        """Refund every ``active`` reservation past its TTL.

        Run on a 30s cadence by the reaper task. Returns the number of
        reservations swept so the reaper can log meaningful counters.

        Returns:
            Count of reservations transitioned ``active -> expired``.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before reap_stale()")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                expired = await conn.fetch(
                    """
                    UPDATE budget_reservations
                       SET status = $1,
                           settled_at = NOW()
                     WHERE status = $2
                       AND expires_at < NOW()
                     RETURNING reservation_id, role, amount_usd, counter_ids
                    """,
                    ReservationStatus.EXPIRED.value,
                    ReservationStatus.ACTIVE.value,
                )

                # FRE-1733: one transaction takes all these locks, so the whole batch updates in
                # ascending id order. Updating per reservation can hold 10 and wait for 3, while a
                # reserve holds 3 and waits for 10.
                refunds: dict[int, Decimal] = {}
                for row in expired:
                    for cid in await self._settle_counter_ids(conn, row):
                        refunds[cid] = refunds.get(cid, Decimal(0)) + row["amount_usd"]
                for cid in sorted(refunds):
                    await conn.execute(
                        """
                        UPDATE budget_counters
                           SET running_total = running_total - $1,
                               updated_at = NOW()
                         WHERE id = $2
                        """,
                        refunds[cid],
                        cid,
                    )

        if expired:
            log.info("cost_gate_reaper_swept", count=len(expired))
        else:
            log.debug("cost_gate_reaper_swept", count=0)
        return len(expired)

    async def snapshot_counters(self) -> int:
        """Emit one ``budget_counter_snapshot`` event per configured cap.

        Reads each cap's current-window ``running_total`` from
        ``budget_counters`` and emits the standing counter state to
        Elasticsearch so Kibana can render cap utilization (``running_total``
        vs ``cap_usd``) — state that otherwise lives only in Postgres and is
        invisible to the dashboard (FRE-547).

        A single ``now`` drives every window computation and all reads run
        inside one ``repeatable_read`` transaction, so the batch is a
        consistent point-in-time snapshot even across a window boundary or a
        concurrent reserve/commit. Money / ratio fields are emitted as
        ``float`` (not ``Decimal``) and ``window_start`` as an ISO-8601 string
        so Elasticsearch maps them as ``double`` / ``date`` rather than
        ``keyword`` (FRE-536 type discipline). A cap with no counter row yet
        this window snapshots at ``running_total = 0.0``.

        This is a standing-state gauge on a fixed cadence with no originating
        request, so there is no ``trace_id`` to thread (ADR-0074) — mirrors the
        reaper's ``cost_gate_reaper_swept`` event.

        Returns:
            Number of snapshot events emitted (one per configured cap).

        Raises:
            RuntimeError: If ``connect()`` was not called first.
        """
        if self.pool is None:
            raise RuntimeError("CostGate.connect() must be called before snapshot_counters()")

        now = datetime.now(timezone.utc)
        emitted = 0
        async with self.pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read"):
                for cap in self.config.caps:
                    window_start = _window_start(cap.time_window, now)
                    row = await conn.fetchrow(
                        """
                        SELECT running_total FROM budget_counters
                         WHERE user_id IS NULL
                           AND time_window = $1
                           AND provider IS NULL
                           AND role = $2
                           AND window_start = $3
                        """,
                        cap.time_window,
                        cap.role,
                        window_start,
                    )
                    running_total = float(row["running_total"]) if row is not None else 0.0
                    cap_usd = float(cap.cap_usd)
                    utilization_ratio = running_total / cap_usd if cap_usd > 0 else 0.0
                    log.info(
                        "budget_counter_snapshot",
                        role=cap.role,
                        time_window=cap.time_window,
                        window_start=window_start.isoformat(),
                        running_total=running_total,
                        cap_usd=cap_usd,
                        utilization_ratio=utilization_ratio,
                    )
                    emitted += 1
        log.debug("budget_counter_snapshot_emitted", count=emitted)
        return emitted

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _lock_counters(
        self,
        conn: asyncpg.Connection,
        *,
        caps: Sequence[Any],
        user_id: UUID | None,
        provider: str | None,
    ) -> list[tuple[Any, ...]]:
        """Upsert + lock every counter row matching the given cap set.

        Locks are acquired in ascending counter ``id`` order — the order that
        ``commit`` / ``refund`` / the reaper update counters in — so a reserve
        cannot deadlock with a settlement or with another reserve.

        Returns:
            List of ``(cap_entry, counter_id, running_total)`` tuples.
        """
        # Upsert each counter row first (no-op if it already exists), then
        # lock them all in a second pass ordered by id.
        for cap in caps:
            window_start = _window_start(cap.time_window)
            await conn.execute(
                """
                INSERT INTO budget_counters
                    (user_id, time_window, provider, role, window_start,
                     running_total, updated_at)
                VALUES ($1, $2, $3, $4, $5, 0, NOW())
                ON CONFLICT (user_id, time_window, provider, role, window_start)
                DO NOTHING
                """,
                user_id,
                cap.time_window,
                provider,
                cap.role,
                window_start,
            )

        # Find every counter id without locking, then lock in ascending id
        # order. Locking in cap order and sorting afterwards does not set the
        # lock order, so two transactions could take the same rows in opposite
        # order and deadlock.
        ids: list[tuple[Any, int]] = []
        for cap in caps:
            window_start = _window_start(cap.time_window)
            counter_id = await conn.fetchval(
                """
                SELECT id FROM budget_counters
                 WHERE user_id IS NOT DISTINCT FROM $1
                   AND time_window = $2
                   AND provider IS NOT DISTINCT FROM $3
                   AND role = $4
                   AND window_start = $5
                """,
                user_id,
                cap.time_window,
                provider,
                cap.role,
                window_start,
            )
            assert counter_id is not None  # we just upserted
            ids.append((cap, counter_id))
        ids.sort(key=lambda pair: pair[1])

        rows: list[tuple[Any, ...]] = []
        for cap, counter_id in ids:
            running_total = await conn.fetchval(
                "SELECT running_total FROM budget_counters WHERE id = $1 FOR UPDATE",
                counter_id,
            )
            rows.append((cap, counter_id, running_total))
        return rows

    async def _counter_ids_for_role(
        self,
        conn: asyncpg.Connection,
        *,
        role: str,
    ) -> list[int]:
        """Re-derive counter ids that a reservation for ``role`` incremented."""
        caps = self.config.caps_for(role)
        ids: list[int] = []
        for cap in caps:
            window_start = _window_start(cap.time_window)
            row = await conn.fetchrow(
                """
                SELECT id FROM budget_counters
                 WHERE user_id IS NULL
                   AND time_window = $1
                   AND provider IS NULL
                   AND role = $2
                   AND window_start = $3
                """,
                cap.time_window,
                cap.role,
                window_start,
            )
            if row is not None:
                ids.append(row["id"])
        return sorted(ids)

    async def _settle_counter_ids(
        self,
        conn: asyncpg.Connection,
        row: asyncpg.Record,
    ) -> list[int]:
        """Return the counter ids a settlement of ``row`` must adjust.

        Uses the ids ``reserve()`` stored on the reservation, so the rows that
        were incremented are the rows that are settled, even after a daily or
        weekly boundary (FRE-1690). A row written before migration 0036 has
        ``counter_ids`` NULL and falls back to the current-window derivation.

        Args:
            conn: Connection inside the settlement transaction.
            row: Reservation row carrying ``role`` and ``counter_ids``.

        Returns:
            Counter ids in ascending order (the lock order of ``reserve()``).
        """
        stored = row["counter_ids"]
        if stored is None:
            return await self._counter_ids_for_role(conn, role=row["role"])
        return sorted(stored)

    async def _insert_uncapped_reservation(
        self,
        conn: asyncpg.Connection,
        *,
        role: str,
        amount: Decimal,
        trace_id: UUID | None,
        session_id: UUID | None = None,
        task_id: UUID | None = None,
    ) -> ReservationId:
        """Write a reservation row when there are no applicable caps.

        Reaches a placeholder ``budget_counters`` row (creating it if
        needed) so the foreign key holds. Used only when ``BudgetConfig``
        declares zero caps — production configs always have at least the
        ``_total`` weekly cap so this is a test/dev-only path.
        """
        await conn.execute(
            """
            INSERT INTO budget_counters
                (user_id, time_window, provider, role, window_start, running_total, updated_at)
            VALUES (NULL, 'weekly', NULL, '_total', $1, 0, NOW())
            ON CONFLICT (user_id, time_window, provider, role, window_start) DO NOTHING
            """,
            _window_start("weekly"),
        )
        row = await conn.fetchrow(
            """
            SELECT id FROM budget_counters
             WHERE user_id IS NULL AND time_window = 'weekly'
               AND provider IS NULL AND role = '_total'
               AND window_start = $1
            """,
            _window_start("weekly"),
        )
        assert row is not None
        ins = await conn.fetchrow(
            """
            INSERT INTO budget_reservations (
                counter_id, role, amount_usd, status,
                created_at, expires_at, trace_id, session_id, task_id, counter_ids
            )
            VALUES ($1, $2, $3, $4, NOW(), NOW() + ($5 || ' seconds')::interval, $6, $7, $8, '{}')
            RETURNING reservation_id
            """,
            row["id"],
            role,
            amount,
            ReservationStatus.ACTIVE.value,
            str(RESERVATION_TTL_SECONDS),
            trace_id,
            session_id,
            task_id,
        )
        rid: UUID = ins["reservation_id"]
        return rid


# ---------------------------------------------------------------------------
# Window arithmetic
# ---------------------------------------------------------------------------


def _window_start(time_window: str, now: datetime | None = None) -> datetime:
    """Return the UTC boundary of the current window.

    Matches the Postgres ``date_trunc`` used in the migration backfill so
    the row that a reservation locks is the same row the migration created.

    Args:
        time_window: ``daily`` or ``weekly``.
        now: Reference instant; defaults to ``datetime.now(timezone.utc)``.
            Callers that compute several windows as one consistent batch
            (e.g. :meth:`CostGate.snapshot_counters`) pass a single captured
            ``now`` so the batch can't straddle a midnight / week boundary.

    Returns:
        UTC ``datetime`` at the start of the window containing ``now``.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if time_window == TimeWindow.DAILY.value:
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if time_window == TimeWindow.WEEKLY.value:
        # ISO week: Monday is day 0. Postgres date_trunc('week', …) is the
        # same convention.
        monday = now - timedelta(days=now.weekday())
        return monday.replace(hour=0, minute=0, second=0, microsecond=0)
    raise ValueError(f"unknown time_window: {time_window}")


def _window_resets_at(time_window: str) -> datetime:
    """Return the UTC boundary of the *next* window — the reset time."""
    start = _window_start(time_window)
    if time_window == TimeWindow.DAILY.value:
        return start + timedelta(days=1)
    if time_window == TimeWindow.WEEKLY.value:
        return start + timedelta(days=7)
    raise ValueError(f"unknown time_window: {time_window}")
