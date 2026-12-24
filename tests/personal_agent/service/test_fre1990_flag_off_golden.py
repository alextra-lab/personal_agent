"""FRE-1990 — with the switch off, the requests of a conversation with tools stay as they were.

``tests/fixtures/fre1990_flag_off_wire.json`` holds the wire form of every model call of turn 3 of a
conversation whose turns 1 and 2 each called a tool. It was recorded from the code before FRE-1990.
With ``conversation_keep_tool_results`` off, the history of turn 3 must produce the same bytes.

To record it again (only when the request form changes on purpose)::

    FRE1990_WRITE_GOLDEN=1 flock /tmp/seshat-pytest.lock make test-file \
        FILE=tests/personal_agent/service/test_fre1990_flag_off_golden.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from tests.personal_agent.orchestrator.test_fre1489_volatile_duplication import _episode
from tests.personal_agent.orchestrator.test_fre1600_stored_history_channel import (
    _SESSION,
    _turn,
)

GOLDEN = Path(__file__).resolve().parents[2] / "fixtures" / "fre1990_flag_off_wire.json"
_CLOCK = re.compile(r"Current (date|time): [0-9:\-]+")
_OFFSET = re.compile(r"(Timezone: [^\n(]*)\(UTC[+-][0-9:]+\)")
_STORED_AT = "2026-12-01T10:00:00+00:00"


def _normalise(wire: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce a wire request to what FRE-1990 must keep: the history and the harness exchange.

    The system prompt depends on the registry and on settings, and the turn block holds the clock
    and the zone offset. Each changes with the environment or the season, and none is the subject
    here. The fixture was recorded with the whole request, system prompt included, and this
    narrowing was applied to the recording afterwards.
    """
    out: list[dict[str, Any]] = []
    for message in wire:
        if message.get("role") == "system":
            out.append({"role": "system", "content": "<system prompt>"})
            continue
        text = json.dumps(message, sort_keys=True)
        text = _CLOCK.sub(lambda m: f"Current {m.group(1)}: <clock>", text)
        text = _OFFSET.sub(r"\1(UTC<offset>)", text)
        out.append(json.loads(text))
    return out


def _row(role: str, content: str, trace_id: str) -> dict[str, Any]:
    return {
        "role": role,
        "content": content,
        "trace_id": trace_id,
        "timestamp": _STORED_AT,
        "metadata": {"source": "service.app"},
    }


async def record_turn_three() -> list[list[dict[str, Any]]]:
    """Run turns 1 to 3 on one session and return the wire form of the calls of turn 3."""
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator import Channel, Orchestrator
    from personal_agent.service.app import _apply_history_window

    orchestrator = Orchestrator()
    stored: list[dict[str, Any]] = []
    turns = [
        ("Check the switch firmware.", "fre1990-t1", True),
        ("And the fan?", "fre1990-t2", True),
        ("Thanks. What did you find first?", "fre1990-t3", False),
    ]
    wires: list[list[dict[str, Any]]] = []
    for message, trace_id, call_tool in turns:
        prior, _ = _apply_history_window(stored, 20)
        manager = orchestrator.session_manager
        if manager.get_session(_SESSION) is None:
            manager.create_session(Mode.NORMAL, Channel.CHAT, session_id=_SESSION)
        manager.update_session(_SESSION, messages=prior)
        reply, wires = await _turn(
            orchestrator,
            message,
            [_episode(f"conv-{trace_id}", f"the owner said {trace_id}")],
            trace_id,
            call_tool=call_tool,
        )
        stored.append(_row("user", message, trace_id))
        stored.append(_row("assistant", reply, trace_id))
    return wires


@pytest.mark.asyncio
async def test_the_requests_of_a_conversation_with_tools_equal_the_recorded_ones() -> None:
    """Turn 3 builds the same requests as the code before FRE-1990."""
    from personal_agent.config import settings

    assert settings.conversation_max_history_messages == 20
    wires = [_normalise(w) for w in await record_turn_three()]
    if os.environ.get("FRE1990_WRITE_GOLDEN") == "1":  # recording the code before the change
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(wires, indent=1, sort_keys=True) + "\n")
    recorded = json.loads(GOLDEN.read_text())
    assert wires == recorded
