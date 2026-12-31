"""FRE-2034 — a turn that was accepted and then stopped runs no recall and calls no model.

The real background task of ``/chat/stream`` runs with the real orchestrator. Only the substrate
is replaced: the database, the gateway pipeline (to see that it does not run), the model client
(to see that it is not called) and the push of events (to see ``CANCELLED``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.transport.agui import ws_endpoint
from tests._helpers.request_tasks import spawn_turn

_USER_ID = uuid4()


@asynccontextmanager
async def _fake_db_session(_db: MagicMock) -> AsyncIterator[MagicMock]:
    yield _db


@pytest.fixture(autouse=True)
def _clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # The real orchestrator writes a capture of the turn. In the real folder, the backfill of a
    # later test finds that file and indexes it.
    monkeypatch.setattr("personal_agent.captains_log.capture._get_captures_dir", lambda: tmp_path)
    yield
    ws_endpoint._session_cancel_events.clear()
    for key in list(ws_endpoint._active_connections):
        ws_endpoint._active_connections.pop(key, None)


@pytest.mark.asyncio
async def test_an_accepted_turn_that_is_stopped_runs_no_pipeline_and_no_model_call() -> None:
    """Accepted, then Stop: CANCELLED, the pipeline is skipped, no model is called."""
    session_id = str(uuid4())
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)
    pushed: list[Any] = []

    async def _push(event: Any, _session_id: str) -> None:
        pushed.append(event)

    pipeline = AsyncMock(return_value=None)
    respond = AsyncMock()
    llm = MagicMock(respond=respond, model_configs={})

    ws_endpoint._active_connections[session_id] = ws_endpoint._ConnectionState(
        websocket=MagicMock(),
        user=MagicMock(),
        session_id=session_id,
        outbound_queue=asyncio.Queue(),
    )
    ws_endpoint._get_or_create_cancel_event(session_id)

    with (
        patch("personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])),
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch(
            "personal_agent.service.app.AsyncSessionLocal",
            side_effect=lambda: _fake_db_session(MagicMock()),
        ),
        patch("personal_agent.service.app.run_gateway_pipeline", new=pipeline),
        patch(
            "personal_agent.transport.agui.transport.open_turn", new=AsyncMock(return_value=None)
        ),
        patch("personal_agent.transport.agui.transport._push_event", new=_push),
        patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=llm),
    ):
        record = spawn_turn(
            session_id=session_id,
            message="a question",
            user_id=_USER_ID,
            trace_id="trace-fre2034-real-task",
        )
        # The request is accepted. The Stop comes before the task has run a line.
        ws_endpoint.request_cancel(session_id)
        assert record.task is not None
        await asyncio.wait_for(record.task, timeout=30)

    assert pipeline.await_count == 0, "the recall of the pipeline must not run for a stopped turn"
    assert respond.await_count == 0, "no model may be called for a stopped turn"
    assert [type(e).__name__ for e in pushed].count("CancelledEvent") == 1
    # The message of the owner is stored: the turn is stopped, the conversation keeps its question.
    stored = [c.args[1] for c in repo.append_message.await_args_list]
    assert any(m.get("role") == "user" and m.get("content") == "a question" for m in stored)


@pytest.mark.asyncio
async def test_a_turn_with_no_stop_still_runs_the_pipeline() -> None:
    """The guard of the pipeline fires only for a Stop."""
    session_id = str(uuid4())
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)
    pipeline = AsyncMock(return_value=None)
    orchestrator = MagicMock()
    orchestrator.session_manager = MagicMock()
    orchestrator.session_manager.get_session.return_value = None
    orchestrator.handle_user_request = AsyncMock(return_value={"reply": "hi", "trace_id": "t"})

    with (
        patch("personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])),
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch(
            "personal_agent.service.app.AsyncSessionLocal",
            side_effect=lambda: _fake_db_session(MagicMock()),
        ),
        patch("personal_agent.service.app.run_gateway_pipeline", new=pipeline),
        patch(
            "personal_agent.transport.agui.transport.open_turn", new=AsyncMock(return_value=None)
        ),
        patch("personal_agent.transport.agui.transport._push_event", new=AsyncMock()),
        patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
        patch("personal_agent.orchestrator.Orchestrator", return_value=orchestrator),
    ):
        record = spawn_turn(
            session_id=session_id,
            message="a question",
            user_id=_USER_ID,
            trace_id="trace-fre2034-no-stop",
        )
        assert record.task is not None
        await asyncio.wait_for(record.task, timeout=30)

    assert pipeline.await_count == 1
