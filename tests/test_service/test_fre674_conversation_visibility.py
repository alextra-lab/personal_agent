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


@pytest.mark.asyncio
@pytest.mark.parametrize(("carried", "expected"), [("group", "group"), (None, "private")])
async def test_a_queued_launch_carries_the_choice_when_the_first_turn_wrote_no_row(
    carried: str | None, expected: str
) -> None:
    """A failed first "group" turn leaves no row; the queued turn still launches as group."""
    import asyncio

    from personal_agent.service import app as app_module
    from personal_agent.service.queued_messages import TurnLaunch

    seen: dict[str, Any] = {}

    async def body(**kwargs: Any) -> None:
        seen.update(kwargs)

    registry = MagicMock()
    registry.spawn = lambda coro, **_k: asyncio.get_running_loop().create_task(coro)
    claim = AsyncMock(return_value=[MagicMock(id="m1", text="hello")])
    launch = TurnLaunch(
        session_id=str(uuid4()),
        user_id=_USER.user_id,
        user_email=None,
        user_display_name=None,
        probe_turn=False,
        client_timezone=None,
        visibility=carried,  # type: ignore[arg-type]
    )
    with (
        patch.object(app_module, "claim_waiting", claim),
        patch.object(app_module, "_process_chat_stream_background", body),
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(
            app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
        ),
        patch.object(
            app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
        ),
        patch.object(app_module, "merged_attachments", return_value=[]),
        patch.object(app_module, "joined_text", return_value="hello"),
        patch.object(app_module, "newest_place", return_value=(None, None)),
        patch.object(app_module, "AsyncSessionLocal", _local(_Db(None))),
    ):
        assert await app_module._start_queued_turn(launch) is not None
        await asyncio.sleep(0)
    assert seen["session_visibility"] == expected
