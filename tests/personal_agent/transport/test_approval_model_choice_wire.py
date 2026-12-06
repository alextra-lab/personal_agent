# ruff: noqa: D101, D102, D103
"""The wire format of the model choice on an approval card (ADR-0159 Amendment 1, Q2; FRE-1824).

Out: ``tool_approval_request`` carries ``model_choice`` only for a card that offers one.
Back: ``APPROVAL_DECISION`` may carry ``model``, and the waiter hands it on.
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

from personal_agent.transport.agui.adapter import serialize_event, to_agui_event
from personal_agent.transport.agui.ws_endpoint import (
    _active_connections,
    _ApprovalWaiter,
    _ConnectionState,
    _resolve_waiter,
    _session_approval_waiters,
    register_waiter,
)
from personal_agent.transport.events import (
    ApprovalModelChoice,
    ApprovalModelOption,
    ToolApprovalRequestEvent,
)

_CHOICE = ApprovalModelChoice(
    options=(
        ApprovalModelOption("glm-5.3-scaleway", "GLM-5.3", "2.12", "6.49"),
        ApprovalModelOption("claude_sonnet", "Sonnet 5", "2.00", "10.00"),
    ),
    default="glm-5.3-scaleway",
)


def _event(choice: ApprovalModelChoice | None) -> ToolApprovalRequestEvent:
    return ToolApprovalRequestEvent(
        request_id="req-1",
        trace_id="tr-1",
        session_id="s1",
        tool="start_dev_job",
        args={"task": "x", "mode": "build"},
        risk_level="high",
        reason="r",
        expires_at="2026-01-01T00:00:00Z",
        model_choice=choice,
    )


class TestTheRequestEnvelope:
    def test_a_card_with_a_choice_carries_the_models_and_the_default(self) -> None:
        envelope = to_agui_event(_event(_CHOICE), seq=3)

        assert envelope["model_choice"] == {
            "default": "glm-5.3-scaleway",
            "options": [
                {
                    "id": "glm-5.3-scaleway",
                    "label": "GLM-5.3",
                    "input_usd_per_mtok": "2.12",
                    "output_usd_per_mtok": "6.49",
                },
                {
                    "id": "claude_sonnet",
                    "label": "Sonnet 5",
                    "input_usd_per_mtok": "2.00",
                    "output_usd_per_mtok": "10.00",
                },
            ],
        }

    def test_a_card_with_no_choice_has_the_old_wire_format(self) -> None:
        assert "model_choice" not in to_agui_event(_event(None))

    def test_the_envelope_survives_json_for_the_replay(self) -> None:
        parsed = json.loads(serialize_event(_event(_CHOICE), seq=4))
        assert [o["id"] for o in parsed["model_choice"]["options"]] == [
            "glm-5.3-scaleway",
            "claude_sonnet",
        ]


def _conn(session_id: str) -> _ConnectionState:
    return _ConnectionState(
        websocket=None,  # type: ignore[arg-type]
        user=None,  # type: ignore[arg-type]
        session_id=session_id,
        outbound_queue=asyncio.Queue(maxsize=10),
    )


class TestTheDecisionCarriesTheModel:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"decision": "approve", "model": "claude_sonnet"}, "claude_sonnet"),
            ({"decision": "approve"}, None),
            ({"decision": "approve", "model": None}, None),
            # A value that is not text must not look like "no choice".
            ({"decision": "approve", "model": 5}, "5"),
            ({"decision": "approve", "model": ["claude_sonnet"]}, "['claude_sonnet']"),
        ],
    )
    async def test_the_waiter_hands_on_the_model(
        self, payload: dict[str, object], expected: str | None
    ) -> None:
        sid = f"model-{uuid4()}"
        conn = _conn(sid)
        _active_connections[sid] = conn

        async def answer() -> None:
            await asyncio.sleep(0.01)
            _resolve_waiter(conn, "req-m", payload)

        try:
            task = asyncio.create_task(answer())
            decision = await register_waiter(sid, "req-m", 5.0)
            await task
        finally:
            _active_connections.pop(sid, None)
            _session_approval_waiters.pop(sid, None)

        assert decision.decision == "approve"
        assert decision.model == expected

    def test_a_waiter_resolve_keeps_the_whole_message(self) -> None:
        sid = f"keep-{uuid4()}"
        waiter = _ApprovalWaiter(event=asyncio.Event(), payload={})
        _session_approval_waiters[sid] = {"r": waiter}
        try:
            _resolve_waiter(_conn(sid), "r", {"decision": "approve", "model": "gpt-6.1-sol"})
            assert waiter.payload["model"] == "gpt-6.1-sol"
        finally:
            _session_approval_waiters.pop(sid, None)
