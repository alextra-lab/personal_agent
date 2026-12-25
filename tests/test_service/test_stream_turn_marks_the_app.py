# ruff: noqa: D103
"""FRE-1998 part C: the stream turn marks itself as an app turn, and the mark ends with the turn.

The turn body reads ``is_app_turn()`` while it runs, like a tool call would. A probe identity
gets no mark. A ``/chat`` turn never goes through this body, so it has none either.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from tests._helpers.request_tasks import run_turn

from personal_agent.app_turn_context import is_app_turn
from personal_agent.service.request_tasks import get_request_task_registry
from personal_agent.transport.agui import ws_endpoint

_USER = uuid4()


@pytest.fixture(autouse=True)
def _no_turn_registry_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )


@asynccontextmanager
async def _fake_db_session(_mock_db: MagicMock):
    yield _mock_db


async def _run(probe: bool, session_id: str, seen: list[bool]) -> None:
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)

    async def _handle(*_a: object, **_k: object) -> dict[str, str]:
        seen.append(is_app_turn())
        return {"reply": "hi", "trace_id": "trace-1"}

    orchestrator = MagicMock()
    orchestrator.session_manager.get_session.return_value = None
    orchestrator.handle_user_request = AsyncMock(side_effect=_handle)
    with (
        patch("personal_agent.service.app._append_assistant_message_background", AsyncMock()),
        patch("personal_agent.service.app._validate_attachments", AsyncMock(return_value=[])),
        patch("personal_agent.transport.agui.transport.emit_done", AsyncMock()),
        patch("personal_agent.transport.agui.transport._push_event", AsyncMock()),
        patch("personal_agent.orchestrator.Orchestrator", return_value=orchestrator),
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch("personal_agent.service.app.AsyncSessionLocal") as local,
    ):
        local.side_effect = lambda: _fake_db_session(MagicMock())
        if probe:
            from personal_agent.service.app import _process_chat_stream_background

            record = get_request_task_registry().spawn(
                _process_chat_stream_background(
                    session_id=session_id,
                    message="hello",
                    user_id=_USER,
                    trace_id="trace-1",
                    probe_turn=True,
                ),
                trace_id="trace-1",
                session_id=session_id,
            )
            assert record.task is not None
            await record.task
        else:
            await run_turn(
                session_id=session_id, message="hello", user_id=_USER, trace_id="trace-1"
            )


@pytest.mark.asyncio
async def test_the_stream_turn_is_an_app_turn_while_it_runs_and_not_after() -> None:
    session_id = str(uuid4())
    seen: list[bool] = []
    ws_endpoint._approval_gap_expired.add(session_id)

    await _run(False, session_id, seen)

    assert seen == [True]
    assert is_app_turn() is False  # the mark lived in the turn's task only
    assert session_id not in ws_endpoint._approval_gap_expired  # a new turn clears the gap


@pytest.mark.asyncio
async def test_a_probe_turn_is_not_an_app_turn() -> None:
    session_id = str(uuid4())
    seen: list[bool] = []
    ws_endpoint._approval_gap_expired.add(session_id)

    await _run(True, session_id, seen)

    assert seen == [False]
    assert session_id in ws_endpoint._approval_gap_expired
    ws_endpoint._approval_gap_expired.discard(session_id)
