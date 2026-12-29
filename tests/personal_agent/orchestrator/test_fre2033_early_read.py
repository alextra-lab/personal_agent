"""FRE-2033: the rules around the early read of a conversation on Splash.

The byte equality of the request is proved in ``test_fre2033_early_read_bytes.py``. These tests
prove the rules of when a read goes out, when it waits and when it stops. The model server is
replaced by a recorder, so no request leaves the process. Only made-up text.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
import structlog

from personal_agent.config import settings
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.llm_client.litellm_client import LiteLLMClient, PrefillResult
from personal_agent.llm_client.prefix_warm_state import (
    get_prefix_warm_state,
    reset_prefix_warm_state,
)
from personal_agent.orchestrator import early_read
from personal_agent.orchestrator.prefix_warmup import (
    WarmupOutcome,
    _local_primary_client,
    _skip_reason,
    schedule_prefix_warmup,
    warm_primary_prefix,
)

SESSION = "11111111-2222-4333-8444-555555555555"
OWNER = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
SPLASH = "muse-glimmer-1.5"
LLAMA = "qwen4-35b-a3b"
PAID = "claude_sonnet"
_SECRET_TEXT = "MADE-UP-SECRET-SENTENCE-OF-THE-CONVERSATION"

_ROWS: list[dict[str, Any]] = [
    {"role": "user", "content": "Hello.", "trace_id": "t0"},
    {"role": "assistant", "content": f"Hello. {_SECRET_TEXT}", "trace_id": "t0"},
]


class _Server:
    """Stands for the model server: records each prefill-only request."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.hold: asyncio.Event | None = None
        self.raises: BaseException | None = None

    async def prefill_only(self, client: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        self.calls.append({"client": client, **kwargs})
        if self.hold is not None:
            await self.hold.wait()
        if self.raises is not None:
            raise self.raises
        return PrefillResult(prompt_tokens=70_000, cached_tokens=68_000)


class _Env:
    """The pieces of the test that the cases change."""

    def __init__(self) -> None:
        self.selection = SPLASH
        self.rows = list(_ROWS)
        self.email: str | None = "person@example.invalid"
        self.built: Any = None


@pytest_asyncio.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[_Env, _Server]]:
    reset_prefix_warm_state()
    early_read._active.clear()
    early_read._latest_turn.clear()
    state = _Env()
    server = _Server()
    state.built = early_read._Built(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "assistant", "content": "Hi."},
            {"role": "user", "content": "ready"},
        ],
        tools=[{"type": "function", "function": {"name": "t"}}],
        system_prompt="A system prompt.",
    )

    async def _prefill(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        return await server.prefill_only(self, **kwargs)

    async def _read_session(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], str]:
        return list(state.rows), "fast"

    async def _selection(*_a: Any, **_k: Any) -> tuple[str, str]:
        return state.selection, "stored"

    async def _user(_user_id: UUID) -> tuple[str | None, str | None]:
        return state.email, "Person"

    async def _build(**_k: Any) -> Any:
        return state.built

    monkeypatch.setattr(settings, "prefix_warmup_enabled", True)
    monkeypatch.setattr(early_read, "_read_session", _read_session)
    monkeypatch.setattr(early_read, "_load_user", _user)
    monkeypatch.setattr(early_read, "_build_request", _build)
    monkeypatch.setattr(early_read, "_ANSWER_ROW_POLL_S", 0.01)
    monkeypatch.setattr(early_read, "_QUIET_POLL_S", 0.01)
    with (
        patch.object(LiteLLMClient, "prefill_only", _prefill),
        patch("personal_agent.service.app._resolve_session_selection", new=_selection),
    ):
        yield state, server
    for entry in list(early_read._active.values()):
        entry.task.cancel()
    reset_prefix_warm_state()


async def _read(trigger: str = "after_answer", trace: str = "t0", session: str = SESSION) -> Any:
    return await early_read.warm_conversation(
        session_id=session,
        user_id=OWNER,
        effort_level=None,
        trigger=trigger,  # type: ignore[arg-type]
        trace_id="read-trace",
        answer_trace_id=trace if trigger == "after_answer" else None,
    )


def _in_flight(active: int) -> Any:
    return patch(
        "personal_agent.llm_client.concurrency.InferenceConcurrencyController.get_status",
        return_value={"models": {SPLASH: {"active": active, "limit": 3}}, "providers": {}},
    )


# ── What goes out ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_after_an_answer_the_read_sends_the_conversation_at_background_priority(
    env: tuple[_Env, _Server],
) -> None:
    state, server = env
    assert await _read() == WarmupOutcome.SENT
    (call,) = server.calls
    assert call["messages"] == state.built.messages
    assert call["priority"] == "background"
    assert call["timeout_s"] == float(settings.prefix_warmup_timeout_seconds)


@pytest.mark.asyncio
async def test_opening_a_conversation_with_history_reads_it_on_splash(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    assert await _read("open_history") == WarmupOutcome.SENT
    assert len(server.calls) == 1


@pytest.mark.asyncio
async def test_opening_a_conversation_with_history_still_sends_nothing_on_llama_cpp(
    env: tuple[_Env, _Server],
) -> None:
    state, server = env
    state.selection = LLAMA
    assert await _read("open_history") == WarmupOutcome.SKIPPED_SESSION_HAS_HISTORY
    assert await _read("after_answer") == WarmupOutcome.SKIPPED_NOT_SPLASH
    assert server.calls == []


@pytest.mark.asyncio
async def test_a_paid_primary_sends_nothing(env: tuple[_Env, _Server]) -> None:
    state, server = env
    state.selection = PAID
    with patch("litellm.acompletion", new=AsyncMock()) as completion:
        assert await _read("after_answer") == WarmupOutcome.SKIPPED_NOT_LOCAL
        assert await _read("open_history") == WarmupOutcome.SKIPPED_NOT_LOCAL
    assert server.calls == []
    completion.assert_not_called()


@pytest.mark.parametrize(
    ("selection", "scheduled"), [(SPLASH, True), (LLAMA, False), (PAID, False)]
)
def test_only_a_splash_primary_starts_a_task_after_an_answer(
    selection: str, scheduled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "prefix_warmup_enabled", True)
    start = MagicMock()
    monkeypatch.setattr(early_read, "schedule_prefix_warmup", start)
    token = set_current_selection({"primary": selection})
    try:
        early_read.schedule_early_read_after_answer(
            SESSION, OWNER, "t1", probe_turn=False, answer_ok=True
        )
    finally:
        reset_current_selection(token)
    assert start.called is scheduled
    if scheduled:
        assert start.call_args.kwargs["trigger"] == "after_answer"
        assert start.call_args.kwargs["answer_trace_id"] == "t1"


@pytest.mark.parametrize(
    ("probe", "ok", "enabled"),
    [(True, True, True), (False, False, True), (False, True, False)],
)
def test_a_probe_turn_a_failed_turn_and_the_off_switch_start_nothing(
    probe: bool, ok: bool, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "prefix_warmup_enabled", enabled)
    start = MagicMock()
    monkeypatch.setattr(early_read, "schedule_prefix_warmup", start)
    token = set_current_selection({"primary": SPLASH})
    try:
        early_read.schedule_early_read_after_answer(
            SESSION, OWNER, "t1", probe_turn=probe, answer_ok=ok
        )
    finally:
        reset_current_selection(token)
    start.assert_not_called()


def test_a_fault_in_the_trigger_never_reaches_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "prefix_warmup_enabled", True)
    monkeypatch.setattr(early_read, "_primary_is_splash", MagicMock(side_effect=RuntimeError("x")))
    early_read.schedule_early_read_after_answer(
        SESSION, OWNER, "t1", probe_turn=False, answer_ok=True
    )


@pytest.mark.asyncio
async def test_a_probe_user_sends_nothing(env: tuple[_Env, _Server]) -> None:
    state, server = env
    with patch.object(settings, "probe_user_email", "probe@example.invalid"):
        state.email = "Probe@Example.invalid"
        assert await _read() == WarmupOutcome.SKIPPED_PROBE
    assert server.calls == []


@pytest.mark.asyncio
async def test_a_question_that_is_stored_and_not_answered_is_not_read(
    env: tuple[_Env, _Server],
) -> None:
    """The role fixer would merge the question with the next message, so the bytes would differ."""
    state, server = env
    state.rows = [*_ROWS, {"role": "user", "content": "Another?", "trace_id": "t1"}]
    assert await _read("open_history") == WarmupOutcome.SKIPPED_HISTORY_OPEN
    assert server.calls == []


@pytest.mark.asyncio
async def test_an_empty_conversation_is_not_read(env: tuple[_Env, _Server]) -> None:
    state, server = env
    state.rows = []
    assert await _read("open_history") == WarmupOutcome.SKIPPED_NO_HISTORY
    assert server.calls == []


@pytest.mark.asyncio
async def test_a_turn_that_would_compact_is_not_read(
    env: tuple[_Env, _Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, server = env
    state.built = WarmupOutcome.SKIPPED_COMPACTION_EXPECTED
    assert await _read() == WarmupOutcome.SKIPPED_COMPACTION_EXPECTED
    assert server.calls == []


@pytest.mark.asyncio
async def test_the_build_skips_when_the_turn_would_compact() -> None:
    """``_build_request`` returns the skip when the first call of a turn would compact."""
    from personal_agent.orchestrator import prefix_warmup

    history = [{"role": "user", "content": "Hello."}, {"role": "assistant", "content": "Hi."}]
    with (
        patch(
            "personal_agent.service.app._history_for_orchestrator",
            new=AsyncMock(return_value=(history, 0, None)),
        ),
        patch.object(
            prefix_warmup, "_build_start", new=AsyncMock(return_value=([], "system", "stanza"))
        ),
        patch(
            "personal_agent.orchestrator.within_session_compression.needs_hard_compression",
            return_value=True,
        ),
    ):
        built = await early_read._build_request(
            session_uuid=UUID(SESSION),
            user_id=OWNER,
            rows=list(_ROWS),
            email=None,
            display_name=None,
            selection=SPLASH,
            client_window=(131_072, 16_384),
            trace_id="x",
        )
    assert built == WarmupOutcome.SKIPPED_COMPACTION_EXPECTED


# ── The rules of the two engines ─────────────────────────────────────────────────────────


def test_the_slot_rules_of_llama_cpp_do_not_apply_to_splash() -> None:
    reset_prefix_warm_state()
    state = get_prefix_warm_state()
    splash = _local_primary_client(SPLASH, "fast")
    llama = _local_primary_client(LLAMA, "fast")
    assert isinstance(splash, LiteLLMClient) and isinstance(llama, LiteLLMClient)
    for client in (splash, llama):
        for other in ("a", "b", "c", "d"):
            state.note_real_primary_call(client.model_key, client.mode_name, other)
        assert state.prefix_recently_used(client.model_key, client.mode_name, 600)
    assert _skip_reason(splash, "mine", 600.0) is None
    assert _skip_reason(llama, "mine", 600.0) in (
        WarmupOutcome.SKIPPED_PREFIX_WARM,
        WarmupOutcome.SKIPPED_SLOTS_HELD,
    )
    reset_prefix_warm_state()


def test_a_call_in_flight_and_the_rate_limit_still_apply_to_splash() -> None:
    reset_prefix_warm_state()
    splash = _local_primary_client(SPLASH, "fast")
    assert isinstance(splash, LiteLLMClient)
    with _in_flight(1):
        assert _skip_reason(splash, "mine", 600.0) is WarmupOutcome.SKIPPED_CALL_IN_FLIGHT
    get_prefix_warm_state().start_warmup(
        splash.model_key, splash.mode_name, "mine", MagicMock(spec=asyncio.Task)
    )
    assert _skip_reason(splash, "mine", 600.0) is WarmupOutcome.SKIPPED_RATE_LIMITED
    reset_prefix_warm_state()


@pytest.mark.asyncio
async def test_an_attach_with_history_logs_the_open_trigger(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    with structlog.testing.capture_logs() as logs:
        schedule_prefix_warmup(
            session_id=SESSION,
            user_id=OWNER,
            effort_level="fast",
            trigger="attach",
            has_history=True,
        )
        for _ in range(50):
            await asyncio.sleep(0.01)
            if any(e["event"] == "prefix_warmup_completed" for e in logs):
                break
    started = [e for e in logs if e["event"] == "prefix_warmup_started"]
    assert [e["trigger"] for e in started] == ["open_history"]
    assert len(server.calls) == 1


# ── Waiting for the jobs of the turn ─────────────────────────────────────────────────────


async def _pending_task() -> tuple[asyncio.Task[None], asyncio.Event]:
    release = asyncio.Event()

    async def _body() -> None:
        await release.wait()

    return asyncio.ensure_future(_body()), release


@pytest.mark.asyncio
async def test_the_read_waits_for_the_version_writer_of_the_answer(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    writer, release = await _pending_task()
    with patch(
        "personal_agent.service.tool_result_versions.running_version_writer",
        return_value=writer,
    ):
        task = asyncio.ensure_future(_read())
        await asyncio.sleep(0.1)
        assert server.calls == []
        release.set()
        assert await asyncio.wait_for(task, 5) == WarmupOutcome.SENT


@pytest.mark.asyncio
async def test_the_read_waits_for_the_fact_check_of_the_answer(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    check = asyncio.Event()
    with patch("personal_agent.fact_check.runner.pending_check", return_value=check):
        task = asyncio.ensure_future(_read())
        await asyncio.sleep(0.1)
        assert server.calls == []
        check.set()
        assert await asyncio.wait_for(task, 5) == WarmupOutcome.SENT


@pytest.mark.asyncio
async def test_with_no_fact_check_and_no_writer_the_read_does_not_wait(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    with (
        patch("personal_agent.fact_check.runner.pending_check", return_value=None),
        patch(
            "personal_agent.service.tool_result_versions.running_version_writer", return_value=None
        ),
    ):
        assert await asyncio.wait_for(_read(), 1) == WarmupOutcome.SENT
    assert len(server.calls) == 1


@pytest.mark.asyncio
async def test_the_wait_has_an_upper_bound_and_never_cancels_the_jobs(
    env: tuple[_Env, _Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    _state, server = env
    monkeypatch.setattr(early_read, "_AFTER_ANSWER_WAIT_S", 0.05)
    writer, release = await _pending_task()
    check = asyncio.Event()
    with (
        patch(
            "personal_agent.service.tool_result_versions.running_version_writer",
            return_value=writer,
        ),
        patch("personal_agent.fact_check.runner.pending_check", return_value=check),
    ):
        assert await asyncio.wait_for(_read(), 5) == WarmupOutcome.SENT
    assert len(server.calls) == 1
    assert not writer.done()
    assert not check.is_set()
    release.set()
    await writer


@pytest.mark.asyncio
async def test_the_answer_row_is_awaited_and_its_absence_ends_the_read(
    env: tuple[_Env, _Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, server = env
    monkeypatch.setattr(early_read, "_ANSWER_ROW_WAIT_S", 0.05)
    assert await _read("after_answer", trace="never-stored") == WarmupOutcome.SKIPPED_NO_HISTORY
    assert server.calls == []
    # The row arrives after the first look: the read goes on.
    state.rows = [_ROWS[0]]
    monkeypatch.setattr(early_read, "_ANSWER_ROW_WAIT_S", 5.0)
    task = asyncio.ensure_future(_read("after_answer", trace="t0"))
    await asyncio.sleep(0.05)
    state.rows = list(_ROWS)
    assert await asyncio.wait_for(task, 5) == WarmupOutcome.SENT


# ── A question wins ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_turn_that_starts_cancels_a_read_that_still_waits(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    check = asyncio.Event()
    with patch("personal_agent.fact_check.runner.pending_check", return_value=check):
        task = asyncio.ensure_future(_read())
        await asyncio.sleep(0.05)
        early_read.note_turn_start(SESSION, "t1")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert server.calls == []
    assert SESSION not in early_read._active


@pytest.mark.asyncio
async def test_a_read_that_started_before_the_turn_but_was_scheduled_later_is_not_sent(
    env: tuple[_Env, _Server],
) -> None:
    """The turn started first: the read of the older answer finds a newer turn and stops."""
    _state, server = env
    early_read.note_turn_start(SESSION, "newer-turn")
    assert await _read("after_answer", trace="t0") == WarmupOutcome.SKIPPED_SUPERSEDED
    assert server.calls == []


@pytest.mark.asyncio
async def test_a_turn_leaves_a_read_that_was_sent_to_the_primary_call(
    env: tuple[_Env, _Server],
) -> None:
    """The turn does not cancel a sent read: the primary call does (``cancel_warmups``)."""
    _state, server = env
    server.hold = asyncio.Event()
    task = asyncio.ensure_future(_read())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if server.calls:
            break
    assert server.calls
    early_read.note_turn_start(SESSION, "t1")
    await asyncio.sleep(0.02)
    assert not task.done()
    # The real call of the turn cancels the read, as ``_respond_local`` does.
    assert get_prefix_warm_state().cancel_warmups(SPLASH) == 1
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_a_question_during_a_read_does_not_wait_for_it(env: tuple[_Env, _Server]) -> None:
    """The real call cancels the read at once. The read never finishes on its own here."""
    _state, server = env
    server.hold = asyncio.Event()  # never set: the read would run for ever
    task = asyncio.ensure_future(_read())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if server.calls:
            break
    started = asyncio.get_running_loop().time()
    get_prefix_warm_state().cancel_warmups(SPLASH)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert asyncio.get_running_loop().time() - started < 0.5


# ── Few reads ────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_many_opens_send_one_read(env: tuple[_Env, _Server]) -> None:
    _state, server = env
    server.hold = asyncio.Event()
    first = asyncio.ensure_future(_read("open_history"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if server.calls:
            break
    # A second tab opens the same conversation while the first read runs.
    assert await _read("open_history") == WarmupOutcome.SKIPPED_RATE_LIMITED
    server.hold.set()
    assert await asyncio.wait_for(first, 2) == WarmupOutcome.SENT
    # A reconnect within the window sends nothing either.
    assert await _read("open_history") == WarmupOutcome.SKIPPED_RATE_LIMITED
    assert len(server.calls) == 1


@pytest.mark.asyncio
async def test_a_new_answer_always_allows_a_new_read(env: tuple[_Env, _Server]) -> None:
    _state, server = env
    assert await _read("open_history") == WarmupOutcome.SENT
    assert await _read("after_answer", trace="t0") == WarmupOutcome.SENT
    assert await _read("after_answer", trace="t0") == WarmupOutcome.SENT
    assert len(server.calls) == 3


@pytest.mark.asyncio
async def test_a_new_answer_cancels_the_older_read_of_its_session(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    server.hold = asyncio.Event()
    older = asyncio.ensure_future(_read("after_answer", trace="t0"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if server.calls:
            break
    newer = asyncio.ensure_future(_read("after_answer", trace="t0"))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(older, 2)
    server.hold.set()
    assert await asyncio.wait_for(newer, 2) == WarmupOutcome.SENT


@pytest.mark.asyncio
async def test_another_session_has_its_own_read(env: tuple[_Env, _Server]) -> None:
    _state, server = env
    other = "99999999-2222-4333-8444-555555555555"
    assert await _read("open_history") == WarmupOutcome.SENT
    assert await _read("open_history", session=other) == WarmupOutcome.SENT
    assert len(server.calls) == 2


# ── A call in flight ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_job_of_the_memory_delays_the_read_and_does_not_cancel_it(
    env: tuple[_Env, _Server],
) -> None:
    _state, server = env
    answers = iter([1, 1, 1, 0])

    def _status(_self: Any) -> dict[str, Any]:
        active = next(answers, 0)
        return {"models": {SPLASH: {"active": active, "limit": 3}}, "providers": {}}

    with patch(
        "personal_agent.llm_client.concurrency.InferenceConcurrencyController.get_status",
        _status,
    ):
        assert await asyncio.wait_for(_read(), 5) == WarmupOutcome.SENT
    assert len(server.calls) == 1


@pytest.mark.asyncio
async def test_a_call_that_outlasts_the_bound_ends_the_read(
    env: tuple[_Env, _Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    _state, server = env
    monkeypatch.setattr(early_read, "_QUIET_WAIT_S", 0.05)
    with _in_flight(1):
        assert await asyncio.wait_for(_read(), 5) == WarmupOutcome.SKIPPED_CALL_IN_FLIGHT
    assert server.calls == []


# ── A fault never reaches a turn; the logs hold no text ──────────────────────────────────


async def _run_scheduled(logs: list[Any], until: str) -> None:
    for _ in range(300):
        await asyncio.sleep(0.01)
        if any(e["event"] == until for e in logs):
            return
    raise AssertionError(f"{until} was not logged: {[e['event'] for e in logs]}")


@pytest.mark.asyncio
async def test_a_failed_read_is_logged_and_never_raises(env: tuple[_Env, _Server]) -> None:
    _state, server = env
    server.raises = TimeoutError("slow")
    with structlog.testing.capture_logs() as logs:
        schedule_prefix_warmup(
            session_id=SESSION,
            user_id=OWNER,
            effort_level=None,
            trigger="after_answer",
            answer_trace_id="t0",
        )
        await _run_scheduled(logs, "prefix_warmup_failed")
    failed = next(e for e in logs if e["event"] == "prefix_warmup_failed")
    assert failed["trigger"] == "after_answer"
    assert failed["error_type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_a_cancelled_read_is_logged(env: tuple[_Env, _Server]) -> None:
    _state, server = env
    server.hold = asyncio.Event()
    with structlog.testing.capture_logs() as logs:
        schedule_prefix_warmup(
            session_id=SESSION,
            user_id=OWNER,
            effort_level=None,
            trigger="after_answer",
            answer_trace_id="t0",
        )
        await _run_scheduled(logs, "prefix_warmup_started")
        get_prefix_warm_state().cancel_warmups(SPLASH)
        await _run_scheduled(logs, "prefix_warmup_cancelled")


@pytest.mark.asyncio
async def test_the_events_hold_the_trigger_and_the_token_counts_and_no_conversation_text(
    env: tuple[_Env, _Server],
) -> None:
    state, _server = env
    state.built = early_read._Built(
        messages=[
            {"role": "user", "content": _SECRET_TEXT},
            {"role": "assistant", "content": _SECRET_TEXT},
            {"role": "user", "content": "ready"},
        ],
        tools=[],
        system_prompt="A system prompt.",
    )
    with structlog.testing.capture_logs() as logs:
        schedule_prefix_warmup(
            session_id=SESSION,
            user_id=OWNER,
            effort_level=None,
            trigger="after_answer",
            answer_trace_id="t0",
        )
        await _run_scheduled(logs, "prefix_warmup_completed")
    started = next(e for e in logs if e["event"] == "prefix_warmup_started")
    done = next(e for e in logs if e["event"] == "prefix_warmup_completed")
    assert started["trigger"] == done["trigger"] == "after_answer"
    assert started["message_count"] == 3
    assert done["input_tokens"] == 70_000
    assert done["cache_read_tokens"] == 68_000
    assert _SECRET_TEXT not in json.dumps(logs, default=str)
    assert "model_call_completed" not in {e["event"] for e in logs}


@pytest.mark.asyncio
async def test_a_read_after_an_answer_does_not_carry_the_context_of_the_turn(
    env: tuple[_Env, _Server],
) -> None:
    """The task starts inside the turn. The trace id of the turn must not reach its own logs."""
    import contextvars

    marker: contextvars.ContextVar[str] = contextvars.ContextVar("fre2033_marker", default="none")
    seen: list[str] = []
    _state, server = env

    async def _spy(client: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        seen.append(marker.get())
        return PrefillResult(prompt_tokens=1, cached_tokens=1)

    marker.set("turn")
    with (
        patch.object(LiteLLMClient, "prefill_only", _spy),
        structlog.testing.capture_logs() as logs,
    ):
        schedule_prefix_warmup(
            session_id=SESSION,
            user_id=OWNER,
            effort_level=None,
            trigger="after_answer",
            answer_trace_id="t0",
        )
        await _run_scheduled(logs, "prefix_warmup_completed")
    assert seen == ["none"]
    assert server.calls == []


# ── The request and the defaults ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_priority_is_in_the_body_of_the_early_read_only_and_no_call_is_recorded() -> None:
    from personal_agent.config.model_loader import load_model_config
    from personal_agent.llm_client.factory import get_llm_client_for_key
    from tests.personal_agent.llm_client.wire_harness import wire_env

    catalog = load_model_config()
    bodies: list[dict[str, Any]] = []
    with (
        wire_env(catalog, bodies, catalog.models[SPLASH].id),
        structlog.testing.capture_logs() as logs,
    ):
        client = get_llm_client_for_key(SPLASH, budget_role="main_inference", mode="default")
        common: dict[str, Any] = {
            "messages": [{"role": "user", "content": "ready"}],
            "system_prompt": "A system prompt.",
            "tools": None,
            "trace_id": "x",
            "timeout_s": 5.0,
        }
        await client.prefill_only(**common)
        await client.prefill_only(**common, priority="background")
    assert "priority" not in bodies[0]
    assert bodies[1]["priority"] == "background"
    assert bodies[0]["max_tokens"] == bodies[1]["max_tokens"] == 1
    assert {k: v for k, v in bodies[1].items() if k != "priority"} == bodies[0]
    assert "model_call_completed" not in {e["event"] for e in logs}


def test_the_timeout_covers_a_conversation_of_seventy_thousand_tokens() -> None:
    from personal_agent.config.settings import AppConfig

    # 70,000 tokens at 300 tokens per second take about 233 s.
    assert AppConfig.model_fields["prefix_warmup_timeout_seconds"].default >= 240


def test_the_url_guard_list_is_fetched_every_six_hours_by_default() -> None:
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["url_guard_cache_ttl_seconds"].default == 21600


@pytest.mark.asyncio
async def test_a_warm_up_of_the_static_start_with_a_missing_level_is_refused_to_a_caller(
    env: tuple[_Env, _Server],
) -> None:
    """A level of ``None`` is for the conversation reads only."""
    with pytest.raises(AssertionError):
        await warm_primary_prefix(
            session_id=SESSION,
            user_id=OWNER,
            effort_level=None,
            trigger="attach",
            trace_id="x",
        )


@pytest.fixture(autouse=True)
def _no_leak() -> Iterator[None]:
    yield
    early_read._active.clear()


# ── The two chat paths call the gate in the right order ──────────────────────────────────


def test_the_stream_path_marks_the_turn_first_and_reads_after_the_jobs_were_queued() -> None:
    """A turn marks itself before any work. The read is scheduled after the writer and the check."""
    import inspect

    from personal_agent.service import app

    stream = inspect.getsource(app._process_chat_stream_background)
    mark = stream.index("note_turn_start(session_id, trace_id)")
    assert mark < stream.index("handle_user_request(")
    writer = stream.index("schedule_version_writer(")
    check = stream.index("schedule_fact_check(")
    read = stream.index("schedule_early_read_after_answer(")
    assert writer < check < read
    assert "answer_ok=answer_ok" in stream[read : read + 200]


def test_the_plain_chat_path_marks_the_turn_first_and_reads_after_the_writer() -> None:
    import inspect

    from personal_agent.service import app

    chat = inspect.getsource(app._chat_impl)
    mark = chat.index("note_turn_start(session_id, trace_id)")
    assert mark < chat.index("handle_user_request(")
    assert chat.index("schedule_version_writer(") < chat.index("schedule_early_read_after_answer(")
