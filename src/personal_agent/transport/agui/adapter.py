"""Converts internal events to AG-UI wire format.

The AG-UI adapter maps backend-agnostic :mod:`personal_agent.transport.events`
types to the AG-UI protocol JSON envelope.  Each event type maps one-to-one
to an AG-UI event kind:

* ``TEXT_DELTA``     — streaming text chunk
* ``TEXT_SNAPSHOT``  — the full current answer text; the client replaces its answer (FRE-675)
* ``TEXT_NOTE``      — a text before a tool call that stays in the conversation (FRE-1953)
* ``THINKING_DELTA`` — live-only chunk of the model's reasoning (FRE-675); never persisted
* ``TOOL_CALL_START`` — tool invocation begun
* ``TOOL_CALL_END``  — tool invocation complete
* ``STATE_DELTA``    — agent state change
* ``INTERRUPT``      — HITL approval request

See: docs/architecture_decisions/ADR-0075-websocket-transport.md
"""

from __future__ import annotations

import json
from typing import Any

from personal_agent.transport.events import (
    CancelledEvent,
    ClassifiedErrorEvent,
    ConstraintPauseEvent,
    ConstraintResolvedEvent,
    InternalEvent,
    InterruptEvent,
    PhaseEndEvent,
    PhaseStartEvent,
    StateUpdateEvent,
    TextDeltaEvent,
    TextNoteEvent,
    TextSnapshotEvent,
    ThinkingDeltaEvent,
    ToolApprovalRequestEvent,
    ToolApprovalResolvedEvent,
    ToolEndEvent,
    ToolStartEvent,
)


def to_agui_event(event: InternalEvent, *, seq: int | None = None) -> dict[str, Any]:
    """Convert an internal event to AG-UI wire format.

    Args:
        event: Internal event to convert.
        seq: Postgres-assigned sequence number for reconnect replay.
            ``None`` for control messages (PONG, REPLAY_GAP).

    Returns:
        Dict ready for JSON serialization as a WebSocket message.

    Examples:
        >>> from personal_agent.transport.events import TextDeltaEvent
        >>> to_agui_event(TextDeltaEvent(text="hello", session_id="s1"), seq=1)
        {'type': 'TEXT_DELTA', 'data': {'text': 'hello'}, 'session_id': 's1', 'seq': 1}
    """
    envelope: dict[str, Any]
    match event:
        case TextDeltaEvent(text=text, session_id=sid):
            envelope = {"type": "TEXT_DELTA", "data": {"text": text}, "session_id": sid}
        case TextSnapshotEvent(text=text, session_id=sid):
            envelope = {"type": "TEXT_SNAPSHOT", "data": {"text": text}, "session_id": sid}
        case TextNoteEvent(text=text, tools_before=tools_before, session_id=sid):
            envelope = {
                "type": "TEXT_NOTE",
                "data": {"text": text, "tools_before": tools_before},
                "session_id": sid,
            }
        case ThinkingDeltaEvent(text=text, session_id=sid):
            envelope = {"type": "THINKING_DELTA", "data": {"text": text}, "session_id": sid}
        case ToolStartEvent(tool_name=name, args=args, session_id=sid, tool_call_id=call_id):
            envelope = {
                "type": "TOOL_CALL_START",
                "data": {"tool_name": name, "args": dict(args)},
                "session_id": sid,
            }
            if call_id:
                envelope["data"]["tool_call_id"] = call_id
        case ToolEndEvent(
            tool_name=name,
            result_summary=summary,
            session_id=sid,
            tool_call_id=call_id,
            error_code=error_code,
            error_message=error_message,
        ):
            envelope = {
                "type": "TOOL_CALL_END",
                "data": {"tool_name": name, "result": summary},
                "session_id": sid,
            }
            if call_id:
                envelope["data"]["tool_call_id"] = call_id
            if error_code:
                # FRE-1930: the failure the user sees. Code and message only, never arguments.
                envelope["data"]["error"] = {"code": error_code, "message": error_message or ""}
        case PhaseStartEvent(
            phase=phase,
            phase_id=phase_id,
            session_id=sid,
            started_at=started_at,
            detail=detail,
            parent_id=parent_id,
        ):
            envelope = {
                "type": "PHASE_START",
                "session_id": sid,
                "data": {
                    "phase": phase.value,
                    "phase_id": phase_id,
                    "started_at": started_at,
                    "detail": detail,
                    "parent_id": parent_id,
                },
            }
        case PhaseEndEvent(
            phase=phase,
            phase_id=phase_id,
            session_id=sid,
            parent_id=parent_id,
            ok=ok,
            ended_at=ended_at,
        ):
            envelope = {
                "type": "PHASE_END",
                "session_id": sid,
                "data": {
                    "phase": phase.value,
                    "phase_id": phase_id,
                    "parent_id": parent_id,
                    "ok": ok,
                    "ended_at": ended_at,
                },
            }
        case StateUpdateEvent(key=key, value=value, session_id=sid):
            envelope = {
                "type": "STATE_DELTA",
                "data": {"key": key, "value": value},
                "session_id": sid,
            }
        case InterruptEvent(context=ctx, options=opts, session_id=sid):
            envelope = {
                "type": "INTERRUPT",
                "data": {"context": ctx, "options": list(opts)},
                "session_id": sid,
            }
        case ToolApprovalRequestEvent(
            request_id=request_id,
            trace_id=trace_id,
            session_id=_sid,
            tool=tool,
            args=args,
            risk_level=risk_level,
            reason=reason,
            expires_at=expires_at,
            worker=worker,
            session_option=session_option,
            model_choice=model_choice,
        ):
            envelope = {
                "type": "tool_approval_request",
                "request_id": request_id,
                "trace_id": trace_id,
                "tool": tool,
                "args": dict(args),
                "risk_level": risk_level,
                "reason": reason,
                "expires_at": expires_at,
                "worker": worker,
                "session_option": session_option,
            }
            if model_choice is not None:
                # Only a card that offers a choice carries the field, so every other card has
                # the same wire format as before (ADR-0159 Amendment 1, Q2).
                envelope["model_choice"] = {
                    "default": model_choice.default,
                    "options": [
                        {
                            "id": option.id,
                            "label": option.label,
                            "input_usd_per_mtok": option.input_usd_per_mtok,
                            "output_usd_per_mtok": option.output_usd_per_mtok,
                        }
                        for option in model_choice.options
                    ],
                }
        case ToolApprovalResolvedEvent(
            request_id=request_id,
            session_id=sid,
            decision=decision,
            answered_from=answered_from,
        ):
            envelope = {
                "type": "tool_approval_resolved",
                "request_id": request_id,
                "decision": decision,
                "answered_from": answered_from,
                "session_id": sid,
            }
        case ConstraintPauseEvent(
            request_id=request_id,
            session_id=sid,
            trace_id=trace_id,
            constraint=constraint,
            context=ctx,
            options=opts,
            default_option=default_option,
            expires_at=expires_at,
        ):
            envelope = {
                "type": "CONSTRAINT_PAUSE",
                "request_id": request_id,
                "session_id": sid,
                "trace_id": trace_id,
                "data": {
                    "constraint": constraint,
                    "context": ctx,
                    "options": list(opts),
                    "default_option": default_option,
                    "expires_at": expires_at,
                },
            }
        case ConstraintResolvedEvent(
            request_id=request_id,
            session_id=sid,
            constraint=constraint,
            action_id=action_id,
            resolution=resolution,
        ):
            envelope = {
                "type": "CONSTRAINT_RESOLVED",
                "request_id": request_id,
                "session_id": sid,
                "data": {
                    "constraint": constraint,
                    "action_id": action_id,
                    "resolution": resolution,
                },
            }
        case CancelledEvent(session_id=sid, trace_id=trace_id, reason=reason):
            envelope = {
                "type": "CANCELLED",
                "session_id": sid,
                "trace_id": trace_id,
                "data": {"reason": reason},
            }
        case ClassifiedErrorEvent(
            session_id=sid,
            trace_id=trace_id,
            category=category,
            reason=reason,
            next_step=next_step,
            actions=actions,
            partial=partial,
        ):
            envelope = {
                "type": "RUN_ERROR",
                "session_id": sid,
                "trace_id": trace_id,
                "data": {
                    "category": category,
                    "reason": reason,
                    "next_step": next_step,
                    "actions": list(actions),
                    "partial": partial,
                },
            }
        case _:
            raise ValueError(f"Unhandled event type: {type(event).__name__}")

    envelope["seq"] = seq
    return envelope


def serialize_event(event: InternalEvent, *, seq: int | None = None) -> str:
    """Serialize an internal event to JSON string.

    Args:
        event: Internal event to serialize.
        seq: Postgres-assigned sequence number.

    Returns:
        JSON-encoded string of the AG-UI envelope.

    Examples:
        >>> from personal_agent.transport.events import TextDeltaEvent
        >>> import json
        >>> raw = serialize_event(TextDeltaEvent(text="hi", session_id="s1"), seq=5)
        >>> json.loads(raw)["seq"]
        5
    """
    return json.dumps(to_agui_event(event, seq=seq))
