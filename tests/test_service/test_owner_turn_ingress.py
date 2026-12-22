"""The owner mark binds at ingress, from the verified email, for both chat paths (FRE-1747).

A tool of the owner's own account (``owner_only``) is offered and run only inside an owner turn.
These tests run the real ``chat()`` and the real stream task body, with the orchestrator mocked
to read the marker from inside the turn.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from tests._helpers.request_tasks import run_turn

from personal_agent.config import settings
from personal_agent.owner_context import bind_owner_turn, is_owner_turn, reset_owner_turn
from personal_agent.service.app import chat
from personal_agent.service.auth import RequestUser

_OWNER = "owner@example.invalid"
_USER_ID = uuid4()


@pytest.fixture(autouse=True)
def _identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A verified-identity deployment with one owner, and no turn registry in Postgres."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    monkeypatch.setattr(settings, "agent_owner_email", _OWNER)
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )


@asynccontextmanager
async def _fake_db_session(_mock_db: MagicMock) -> Any:
    yield _mock_db


def _orchestrator(seen: list[bool]) -> MagicMock:
    """An orchestrator whose turn records the owner marker that it runs under."""

    async def handle(**_kwargs: Any) -> dict[str, str]:
        seen.append(is_owner_turn())
        return {"reply": "hi", "trace_id": "trace-1"}

    session_manager = MagicMock()
    session_manager.get_session.return_value = None
    orchestrator = MagicMock()
    orchestrator.session_manager = session_manager
    orchestrator.handle_user_request = handle
    return orchestrator


def _repo(session_id: Any) -> MagicMock:
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.create = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)
    return repo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email", "expected"),
    [(_OWNER, True), (_OWNER.upper(), True), ("other@example.invalid", False)],
)
@patch("personal_agent.orchestrator.Orchestrator")
@patch("personal_agent.service.app.SessionRepository")
async def test_chat_marks_the_turn_of_the_owner_and_no_other(
    mock_repo_cls: MagicMock, mock_orchestrator_cls: MagicMock, email: str, expected: bool
) -> None:
    """The /chat path binds the marker for its turn, and clears it afterwards."""
    session_id = uuid4()
    mock_repo_cls.return_value = _repo(session_id)
    seen: list[bool] = []
    mock_orchestrator_cls.return_value = _orchestrator(seen)

    await chat(
        message="Tell me about Python",
        session_id=str(session_id),
        request_user=RequestUser(user_id=_USER_ID, email=email),
        db=AsyncMock(),
    )

    assert seen == [expected]
    assert is_owner_turn() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email", "expected"),
    [(_OWNER, True), ("other@example.invalid", False), (None, False)],
)
@patch("personal_agent.service.app._append_assistant_message_background", new_callable=AsyncMock)
@patch("personal_agent.service.app._validate_attachments", new_callable=AsyncMock)
@patch("personal_agent.transport.agui.transport.emit_done", new_callable=AsyncMock)
@patch("personal_agent.transport.agui.transport._push_event", new_callable=AsyncMock)
@patch("personal_agent.orchestrator.Orchestrator")
@patch("personal_agent.service.app.SessionRepository")
@patch("personal_agent.service.app.AsyncSessionLocal")
async def test_the_stream_task_marks_the_turn_of_the_owner_and_no_other(
    mock_session_local: MagicMock,
    mock_repo_cls: MagicMock,
    mock_orchestrator_cls: MagicMock,
    _mock_push: AsyncMock,
    _mock_done: AsyncMock,
    mock_validate: AsyncMock,
    _mock_append: AsyncMock,
    email: str | None,
    expected: bool,
) -> None:
    """The streaming path binds the marker from the email that its caller passed."""
    session_id = uuid4()
    mock_repo_cls.return_value = _repo(session_id)
    mock_session_local.side_effect = lambda: _fake_db_session(MagicMock())
    mock_validate.return_value = []
    seen: list[bool] = []
    mock_orchestrator_cls.return_value = _orchestrator(seen)

    record = await run_turn(
        session_id=str(session_id),
        message="Tell me about Python",
        user_id=_USER_ID,
        trace_id="trace-1",
        user_email=email,
    )

    assert seen == [expected]
    assert record.task is not None
    assert record.task.get_context().run(is_owner_turn) is False


@pytest.mark.asyncio
@patch("personal_agent.orchestrator.Orchestrator")
@patch("personal_agent.service.app.SessionRepository")
async def test_chat_of_a_stranger_inside_an_inherited_owner_context_is_not_an_owner_turn(
    mock_repo_cls: MagicMock, mock_orchestrator_cls: MagicMock
) -> None:
    """The marker is set to False, not left as the inherited True."""
    session_id = uuid4()
    mock_repo_cls.return_value = _repo(session_id)
    seen: list[bool] = []
    mock_orchestrator_cls.return_value = _orchestrator(seen)

    outer = bind_owner_turn(True)
    try:
        await chat(
            message="Tell me about Python",
            session_id=str(session_id),
            request_user=RequestUser(user_id=_USER_ID, email="other@example.invalid"),
            db=AsyncMock(),
        )
        assert is_owner_turn() is True
    finally:
        reset_owner_turn(outer)

    assert seen == [False]
