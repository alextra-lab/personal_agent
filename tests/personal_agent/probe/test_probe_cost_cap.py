"""FRE-1886 criterion 5: the probe cost cap is a hard reservation, with a 429 in front.

Unit tests run with no database. The integration tests need the test-stack Postgres
(``make test-infra-up``, :5433) and run with ``pytest -m integration``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.config import settings
from personal_agent.cost_gate import (
    BudgetConfig,
    BudgetDenied,
    CapEntry,
    CostGate,
    OnDenialBehaviour,
    RoleConfig,
)
from personal_agent.cost_gate.gate import _window_start
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from personal_agent.probe_context import bind_probe_turn, is_probe_turn, reset_probe_turn
from personal_agent.service import app as app_module
from personal_agent.service.database import get_db_session

_PROBE = "probe@example.invalid"
_OWNER = "owner@example.invalid"


def _config(role: str, *, probe_cap: Decimal | None) -> BudgetConfig:
    """Build a config with one role, a weekly total and, optionally, a daily probe cap."""
    caps = [
        CapEntry(time_window="daily", role=role, cap_usd=Decimal("10.00")),
        CapEntry(time_window="weekly", role="_total", cap_usd=Decimal("100.00")),
    ]
    if probe_cap is not None:
        caps.append(CapEntry(time_window="daily", role="probe", cap_usd=probe_cap))
    return BudgetConfig(
        roles={
            role: RoleConfig(
                default_output_tokens=256, safety_factor=1.2, on_denial=OnDenialBehaviour.RAISE
            )
        },
        caps=caps,
    )


# -- ingress: 429 before the turn starts ------------------------------------------------


@pytest.fixture
def dev_identity(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Dev posture with the users table stubbed: the email header decides identity."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    monkeypatch.setattr(settings, "agent_owner_email", _OWNER)
    monkeypatch.setattr(settings, "probe_user_email", _PROBE)
    with (
        patch(
            "personal_agent.service.auth._get_user_with_display_name",
            new_callable=AsyncMock,
            return_value=(uuid4(), None),
        ),
        patch("personal_agent.service.auth._get_db_session") as db,
    ):
        db.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        db.return_value.__aexit__ = AsyncMock(return_value=False)
        yield


def _app() -> FastAPI:
    """Build an app with the real routes of the service."""
    app = FastAPI()
    for route in app_module.app.routes:
        app.router.routes.append(route)

    async def _db() -> Any:
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = _db
    return app


def _spent_gate(spent: bool = True) -> MagicMock:
    gate = MagicMock()
    gate.probe_cap_spent = AsyncMock(return_value=spent)
    return gate


def test_chat_returns_429_before_any_model_call_when_the_cap_is_spent(dev_identity: None) -> None:
    """Criterion 5: no session, no gateway pipeline and no orchestrator call start."""
    impl = AsyncMock()
    orchestrator = AsyncMock()
    with (
        patch(
            "personal_agent.service.probe_cap.get_default_gate_or_none", return_value=_spent_gate()
        ),
        patch.object(app_module, "_chat_impl", impl),
        patch.object(app_module, "run_gateway_pipeline", AsyncMock()) as pipeline,
        patch("personal_agent.orchestrator.Orchestrator.handle_user_request", orchestrator),
        TestClient(_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat",
            params={"message": "hi"},
            headers={"cf-access-authenticated-user-email": _PROBE},
        )
    assert resp.status_code == 429
    assert int(resp.headers["retry-after"]) >= 1
    impl.assert_not_awaited()
    pipeline.assert_not_awaited()
    orchestrator.assert_not_awaited()


def test_chat_stream_returns_429_before_the_stream_task_starts(dev_identity: None) -> None:
    """Criterion 5: no stream task is spawned and no dedup entry is made."""
    registry = MagicMock()
    dedup = MagicMock()
    with (
        patch(
            "personal_agent.service.probe_cap.get_default_gate_or_none", return_value=_spent_gate()
        ),
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(app_module, "get_deduplicator", return_value=dedup),
        TestClient(_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat/stream",
            data={"message": "hi", "session_id": str(uuid4())},
            headers={"cf-access-authenticated-user-email": _PROBE},
        )
    assert resp.status_code == 429
    registry.spawn.assert_not_called()
    dedup.check_and_record.assert_not_called()


def test_the_owner_is_never_checked_against_the_probe_cap(dev_identity: None) -> None:
    """Seeded negative: the same spent gate does not stop a normal user."""
    impl = AsyncMock(return_value={"session_id": "s", "response": "ok", "trace_id": "t"})
    gate = _spent_gate()
    with (
        patch("personal_agent.service.probe_cap.get_default_gate_or_none", return_value=gate),
        patch.object(app_module, "_chat_impl", impl),
        patch.object(app_module, "_record_first_token", AsyncMock()),
        TestClient(_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat",
            params={"message": "hi"},
            headers={"cf-access-authenticated-user-email": _OWNER},
        )
    assert resp.status_code == 200
    gate.probe_cap_spent.assert_not_awaited()


def test_a_probe_below_its_cap_is_admitted(dev_identity: None) -> None:
    """The check passes when the cap has room."""
    impl = AsyncMock(return_value={"session_id": "s", "response": "ok", "trace_id": "t"})
    with (
        patch(
            "personal_agent.service.probe_cap.get_default_gate_or_none",
            return_value=_spent_gate(False),
        ),
        patch.object(app_module, "_chat_impl", impl),
        patch.object(app_module, "_record_first_token", AsyncMock()),
        TestClient(_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat",
            params={"message": "hi"},
            headers={"cf-access-authenticated-user-email": _PROBE},
        )
    assert resp.status_code == 200


def test_a_probe_with_no_gate_is_refused(dev_identity: None) -> None:
    """Fail closed: without a cost gate the cap cannot hold, so the turn does not start."""
    with (
        patch("personal_agent.service.probe_cap.get_default_gate_or_none", return_value=None),
        TestClient(_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat",
            params={"message": "hi"},
            headers={"cf-access-authenticated-user-email": _PROBE},
        )
    assert resp.status_code == 503


# -- the gate: every reservation in a probe context carries the probe cap ----------------


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[Any] = []

    def transaction(self) -> Any:
        class _Tx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Tx()

    async def fetchrow(self, *args: Any) -> dict[str, Any]:
        return {"reservation_id": uuid4()}

    async def execute(self, *args: Any) -> None:
        self.executed.append(args)


def _gate_with_fake_pool(config: BudgetConfig) -> tuple[CostGate, list[list[str]]]:
    """Build a gate whose lock step records the roles of the caps that it was handed."""
    gate = CostGate(config, "postgresql://u:p@localhost:5433/db")
    conn = _FakeConn()

    class _Acquire:
        async def __aenter__(self) -> _FakeConn:
            return conn

        async def __aexit__(self, *exc: object) -> None:
            return None

    pool = MagicMock()
    pool.acquire = lambda: _Acquire()
    gate.pool = pool
    seen: list[list[str]] = []

    async def _lock(_conn: Any, *, caps: Any, user_id: Any, provider: Any) -> list[Any]:
        seen.append([cap.role for cap in caps])
        return [(cap, index + 1, Decimal(0)) for index, cap in enumerate(caps)]

    gate._lock_counters = _lock  # type: ignore[method-assign,assignment]
    return gate, seen


@pytest.mark.asyncio
async def test_reserve_adds_the_probe_cap_only_in_a_probe_context() -> None:
    """A background call in a probe context reserves against the ``probe`` cap."""
    gate, seen = _gate_with_fake_pool(_config("main_inference", probe_cap=Decimal("1.00")))

    await gate.reserve("main_inference", Decimal("0.01"))
    assert seen[-1] == ["main_inference", "_total"]  # a normal call, unchanged

    token = bind_probe_turn(True)
    try:
        # A background task copies the context of the turn that started it.
        await asyncio.create_task(gate.reserve("main_inference", Decimal("0.01")))
        await asyncio.to_thread(lambda: is_probe_turn() or (_ for _ in ()).throw(AssertionError()))
    finally:
        reset_probe_turn(token)
    assert seen[-1] == ["main_inference", "_total", "probe"]
    assert is_probe_turn() is False  # the reset is complete


@pytest.mark.asyncio
async def test_reserve_denies_when_the_budget_file_holds_no_probe_cap() -> None:
    """Fail closed: a missing cap must not mean no limit."""
    gate, seen = _gate_with_fake_pool(_config("main_inference", probe_cap=None))
    token = bind_probe_turn(True)
    try:
        with pytest.raises(BudgetDenied) as denied:
            await gate.reserve("main_inference", Decimal("0.01"))
    finally:
        reset_probe_turn(token)
    assert denied.value.role == "probe"
    assert seen == []  # no counter was touched


# -- the gate against real counters (test-stack Postgres) ---------------------------------


@pytest_asyncio.fixture
async def real_gate() -> AsyncIterator[tuple[CostGate, str, asyncpg.Pool]]:
    """A connected gate with a USD 0.10 daily probe cap, and a pool to read the counters."""
    role = f"test_{uuid4().hex[:8]}"
    gate = CostGate(config=_config(role, probe_cap=Decimal("0.10")), db_url=settings.database_url)
    await gate.connect()
    pool = await asyncpg.create_pool(
        _normalize_asyncpg_dsn(settings.database_url), min_size=1, max_size=2
    )
    assert pool is not None
    try:
        yield gate, role, pool
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM budget_reservations WHERE role = $1", role)
            await conn.execute("DELETE FROM budget_counters WHERE role IN ($1, 'probe')", role)
        await pool.close()
        await gate.disconnect()


async def _total(pool: asyncpg.Pool, role: str, window: str) -> Decimal:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            """
            SELECT running_total FROM budget_counters
             WHERE user_id IS NULL AND time_window = $1 AND provider IS NULL
               AND role = $2 AND window_start = $3
            """,
            window,
            role,
            _window_start(window),
        )
    return Decimal(value) if value is not None else Decimal(0)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_probe_reservation_counts_on_the_probe_cap_and_the_callers_lane(
    real_gate: tuple[CostGate, str, asyncpg.Pool],
) -> None:
    """Probe spend counts against the probe cap, its own lane and ``_total``, and settles on all."""
    gate, role, pool = real_gate
    token = bind_probe_turn(True)
    try:
        reservation = await asyncio.create_task(gate.reserve(role, Decimal("0.06")))
    finally:
        reset_probe_turn(token)
    assert await _total(pool, "probe", "daily") == Decimal("0.06")
    assert await _total(pool, role, "daily") == Decimal("0.06")

    await gate.commit(reservation, Decimal("0.02"))
    assert await _total(pool, "probe", "daily") == Decimal("0.02")
    assert await _total(pool, role, "daily") == Decimal("0.02")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_normal_reservation_leaves_the_probe_counter_alone(
    real_gate: tuple[CostGate, str, asyncpg.Pool],
) -> None:
    """Seeded negative: outside a probe context, the probe counter does not move."""
    gate, role, pool = real_gate
    await gate.reserve(role, Decimal("0.06"))
    assert await _total(pool, role, "daily") == Decimal("0.06")
    assert await _total(pool, "probe", "daily") == Decimal(0)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_probe_cap_refuses_the_call_that_would_pass_it(
    real_gate: tuple[CostGate, str, asyncpg.Pool],
) -> None:
    """The cap is hard: a second reservation that would pass USD 0.10 is denied, and nothing moves."""
    gate, role, pool = real_gate
    token = bind_probe_turn(True)
    try:
        await gate.reserve(role, Decimal("0.06"))
        with pytest.raises(BudgetDenied) as denied:
            await gate.reserve(role, Decimal("0.06"))
        assert await gate.probe_cap_spent() is False  # room is left, the next call is too big
        await gate.reserve(role, Decimal("0.04"))
        assert await gate.probe_cap_spent() is True  # now the ingress check closes
    finally:
        reset_probe_turn(token)
    assert denied.value.role == "probe"
    assert await _total(pool, role, "daily") == Decimal("0.10")
