"""FRE-1956: the terminal stop on calls in a row counts failures in a row, not calls.

Unit tests drive ``ToolLoopGate`` and ``call_failed``. The round tests drive
``step_tool_execution`` with a stub for the dispatch, so the real gate, the real
``config/governance/tools.yaml`` policy and the real result assembly run.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.loop_gate import (
    GateDecision,
    ToolLoopGate,
    ToolLoopPolicy,
    call_failed,
)
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from tests._helpers.active_primary import paid_primary

_POLICY = ToolLoopPolicy(
    loop_max_per_signature=5,
    loop_max_consecutive=10,
    loop_output_sensitive=True,
    loop_consecutive_terminal=True,
)


def _round(gate: ToolLoopGate, args: list[str], failed: list[bool]) -> list[GateDecision]:
    """One round: the gate checks every call, then every result is recorded."""
    gate.begin_turn()
    decisions = [gate.check_before("bash", a, _POLICY).decision for a in args]
    for f in failed:
        gate.record_result("bash", failed=f)
    return decisions


class TestCallFailed:
    """What counts as a failed call."""

    def test_a_refused_call_is_failed(self) -> None:
        """A refused call is failed."""
        assert call_failed(False, None) is True

    def test_exit_zero_is_not_failed(self) -> None:
        """Exit zero is not failed."""
        assert call_failed(True, {"exit_code": 0, "stdout": "ok"}) is False

    def test_a_nonzero_exit_is_failed_although_the_tool_reports_success(self) -> None:
        """A nonzero exit is failed although the tool reports success."""
        assert call_failed(True, {"exit_code": 127, "stderr": "command not found"}) is True

    def test_a_pipe_closed_early_is_not_failed(self) -> None:
        """A pipe closed early is not failed."""
        out = {"exit_code": 141, "note": "exit 141 (SIGPIPE): treated as success."}
        assert call_failed(True, out) is False

    def test_exit_141_without_the_note_is_failed(self) -> None:
        """Exit 141 without the note is failed."""
        assert call_failed(True, {"exit_code": 141, "note": None}) is True

    def test_an_output_without_an_exit_code_is_not_failed(self) -> None:
        """An output without an exit code is not failed."""
        assert call_failed(True, {"results": []}) is False
        assert call_failed(True, "text") is False
        assert call_failed(True, None) is False


class TestFailuresInARow:
    """AC-1 to AC-3 and AC-6 on the gate."""

    def test_twenty_different_successful_calls_are_all_allowed(self) -> None:
        """Twenty different successful calls are all allowed."""
        gate = ToolLoopGate()
        for i in range(20):
            assert _round(gate, [f"cmd_{i}"], [False]) == [GateDecision.ALLOW]

    def test_ten_failed_calls_in_a_row_stop_the_eleventh(self) -> None:
        """Ten failed calls in a row stop the eleventh."""
        gate = ToolLoopGate()
        for i in range(10):
            assert _round(gate, [f"cmd_{i}"], [True]) == [GateDecision.ALLOW]
        assert _round(gate, ["cmd_10"], [])[0] == GateDecision.BLOCK_CONSECUTIVE

    def test_the_stop_holds_for_every_later_call_of_the_tool(self) -> None:
        """The stop holds for every later call of the tool."""
        gate = ToolLoopGate()
        for i in range(10):
            _round(gate, [f"cmd_{i}"], [True])
        for i in range(10, 13):
            assert _round(gate, [f"cmd_{i}"], [])[0] == GateDecision.BLOCK_CONSECUTIVE

    def test_a_success_between_failures_resets_the_count(self) -> None:
        """A success between failures resets the count."""
        gate = ToolLoopGate()
        n = 0
        for _ in range(5):  # 9 failures, one success: 45 failures, never 10 in a row
            for _ in range(9):
                assert _round(gate, [f"c{n}"], [True]) == [GateDecision.ALLOW]
                n += 1
            assert _round(gate, [f"c{n}"], [False]) == [GateDecision.ALLOW]
            n += 1

    def test_another_tool_between_failures_does_not_reset_the_count(self) -> None:
        """Another tool between failures does not reset the count."""
        gate = ToolLoopGate()
        other = ToolLoopPolicy()
        for i in range(10):
            _round(gate, [f"c{i}"], [True])
            gate.begin_turn()
            gate.check_before("read", f"r{i}", other)
            gate.record_result("read", failed=False)
        assert _round(gate, ["c10"], [])[0] == GateDecision.BLOCK_CONSECUTIVE

    def test_a_round_of_parallel_failures_is_one_failure(self) -> None:
        """A round of parallel failures is one failure."""
        gate = ToolLoopGate()
        for i in range(9):
            _round(gate, [f"c{i}_{j}" for j in range(5)], [True] * 5)
        assert gate._fsms["bash"].consecutive_failures == 9
        assert _round(gate, ["last"], [True]) == [GateDecision.ALLOW]
        assert _round(gate, ["next"], [])[0] == GateDecision.BLOCK_CONSECUTIVE

    @pytest.mark.parametrize(
        "order", [[True, False, True], [False, True, True], [True, True, False]]
    )
    def test_a_round_with_one_success_resets_the_count(self, order: list[bool]) -> None:
        """A round with one success resets the count."""
        gate = ToolLoopGate()
        for i in range(9):
            _round(gate, [f"c{i}"], [True])
        _round(gate, ["a", "b", "c"], order)
        assert gate._fsms["bash"].consecutive_failures == 0

    def test_a_round_of_only_failures_adds_one(self) -> None:
        """A round of only failures adds one."""
        gate = ToolLoopGate()
        _round(gate, ["a", "b", "c"], [True, True, True])
        assert gate._fsms["bash"].consecutive_failures == 1

    def test_the_result_names_the_count_of_failures(self) -> None:
        """The result names the count of failures."""
        gate = ToolLoopGate()
        for i in range(4):
            _round(gate, [f"c{i}"], [True])
        gate.begin_turn()
        result = gate.check_before("bash", "next", _POLICY)
        assert result.consecutive_failures == 4

    def test_the_same_call_is_still_stopped(self) -> None:
        """The same call is still stopped."""
        gate = ToolLoopGate()
        decisions = [_round(gate, ["same"], [False])[0] for _ in range(8)]
        assert decisions[:5] == [GateDecision.ALLOW] * 5
        assert decisions[5:7] == [GateDecision.ADVISE_IDENTITY] * 2
        assert decisions[7] == GateDecision.BLOCK_IDENTITY

    def test_a_tool_without_the_terminal_flag_keeps_its_advisory(self) -> None:
        """A tool without the terminal flag keeps its advisory."""
        gate = ToolLoopGate()
        policy = ToolLoopPolicy(loop_max_per_signature=10, loop_max_consecutive=2)
        gate.check_before("read", "a", policy)
        assert gate.check_before("read", "b", policy).decision == GateDecision.WARN_CONSECUTIVE


# ── Rounds through step_tool_execution ──────────────────────────────────────


@pytest.fixture(autouse=True)
def _paid_primary() -> Iterator[None]:
    with paid_primary():
        yield


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        session_id="s1",
        trace_id="t1",
        user_message="hi",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        spend_pause_raised=True,
    )


def _session() -> MagicMock:
    return MagicMock()


def _stub_dispatch(monkeypatch: pytest.MonkeyPatch, outputs: dict[str, dict[str, Any]]) -> None:
    """Replace the dispatch: the command in the arguments picks the output."""

    async def fake(**kw: Any) -> dict[str, Any]:
        out = outputs.get(kw["arguments"]["command"], {"exit_code": 0, "stdout": "ok"})
        return {
            "tool_call_id": kw["tool_call_id"],
            "tool_name": kw["tool_name"],
            "content": json.dumps({"success": True, "output": out}),
            "success": True,
            "latency_ms": 1,
            "output_hash": f"h-{kw['args_hash']}",
            "gate_result": kw["gate_result"],
            "args_hash": kw["args_hash"],
            "loop_policy": kw["loop_policy"],
            "tool_layer_output": out,
            "tool_layer_error": None,
            "terminal": False,
            "terminal_reason": None,
            "terminal_next_step": None,
        }

    monkeypatch.setattr(ex, "dispatch_tool_call", fake)
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: MagicMock())


async def _run_round(ctx: ExecutionContext, commands: list[str], n: int) -> list[str]:
    ctx.messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call_{n}_{i}",
                    "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps({"command": c})},
                }
                for i, c in enumerate(commands)
            ],
        }
    )
    before = len(ctx.messages)
    state = await ex.step_tool_execution(ctx, _session(), TraceContext.new_trace())
    assert state == TaskState.LLM_CALL
    return [m["content"] for m in ctx.messages[before:]]


def _refused(content: str) -> bool:
    return "loop_blocked" in content


@pytest.mark.asyncio
class TestRoundsThroughTheExecutor:
    """The shipped bash policy, the real gate and the real result assembly."""

    async def test_the_bash_policy_is_the_shipped_one(self) -> None:
        """The bash policy is the shipped one."""
        policy = ex._get_tool_loop_policy("bash")
        assert policy.loop_max_consecutive == 10
        assert policy.loop_consecutive_terminal is True

    async def test_twenty_different_successful_bash_calls_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Twenty different successful bash calls run."""
        _stub_dispatch(monkeypatch, {})
        ctx = _ctx()
        for n in range(20):
            (content,) = await _run_round(ctx, [f"echo {n}"], n)
            assert not _refused(content), f"call {n + 1} was refused"

    async def test_ten_failed_bash_calls_stop_the_next_one_with_a_clear_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ten failed bash calls stop the next one with a clear text."""
        _stub_dispatch(
            monkeypatch, {f"bad{n}": {"exit_code": 127, "stderr": "nope"} for n in range(12)}
        )
        ctx = _ctx()
        for n in range(10):
            (content,) = await _run_round(ctx, [f"bad{n}"], n)
            assert not _refused(content)
        (content,) = await _run_round(ctx, ["bad10"], 10)
        assert _refused(content)
        # What was refused, why, and that other tools still work.
        assert "bash was refused by the loop guard" in content
        assert "last 10 calls in a row failed" in content
        assert "Other tools still work" in content

    async def test_a_success_between_failures_keeps_the_turn_going(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A success between failures keeps the turn going."""
        bad = {f"bad{n}": {"exit_code": 1, "stderr": "no"} for n in range(40)}
        _stub_dispatch(monkeypatch, bad)
        ctx = _ctx()
        n = 0
        for _ in range(2):
            for _ in range(9):
                (content,) = await _run_round(ctx, [f"bad{n}"], n)
                assert not _refused(content)
                n += 1
            (content,) = await _run_round(ctx, [f"good{n}"], n)
            assert not _refused(content)
            n += 1

    async def test_a_pipe_closed_early_does_not_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pipe closed early does not count."""
        piped = {
            f"p{n}": {"exit_code": 141, "note": "exit 141 (SIGPIPE): treated as success."}
            for n in range(15)
        }
        _stub_dispatch(monkeypatch, piped)
        ctx = _ctx()
        for n in range(15):
            (content,) = await _run_round(ctx, [f"p{n}"], n)
            assert not _refused(content)

    async def test_the_log_event_shows_the_count_of_failures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The log event shows the count of failures."""
        _stub_dispatch(monkeypatch, {f"bad{n}": {"exit_code": 2} for n in range(3)})
        events: list[dict[str, Any]] = []
        real_info = ex.log.info

        def spy(event: str, **kw: Any) -> Any:
            if event == "tool_loop_gate":
                events.append(kw)
            return real_info(event, **kw)

        monkeypatch.setattr(ex.log, "info", spy)
        ctx = _ctx()
        for n in range(3):
            await _run_round(ctx, [f"bad{n}"], n)
        assert [e["consecutive_failures"] for e in events] == [0, 1, 2]
