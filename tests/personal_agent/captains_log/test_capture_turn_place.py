"""FRE-1884: the capture carries the place of the turn, taken at the time of the turn.

Consolidation runs later and outside the turn, and it reads the capture. The place must be in
the capture. The capture file keeps the coordinates. The Elasticsearch copy does not.
"""

from __future__ import annotations

import pathlib
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from personal_agent.captains_log.capture import TaskCapture, read_captures, write_capture
from personal_agent.geo.turn_place import TurnPlace, TurnPlaceRecord
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.executor import _write_task_capture
from personal_agent.orchestrator.types import ExecutionContext

_WHEN = datetime(2026, 12, 20, 15, 30, 0, tzinfo=UTC)
# New York City: a generic, well-known place.
_PLACE = TurnPlace(
    timezone="America/New_York",
    timezone_source="request",
    town="Springfield",
    country="Exampleland",
    latitude=40.7128,
    longitude=-74.006,
    location_latitude=40.7128,
    location_longitude=-74.006,
)


def _capture(**overrides: object) -> TaskCapture:
    fields: dict[str, Any] = {
        "trace_id": "trace-place-1",
        "session_id": "sess-place",
        "timestamp": _WHEN,
        "user_message": "what is the capital of France?",
        "outcome": "completed",
        "user_id": uuid4(),
    }
    fields.update(overrides)
    return TaskCapture(**fields)


def _written(capture: TaskCapture, tmp_path: pathlib.Path) -> tuple[TaskCapture, dict[str, Any]]:
    """Write the capture the way production does. Return the file copy and the ES document."""
    with (
        patch(
            "personal_agent.captains_log.capture._get_captures_dir",
            return_value=tmp_path / "captures",
        ),
        patch("personal_agent.captains_log.capture.schedule_es_index") as es,
    ):
        write_capture(capture)
        (back,) = read_captures(
            start_date=datetime(2026, 12, 20, tzinfo=UTC),
            end_date=datetime(2026, 12, 20, 23, 59, tzinfo=UTC),
            session_id="sess-place",
        )
    return back, es.call_args.args[1]


def test_a_capture_without_the_field_loads_as_no_place() -> None:
    """A capture written before the deploy has no place. It is not 'unknown'."""
    assert _capture().turn_place is None


def test_the_file_keeps_the_place_with_its_coordinates(tmp_path: pathlib.Path) -> None:
    capture = _capture(turn_place=_PLACE.record(_WHEN))

    back, _ = _written(capture, tmp_path)

    assert back.turn_place == capture.turn_place
    assert back.turn_place is not None
    assert (back.turn_place.latitude, back.turn_place.longitude) == (40.7128, -74.006)


def test_the_elasticsearch_copy_has_the_town_and_no_coordinates(tmp_path: pathlib.Path) -> None:
    _, doc = _written(_capture(turn_place=_PLACE.record(_WHEN)), tmp_path)

    place = doc["turn_place"]
    assert place["town"] == "Springfield"
    assert place["place_status"] == "known"
    assert place["local_time"] == "2026-12-20T10:30:00-05:00"
    assert "latitude" not in place
    assert "longitude" not in place
    assert "40.7128" not in str(doc)


def test_an_unknown_place_is_stored_as_unknown(tmp_path: pathlib.Path) -> None:
    unknown = TurnPlace(timezone="Asia/Tokyo", timezone_source="request").record(_WHEN)

    back, doc = _written(_capture(turn_place=unknown), tmp_path)

    assert back.turn_place == unknown
    assert doc["turn_place"]["place_status"] == "unknown"


def test_a_capture_without_a_place_writes_a_null_place_to_elasticsearch(
    tmp_path: pathlib.Path,
) -> None:
    _, doc = _written(_capture(), tmp_path)

    # null means no record (the capture predates the field), not "unknown".
    assert doc["turn_place"] is None


def test_the_executor_stamps_the_place_of_the_turn_on_the_capture() -> None:
    ctx = ExecutionContext(
        trace_id="trace-place-2",
        session_id="sess-place",
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        user_id=uuid4(),
        turn_place=_PLACE,
        turn_started_at=_WHEN,
    )
    written: list[TaskCapture] = []

    with patch("personal_agent.captains_log.capture.write_capture", side_effect=written.append):
        _write_task_capture(ctx, outcome="completed")

    (capture,) = written
    assert isinstance(capture.turn_place, TurnPlaceRecord)
    assert capture.turn_place.place_status == "known"
    assert capture.turn_place.town == "Springfield"
    assert capture.turn_place.local_time == "2026-12-20T10:30:00-05:00"


def test_a_turn_without_a_position_is_stamped_unknown_and_never_inherits_one() -> None:
    ctx = ExecutionContext(
        trace_id="trace-place-3",
        session_id="sess-place",
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        user_id=uuid4(),
    )
    written: list[TaskCapture] = []

    with patch("personal_agent.captains_log.capture.write_capture", side_effect=written.append):
        _write_task_capture(ctx, outcome="completed")

    (capture,) = written
    assert capture.turn_place is not None
    assert capture.turn_place.place_status == "unknown"
    assert capture.turn_place.latitude is None
    assert capture.turn_place.timezone is None


def test_an_error_in_the_place_record_never_loses_the_capture() -> None:
    """A place that cannot be recorded gives a capture with no place, not no capture."""

    class _BrokenPlace:
        def record(self, at: datetime) -> TurnPlaceRecord:
            raise RuntimeError("cannot record")

    ctx = ExecutionContext(
        trace_id="trace-place-4",
        session_id="sess-place",
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        user_id=uuid4(),
        turn_place=_BrokenPlace(),  # type: ignore[arg-type]
    )
    written: list[TaskCapture] = []

    with patch("personal_agent.captains_log.capture.write_capture", side_effect=written.append):
        _write_task_capture(ctx, outcome="completed")

    (capture,) = written
    assert capture.trace_id == "trace-place-4"
    assert capture.turn_place is None
