"""FRE-1886 criterion 1: a probe turn leaves no trace in memory, captures or the Captain's Log.

The test runs on the isolated test stack (``make test-infra-up``, Neo4j on :7688, FRE-375). A
real turn runs through ``Orchestrator.handle_user_request`` with a stubbed model. Then a real
consolidation pass reads the capture files and writes to the real test graph. The model is the
only stub, besides entity extraction and the Postgres attempt ledger.

The seeded negative runs the same turn for a normal user. It must show the writes: the capture
file, the Captain's Log entry and the graph nodes. Without it, "nothing changed" could also mean
that the instrument cannot see a write.
"""

from __future__ import annotations

import pathlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from personal_agent.captains_log.background import wait_for_background_tasks
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.memory.service import MemoryService
from personal_agent.orchestrator import Channel, Orchestrator
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

# FRE-1979: these tests need the test stack (Postgres :5433, Neo4j :7688, Elasticsearch :9201).
# An integration run starts it. A unit run does not, so they are not unit tests.
pytestmark = pytest.mark.integration

_MOD = "personal_agent.second_brain.consolidator"


@dataclass(frozen=True)
class Footprint:
    """What a turn and the consolidation pass left behind."""

    captures: int
    captains_log_files: int
    graph_nodes: int


@pytest_asyncio.fixture
async def graph() -> AsyncIterator[MemoryService]:
    """Connected MemoryService on the test substrate; skips when Neo4j is not up."""
    service = MemoryService()  # fre-375-allow: test stack only, skips when Neo4j is unavailable
    if not await service.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    yield service
    await service.disconnect()


async def _node_count(graph: MemoryService) -> int:
    assert graph.driver is not None
    async with graph.driver.session() as db:
        record = await (await db.run("MATCH (n) RETURN count(n) AS n")).single()
    return int(record["n"])


def _llm_response(content: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 50, "prompt_tokens": 30, "completion_tokens": 20},
        "raw": {},
    }


async def _run_turn_then_consolidate(
    graph: MemoryService,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    probe_turn: bool,
) -> Footprint:
    """Run one stubbed turn, then a consolidation pass, and measure what they wrote."""
    captures_dir = tmp_path / "captures"
    captains_log_dir = tmp_path / "captains_log"
    captures_dir.mkdir()
    captains_log_dir.mkdir()
    # Reflection is forced on and un-throttled, so that a normal turn must reflect.
    monkeypatch.setattr(settings, "captains_log_reflection_enabled", True)
    monkeypatch.setattr(settings, "captains_log_reflection_cadence_enabled", False)

    before = await _node_count(graph)
    session_id = str(uuid.uuid4())
    with (
        patch("personal_agent.llm_client.factory.get_llm_client") as get_client,
        patch("personal_agent.captains_log.capture._get_captures_dir", return_value=captures_dir),
        patch(
            "personal_agent.captains_log.manager._get_captains_log_dir",
            return_value=captains_log_dir,
        ),
    ):
        client = AsyncMock()
        configure_mock_llm_client_model_configs(client)
        client.respond.return_value = _llm_response("Paris is the capital of France.")
        get_client.return_value = client
        await Orchestrator().handle_user_request(
            session_id=session_id,
            user_message="What is the capital of France?",
            mode=Mode.NORMAL,
            channel=Channel.CHAT,
            user_id=uuid.uuid4(),
            user_email="turn@example.invalid",
            authenticated=True,
            probe_turn=probe_turn,
        )
        await wait_for_background_tasks()

        consolidator = SecondBrainConsolidator(memory_service=graph)
        with (
            patch(
                f"{_MOD}.extract_entities_and_relationships",
                AsyncMock(
                    side_effect=lambda *a, **k: {
                        "entities": [],
                        "relationships": [],
                        "entity_names": [],
                        "summary": "a question about France",
                    }
                ),
            ),
            patch(f"{_MOD}.previous_attempt_count", AsyncMock(return_value=0)),
            patch(f"{_MOD}.record_consolidation_attempt", AsyncMock(return_value=None)),
            patch(
                f"{_MOD}.run_promotion_pipeline",
                AsyncMock(return_value=MagicMock(promoted_count=0)),
            ),
        ):
            await consolidator.consolidate_recent_captures()
        await wait_for_background_tasks()

    footprint = Footprint(
        captures=len(list(captures_dir.rglob("*.json"))),
        captains_log_files=len([p for p in captains_log_dir.rglob("*") if p.is_file()]),
        graph_nodes=await _node_count(graph) - before,
    )
    # Remove what the normal turn wrote, so the test stack returns to its start.
    assert graph.driver is not None
    async with graph.driver.session() as db:
        await db.run("MATCH (s:Session {session_id: $sid}) DETACH DELETE s", sid=session_id)
        await db.run("MATCH (t:Turn) WHERE t.session_id = $sid DETACH DELETE t", sid=session_id)
    return footprint


@pytest.mark.asyncio
async def test_a_normal_turn_leaves_a_capture_a_log_entry_and_graph_nodes(
    graph: MemoryService, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeded negative: the instrument sees a write when the user is not a probe."""
    footprint = await _run_turn_then_consolidate(graph, tmp_path, monkeypatch, probe_turn=False)

    assert footprint.captures >= 1
    assert footprint.captains_log_files >= 1
    assert footprint.graph_nodes >= 1


@pytest.mark.asyncio
async def test_a_probe_turn_leaves_no_capture_no_log_entry_and_no_graph_node(
    graph: MemoryService, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: after a probe turn and a consolidation pass, nothing has changed."""
    footprint = await _run_turn_then_consolidate(graph, tmp_path, monkeypatch, probe_turn=True)

    assert footprint == Footprint(captures=0, captains_log_files=0, graph_nodes=0)
