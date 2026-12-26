"""FRE-674: the consolidator marks what it writes with the value of the conversation.

The mark comes from ``capture.session_visibility`` and the user of the capture:
``private`` -> ``private:<user>``; ``group`` -> ``group``; an unknown user -> the mark that nobody
can read. A capture file from before FRE-674 has no value and reads as private. A group capture
must not mark anything ``public``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.captains_log.capture import TaskCapture
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from personal_agent.second_brain.entity_extraction import default_extraction_summary

_MOD = "personal_agent.second_brain.consolidator"
_USER = uuid.UUID("00000000-0000-4000-8000-000000000674")  # fixed: it is part of the test ids (pytest-xdist)
_NIL = uuid.UUID(int=0)  # what an old capture file with no user gets


def _capture(**kwargs: Any) -> TaskCapture:
    base: dict[str, Any] = {
        "trace_id": str(uuid.uuid4()),
        "timestamp": datetime(2026, 12, 20, 15, 30, tzinfo=UTC),
        "user_message": "What is the meaning of life?",
        "assistant_response": "42, of course.",
        "session_id": str(uuid.uuid4()),
        "outcome": "completed",
        "user_id": _USER,
    }
    base.update(kwargs)
    return TaskCapture(**base)


def _memory() -> MagicMock:
    svc = MagicMock()
    svc.create_conversation = AsyncMock(return_value=True)
    svc.create_entity = AsyncMock(side_effect=lambda entity, **kw: entity.name)
    svc.create_relationship = AsyncMock(return_value="rel-elem-1")
    svc.fetch_turn_discusses_relationship_element_ids = AsyncMock(return_value=[])
    svc.get_person_location = AsyncMock()
    svc.assert_stance = AsyncMock(return_value=True)
    return svc


_EXTRACTION: dict[str, Any] = {
    "entities": [
        {"name": "Life", "type": "Concept", "description": "abstract"},
        {"name": "Paris", "type": "Place", "description": "a city"},
    ],
    "relationships": [{"source": "Life", "target": "Paris", "type": "RELATED_TO"}],
    "entity_names": ["Life", "Paris"],
    "summary": "Discussion about life",
}


async def _process(capture: TaskCapture, memory: MagicMock, extraction: dict[str, Any], prior: int):
    consolidator = SecondBrainConsolidator(memory_service=memory)
    with (
        patch(f"{_MOD}.extract_entities_and_relationships", AsyncMock(return_value=extraction)),
        patch(f"{_MOD}.previous_attempt_count", AsyncMock(return_value=prior)),
        patch(f"{_MOD}.record_consolidation_attempt", AsyncMock(return_value=None)),
    ):
        return await consolidator._process_capture(capture)


def _marks(memory: MagicMock) -> set[str | None]:
    calls = [
        *memory.create_conversation.await_args_list,
        *memory.create_entity.await_args_list,
        *memory.create_relationship.await_args_list,
    ]
    assert calls, "nothing was written"
    return {c.kwargs.get("visibility") for c in calls}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"session_visibility": "private"}, f"private:{_USER}"),
        ({"session_visibility": "group"}, "group"),
        ({}, f"private:{_USER}"),  # a capture with no value reads as private
        ({"session_visibility": "group", "user_id": _NIL}, "private:none"),
        ({"session_visibility": "private", "user_id": _NIL}, "private:none"),
    ],
)
async def test_every_write_of_the_normal_path_carries_the_mark_of_the_conversation(
    kwargs: dict[str, Any], expected: str
) -> None:
    memory = _memory()
    await _process(_capture(**kwargs), memory, _EXTRACTION, prior=0)
    assert _marks(memory) == {expected}
    assert memory.create_entity.await_count == 2  # the Place entity is marked too, never public


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "expected"), [("private", f"private:{_USER}"), ("group", "group")]
)
async def test_the_stub_path_carries_the_mark_too(value: str, expected: str) -> None:
    memory = _memory()
    capture = _capture(session_visibility=value)
    fallback = {
        "entities": [],
        "relationships": [],
        "entity_names": [],
        "summary": default_extraction_summary(capture.user_message),
    }
    await _process(capture, memory, fallback, prior=4)
    assert _marks(memory) == {expected}


def test_a_capture_file_from_before_the_change_reads_as_private() -> None:
    capture = _capture()
    legacy = capture.model_dump_json(exclude={"session_visibility"})
    assert "session_visibility" not in legacy
    assert TaskCapture.model_validate_json(legacy).session_visibility == "private"
    assert _capture(session_visibility="group").session_visibility == "group"
    with pytest.raises(ValueError):
        _capture(session_visibility="public")
