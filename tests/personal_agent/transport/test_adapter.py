"""Tests for the AG-UI adapter (event → wire format conversion)."""

from __future__ import annotations

import json

from personal_agent.transport.agui.adapter import serialize_event, to_agui_event
from personal_agent.transport.events import (
    CancelledEvent,
    ClassifiedErrorEvent,
    ConstraintPauseEvent,
    InterruptEvent,
    Phase,
    PhaseEndEvent,
    PhaseStartEvent,
    StateUpdateEvent,
    TextDeltaEvent,
    ToolEndEvent,
    ToolStartEvent,
)


class TestToAguiEvent:
    def test_text_delta(self) -> None:
        event = TextDeltaEvent(text="hello", session_id="s1")
        result = to_agui_event(event)
        assert result["type"] == "TEXT_DELTA"
        assert result["data"] == {"text": "hello"}
        assert result["session_id"] == "s1"

    def test_tool_start(self) -> None:
        event = ToolStartEvent(tool_name="web_search", args={"q": "python"}, session_id="s2")
        result = to_agui_event(event)
        assert result["type"] == "TOOL_CALL_START"
        assert result["data"]["tool_name"] == "web_search"
        assert result["data"]["args"] == {"q": "python"}
        assert result["session_id"] == "s2"

    def test_tool_start_empty_args(self) -> None:
        event = ToolStartEvent(tool_name="ping", args={}, session_id="s")
        result = to_agui_event(event)
        assert result["data"]["args"] == {}

    def test_tool_end(self) -> None:
        event = ToolEndEvent(tool_name="web_search", result_summary="5 results", session_id="s3")
        result = to_agui_event(event)
        assert result["type"] == "TOOL_CALL_END"
        assert result["data"]["tool_name"] == "web_search"
        assert result["data"]["result"] == "5 results"
        assert result["session_id"] == "s3"

    def test_a_failed_tool_end_carries_the_code_and_message(self) -> None:
        """FRE-1930: the failure travels with the end; a success end has no ``error`` key."""
        failed = to_agui_event(
            ToolEndEvent(
                tool_name="web_search",
                result_summary="failed",
                session_id="s",
                error_code="search_unavailable",
                error_message="No provider answered.",
            )
        )
        ok = to_agui_event(ToolEndEvent(tool_name="web_search", result_summary="", session_id="s"))
        assert failed["data"]["error"] == {
            "code": "search_unavailable",
            "message": "No provider answered.",
        }
        assert "error" not in ok["data"]

    def test_tool_events_carry_the_call_id_when_given(self) -> None:
        start = to_agui_event(
            ToolStartEvent(tool_name="t", args={}, session_id="s", tool_call_id="c1")
        )
        end = to_agui_event(
            ToolEndEvent(tool_name="t", result_summary="", session_id="s", tool_call_id="c1")
        )
        assert start["data"]["tool_call_id"] == "c1"
        assert end["data"]["tool_call_id"] == "c1"

    def test_tool_events_without_a_call_id_omit_the_key(self) -> None:
        start = to_agui_event(ToolStartEvent(tool_name="t", args={}, session_id="s"))
        end = to_agui_event(ToolEndEvent(tool_name="t", result_summary="", session_id="s"))
        empty = to_agui_event(
            ToolStartEvent(tool_name="t", args={}, session_id="s", tool_call_id="")
        )
        assert "tool_call_id" not in empty["data"]
        assert "tool_call_id" not in start["data"]
        assert "tool_call_id" not in end["data"]

    def test_state_update(self) -> None:
        event = StateUpdateEvent(key="mode", value="HYBRID", session_id="s4")
        result = to_agui_event(event)
        assert result["type"] == "STATE_DELTA"
        assert result["data"] == {"key": "mode", "value": "HYBRID"}
        assert result["session_id"] == "s4"

    def test_state_update_numeric_value(self) -> None:
        event = StateUpdateEvent(key="budget", value=3, session_id="s")
        result = to_agui_event(event)
        assert result["data"]["value"] == 3

    def test_interrupt(self) -> None:
        event = InterruptEvent(context="Approve?", options=["approve", "reject"], session_id="s5")
        result = to_agui_event(event)
        assert result["type"] == "INTERRUPT"
        assert result["data"]["context"] == "Approve?"
        assert result["data"]["options"] == ["approve", "reject"]
        assert result["session_id"] == "s5"

    def test_interrupt_options_as_list(self) -> None:
        """Options from a tuple should be converted to list in wire format."""
        event = InterruptEvent(context="c", options=("yes", "no"), session_id="s")  # type: ignore[arg-type]
        result = to_agui_event(event)
        assert isinstance(result["data"]["options"], list)

    def test_args_mapping_converted_to_dict(self) -> None:
        """Mapping args must be serializable as plain dict."""
        from collections.abc import Mapping

        class FrozenMapping(Mapping):  # type: ignore[type-arg]
            def __init__(self, d: dict) -> None:
                self._d = d

            def __getitem__(self, k: str) -> object:
                return self._d[k]

            def __iter__(self):  # type: ignore[override]
                return iter(self._d)

            def __len__(self) -> int:
                return len(self._d)

        event = ToolStartEvent(tool_name="t", args=FrozenMapping({"x": 1}), session_id="s")
        result = to_agui_event(event)
        assert result["data"]["args"] == {"x": 1}
        assert isinstance(result["data"]["args"], dict)


class TestPhaseEvents:
    """ADR-0123 §2: PhaseStart/PhaseEnd → PHASE_START / PHASE_END wire format."""

    def test_phase_start_full(self) -> None:
        event = PhaseStartEvent(
            phase=Phase.SUB_AGENT,
            phase_id="c1",
            session_id="s",
            started_at="2026-07-25T10:00:00+00:00",
            detail="pricing history",
            parent_id="p0",
        )
        result = to_agui_event(event, seq=7)
        assert result["type"] == "PHASE_START"
        assert result["session_id"] == "s"
        assert result["seq"] == 7
        assert result["data"] == {
            "phase": "sub_agent",
            "phase_id": "c1",
            "started_at": "2026-07-25T10:00:00+00:00",
            "detail": "pricing history",
            "parent_id": "p0",
        }

    def test_phase_start_defaults(self) -> None:
        event = PhaseStartEvent(
            phase=Phase.PLANNING,
            phase_id="p1",
            session_id="s",
            started_at="2026-07-25T10:00:00+00:00",
        )
        result = to_agui_event(event)
        assert result["data"]["detail"] is None
        assert result["data"]["parent_id"] is None
        assert result["data"]["phase"] == "planning"

    def test_phase_end(self) -> None:
        event = PhaseEndEvent(
            phase=Phase.EXPANSION,
            phase_id="p0",
            session_id="s",
            parent_id=None,
            ended_at="2026-07-25T10:00:05+00:00",
        )
        result = to_agui_event(event, seq=9)
        assert result["type"] == "PHASE_END"
        assert result["session_id"] == "s"
        assert result["seq"] == 9
        assert result["data"] == {
            "phase": "expansion",
            "phase_id": "p0",
            "parent_id": None,
            "ok": True,
            "ended_at": "2026-07-25T10:00:05+00:00",
        }

    def test_phase_end_ok_false(self) -> None:
        """FRE-936 / AC-9(b): a failed phase's PHASE_END carries ok=False."""
        event = PhaseEndEvent(phase=Phase.PLANNING, phase_id="p1", session_id="s", ok=False)
        result = to_agui_event(event)
        assert result["data"]["ok"] is False

    def test_phase_events_json_serializable(self) -> None:
        """The persisted payload must be JSON-safe (enum → value)."""
        start = PhaseStartEvent(
            phase=Phase.ARTIFACT_BUILD,
            phase_id="a1",
            session_id="s",
            started_at="2026-07-25T10:00:00+00:00",
            detail="My Report",
        )
        parsed = json.loads(serialize_event(start, seq=1))
        assert parsed["type"] == "PHASE_START"
        assert parsed["data"]["phase"] == "artifact_build"
        end = PhaseEndEvent(phase=Phase.ARTIFACT_BUILD, phase_id="a1", session_id="s")
        assert json.loads(serialize_event(end))["type"] == "PHASE_END"


class TestSerializeEvent:
    def test_returns_valid_json(self) -> None:
        event = TextDeltaEvent(text="hi", session_id="s1")
        raw = serialize_event(event)
        parsed = json.loads(raw)
        assert parsed["type"] == "TEXT_DELTA"

    def test_tool_start_json(self) -> None:
        event = ToolStartEvent(tool_name="t", args={"a": 1}, session_id="s")
        raw = serialize_event(event)
        parsed = json.loads(raw)
        assert parsed["type"] == "TOOL_CALL_START"
        assert parsed["data"]["args"] == {"a": 1}

    def test_tool_end_json(self) -> None:
        event = ToolEndEvent(tool_name="t", result_summary="ok", session_id="s")
        raw = serialize_event(event)
        parsed = json.loads(raw)
        assert parsed["type"] == "TOOL_CALL_END"

    def test_state_update_json(self) -> None:
        event = StateUpdateEvent(key="k", value=42, session_id="s")
        raw = serialize_event(event)
        parsed = json.loads(raw)
        assert parsed["type"] == "STATE_DELTA"
        assert parsed["data"]["value"] == 42

    def test_interrupt_json(self) -> None:
        event = InterruptEvent(context="c", options=["a", "b"], session_id="s")
        raw = serialize_event(event)
        parsed = json.loads(raw)
        assert parsed["type"] == "INTERRUPT"
        assert parsed["data"]["options"] == ["a", "b"]

    def test_output_is_string(self) -> None:
        event = TextDeltaEvent(text="x", session_id="s")
        assert isinstance(serialize_event(event), str)

    def test_all_event_types_serialize(self) -> None:
        """Smoke test: all event types produce parseable JSON."""
        from personal_agent.transport.events import InternalEvent

        events: list[InternalEvent] = [
            TextDeltaEvent(text="t", session_id="s"),
            ToolStartEvent(tool_name="t", args={}, session_id="s"),
            ToolEndEvent(tool_name="t", result_summary="r", session_id="s"),
            StateUpdateEvent(key="k", value="v", session_id="s"),
            InterruptEvent(context="c", options=["a"], session_id="s"),
        ]
        for event in events:
            raw = serialize_event(event)
            parsed = json.loads(raw)
            assert "type" in parsed
            assert "session_id" in parsed


class TestClassifiedErrorEventAdapter:
    """RUN_ERROR wire envelope shape (FRE-398)."""

    def _event(self, *, partial: bool = False) -> ClassifiedErrorEvent:
        return ClassifiedErrorEvent(
            session_id="s1",
            trace_id="t1",
            category="model_server",
            reason="The local model server hit an error.",
            next_step="Retry, switch to Cloud, or shorten the request.",
            actions=["retry", "switch_to_cloud", "stop"],
            partial=partial,
        )

    def test_wire_type(self) -> None:
        env = to_agui_event(self._event())
        assert env["type"] == "RUN_ERROR"

    def test_session_id_at_top_level(self) -> None:
        env = to_agui_event(self._event())
        assert env["session_id"] == "s1"

    def test_trace_id_at_top_level(self) -> None:
        env = to_agui_event(self._event())
        assert env["trace_id"] == "t1"

    def test_data_contains_category(self) -> None:
        env = to_agui_event(self._event())
        assert env["data"]["category"] == "model_server"

    def test_data_contains_reason(self) -> None:
        env = to_agui_event(self._event())
        assert env["data"]["reason"]

    def test_data_contains_next_step(self) -> None:
        env = to_agui_event(self._event())
        assert env["data"]["next_step"]

    def test_data_actions_is_list(self) -> None:
        env = to_agui_event(self._event())
        assert env["data"]["actions"] == ["retry", "switch_to_cloud", "stop"]

    def test_data_partial_false(self) -> None:
        env = to_agui_event(self._event(partial=False))
        assert env["data"]["partial"] is False

    def test_data_partial_true(self) -> None:
        env = to_agui_event(self._event(partial=True))
        assert env["data"]["partial"] is True

    def test_serialize_round_trip(self) -> None:
        import json

        raw = serialize_event(self._event())
        parsed = json.loads(raw)
        assert parsed["type"] == "RUN_ERROR"
        assert parsed["data"]["category"] == "model_server"


class TestTurnTerminalEventsCarryTraceId:
    """FRE-427: a turn-terminal envelope must not drop an identity its internal
    event dataclass already carries — regression guard for the adapter silently
    dropping ``trace_id`` on CANCELLED / CONSTRAINT_PAUSE (both dataclasses
    declare the field; the wire conversion just never forwarded it).
    """

    def test_cancelled_carries_trace_id(self) -> None:
        event = CancelledEvent(session_id="s1", trace_id="t1", reason="user_cancel")
        env = to_agui_event(event)
        assert env["type"] == "CANCELLED"
        assert env["trace_id"] == "t1"

    def test_constraint_pause_carries_trace_id(self) -> None:
        event = ConstraintPauseEvent(
            request_id="r1",
            session_id="s1",
            trace_id="t1",
            constraint="tool_iteration_limit",
            context="Tool iteration limit reached.",
            options=["continue", "stop"],
            default_option="stop",
            expires_at="2026-09-05T12:00:00+00:00",
        )
        env = to_agui_event(event)
        assert env["type"] == "CONSTRAINT_PAUSE"
        assert env["trace_id"] == "t1"
