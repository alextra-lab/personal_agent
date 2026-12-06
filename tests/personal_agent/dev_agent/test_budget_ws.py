# ruff: noqa: D103
"""The owner's answer to a budget question over the WebSocket (ADR-0159 A1.6; FRE-1826 AC-11).

The handler runs on the test stack. ``running_pool`` stands for the supervisor's pool.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent import gateway
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_broker.tokens import issue_job_token
from personal_agent.service.auth import RequestUser
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.ws_endpoint import _ConnectionState, handle_budget_decision

from .conftest import MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def waiting(admin_pool: asyncpg.Pool, make_job: MakeJob) -> AsyncIterator[DevJob]:
    job = await make_job()
    now = datetime.now(timezone.utc)
    month = date(random.randint(2200, 9000), random.randint(1, 12), 1)
    await issue_job_token(
        admin_pool,
        job_id=job.id,
        model_key=job.model_id,
        trace_id=job.trace_id,
        session_id=job.session_id,
        expires_at=now + timedelta(hours=1),
        job_cap_usd=Decimal("5"),
    )
    await admin_pool.execute(
        "UPDATE dev_job_tokens SET status = 'paused', pause_reason = 'budget_step',"
        " pause_job_overflow_usd = 0.43, pause_month_overflow_usd = 0, pause_month = $2,"
        " paused_at = $3 WHERE job_id = $1",
        job.id,
        month,
        now - timedelta(seconds=5),
    )
    await admin_pool.execute("UPDATE dev_jobs SET state = 'awaiting_budget' WHERE id = $1", job.id)
    await admin_pool.execute(
        "INSERT INTO dev_job_pauses (job_id, step, binding_cap, needed_usd, job_amount_usd,"
        " month_amount_usd, month_start, started_at) VALUES ($1, 1, 'job', 0.43, 5, 0, $2, $3)",
        job.id,
        month,
        now,
    )
    yield job


@pytest.fixture(autouse=True)
def the_pool(admin_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "running_pool", lambda: admin_pool)


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture the cards. A refused answer sends the card again, and no test may reach the real store."""
    cards: list[dict[str, object]] = []

    async def push(event: object, session_id: str) -> bool:
        cards.append(to_agui_event(event))  # type: ignore[arg-type]
        return True

    monkeypatch.setattr(transport_mod, "_push_event", push)
    return cards


def _conn(job: DevJob, *, user_id: object | None = None, session_id: object | None = None):  # type: ignore[no-untyped-def]
    return _ConnectionState(
        websocket=None,  # type: ignore[arg-type]
        user=RequestUser(
            user_id=user_id or job.user_id, email="x@example.invalid", display_name=None
        ),  # type: ignore[arg-type]
        session_id=str(session_id or job.session_id),
        outbound_queue=asyncio.Queue(maxsize=10),
    )


def _message(job: DevJob, decision: str = "extend", **overrides: object) -> dict[str, object]:
    message: dict[str, object] = {
        "type": "DEV_JOB_BUDGET_DECISION",
        "job_id": str(job.id),
        "step": 1,
        "decision": decision,
    }
    message.update(overrides)
    return message


async def _rows(pool: asyncpg.Pool, job: DevJob) -> list[tuple[str, object]]:
    return [
        (r["decision"], r["user_id"])
        for r in await pool.fetch(
            "SELECT decision, user_id FROM dev_job_extensions WHERE job_id = $1", job.id
        )
    ]


async def test_the_owners_extend_raises_the_cap(admin_pool: asyncpg.Pool, waiting: DevJob) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting))
    assert await _rows(admin_pool, waiting) == [("extend", waiting.user_id)]
    token = await admin_pool.fetchrow(
        "SELECT status, job_cap_usd FROM dev_job_tokens WHERE job_id = $1", waiting.id
    )
    assert (token["status"], token["job_cap_usd"]) == ("active", Decimal("10.000000"))


async def test_the_owners_stop_writes_a_stop_row(admin_pool: asyncpg.Pool, waiting: DevJob) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting, "stop"))
    assert await _rows(admin_pool, waiting) == [("stop", waiting.user_id)]


@pytest.mark.parametrize(
    "case",
    [
        "other_user",
        "other_session",
        "unknown_decision",
        "step_is_text",
        "bad_job_id",
        "step_is_bool",
    ],
)
async def test_a_message_that_is_not_the_owners_changes_nothing(
    admin_pool: asyncpg.Pool, waiting: DevJob, case: str
) -> None:
    conn = _conn(waiting)
    message = _message(waiting)
    if case == "other_user":
        conn = _conn(waiting, user_id=uuid4())
    elif case == "other_session":
        conn = _conn(waiting, session_id=uuid4())
    elif case == "unknown_decision":
        message["decision"] = "approve"
    elif case == "step_is_text":
        message["step"] = "1"
    elif case == "step_is_bool":
        message["step"] = True
    else:
        message["job_id"] = "not-a-uuid"

    await handle_budget_decision(conn, message)

    assert await _rows(admin_pool, waiting) == []
    token = await admin_pool.fetchrow(
        "SELECT status, job_cap_usd FROM dev_job_tokens WHERE job_id = $1", waiting.id
    )
    assert (token["status"], token["job_cap_usd"]) == ("paused", Decimal("5.000000"))


async def test_a_second_answer_changes_nothing(admin_pool: asyncpg.Pool, waiting: DevJob) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting))
    await handle_budget_decision(_conn(waiting), _message(waiting, "stop"))
    assert await _rows(admin_pool, waiting) == [("extend", waiting.user_id)]


async def test_no_running_supervisor_changes_nothing(
    admin_pool: asyncpg.Pool, waiting: DevJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "running_pool", lambda: None)
    await handle_budget_decision(_conn(waiting), _message(waiting))
    assert await _rows(admin_pool, waiting) == []


def _answers(sent: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        e["data"]["value"]["budget_answer"]  # type: ignore[index]
        for e in sent
        if e["data"]["key"] == "dev_job"  # type: ignore[index]
    ]


async def test_an_accepted_answer_sends_the_current_card_with_its_result(
    waiting: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting))
    assert _answers(sent) == [{"step": 1, "result": "accepted"}]


async def test_a_refused_answer_sends_the_card_with_the_reason(
    waiting: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting))
    await handle_budget_decision(_conn(waiting), _message(waiting, "stop"))
    assert [a["result"] for a in _answers(sent)] == ["accepted", "already_answered"]


async def test_no_running_supervisor_still_sends_the_card(
    admin_pool: asyncpg.Pool,
    waiting: DevJob,
    sent: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.transport.agui import ws_endpoint as we

    monkeypatch.setattr(gateway, "running_pool", lambda: None)
    payload = {
        "event": "state",
        "job_id": str(waiting.id),
        "state": "awaiting_budget",
        "ended": False,
    }

    class FakeStore:
        def __init__(self, db: object) -> None:
            pass

        async def latest(self, session_id: object) -> dict[str, object]:
            return dict(payload)

    class FakeSession:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(we, "JobCardStore", FakeStore)
    monkeypatch.setattr(we, "AsyncSessionLocal", lambda: FakeSession())

    await handle_budget_decision(_conn(waiting), _message(waiting))

    assert _answers(sent) == [{"step": 1, "result": "no_supervisor"}]


async def test_a_message_with_a_bad_shape_still_sends_the_card_of_the_session(
    waiting: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_budget_decision(_conn(waiting), _message(waiting, step="1"))
    cards = [e["data"]["value"] for e in sent if e["data"]["key"] == "dev_job"]  # type: ignore[index]
    assert [c["job_id"] for c in cards] == [str(waiting.id)]  # type: ignore[index]
    assert cards[0]["budget_answer"] is None  # type: ignore[index]  # no step to answer


async def test_a_card_of_another_session_is_never_sent(
    admin_pool: asyncpg.Pool, waiting: DevJob, sent: list[dict[str, object]]
) -> None:
    """The job id of the message belongs to another session: the answer is refused, and the card sent is this session's own (none)."""
    await handle_budget_decision(_conn(waiting, session_id=uuid4()), _message(waiting))
    assert all(
        e["data"]["value"]["job_id"] != str(waiting.id)  # type: ignore[index]
        for e in sent
        if e["data"]["key"] == "dev_job"  # type: ignore[index]
    )
