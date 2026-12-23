# ruff: noqa: D103
"""The owner's Stop over the WebSocket (ADR-0159 Amendment 2, A6; FRE-1948).

The handler runs on the test stack. ``running_pool`` stands for the supervisor's pool. The file name
holds ``budget`` so that the CI filter of the integration job runs it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.dev_agent import gateway
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_broker.tokens import issue_job_token
from personal_agent.service.auth import RequestUser
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.ws_endpoint import _ConnectionState, handle_job_stop

from .conftest import MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def running(admin_pool: asyncpg.Pool, make_job: MakeJob) -> DevJob:
    job = await make_job()
    await admin_pool.execute("UPDATE dev_jobs SET state = 'running' WHERE id = $1", job.id)
    await issue_job_token(
        admin_pool,
        job_id=job.id,
        model_key=job.model_id,
        trace_id=job.trace_id,
        session_id=job.session_id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        job_cap_usd=Decimal("5"),
    )
    return job


@pytest.fixture(autouse=True)
def the_pool(admin_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "running_pool", lambda: admin_pool)


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture the cards. No test may reach the real store."""
    cards: list[dict[str, object]] = []

    async def push(event: object, session_id: str) -> bool:
        cards.append(to_agui_event(event))  # type: ignore[arg-type]
        return True

    monkeypatch.setattr(transport_mod, "_push_event", push)
    return cards


_PROBE = "probe@example.invalid"


def _conn(  # type: ignore[no-untyped-def]
    job: DevJob,
    *,
    user_id: object | None = None,
    session_id: object | None = None,
    email="x@example.invalid",
):
    return _ConnectionState(
        websocket=None,  # type: ignore[arg-type]
        user=RequestUser(
            user_id=user_id or job.user_id,  # type: ignore[arg-type]
            email=email,
            display_name=None,
        ),
        session_id=str(session_id or job.session_id),
        outbound_queue=asyncio.Queue(maxsize=10),
    )


def _message(job: DevJob, **overrides: object) -> dict[str, object]:
    message: dict[str, object] = {"type": "DEV_JOB_STOP", "job_id": str(job.id)}
    message.update(overrides)
    return message


async def _token(pool: asyncpg.Pool, job: DevJob) -> tuple[str, str | None]:
    row = await pool.fetchrow(
        "SELECT status, stop_reason FROM dev_job_tokens WHERE job_id = $1", job.id
    )
    return row["status"], row["stop_reason"]


def _answers(sent: list[dict[str, object]]) -> list[object]:
    return [
        e["data"]["value"].get("stop_answer")  # type: ignore[index, union-attr]
        for e in sent
        if e["data"]["key"] == "dev_job"  # type: ignore[index]
    ]


async def test_the_owners_stop_stops_the_token_and_the_card_says_accepted(
    admin_pool: asyncpg.Pool, running: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_job_stop(_conn(running), _message(running))
    assert await _token(admin_pool, running) == ("stopped", "owner_stop")
    assert _answers(sent) == [{"result": "accepted"}]


async def test_a_second_stop_changes_nothing_and_the_card_says_so(
    admin_pool: asyncpg.Pool, running: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_job_stop(_conn(running), _message(running))
    await handle_job_stop(_conn(running), _message(running))
    assert await _token(admin_pool, running) == ("stopped", "owner_stop")
    assert _answers(sent) == [{"result": "accepted"}, {"result": "already_stopped"}]


async def test_a_stop_after_the_end_changes_nothing_and_the_card_says_so(
    admin_pool: asyncpg.Pool, running: DevJob, sent: list[dict[str, object]]
) -> None:
    await admin_pool.execute(
        "UPDATE dev_job_tokens SET status = 'revoked' WHERE job_id = $1", running.id
    )
    await admin_pool.execute(
        "UPDATE dev_jobs SET state = 'succeeded', ended_at = NOW() WHERE id = $1", running.id
    )
    await handle_job_stop(_conn(running), _message(running))
    assert await _token(admin_pool, running) == ("revoked", None)
    assert _answers(sent) == [{"result": "already_ended"}]
    assert sent[-1]["data"]["value"]["ended"] is True  # type: ignore[index]


@pytest.mark.parametrize("case", ["other_user", "other_session", "bad_job_id"])
async def test_a_message_that_is_not_the_owners_changes_nothing(
    admin_pool: asyncpg.Pool, running: DevJob, case: str
) -> None:
    conn = _conn(running)
    message = _message(running)
    if case == "other_user":
        conn = _conn(running, user_id=uuid4())
    elif case == "other_session":
        conn = _conn(running, session_id=uuid4())
    else:
        message["job_id"] = "not-a-uuid"
    await handle_job_stop(conn, message)
    assert await _token(admin_pool, running) == ("active", None)


async def test_a_probe_connection_cannot_stop_a_job(
    admin_pool: asyncpg.Pool,
    running: DevJob,
    sent: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "probe_user_email", _PROBE)
    await handle_job_stop(_conn(running, email=_PROBE), _message(running))
    assert await _token(admin_pool, running) == ("active", None)
    assert sent == []


async def test_a_card_of_another_session_is_never_sent(
    running: DevJob, sent: list[dict[str, object]]
) -> None:
    await handle_job_stop(_conn(running, session_id=uuid4()), _message(running))
    assert all(
        e["data"]["value"]["job_id"] != str(running.id)  # type: ignore[index]
        for e in sent
        if e["data"]["key"] == "dev_job"  # type: ignore[index]
    )


async def test_no_running_supervisor_changes_nothing(
    admin_pool: asyncpg.Pool, running: DevJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "running_pool", lambda: None)
    await handle_job_stop(_conn(running), _message(running))
    assert await _token(admin_pool, running) == ("active", None)
