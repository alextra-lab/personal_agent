"""The silent warm-up of the local primary's prompt start (FRE-1815, option c).

These tests drive ``warm_primary_prefix`` against the real catalog (the Qwen4 primary, at its
``fast`` mode) with the model server replaced by a recorder. No request leaves the process.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.llm_client.litellm_client import LiteLLMClient, PrefillResult
from personal_agent.llm_client.prefix_warm_state import (
    get_prefix_warm_state,
    reset_prefix_warm_state,
)
from personal_agent.orchestrator import Channel
from personal_agent.orchestrator.executor import execute_task_safe
from personal_agent.orchestrator.prefix_warmup import schedule_prefix_warmup, warm_primary_prefix
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.owner_context import bind_owner_turn, reset_owner_turn
from personal_agent.telemetry.trace import TraceContext
from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

_DEPLOYMENT = "qwen4-35b-a3b"
_STANZA = "## Operator\nYou are assisting Test User."


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    reset_prefix_warm_state()
    # The test environment turns the warm-up off (tests/conftest.py); these tests turn it on.
    with patch.object(settings, "prefix_warmup_enabled", True):
        yield
    reset_prefix_warm_state()


async def _fake_identity(ctx: ExecutionContext, memory_service: Any) -> None:
    ctx.operator_stanza = _STANZA


class _Recorder:
    """Stands for the model server: records the prefill-only calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def prefill_only(self, client: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        self.calls.append({"client": client, **kwargs})
        return PrefillResult(prompt_tokens=12000, cached_tokens=0)


@pytest.fixture
def recorder() -> Iterator[_Recorder]:
    rec = _Recorder()

    async def _prefill(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        return await rec.prefill_only(self, **kwargs)

    with (
        patch.object(LiteLLMClient, "prefill_only", _prefill),
        patch(
            "personal_agent.service.app._resolve_session_selection",
            new=AsyncMock(return_value=(_DEPLOYMENT, "stored")),
        ),
        patch(
            "personal_agent.orchestrator.prefix_warmup._load_user",
            new=AsyncMock(return_value=("owner@example.invalid", "Test User")),
        ),
        patch(
            "personal_agent.orchestrator.executor._populate_operator_identity",
            new=_fake_identity,
        ),
    ):
        yield rec


async def _warm(level: str = "fast", session: str = "session-a", trace: str = "t1") -> str:
    return await warm_primary_prefix(
        session_id=session,
        user_id=uuid4(),
        effort_level=level,  # type: ignore[arg-type]
        trigger="attach",
        trace_id=trace,
    )


@pytest.mark.asyncio
async def test_warmup_sends_one_prefill_with_the_levels_mode(recorder: _Recorder) -> None:
    assert await _warm("fast") == "sent"
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["client"].mode_name == "fast"
    assert "session_id" not in call  # the request carries no session id (FRE-1815)
    assert call["messages"] == [{"role": "user", "content": "ready"}]
    assert call["tools"]
    assert _STANZA in call["system_prompt"]


@pytest.mark.asyncio
async def test_each_level_resolves_to_its_own_mode(recorder: _Recorder) -> None:
    assert await _warm("fast", session="s1") == "sent"
    assert await _warm("deep", session="s1") == "sent"
    modes = [c["client"].mode_name for c in recorder.calls]
    assert modes == ["fast", "deep"]


@pytest.mark.asyncio
async def test_warmup_prefix_matches_a_real_turns_prefix(recorder: _Recorder) -> None:
    """The warm-up and the first turn of a session send the same tools and system prompt.

    The check runs to the wire: both argument sets go through the client's one request builder,
    and everything except the user message and the output cap is equal.
    """
    mock_client = AsyncMock()
    configure_mock_llm_client_model_configs(mock_client)
    mock_client.respond.return_value = {
        "role": "assistant",
        "content": "Done.",
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2},
        "raw": {},
        "cost_usd": 0.0,
    }
    manager = SessionManager()
    session_id = manager.create_session(Mode.NORMAL, Channel.CHAT)
    ctx = ExecutionContext(
        session_id=session_id,
        trace_id=TraceContext.new_trace().trace_id,
        user_message="What is today's date?",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        operator_stanza=_STANZA,
    )
    # FRE-2007: the warm-up builds the owner's prefix, so the real turn is the owner's turn. Another
    # identity gets a smaller tool array and its own prefix.
    owner_token = bind_owner_turn(True)
    # FRE-2036: a turn runs under the selection of its session, as the gateway sets it, and the text of
    # ``web_search`` depends on the primary. The warm-up of the session builds it for the same key.
    selection_token = set_current_selection({"primary": _DEPLOYMENT})
    try:
        with patch("personal_agent.llm_client.factory.get_llm_client", return_value=mock_client):
            await execute_task_safe(ctx, manager)
    finally:
        reset_current_selection(selection_token)
        reset_owner_turn(owner_token)
    real = mock_client.respond.call_args_list[0].kwargs

    # The warm-up builds its client with the real factory.
    # The warm-up builds the owner's tools when the identity is the owner's (FRE-1747, FRE-2007).
    with (
        patch.object(settings, "gateway_auth_enabled", True),
        patch.object(settings, "agent_owner_email", "owner@example.invalid"),
    ):
        assert await _warm("fast") == "sent"
    warm = recorder.calls[0]
    assert warm["system_prompt"] == real["system_prompt"]
    assert json.dumps(warm["tools"]) == json.dumps(real["tools"])

    client: LiteLLMClient = warm["client"]

    def _wire(args: dict[str, Any], user: str, max_tokens: int | None) -> dict[str, Any]:
        built = client._build_local_request(
            role=client_role(),
            messages=[{"role": "user", "content": user}],
            trace_id="t",
            tools=args["tools"],
            tool_choice=None,
            response_format=None,
            system_prompt=args["system_prompt"],
            max_tokens=max_tokens,
            temperature=None,
            timeout_s=None,
            max_retries=0,
        )
        body = dict(built.litellm_kwargs)
        body.pop("client", None)
        body["messages"] = [built.request_messages[0]]
        return body

    def client_role() -> Any:
        from personal_agent.llm_client.types import ModelRole

        return ModelRole.PRIMARY

    warm_wire = _wire(warm, "ready", 1)
    real_wire = _wire(real, "What is today's date?", None)
    warm_wire.pop("max_tokens")
    real_wire.pop("max_tokens", None)
    assert warm_wire == real_wire
    assert warm_wire["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == "low"
    assert warm_wire["extra_body"]["cache_prompt"] is True


@pytest.mark.asyncio
async def test_off_switch(recorder: _Recorder) -> None:
    with patch.object(settings, "prefix_warmup_enabled", False):
        assert await _warm() == "skipped_disabled"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_off_switch_schedules_nothing(recorder: _Recorder) -> None:
    with patch.object(settings, "prefix_warmup_enabled", False):
        schedule_prefix_warmup(
            session_id="s", user_id=uuid4(), effort_level="fast", trigger="attach"
        )
        await asyncio.sleep(0)
    assert recorder.calls == []


def test_the_flag_defaults_to_on() -> None:
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["prefix_warmup_enabled"].default is True


@pytest.mark.asyncio
async def test_a_cloud_primary_is_not_warmed(recorder: _Recorder) -> None:
    cloud = MagicMock()  # not a LiteLLMClient
    with patch("personal_agent.llm_client.factory.get_llm_client", return_value=cloud):
        assert await _warm() == "skipped_not_local"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_call_in_flight_skips_the_warmup(recorder: _Recorder) -> None:
    status = {"models": {_DEPLOYMENT: {"active": 1, "limit": 3}}, "providers": {}}
    with patch(
        "personal_agent.llm_client.concurrency.InferenceConcurrencyController.get_status",
        return_value=status,
    ):
        assert await _warm() == "skipped_call_in_flight"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_prompt_start_that_a_turn_used_is_not_read_again(recorder: _Recorder) -> None:
    get_prefix_warm_state().note_real_primary_call(_DEPLOYMENT, "fast", "someone-else")
    assert await _warm("fast") == "skipped_prefix_warm"
    # A level with another mode has another prompt start, so it is still warmed.
    assert await _warm("deep") == "sent"


@pytest.mark.asyncio
async def test_one_session_gets_one_warmup_per_mode_and_window(recorder: _Recorder) -> None:
    assert await _warm("fast", session="s1") == "sent"
    # Same prompt start, same session: the second request is refused by the prefix check
    # first, so forget the prefix to reach the per-session limit itself.
    get_prefix_warm_state().forget_prefix(_DEPLOYMENT, "fast")
    assert await _warm("fast", session="s1") == "skipped_rate_limited"
    assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_a_second_session_at_the_same_level_does_not_warm_again(
    recorder: _Recorder,
) -> None:
    """The prompt start is the same for every session, so one read serves both."""
    assert await _warm("fast", session="s1") == "sent"
    assert await _warm("fast", session="s2") == "skipped_prefix_warm"
    assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_no_warmup_when_every_slot_is_probably_held(recorder: _Recorder) -> None:
    state = get_prefix_warm_state()
    for other in ("a", "b", "c"):  # three sessions, three slots (max_concurrency 3)
        state.note_real_primary_call(_DEPLOYMENT, "deep", other)
    assert await _warm("fast") == "skipped_slots_held"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_failed_request_leaves_the_prefix_cold_and_never_raises_to_the_caller() -> None:
    async def _boom(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        raise TimeoutError

    with (
        patch.object(LiteLLMClient, "prefill_only", _boom),
        patch(
            "personal_agent.service.app._resolve_session_selection",
            new=AsyncMock(return_value=(_DEPLOYMENT, "stored")),
        ),
        patch(
            "personal_agent.orchestrator.prefix_warmup._load_user",
            new=AsyncMock(return_value=(None, None)),
        ),
    ):
        with pytest.raises(TimeoutError):
            await _warm("fast")
        assert not get_prefix_warm_state().prefix_recently_used(_DEPLOYMENT, "fast", 600)
        # The scheduled form swallows the failure.
        schedule_prefix_warmup(
            session_id="s9", user_id=uuid4(), effort_level="fast", trigger="attach"
        )
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_two_simultaneous_attaches_send_one_warmup(recorder: _Recorder) -> None:
    """Every open page reconnects at once after a deploy. Only one may read the prompt start.

    The checks run before several awaits (the user read, the identity read). The test makes
    the first await really suspend, so a second session passes the same checks.
    """

    async def _slow_user(user_id: Any) -> tuple[str | None, str | None]:
        await asyncio.sleep(0)
        return ("owner@example.invalid", "Test User")

    with patch("personal_agent.orchestrator.prefix_warmup._load_user", new=_slow_user):
        outcomes = await asyncio.gather(
            _warm("fast", session="s1", trace="t1"),
            _warm("fast", session="s2", trace="t2"),
            _warm("fast", session="s3", trace="t3"),
        )
    assert sorted(outcomes) == ["sent", "skipped_prefix_warm", "skipped_prefix_warm"]
    assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_a_real_call_that_cancels_a_warmup_keeps_its_own_mark(recorder: _Recorder) -> None:
    """The real call marks the prompt start after it cancels the warm-up. The cancelled task's
    cleanup runs after that mark, so it must not erase it (the next attach would then warm into
    the slot of the real call)."""
    state = get_prefix_warm_state()
    started = asyncio.Event()

    async def _blocked(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        started.set()
        await asyncio.sleep(60)
        return PrefillResult(prompt_tokens=1, cached_tokens=0)

    with patch.object(LiteLLMClient, "prefill_only", _blocked):
        task = asyncio.create_task(_warm("fast", session="warm-session"))
        await started.wait()
        # The order of ``LiteLLMClient._respond_local``: cancel, then mark.
        state.cancel_warmups(_DEPLOYMENT)
        state.note_real_primary_call(_DEPLOYMENT, "fast", "real-session")
        with pytest.raises(asyncio.CancelledError):
            await task
    assert state.prefix_recently_used(_DEPLOYMENT, "fast", 600)
    assert state.slots_held(_DEPLOYMENT, 600, excluding=None) == 1


@pytest.mark.asyncio
async def test_a_failed_warmup_still_forgets_its_prefix(recorder: _Recorder) -> None:
    async def _boom(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        raise TimeoutError

    with patch.object(LiteLLMClient, "prefill_only", _boom), pytest.raises(TimeoutError):
        await _warm("fast")
    assert not get_prefix_warm_state().prefix_recently_used(_DEPLOYMENT, "fast", 600)


@pytest.mark.asyncio
async def test_an_attach_of_a_session_with_history_sends_no_warmup(recorder: _Recorder) -> None:
    """A session with turns holds its own slot: the stable start plus its history. A warm-up
    would match that slot and cut the history from it. (Splash reads such a session: FRE-2033.)"""
    rows = [
        {"role": "user", "content": "Hello.", "trace_id": "t0"},
        {"role": "assistant", "content": "Hi.", "trace_id": "t0"},
    ]
    with patch(
        "personal_agent.orchestrator.early_read._read_session",
        new=AsyncMock(return_value=(rows, "fast")),
    ):
        outcome = await warm_primary_prefix(
            session_id="11111111-2222-4333-8444-555555555555",
            user_id=uuid4(),
            effort_level="fast",
            trigger="attach",
            trace_id="t",
            has_history=True,
        )
    assert outcome == "skipped_session_has_history"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_an_effort_change_of_a_session_with_history_is_warmed(recorder: _Recorder) -> None:
    """The new level changes the start early, so it does not match the session's own slot."""
    outcome = await warm_primary_prefix(
        session_id="old-session",
        user_id=uuid4(),
        effort_level="deep",
        trigger="effort_change",
        trace_id="t",
        has_history=True,
    )
    assert outcome == "sent"
