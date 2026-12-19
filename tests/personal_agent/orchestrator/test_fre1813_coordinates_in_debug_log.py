"""FRE-1813 item 5: ``llm_call_messages_debug`` never carries exact coordinates.

The ``get_location`` tool result opens with ``{"resolved": true, "location": {"city": ...,
"latitude": ...``. The first 100 characters of every message ride this event into the log
index. Redaction sits at the logging seam, so what the model sees does not change.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent.telemetry.redaction import round_coordinates
from personal_agent.tools.location import LocationResolution, _executor_output
from tests.personal_agent.orchestrator.test_fre1489_volatile_duplication import (
    _drive_loop,
    _make_ctx,
)

# Seeded values. They are not a real position. Exact values must never reach the log.
_LAT = 12.3456789
_LON = -45.6789012


def _real_tool_message_content() -> str:
    """Serialize a result the way the executor does: the real output dict through json.dumps."""
    resolution = LocationResolution(
        city=None,
        country=None,
        latitude=_LAT,
        longitude=_LON,
        timezone="Europe/Paris",
        source="client",
        precise=True,
    )
    return json.dumps(_executor_output(resolution, 0.0))


class TestRoundCoordinates:
    def test_json_keys_are_rounded_to_two_decimals(self) -> None:
        out = round_coordinates('{"latitude": 12.3456789, "longitude": -45.6789012}')
        assert out == '{"latitude": 12.35, "longitude": -45.68}'

    def test_python_repr_keys_are_rounded(self) -> None:
        out = round_coordinates("{'lat': 12.3456789, 'lon': -45.6789012, 'lng': 1.23456}")
        assert out == "{'lat': 12.35, 'lon': -45.68, 'lng': 1.23}"

    def test_a_bare_coordinate_pair_is_rounded(self) -> None:
        text = "I am at 12.3456789, -45.6789012 now"
        assert round_coordinates(text) == "I am at 12.35, -45.68 now"

    def test_other_numbers_and_text_stay(self) -> None:
        text = "price 3.14159, version 1.2.3, count 42, latency_ms 12.3456789"
        assert round_coordinates(text) == text

    def test_the_real_tool_result_loses_its_exact_values(self) -> None:
        out = round_coordinates(_real_tool_message_content())
        assert "12.3456789" not in out
        assert "45.6789012" not in out
        assert '"latitude": 12.35' in out


@pytest.mark.asyncio
async def test_the_debug_event_carries_no_exact_coordinates(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Seed a get_location result in the history and read what the event logs."""
    caplog.set_level("INFO", logger="personal_agent.orchestrator.executor")
    ctx = _make_ctx(hybrid=False, memory=None)
    content = _real_tool_message_content()
    ctx.messages = [
        *ctx.messages,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "loc1",
                    "type": "function",
                    "function": {"name": "get_location", "arguments": "{}"},
                }
            ],
        },
        {"tool_call_id": "loc1", "role": "tool", "name": "get_location", "content": content},
    ]

    wires: list[list[dict[str, Any]]] = await _drive_loop(ctx, 1, monkeypatch)

    # The seed is real: an unredacted 100-character preview would hold the latitude.
    assert "12.3456789" in content[:100]
    assert "llm_call_messages_debug" in caplog.text
    assert "12.3456789" not in caplog.text
    assert "45.6789012" not in caplog.text
    # The model still sees the exact value: only the log is redacted.
    assert any("12.3456789" in str(m.get("content")) for m in wires[0])


@pytest.mark.asyncio
async def test_a_turn_place_with_a_position_leaves_no_coordinates_in_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """FRE-1883 criterion 7: the turn's position reaches neither the prompt nor the INFO log.

    The volatile block names the town. The coordinates live on ``ctx.turn_place`` only.
    """
    from personal_agent.geo.turn_place import TurnPlace

    caplog.set_level("INFO")
    ctx = _make_ctx(hybrid=False, memory=None)
    ctx.turn_place = TurnPlace(
        timezone="America/New_York",
        timezone_source="request",
        town="Springfield",
        country="Exampleland",
        latitude=_LAT,
        longitude=_LON,
    )

    wires: list[list[dict[str, Any]]] = await _drive_loop(ctx, 1, monkeypatch)

    assert any("Place: Springfield, Exampleland." in str(m.get("content")) for m in wires[0])
    assert "12.3456789" not in caplog.text
    assert "45.6789012" not in caplog.text
    assert not any("12.3456789" in str(m.get("content")) for m in wires[0])
