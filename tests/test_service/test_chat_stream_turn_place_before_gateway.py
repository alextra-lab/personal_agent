"""FRE-1884: the place of the turn is bound before the gateway recall runs.

The gateway pipeline recalls memory before the orchestrator starts. The recall ranks by the
place of the turn, which it reads from ``current_turn_place``. Before FRE-1884 the place was
built after the pipeline, so the recall could not see it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from tests._helpers.request_tasks import run_turn

from personal_agent.geo.turn_place import TurnPlace, current_turn_place

_PLACE = TurnPlace(timezone="Asia/Tokyo", timezone_source="request", town="Springfield")


@pytest.fixture(autouse=True)
def _no_turn_registry_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )


@asynccontextmanager
async def _fake_db_session(_mock_db: MagicMock):
    yield _mock_db


@pytest.mark.asyncio
@patch("personal_agent.service.app._append_assistant_message_background", new_callable=AsyncMock)
@patch("personal_agent.service.app._validate_attachments", new_callable=AsyncMock)
@patch("personal_agent.transport.agui.transport.emit_done", new_callable=AsyncMock)
@patch("personal_agent.transport.agui.transport._push_event", new_callable=AsyncMock)
@patch("personal_agent.orchestrator.Orchestrator")
@patch("personal_agent.service.app.SessionRepository")
@patch("personal_agent.service.app.AsyncSessionLocal")
async def test_the_gateway_pipeline_sees_the_place_and_the_orchestrator_gets_the_same_one(
    mock_session_local: MagicMock,
    mock_repo_cls: MagicMock,
    mock_orchestrator_cls: MagicMock,
    mock_push_event: AsyncMock,
    mock_emit_done: AsyncMock,
    mock_validate_attachments: AsyncMock,
    mock_append_bg: AsyncMock,
) -> None:
    session_id = uuid4()
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    mock_repo = MagicMock()
    mock_repo.get = AsyncMock(return_value=session)
    mock_repo.append_message = AsyncMock(return_value=None)
    mock_repo_cls.return_value = mock_repo
    mock_session_local.side_effect = lambda: _fake_db_session(MagicMock())
    mock_validate_attachments.return_value = []

    orchestrator = MagicMock()
    orchestrator.session_manager = MagicMock()
    orchestrator.session_manager.get_session.return_value = None
    orchestrator.handle_user_request = AsyncMock(
        return_value={"reply": "hi", "trace_id": "trace-1"}
    )
    mock_orchestrator_cls.return_value = orchestrator

    seen: dict[str, object] = {}

    async def _gateway(**_kwargs: object) -> None:
        seen["place_in_gateway"] = current_turn_place.get()

    with (
        patch("personal_agent.service.app.run_gateway_pipeline", new=_gateway),
        patch(
            "personal_agent.service.app.build_turn_place",
            new=AsyncMock(return_value=_PLACE),
        ) as build,
    ):
        record = await run_turn(
            session_id=str(session_id),
            message="Tell me about Python",
            user_id=uuid4(),
            trace_id="trace-1",
        )

    assert seen["place_in_gateway"] is _PLACE
    build.assert_awaited_once()  # built once, not again for the orchestrator
    assert orchestrator.handle_user_request.await_args.kwargs["turn_place"] is _PLACE
    # The binding does not outlive the turn.
    assert record.task is not None
    assert record.task.get_context().run(current_turn_place.get) is None


@pytest.mark.asyncio
@patch("personal_agent.orchestrator.Orchestrator")
@patch("personal_agent.service.app.SessionRepository")
async def test_the_plain_chat_endpoint_binds_the_place_before_the_gateway_too(
    mock_repo_cls: MagicMock, mock_orchestrator_cls: MagicMock
) -> None:
    from personal_agent.service.app import chat
    from personal_agent.service.auth import RequestUser

    session_id = uuid4()
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    mock_repo = MagicMock()
    mock_repo.get = AsyncMock(return_value=session)
    mock_repo.create = AsyncMock(return_value=session)
    mock_repo.append_message = AsyncMock(return_value=None)
    mock_repo_cls.return_value = mock_repo
    orchestrator = MagicMock()
    orchestrator.session_manager = MagicMock()
    orchestrator.session_manager.get_session.return_value = None
    orchestrator.handle_user_request = AsyncMock(
        return_value={"reply": "hi", "trace_id": "trace-1"}
    )
    mock_orchestrator_cls.return_value = orchestrator
    seen: dict[str, object] = {}

    async def _gateway(**_kwargs: object) -> None:
        seen["place_in_gateway"] = current_turn_place.get()

    with (
        patch("personal_agent.service.app.run_gateway_pipeline", new=_gateway),
        patch("personal_agent.service.app.build_turn_place", new=AsyncMock(return_value=_PLACE)),
    ):
        await chat(
            message="Tell me about Python",
            session_id=str(session_id),
            request_user=RequestUser(user_id=uuid4(), email="test@example.com"),
            db=AsyncMock(),
        )

    assert seen["place_in_gateway"] is _PLACE
    assert orchestrator.handle_user_request.await_args.kwargs["turn_place"] is _PLACE
    assert current_turn_place.get() is None
