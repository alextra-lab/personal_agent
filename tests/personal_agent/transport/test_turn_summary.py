"""FRE-1543 — the server builds the folded call history from the turn's own transport events.

The record must hold the same content the live panel (PWA ``buildTurnSummary``) showed: the
phases in start order with their state and duration, the deduplicated tool names, and the
terminal state.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from personal_agent.transport.turn_summary import (
    TurnSummaryPhase,
    TurnSummaryRecord,
    TurnSummaryTool,
    build_turn_summary,
)

T0 = "2026-10-04T10:00:00+00:00"
T1 = "2026-10-04T10:00:02.500000+00:00"
T2 = "2026-10-04T10:00:03+00:00"
T3 = "2026-10-04T10:00:07+00:00"
NOW = datetime(2026, 10, 4, 10, 0, 10, tzinfo=UTC)


def _start(
    phase_id: str,
    phase: str,
    started_at: str,
    *,
    detail: str | None = None,
    parent: str | None = None,
) -> dict[str, object]:
    return {
        "type": "PHASE_START",
        "data": {
            "phase": phase,
            "phase_id": phase_id,
            "started_at": started_at,
            "detail": detail,
            "parent_id": parent,
        },
    }


def _end(phase_id: str, ended_at: str, *, ok: bool = True) -> dict[str, object]:
    return {"type": "PHASE_END", "data": {"phase_id": phase_id, "ok": ok, "ended_at": ended_at}}


def _tool(name: str, call_id: str | None = None) -> dict[str, object]:
    data: dict[str, object] = {"tool_name": name, "args": {}}
    if call_id is not None:
        data["tool_call_id"] = call_id
    return {"type": "TOOL_CALL_START", "data": data}


def _tool_end(name: str, call_id: str | None = None, *, result: str = "") -> dict[str, object]:
    data: dict[str, object] = {"tool_name": name, "result": result}
    if call_id is not None:
        data["tool_call_id"] = call_id
    return {"type": "TOOL_CALL_END", "data": data}


def test_two_round_turn_holds_phases_in_order_with_server_durations() -> None:
    events = [
        _start("p1", "planning", T0),
        {"type": "STATE_DELTA", "data": {"key": "turn_status", "value": {}}},
        _end("p1", T1),
        _tool("web_search"),
        _tool("web_search"),
        _tool("read_url"),
        _start("p2", "synthesis", T2),
        _end("p2", T3),
        {"type": "TEXT_DELTA", "data": {"text": "answer"}},
        {"type": "DONE", "trace_id": "t"},
    ]

    record = build_turn_summary(events, now=NOW)

    assert record == TurnSummaryRecord(
        phases=[
            TurnSummaryPhase(
                phase_id="p1",
                phase="planning",
                detail=None,
                duration_ms=2500,
                state="completed",
                parent_id=None,
            ),
            TurnSummaryPhase(
                phase_id="p2",
                phase="synthesis",
                detail=None,
                duration_ms=4000,
                state="completed",
                parent_id=None,
            ),
        ],
        tools=[
            TurnSummaryTool(name="web_search", status="unfinished"),
            TurnSummaryTool(name="web_search", status="unfinished"),
            TurnSummaryTool(name="read_url", status="unfinished"),
        ],
        terminal_state="completed",
    )


def test_failed_phase_is_error_and_concurrent_child_keeps_its_parent() -> None:
    events = [
        _start("e1", "expansion", T0),
        _start("c1", "sub_agent", T0, detail="worker 1", parent="e1"),
        _end("c1", T1, ok=False),
        _end("e1", T2),
    ]

    record = build_turn_summary(events, now=NOW)

    assert record is not None
    child = record.phases[1]
    assert (child.phase_id, child.parent_id, child.state, child.detail) == (
        "c1",
        "e1",
        "error",
        "worker 1",
    )
    assert record.terminal_state == "completed"


def test_cancelled_turn_resolves_unended_phase_to_cancelled_and_uses_build_time() -> None:
    events = [
        _start("p1", "planning", T0),
        {"type": "CANCELLED", "data": {"reason": "user_cancel"}},
    ]

    record = build_turn_summary(events, now=NOW)

    assert record is not None
    assert record.terminal_state == "cancelled"
    assert record.phases[0].state == "cancelled"
    assert record.phases[0].duration_ms == 10_000


def test_run_error_marks_the_turn_failed() -> None:
    events = [_start("p1", "planning", T0), {"type": "RUN_ERROR", "data": {}}]

    record = build_turn_summary(events, now=NOW)

    assert record is not None
    assert record.terminal_state == "error"
    assert record.phases[0].state == "error"


def test_a_turn_with_no_phases_and_no_tools_stores_no_record() -> None:
    events = [{"type": "TEXT_DELTA", "data": {"text": "hi"}}, {"type": "DONE"}]

    assert build_turn_summary(events, now=NOW) is None


def test_malformed_events_are_skipped_not_raised() -> None:
    events: list[dict[str, object]] = [
        {"type": "PHASE_START", "data": "not-a-dict"},
        {"type": "PHASE_START", "data": {"phase_id": "p1"}},  # no phase / started_at
        {"type": "PHASE_END", "data": {"phase_id": "unknown", "ended_at": T1}},
        {"type": "TOOL_CALL_START", "data": {}},
        _start("p2", "planning", T0),
        _end("p2", "not-a-timestamp"),
    ]

    record = build_turn_summary(events, now=NOW)

    assert record is not None
    assert [p.phase_id for p in record.phases] == ["p2"]
    # An unparseable end stamp falls back to the build time rather than inventing a value.
    assert record.phases[0].duration_ms == 10_000
    assert record.tools == []


def test_record_serializes_to_the_stored_wire_shape() -> None:
    record = build_turn_summary([_start("p1", "planning", T0), _end("p1", T1)], now=NOW)

    assert record is not None
    assert record.model_dump() == {
        "phases": [
            {
                "phase_id": "p1",
                "phase": "planning",
                "detail": None,
                "duration_ms": 2500,
                "state": "completed",
                "parent_id": None,
            }
        ],
        "tools": [],
        "terminal_state": "completed",
    }


# ── per-turn recorder (codex plan review finding 1) ────────────────────────────


@pytest.mark.asyncio
async def test_two_concurrent_turns_on_one_session_never_blend() -> None:
    """Each turn's task records only its own events, including a sub-agent task it spawns."""
    import asyncio

    from personal_agent.transport.turn_summary import record_turn_event, start_turn_recording

    gate = asyncio.Event()

    async def turn(phase_id: str) -> list[str]:
        recorder = start_turn_recording()
        record_turn_event(_start(phase_id, "planning", T0))
        await gate.wait()  # both turns are now live at once

        async def sub_agent() -> None:
            record_turn_event(_start(f"{phase_id}-child", "sub_agent", T0, parent=phase_id))

        await asyncio.create_task(sub_agent())
        record = build_turn_summary(recorder.events, now=NOW)
        assert record is not None
        return [p.phase_id for p in record.phases]

    first = asyncio.create_task(turn("a"))
    second = asyncio.create_task(turn("b"))
    await asyncio.sleep(0)
    gate.set()

    assert await first == ["a", "a-child"]
    assert await second == ["b", "b-child"]


def test_an_event_outside_any_turn_is_not_recorded() -> None:
    from personal_agent.transport.turn_summary import record_turn_event

    record_turn_event(_start("x", "planning", T0))  # no recorder in this context: a no-op


def _statuses(record: TurnSummaryRecord | None) -> list[tuple[str, str]]:
    assert record is not None
    return [(t.name, t.status) for t in record.tools]


def test_every_call_is_a_row_in_start_order_with_its_own_status() -> None:
    """FRE-1551 AC-1: two parallel calls of one tool plus one of another store 3 rows."""
    events = [
        _tool("web_search", "a"),
        _tool("web_search", "b"),
        _tool_end("web_search", "a"),
        _tool_end("web_search", "b"),
        _tool("fetch_url", "c"),
        _tool_end("fetch_url", "c"),
    ]

    record = build_turn_summary(events, now=NOW)

    assert _statuses(record) == [
        ("web_search", "completed"),
        ("web_search", "completed"),
        ("fetch_url", "completed"),
    ]


def test_parallel_same_name_calls_ending_in_reverse_order_keep_their_own_outcome() -> None:
    """The second call fails first; the first call's row must not take that outcome."""
    events = [
        _tool("web_search", "a"),
        _tool("web_search", "b"),
        _tool_end("web_search", "b", result="failed"),
        _tool_end("web_search", "a"),
    ]

    assert _statuses(build_turn_summary(events, now=NOW)) == [
        ("web_search", "completed"),
        ("web_search", "failed"),
    ]


def test_a_call_with_no_end_is_unfinished() -> None:
    events = [_tool("web_search", "a"), _tool("fetch_url", "b"), _tool_end("fetch_url", "b")]

    assert _statuses(build_turn_summary(events, now=NOW)) == [
        ("web_search", "unfinished"),
        ("fetch_url", "completed"),
    ]


def test_events_without_a_call_id_pair_by_name_in_order() -> None:
    """An emitter that sends no id still gets one row per call."""
    events = [
        _tool("web_search"),
        _tool("web_search"),
        _tool_end("web_search", result="failed"),
        _tool_end("web_search"),
    ]

    assert _statuses(build_turn_summary(events, now=NOW)) == [
        ("web_search", "failed"),
        ("web_search", "completed"),
    ]


def test_an_end_with_no_open_row_is_ignored() -> None:
    events = [_tool_end("web_search", "zzz"), _tool("fetch_url", "a"), _tool_end("fetch_url", "a")]

    assert _statuses(build_turn_summary(events, now=NOW)) == [("fetch_url", "completed")]


def test_an_empty_call_id_counts_as_no_id() -> None:
    """A provider that sends no ids gives ``""``; calls of different tools still pair by name."""
    events = [
        _tool("web_search", ""),
        _tool("fetch_url", ""),
        _tool_end("fetch_url", "", result="failed"),
        _tool_end("web_search", ""),
    ]

    assert _statuses(build_turn_summary(events, now=NOW)) == [
        ("web_search", "completed"),
        ("fetch_url", "failed"),
    ]


def _failed_end(
    name: str, call_id: str, code: str | None, message: str | None
) -> dict[str, object]:
    end = _tool_end(name, call_id, result="failed")
    if code is not None:
        end["data"]["error"] = {"code": code, "message": message}  # type: ignore[index]
    return end


def test_a_failed_call_keeps_its_code_and_message_and_a_retry_that_worked_does_not() -> None:
    """FRE-1930: the stored row of a failed call holds the contract's code and message."""
    events = [
        _tool("web_search", "a"),
        _failed_end("web_search", "a", "search_unavailable", "No provider answered."),
        _tool("web_search", "b"),
        _tool_end("web_search", "b"),
        _tool("fetch_url", "c"),
        _failed_end("fetch_url", "c", None, None),
    ]

    summary = build_turn_summary(events, now=NOW)

    assert summary is not None
    assert [(t.name, t.status, t.error_code, t.error_message) for t in summary.tools] == [
        ("web_search", "failed", "search_unavailable", "No provider answered."),
        ("web_search", "completed", None, None),
        ("fetch_url", "failed", None, None),
    ]


def test_a_malformed_error_is_ignored_and_the_row_still_fails() -> None:
    """The record is cosmetic: an unreadable ``error`` never raises, the row stays failed."""
    end = _tool_end("web_search", "a", result="failed")
    end["data"]["error"] = ["not", "a", "mapping"]  # type: ignore[index]

    summary = build_turn_summary([_tool("web_search", "a"), end], now=NOW)

    assert summary is not None
    assert [(t.status, t.error_code) for t in summary.tools] == [("failed", None)]


def test_a_record_stored_before_the_error_fields_still_loads() -> None:
    """A stored ``turn_summary`` with no ``error_code`` keys reads back with ``None``."""
    record = TurnSummaryRecord.model_validate(
        {
            "phases": [],
            "tools": [{"name": "web_search", "status": "failed"}],
            "terminal_state": "completed",
        }
    )

    assert record.tools[0].error_code is None and record.tools[0].error_message is None
