"""FRE-674: the value of a conversation (``private`` or ``group``).

* a new conversation is private; its user may choose ``group`` before the first message;
* after the first message the value is fixed: a different value is refused (409), the same one
  is accepted, and the stored value is what the turn uses;
* only the two values are valid.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

from personal_agent.memory.models import ConversationVisibility
from personal_agent.service.app import _resolve_session_visibility, chat_stream_endpoint
from personal_agent.service.auth import RequestUser
from personal_agent.service.idempotency import DeduplicationResult

_USER = RequestUser(user_id=uuid4(), email="test@example.com")


class _Db:
    def __init__(self, stored: str | None) -> None:
        self.stored = stored

    async def execute(self, _stmt: Any) -> Any:
        stored = self.stored
        return SimpleNamespace(scalar_one_or_none=lambda: stored)


def _local(db: Any) -> Any:
    @asynccontextmanager
    async def _cm() -> Any:
        yield db

    return lambda: _cm()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "sent", "expected"),
    [
        (None, None, "private"),  # a new conversation is private
        (None, "private", "private"),
        (None, "group", "group"),  # chosen before the first message
        ("private", None, "private"),
        ("private", "private", "private"),
        ("group", None, "group"),
        ("group", "group", "group"),
    ],
)
async def test_the_resolver_takes_the_sent_value_for_a_new_conversation_only(
    stored: str | None, sent: ConversationVisibility | None, expected: str
) -> None:
    with patch("personal_agent.service.app.AsyncSessionLocal", _local(_Db(stored))):
        assert await _resolve_session_visibility(str(uuid4()), sent, _USER.user_id) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "sent"), [("private", "group"), ("group", "private")])
async def test_a_later_value_is_refused_with_a_clear_error(stored: str, sent: str) -> None:
    with patch("personal_agent.service.app.AsyncSessionLocal", _local(_Db(stored))):
        with pytest.raises(HTTPException) as err:
            await _resolve_session_visibility(
                str(uuid4()),
                sent,  # type: ignore[arg-type]
                _USER.user_id,
            )
    assert err.value.status_code == 409
    assert "conversation_visibility_fixed" in str(err.value.detail)


def test_only_private_and_group_are_valid_values() -> None:
    adapter = TypeAdapter(ConversationVisibility)
    assert adapter.validate_python("group") == "group"
    for bad in ("public", "private:x", "", "Group"):
        with pytest.raises(ValidationError):
            adapter.validate_python(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize(("sent", "expected"), [(None, "private"), ("group", "group")])
async def test_the_launch_hands_the_value_to_the_turn_and_returns_it(
    sent: str | None, expected: str
) -> None:
    launched: dict[str, Any] = {}

    def _capture_task(coro: Any, **_kwargs: Any) -> MagicMock:
        launched.update(coro.cr_frame.f_locals)
        coro.close()
        return MagicMock()

    registry = MagicMock()
    registry.spawn.side_effect = _capture_task
    dedup = MagicMock()
    dedup.check_and_record.return_value = DeduplicationResult(is_duplicate=False)
    with (
        patch("personal_agent.service.app.get_deduplicator", return_value=dedup),
        patch(
            "personal_agent.service.app._resolve_session_selection",
            new=AsyncMock(return_value=("qwen3.8-flash-next", "default")),
        ),
        patch("personal_agent.service.app.AsyncSessionLocal", _local(_Db(None))),
        patch("personal_agent.service.app.get_request_task_registry", return_value=registry),
    ):
        body = await chat_stream_endpoint(
            message="hello",
            session_id=str(uuid4()),
            primary_selection=None,
            seshat_effort=None,
            visibility=sent,  # type: ignore[arg-type]
            client_msg_id=None,
            attachments=None,
            client_timezone=None,
            client_position=None,
            request_user=_USER,
        )
    assert launched["session_visibility"] == expected
    assert body["visibility"] == expected
