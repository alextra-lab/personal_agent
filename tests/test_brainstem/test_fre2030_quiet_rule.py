"""FRE-2030: the memory jobs of a local model start only when the chat is quiet.

The fact extraction and the session summary run on the model of the owner's chat. One rule
(``BrainstemScheduler.chat_is_quiet``): no turn runs and the last one ended at least
``second_brain_local_quiet_seconds`` ago. A job that waits is picked up by a tick, not only by the
next event: ``request.captured`` is published while its own turn still runs, so every event finds
the chat busy (the FRE-560 fault of the old gate). A cloud model keeps the old rule.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.brainstem.scheduler as scheduler_module
from personal_agent.brainstem.scheduler import BrainstemScheduler
from personal_agent.captains_log.capture import TaskCapture
from personal_agent.second_brain.consolidator import SecondBrainConsolidator

QUIET = 60.0
MAX_WAIT = 1800.0
RETRY = 900.0


def _result(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "captures_processed": 1,
        "captures_skipped": 0,
        "turns_created": 1,
        "stopped_for_chat": False,
        "server_unavailable": False,
        "captures_left_open": 0,
    }
    return {**base, **over}


def _ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def _make(monkeypatch: pytest.MonkeyPatch, *, local: bool = True) -> BrainstemScheduler:
    for name, value in (
        ("enable_second_brain", True),
        ("second_brain_local_quiet_seconds", QUIET),
        ("second_brain_local_max_wait_seconds", MAX_WAIT),
        ("second_brain_local_retry_seconds", RETRY),
        ("session_summary_enabled", True),
    ):
        monkeypatch.setattr(scheduler_module.settings, name, value)
    sched = BrainstemScheduler()
    monkeypatch.setattr(sched, "role_runs_locally", lambda role: local)
    sched.consolidator = MagicMock()
    sched.consolidator.consolidate_recent_captures = AsyncMock(return_value=_result())
    monkeypatch.setattr(sched, "_publish_consolidation_completed", AsyncMock())
    return sched


@pytest.fixture
def sched(monkeypatch: pytest.MonkeyPatch) -> BrainstemScheduler:
    """A scheduler whose extraction and summary models are local."""
    return _make(monkeypatch)


def _calls(sched: BrainstemScheduler) -> AsyncMock:
    return sched.consolidator.consolidate_recent_captures  # type: ignore[union-attr, no-any-return]


class TestTheRule:
    """AC-2: one rule for both jobs."""

    def test_a_running_turn_is_never_quiet(self, sched: BrainstemScheduler) -> None:
        """A turn that runs (also one that waits for the owner) holds the count."""
        sched.notify_request_start()
        sched.last_request_time = _ago(10_000)
        assert sched.chat_is_quiet() is False

    def test_a_turn_that_ended_30_seconds_ago_is_not_quiet(self, sched: BrainstemScheduler) -> None:
        """Less than the quiet time since the last turn."""
        sched.last_request_time = _ago(30)
        assert sched.chat_is_quiet() is False

    def test_it_is_quiet_after_the_quiet_time(self, sched: BrainstemScheduler) -> None:
        """One minute after the last turn, with no turn running."""
        sched.last_request_time = _ago(61)
        assert sched.chat_is_quiet() is True

    def test_it_is_quiet_when_no_turn_ever_ran(self, sched: BrainstemScheduler) -> None:
        """After a restart nobody chats: the open captures may run."""
        assert sched.last_request_time is None
        assert sched.chat_is_quiet() is True

    def test_a_turn_end_starts_the_quiet_time(self, sched: BrainstemScheduler) -> None:
        """``notify_request_end`` stamps the last turn: the real counters feed the rule."""
        sched.notify_request_start()
        sched.notify_request_end()
        assert sched.chat_is_quiet() is False


class TestTheExtraction:
    """AC-2: an event during a turn, or inside the quiet time, starts no extraction."""

    @pytest.mark.asyncio
    async def test_an_event_during_a_turn_starts_no_pass(self, sched: BrainstemScheduler) -> None:
        """``request.captured`` arrives while its own turn runs: no call, and the work is pending."""
        sched.notify_request_start()
        await sched.on_request_captured(trace_id="t1", session_id="s1")

        _calls(sched).assert_not_awaited()
        assert sched._memory_work_pending is True

    @pytest.mark.asyncio
    async def test_an_event_inside_the_quiet_time_starts_no_pass(
        self, sched: BrainstemScheduler
    ) -> None:
        """The turn ended 20 s ago: no call yet."""
        sched.notify_request_start()
        sched.notify_request_end()
        sched.last_request_time = _ago(20)
        await sched.on_request_captured(trace_id="t1", session_id="s1")

        _calls(sched).assert_not_awaited()

    @pytest.mark.asyncio
    async def test_after_the_quiet_time_the_tick_runs_the_pass_one_time(
        self, sched: BrainstemScheduler
    ) -> None:
        """The facts are not lost to FRE-560: the tick starts the pass, and only one."""
        sched.notify_request_start()
        await sched.on_request_captured(trace_id="t1", session_id="s1")
        sched.notify_request_end()

        sched.last_request_time = _ago(30)
        assert await sched.run_pending_memory_work() is False  # inside the quiet time
        _calls(sched).assert_not_awaited()

        sched.last_request_time = _ago(QUIET + 1)
        assert await sched.run_pending_memory_work() is True
        assert _calls(sched).await_count == 1
        # The pass found nothing more: the next tick does nothing.
        assert await sched.run_pending_memory_work() is False
        assert _calls(sched).await_count == 1

    @pytest.mark.asyncio
    async def test_the_pass_is_called_with_a_stop_for_the_chat(
        self, sched: BrainstemScheduler
    ) -> None:
        """The pass receives ``should_stop`` and no ``should_pause``; the stop reads the rule."""
        sched.last_request_time = _ago(QUIET + 1)
        await sched.run_pending_memory_work()

        kwargs = _calls(sched).await_args.kwargs
        assert kwargs["should_pause"] is None
        assert kwargs["limit"] == 50
        stop = kwargs["should_stop"]
        assert stop() is False
        sched.notify_request_start()
        assert stop() is True

    @pytest.mark.asyncio
    async def test_a_restart_does_not_lose_open_captures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A new process starts with the work pending: the first quiet tick runs a pass."""
        fresh = _make(monkeypatch)
        assert fresh._memory_work_pending is True
        assert await fresh.run_pending_memory_work() is True
        assert _calls(fresh).await_count == 1

    @pytest.mark.asyncio
    async def test_a_stopped_pass_leaves_the_work_pending(self, sched: BrainstemScheduler) -> None:
        """A pass that stopped for a turn is followed by another after the next quiet time."""
        _calls(sched).return_value = _result(stopped_for_chat=True)
        await sched.run_pending_memory_work()
        assert sched._memory_work_pending is True

        _calls(sched).return_value = _result()
        assert await sched.run_pending_memory_work() is True
        assert sched._memory_work_pending is False

    @pytest.mark.asyncio
    async def test_a_full_pass_leaves_the_work_pending(self, sched: BrainstemScheduler) -> None:
        """A pass that took its limit of 50 may have left captures unread."""
        _calls(sched).return_value = _result(captures_processed=50)
        await sched.run_pending_memory_work()
        assert sched._memory_work_pending is True

    @pytest.mark.asyncio
    async def test_an_event_during_a_pass_is_not_lost(self, sched: BrainstemScheduler) -> None:
        """A capture that arrives while a pass runs makes the next tick run another pass."""

        async def during_pass(**_: Any) -> dict[str, Any]:
            await sched.on_request_captured(trace_id="t2", session_id="s1")  # coalesced
            return _result()

        _calls(sched).side_effect = during_pass
        sched.last_request_time = _ago(QUIET + 1)
        await sched.run_pending_memory_work()

        assert sched._memory_work_pending is True

    @pytest.mark.asyncio
    async def test_a_cloud_model_keeps_the_old_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cloud binding consolidates on every event, also during a turn, as before."""
        cloud = _make(monkeypatch, local=False)
        monkeypatch.setattr(cloud, "resource_gating_enabled", False)
        cloud.notify_request_start()
        await cloud.on_request_captured(trace_id="t1", session_id="s1")

        assert _calls(cloud).await_count == 1
        assert _calls(cloud).await_args.kwargs["should_stop"] is None
        assert await cloud.run_pending_memory_work() is False  # nothing waits for a quiet time


class TestTheTimerPicksUpWaitingWork:
    """The FRE-560 trap: with no new event, the timer alone must start the pass."""

    @pytest.mark.asyncio
    async def test_the_tick_loop_runs_the_pass_after_the_quiet_time(
        self, sched: BrainstemScheduler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A turn runs, its event is skipped, the turn ends; the loop starts the pass alone."""
        import asyncio

        monkeypatch.setattr(scheduler_module, "_LOCAL_JOB_TICK_SECONDS", 0.01)
        sched.notify_request_start()
        await sched.on_request_captured(trace_id="t1", session_id="s1")  # skipped: chat busy
        _calls(sched).assert_not_awaited()
        sched.notify_request_end()
        sched.last_request_time = _ago(QUIET + 1)  # the quiet minute has passed

        sched.running = True
        task = asyncio.create_task(sched._memory_tick_loop())
        try:
            async with asyncio.timeout(5):
                while _calls(sched).await_count == 0:
                    await asyncio.sleep(0.01)
        finally:
            sched.running = False
            await task

        assert _calls(sched).await_count == 1


class TestATurnBetweenTwoCalls:
    """AC-3: a turn that starts between two extraction calls holds the next call back."""

    @pytest.mark.asyncio
    async def test_the_second_call_waits_for_the_next_quiet_time(
        self, sched: BrainstemScheduler
    ) -> None:
        """Three captures. A turn starts during the first call: calls two and three wait.

        The real consolidator and the real scheduler rule run. After the turn ends and the quiet
        time passes, the next tick extracts the two that are left, in one pass.
        """
        memory_service = MagicMock()
        memory_service.connected = True
        memory_service.turn_exists = AsyncMock(return_value=False)
        memory_service.get_promotion_candidates = AsyncMock(return_value=[])
        sched.consolidator = SecondBrainConsolidator(memory_service=memory_service)
        captures = [
            TaskCapture(
                trace_id=str(uuid.UUID(int=n)),
                timestamp=datetime.now(timezone.utc),
                user_message=f"message {n}",
                assistant_response="reply",
                session_id=str(uuid.UUID(int=500 + n)),
                tools_used=[],
                duration_ms=1,
                outcome="completed",
                user_id=uuid.UUID(int=7),
            )
            for n in (1, 2, 3)
        ]
        done: set[str] = set()
        called: list[str] = []

        async def process(capture: TaskCapture, **_: Any) -> dict[str, Any]:
            called.append(capture.trace_id)
            done.add(capture.trace_id)
            if len(called) == 1:
                sched.notify_request_start()  # the owner sends the next message
            return {"turns_created": 1}

        def open_captures(**_: Any) -> list[TaskCapture]:
            return [c for c in captures if c.trace_id not in done]

        with (
            patch("personal_agent.second_brain.consolidator.read_captures", open_captures),
            patch.object(sched.consolidator, "_process_capture", side_effect=process),
        ):
            sched.last_request_time = _ago(QUIET + 1)
            assert await sched.run_pending_memory_work() is True

            assert called == [captures[0].trace_id]  # the running call finished, no new one
            assert sched._memory_work_pending is True

            # The turn is still running: the tick starts nothing.
            assert await sched.run_pending_memory_work() is False
            # The turn ends. Inside the quiet time: still nothing.
            sched.notify_request_end()
            assert await sched.run_pending_memory_work() is False
            assert len(called) == 1
            # After the quiet time: the two that are left.
            sched.last_request_time = _ago(QUIET + 1)
            assert await sched.run_pending_memory_work() is True

        assert called == [c.trace_id for c in captures]
        assert sched._memory_work_pending is False


class TestALongBusyDay:
    """The owner writes every 40 seconds for two hours: the quiet time never comes."""

    @pytest.mark.asyncio
    async def test_after_30_minutes_one_capture_runs_between_two_turns(
        self, sched: BrainstemScheduler
    ) -> None:
        """No quiet minute for 31 minutes, no turn running now: ONE capture, once per 30 minutes."""
        sched.last_request_time = _ago(40)  # the last turn ended 40 s ago, as every 40 s
        sched._memory_work_since = _ago(MAX_WAIT - 60)
        assert await sched.run_pending_memory_work() is False  # 29 minutes: still waiting

        sched._memory_work_since = _ago(MAX_WAIT + 60)
        _calls(sched).return_value = _result(captures_processed=1)  # the one job; more wait
        assert await sched.run_pending_memory_work() is True

        kwargs = _calls(sched).await_args.kwargs
        assert kwargs["limit"] == 1
        assert sched._memory_work_pending is True
        # The wait starts again: the next tick, a moment later, runs nothing.
        assert await sched.run_pending_memory_work() is False
        assert _calls(sched).await_count == 1

    @pytest.mark.asyncio
    async def test_the_capped_pass_stops_for_a_running_turn_only(
        self, sched: BrainstemScheduler
    ) -> None:
        """Its stop reads the count, not the quiet time: the quiet time never comes today."""
        sched.last_request_time = _ago(40)
        sched._memory_work_since = _ago(MAX_WAIT + 60)
        await sched.run_pending_memory_work()

        stop = _calls(sched).await_args.kwargs["should_stop"]
        assert stop() is False  # 40 s after the last turn, no turn running
        sched.notify_request_start()
        assert stop() is True

    @pytest.mark.asyncio
    async def test_a_running_turn_blocks_the_capped_pass_too(
        self, sched: BrainstemScheduler
    ) -> None:
        """A turn that waits for the owner for minutes holds the memory; the bound never starts a call in it."""
        sched.notify_request_start()
        sched._memory_work_since = _ago(MAX_WAIT * 10)
        assert await sched.run_pending_memory_work() is False
        _calls(sched).assert_not_awaited()


class TestAServerThatDoesNotAnswer:
    """AC-6: the Mac is off. Retry later, no tight loop, no paid fallback."""

    @pytest.mark.asyncio
    async def test_the_retry_waits_and_then_goes_on(self, sched: BrainstemScheduler) -> None:
        """One failed pass, then no call for the retry time, then another try."""
        _calls(sched).return_value = _result(
            server_unavailable=True, captures_left_open=1, turns_created=0
        )
        sched.last_request_time = _ago(QUIET + 1)
        assert await sched.run_pending_memory_work() is True
        assert sched._memory_work_pending is True

        for _ in range(5):  # the next ticks
            assert await sched.run_pending_memory_work() is False
        assert _calls(sched).await_count == 1

        assert sched._memory_retry_not_before is not None
        sched._memory_retry_not_before = _ago(1)
        _calls(sched).return_value = _result()
        assert await sched.run_pending_memory_work() is True
        assert _calls(sched).await_count == 2
        assert sched._memory_work_pending is False

    @pytest.mark.asyncio
    async def test_a_failed_call_does_not_stop_the_event_path_for_a_cloud_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pass that raises leaves the work pending (local) and never kills the tick."""
        local = _make(monkeypatch)
        _calls(local).side_effect = RuntimeError("boom")
        local.last_request_time = _ago(QUIET + 1)
        await local.run_pending_memory_work()
        assert local._memory_work_pending is True
        assert local._consolidation_in_progress is False
        # A fault of the stores does not repeat every tick: the next try is a quiet time away.
        assert local._memory_retry_not_before is not None


def _dirty_rows(n: int) -> list[dict[str, Any]]:
    return [{"session_id": str(uuid.UUID(int=n_ + 1))} for n_ in range(n)]


class TestTheSummarySweep:
    """AC-2: the summary sweep follows the same rule, with the same upper bound."""

    @staticmethod
    def _wire(sched: BrainstemScheduler, rows: list[dict[str, Any]]) -> list[str]:
        swept: list[str] = []
        memory_service = MagicMock()
        memory_service.find_dirty_idle_sessions = AsyncMock(return_value=rows)
        sched.memory_service = memory_service

        async def sweep_one(row: dict[str, Any], *, result: dict[str, int], trace_id: str) -> None:
            swept.append(row["session_id"])
            result["generated"] += 1

        sched._sweep_one_session = sweep_one  # type: ignore[method-assign]
        return swept

    @pytest.mark.asyncio
    async def test_a_running_turn_holds_the_sweep_back(self, sched: BrainstemScheduler) -> None:
        """No call and no query while a turn runs; the sweep says why."""
        swept = self._wire(sched, _dirty_rows(2))
        sched.notify_request_start()
        with patch.object(scheduler_module.log, "info") as info:
            result = await sched.run_session_summary_sweep(trace_id="sw1")

        assert swept == []
        assert result["generated"] == 0
        sched.memory_service.find_dirty_idle_sessions.assert_not_awaited()  # type: ignore[union-attr]
        reasons = [
            c.kwargs.get("reason")
            for c in info.call_args_list
            if c.args == ("session_summary_sweep_returned_early",)
        ]
        assert reasons == ["waiting_for_quiet"]

    @pytest.mark.asyncio
    async def test_the_sweep_runs_when_the_chat_is_quiet(self, sched: BrainstemScheduler) -> None:
        """One minute after the last turn the sweep summarises every dirty session."""
        swept = self._wire(sched, _dirty_rows(3))
        sched.last_request_time = _ago(QUIET + 1)
        result = await sched.run_session_summary_sweep(trace_id="sw1")

        assert len(swept) == 3
        assert result["generated"] == 3

    @pytest.mark.asyncio
    async def test_a_turn_between_two_sessions_holds_the_next_one_back(
        self, sched: BrainstemScheduler
    ) -> None:
        """A turn starts during the first summary: the other sessions stay dirty."""
        rows = _dirty_rows(3)
        swept = self._wire(sched, rows)
        original = sched._sweep_one_session

        async def first_then_turn(
            row: dict[str, Any], *, result: dict[str, int], trace_id: str
        ) -> None:
            await original(row, result=result, trace_id=trace_id)  # type: ignore[misc]
            sched.notify_request_start()

        sched._sweep_one_session = first_then_turn  # type: ignore[method-assign]
        sched.last_request_time = _ago(QUIET + 1)
        await sched.run_session_summary_sweep(trace_id="sw1")

        assert swept == [rows[0]["session_id"]]

    @pytest.mark.asyncio
    async def test_after_30_minutes_one_session_runs_between_two_turns(
        self, sched: BrainstemScheduler
    ) -> None:
        """The same bound as the extraction: ONE session, then the wait starts again."""
        swept = self._wire(sched, _dirty_rows(3))
        sched.last_request_time = _ago(40)
        await sched.run_session_summary_sweep(trace_id="sw1")  # the first blocked tick
        assert swept == []

        sched._summary_blocked_since = _ago(MAX_WAIT + 60)
        await sched.run_session_summary_sweep(trace_id="sw2")
        assert len(swept) == 1

        await sched.run_session_summary_sweep(trace_id="sw3")  # the wait started again
        assert len(swept) == 1

    @pytest.mark.asyncio
    async def test_a_cloud_summary_model_ignores_the_rule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The way back to a cloud binding: the sweep runs in a busy chat, as before."""
        cloud = _make(monkeypatch, local=False)
        swept = self._wire(cloud, _dirty_rows(2))
        cloud.notify_request_start()
        await cloud.run_session_summary_sweep(trace_id="sw1")

        assert len(swept) == 2
