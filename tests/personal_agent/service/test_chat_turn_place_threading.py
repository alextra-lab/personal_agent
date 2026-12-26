"""FRE-1883: the two request fields reach the orchestrator as one ``TurnPlace``."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.service.auth import RequestUser
from personal_agent.service.idempotency import DeduplicationResult

_SESSION_ID = "2b6f1f0e-8c1a-4f0e-9d63-0c7a1f6b2a11"


@pytest.mark.asyncio
async def test_chat_stream_hands_both_fields_to_the_background_task() -> None:
    from personal_agent.service.app import chat_stream_endpoint

    threaded: dict[str, Any] = {}

    def _capture(coro: Any, **_kwargs: Any) -> MagicMock:
        threaded.update(coro.cr_frame.f_locals)
        coro.close()
        return MagicMock()

    registry = MagicMock()
    registry.spawn.side_effect = _capture
    dedup = MagicMock()
    dedup.check_and_record.return_value = DeduplicationResult(is_duplicate=False)

    with (
        patch("personal_agent.service.app.get_deduplicator", return_value=dedup),
        patch(
            "personal_agent.service.app._resolve_session_selection",
            new=AsyncMock(return_value=("anthropic-sonnet", "default")),
        ),
        patch(
            "personal_agent.service.app._resolve_session_effort",
            new=AsyncMock(return_value=("standard", "default")),
        ),
        patch(
            "personal_agent.service.app._resolve_session_visibility",
            new=AsyncMock(return_value="private"),
        ),
        patch("personal_agent.service.app.get_request_task_registry", return_value=registry),
    ):
        await chat_stream_endpoint(
            message="hello",
            session_id=_SESSION_ID,
            primary_selection=None,
            seshat_effort=None,
            client_msg_id=None,
            attachments=None,
            client_timezone="America/New_York",
            client_position='{"latitude": 1.5, "longitude": 2.5}',
            request_user=RequestUser(user_id=uuid4(), email="o@example.test"),
        )

    assert threaded["client_timezone"] == "America/New_York"
    assert threaded["client_position"] == '{"latitude": 1.5, "longitude": 2.5}'


@pytest.mark.asyncio
async def test_the_orchestrator_puts_the_place_on_the_context_and_on_the_tool_contextvar() -> None:
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator.orchestrator import Orchestrator

    place = TurnPlace(timezone="Asia/Tokyo", timezone_source="request", town="Springfield")
    seen: dict[str, Any] = {}

    async def _fake_execute(ctx: Any, _manager: Any) -> dict[str, Any]:
        seen["ctx_place"] = ctx.turn_place
        seen["var_place"] = current_turn_place.get()
        return {"reply": "ok"}

    with patch("personal_agent.orchestrator.orchestrator.execute_task_safe", new=_fake_execute):
        await Orchestrator().handle_user_request(
            session_id="s",
            user_message="hi",
            mode=Mode.NORMAL,
            turn_place=place,
            probe_turn=False,
        )

    assert seen["ctx_place"] is place
    assert seen["var_place"] is place
    assert current_turn_place.get() is None  # reset when the turn ends


@pytest.mark.asyncio
async def test_a_caller_without_a_place_gets_the_unknown_place() -> None:
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator.orchestrator import Orchestrator

    seen: dict[str, Any] = {}

    async def _fake_execute(ctx: Any, _manager: Any) -> dict[str, Any]:
        seen["ctx_place"] = ctx.turn_place
        return {"reply": "ok"}

    with patch("personal_agent.orchestrator.orchestrator.execute_task_safe", new=_fake_execute):
        await Orchestrator().handle_user_request(
            session_id="s",
            user_message="hi",
            mode=Mode.NORMAL,
            probe_turn=False,
        )

    assert seen["ctx_place"].position_known is False


def test_the_query_string_endpoint_takes_the_zone_but_never_a_position() -> None:
    """A position in a URL reaches access logs and spans, so ``/chat`` has no such parameter."""
    import inspect

    from personal_agent.service.app import chat

    parameters = inspect.signature(chat).parameters
    assert "client_timezone" in parameters
    assert "client_position" not in parameters
