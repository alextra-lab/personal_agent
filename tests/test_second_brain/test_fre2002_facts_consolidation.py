"""FRE-2002: the facts reach the store through the consolidation, and a busy day is reached whole.

The consolidation reads at most 50 captures of 7 days. Before this fix, the 50 that it read
were the same 50 on every run: once a Turn held them, a day with more than 50 turns kept its older
captures out of reach, and failed and probe captures used the limit too.
"""

# ruff: noqa: D103

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.captains_log.capture import TaskCapture
from personal_agent.exceptions import FactsWriteFailedError
from personal_agent.second_brain.consolidator import SecondBrainConsolidator

_TS = datetime.now(timezone.utc)


def _capture(**kwargs: Any) -> TaskCapture:
    base: dict[str, Any] = {
        "trace_id": str(uuid.uuid4()),
        "timestamp": _TS,
        "user_message": "The Kestrel pump needs a 12 millimetre hose.",
        "assistant_response": "Noted.",
        "session_id": str(uuid.uuid4()),
        "tools_used": [],
        "duration_ms": 100,
        "outcome": "completed",
        "user_id": uuid.uuid4(),
        "eval_mode": False,
    }
    base.update(kwargs)
    return TaskCapture(**base)


def _extraction(capture: TaskCapture, **extra: Any) -> dict[str, Any]:
    prov = {
        "trace_id": capture.trace_id,
        "session_id": capture.session_id,
        "source_type": "conversation",
        "observed_at": capture.timestamp.isoformat(),
        "extracted_at": capture.timestamp.isoformat(),
    }
    return {
        "entities": [
            {"name": "kestrel pump", "type": "TechnicalArtifact", "output_kind": "knowledge"},
            {"name": "Scratch note", "type": "Event", "output_kind": "ephemeral"},
        ],
        "relationships": [],
        "entity_names": ["kestrel pump"],
        "summary": "A pump.",
        "stances": [],
        "claims": [],
        "facts": [
            {
                "content": "The Kestrel pump needs a 12 millimetre hose.",
                "about": ["kestrel pump", "Scratch note", "Harbour shop"],
                "stated_by": "assistant",
                "asserted_by": "agent",
                "provenance": dict(prov),
            }
        ],
        **extra,
    }


@pytest.fixture
def memory_service() -> MagicMock:
    svc = MagicMock()
    svc.connected = True
    svc.create_conversation = AsyncMock(return_value=True)
    svc.create_entity = AsyncMock(return_value="Kestrel Pump")  # dedup renamed it
    svc.create_relationship = AsyncMock(return_value="rel-1")
    svc.fetch_turn_discusses_relationship_element_ids = AsyncMock(return_value=[])
    svc.assert_stance = AsyncMock(return_value=True)
    svc.assert_claim = AsyncMock(return_value="c1")
    svc.write_facts = AsyncMock(return_value=1)
    return svc


async def _process(
    svc: MagicMock, capture: TaskCapture, extraction: dict[str, Any]
) -> dict[str, Any]:
    consolidator = SecondBrainConsolidator(memory_service=svc)
    with (
        patch(
            "personal_agent.second_brain.consolidator.extract_entities_and_relationships",
            new_callable=AsyncMock,
            return_value=extraction,
        ),
        patch(
            "personal_agent.second_brain.consolidator.previous_attempt_count",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch(
            "personal_agent.second_brain.consolidator.record_consolidation_attempt",
            new_callable=AsyncMock,
        ),
    ):
        return await consolidator._process_capture(capture, extractor_model="entity_extraction")


@pytest.mark.asyncio
async def test_the_facts_of_a_turn_are_stored_with_the_canonical_names(
    memory_service: MagicMock,
) -> None:
    capture = _capture()
    result = await _process(memory_service, capture, _extraction(capture))
    memory_service.write_facts.assert_awaited_once()
    args, kwargs = memory_service.write_facts.await_args
    (fact,) = args[0]
    # The extractor's name is followed to the name that dedup resolved. An entity that went to
    # the findings store has no node to point to, and a name that no entity of the turn wrote is
    # passed as it is: the store points to it only when an entity of that name exists.
    assert fact["anchors"] == ["Kestrel Pump", "Harbour shop"]
    assert fact["about"] == ["kestrel pump", "Scratch note", "Harbour shop"]
    assert fact["stated_by"] == "assistant"
    assert kwargs["turn_id"] == capture.trace_id
    assert kwargs["session_id"] == capture.session_id
    assert kwargs["user_id"] == capture.user_id
    # FRE-674: the capture is private by default, so the turn is marked for its user.
    assert kwargs["visibility"] == f"private:{capture.user_id}"
    assert kwargs["extractor_model"] == "entity_extraction"
    assert result["facts_created"] == 1


@pytest.mark.asyncio
async def test_no_facts_no_write(memory_service: MagicMock) -> None:
    capture = _capture()
    result = await _process(memory_service, capture, _extraction(capture, facts=[]))
    memory_service.write_facts.assert_not_awaited()
    assert result["facts_created"] == 0


@pytest.mark.asyncio
async def test_the_facts_are_written_before_the_turn_because_the_turn_is_the_done_sign(
    memory_service: MagicMock,
) -> None:
    order: list[str] = []
    memory_service.write_facts = AsyncMock(side_effect=lambda *a, **k: order.append("facts") or 1)
    memory_service.create_conversation = AsyncMock(
        side_effect=lambda *a, **k: order.append("turn") or True
    )
    capture = _capture()
    await _process(memory_service, capture, _extraction(capture))
    assert order == ["facts", "turn"]


@pytest.mark.asyncio
async def test_a_failed_turn_write_still_leaves_the_facts_and_the_retry_adds_no_second_set(
    memory_service: MagicMock,
) -> None:
    memory_service.create_conversation = AsyncMock(return_value=False)
    capture = _capture()
    result = await _process(memory_service, capture, _extraction(capture))
    memory_service.write_facts.assert_awaited_once()
    assert result["turns_created"] == 0


@pytest.mark.asyncio
async def test_a_failed_facts_write_stops_the_turn_so_the_next_run_tries_again(
    memory_service: MagicMock,
) -> None:
    memory_service.write_facts = AsyncMock(side_effect=FactsWriteFailedError("down"))
    capture = _capture()
    result = await _process(memory_service, capture, _extraction(capture))
    memory_service.create_conversation.assert_not_awaited()
    assert result["turns_created"] == 0
    assert result["facts_created"] == 0


class _Graph:
    """A graph with the two writes of the consolidation and the rule of the real facts write."""

    def __init__(self) -> None:
        self.turns: set[str] = set()
        self.facts: dict[str, list[str]] = {}
        self.crash_in_turn_write = False

    async def write_facts(self, facts: Any, *, turn_id: str, **_: Any) -> int:
        if turn_id in self.facts:  # the real write stores nothing when the turn has facts
            return 0
        self.facts[turn_id] = [f["content"] for f in facts]
        return len(facts)

    async def create_conversation(self, turn: Any, **_: Any) -> bool:
        if self.crash_in_turn_write:
            raise RuntimeError("the process died between the two writes")
        self.turns.add(turn.turn_id)
        return True


@pytest.mark.asyncio
async def test_a_crash_between_the_facts_and_the_turn_loses_nothing(
    memory_service: MagicMock,
) -> None:
    graph = _Graph()
    memory_service.write_facts = AsyncMock(side_effect=graph.write_facts)
    memory_service.create_conversation = AsyncMock(side_effect=graph.create_conversation)
    capture = _capture()

    graph.crash_in_turn_write = True
    with pytest.raises(RuntimeError, match="died"):
        await _process(memory_service, capture, _extraction(capture))
    # The turn is not consolidated, so the next run reaches the capture again. The facts are there.
    assert capture.trace_id not in graph.turns
    assert graph.facts[capture.trace_id] == ["The Kestrel pump needs a 12 millimetre hose."]

    graph.crash_in_turn_write = False
    await _process(memory_service, capture, _extraction(capture))
    assert capture.trace_id in graph.turns
    assert list(graph.facts) == [capture.trace_id]
    assert len(graph.facts[capture.trace_id]) == 1


# -- the window ------------------------------------------------------------------------------------


def _write_files(root: Path, captures: list[TaskCapture]) -> None:
    day = root / _TS.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    for i, capture in enumerate(captures):
        path = day / f"{capture.trace_id}.json"
        path.write_text(capture.model_dump_json())
        os.utime(path, (1_000_000 + i, 1_000_000 + i))  # a later index is a newer file


class _Store:
    """A memory service that knows which turns exist, and a consolidator that records its work."""

    def __init__(self) -> None:
        self.turns: set[str] = set()
        self.service = MagicMock()
        self.service.connected = True
        self.service.turn_exists = AsyncMock(side_effect=lambda tid, **_: tid in self.turns)
        self.service.existing_turn_ids = AsyncMock(
            side_effect=lambda ids, **_: {i for i in ids if i in self.turns}
        )
        self.service.get_promotion_candidates = AsyncMock(return_value=[])
        self.consolidator = SecondBrainConsolidator(memory_service=self.service)
        self.consolidator._consolidate_sessions = AsyncMock(return_value=0)  # type: ignore[method-assign]
        self.processed: list[str] = []

        async def process(capture: TaskCapture, **_: Any) -> dict[str, Any]:
            self.turns.add(capture.trace_id)
            self.processed.append(capture.trace_id)
            return {"turns_created": 1}

        self.consolidator._process_capture = process  # type: ignore[method-assign]

    async def run(self, root: Path) -> list[str]:
        self.processed = []
        with (
            patch("personal_agent.captains_log.capture._get_captures_dir", return_value=root),
            patch("personal_agent.second_brain.consolidator.get_event_bus") as bus,
        ):
            bus.return_value.publish = AsyncMock()
            await self.consolidator.consolidate_recent_captures(days=7, limit=50)
        return list(self.processed)


@pytest.mark.asyncio
async def test_every_capture_that_is_not_consolidated_yet_is_reached_in_a_later_run(
    tmp_path: Path,
) -> None:
    good = [_capture() for _ in range(120)]
    failed = [_capture(outcome="failed") for _ in range(4)]
    probe = [_capture(probe_turn=True) for _ in range(3)]
    # The failed and probe captures are the NEWEST files: they would use the limit of every read.
    _write_files(tmp_path, good + failed + probe)
    store = _Store()
    wanted = {c.trace_id for c in good}

    first = await store.run(tmp_path)
    second = await store.run(tmp_path)
    third = await store.run(tmp_path)
    fourth = await store.run(tmp_path)

    assert (len(first), len(second), len(third), len(fourth)) == (50, 50, 20, 0)  # no run above 50
    assert set(first + second + third) == wanted  # all reached, none twice
    assert len(first + second + third) == 120
    assert first[0] == good[-1].trace_id  # the newest capture of the day goes first


@pytest.mark.asyncio
async def test_a_window_with_less_than_the_limit_still_reads_as_before(tmp_path: Path) -> None:
    captures = [_capture() for _ in range(7)]
    _write_files(tmp_path, captures)
    store = _Store()
    assert len(await store.run(tmp_path)) == 7
    store.service.existing_turn_ids.assert_not_awaited()  # the cheap read is enough
