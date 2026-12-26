"""FRE-1886: a probe turn reads no memory, so the owner's facts never reach its answer.

The visibility filter shows ``group`` nodes to any authenticated user, so a probe turn that
recalled memory would put the owner's facts into its prompt, and from there into its answer and
its stored session. Three layers close this, and each has a test:

- Stage 6 context assembly runs no recall query for a probe turn;
- every memory read that a turn can reach returns empty in a probe context, before any query;
- no memory tool is on the probe tool list.

The end-to-end test seeds a ``group`` node in the test graph (``make test-infra-up``, Neo4j on
:7688). The same call for a normal turn must include it: that is the seeded negative.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.memory.models import MemoryQuery
from personal_agent.memory.protocol_adapter import MemoryServiceAdapter
from personal_agent.memory.service import MemoryService
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.request_gateway.context import assemble_context
from personal_agent.request_gateway.types import Complexity, IntentResult, TaskType


@pytest.fixture
def in_probe_context() -> Iterator[None]:
    """Run the test inside a probe turn."""
    token = bind_probe_turn(True)
    try:
        yield
    finally:
        reset_probe_turn(token)


def _intent(task_type: TaskType) -> IntentResult:
    return IntentResult(
        task_type=task_type, complexity=Complexity.SIMPLE, confidence=1.0, signals=[]
    )


# -- the tool list ----------------------------------------------------------------------------


def test_no_memory_tool_is_on_the_probe_list() -> None:
    """The shipped list holds no tool that reads memory."""
    probe_tools = set(load_governance_config().probe_tools)
    assert not probe_tools & {"search_memory", "recall_personal_history"}
    assert "web_search" in probe_tools


# -- Stage 6 ----------------------------------------------------------------------------------


def _adapter() -> MagicMock:
    adapter = MagicMock()
    adapter.is_connected = AsyncMock(return_value=True)
    adapter.recall_broad = AsyncMock()
    adapter.recall = AsyncMock()
    adapter.suggest_relevant = AsyncMock(return_value=[])
    adapter.resolve_message_entities = AsyncMock()
    adapter.get_current_stances = AsyncMock(return_value=[])
    return adapter


_ADAPTER_READS = (
    "is_connected",
    "recall_broad",
    "recall",
    "suggest_relevant",
    "resolve_message_entities",
    "get_current_stances",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("task_type", [TaskType.MEMORY_RECALL, TaskType.CONVERSATIONAL])
async def test_a_probe_turn_runs_no_recall_query_in_stage_6(
    task_type: TaskType, in_probe_context: None
) -> None:
    """No adapter method runs, the context holds no memory, and the status is not 'empty'."""
    adapter = _adapter()

    context = await assemble_context(
        user_message="what do you know about me?",
        session_messages=[],
        intent=_intent(task_type),
        memory_adapter=adapter,
        trace_id="trace-s6",
        session_id=str(uuid4()),
        user_id=uuid4(),
        authenticated=True,
    )

    assert context.memory_context is None
    for name in _ADAPTER_READS:
        getattr(adapter, name).assert_not_awaited()
    assert context.memory_status.recall.cause == "probe_turn"


@pytest.mark.asyncio
async def test_a_normal_turn_runs_its_recall_query_in_stage_6() -> None:
    """Seeded negative: the same call outside a probe context reaches the adapter."""
    adapter = _adapter()
    adapter.recall_broad.return_value = MagicMock(entities=[], sessions=[], turns_summary=[])

    await assemble_context(
        user_message="what do you know about me?",
        session_messages=[],
        intent=_intent(TaskType.MEMORY_RECALL),
        memory_adapter=adapter,
        trace_id="trace-s6",
        session_id=str(uuid4()),
        user_id=uuid4(),
        authenticated=True,
    )

    adapter.recall_broad.assert_awaited()


# -- the memory service read path -------------------------------------------------------------


def _service() -> tuple[MemoryService, MagicMock]:
    service = MemoryService.__new__(MemoryService)
    service.connected = True
    service._query_feedback_by_key = {}
    service.driver = MagicMock()
    return service, service.driver


_USER = uuid4()


async def _read(service: MemoryService, name: str) -> Any:
    """Call one memory read with minimal arguments."""
    calls: dict[str, Any] = {
        "query_memory": lambda: service.query_memory(MemoryQuery(entity_names=["x"])),
        "query_memory_broad": lambda: service.query_memory_broad(query_text="x"),
        "suggest_proactive_raw": lambda: service.suggest_proactive_raw(
            [0.1], "sid", "trace", user_id=_USER, authenticated=True
        ),
        "resolve_message_entity_names": lambda: service.resolve_message_entity_names(
            "x", trace_id="trace", user_id=_USER, authenticated=True
        ),
        "fetch_session_discussed_entity_names": lambda: (
            service.fetch_session_discussed_entity_names("sid", user_id=_USER, authenticated=True)
        ),
        "query_claims": lambda: service.query_claims("x", user_id=_USER, authenticated=True),
        "query_stance_history": lambda: service.query_stance_history(
            "x", authenticated=True, user_id=_USER
        ),
        "query_current_stances": lambda: service.query_current_stances(
            ["x"], authenticated=True, user_id=_USER
        ),
        "query_claims_history": lambda: service.query_claims_history(
            "x", user_id=_USER, authenticated=True
        ),
        "get_user_interests": lambda: service.get_user_interests(user_id=_USER, authenticated=True),
        "get_related_conversations": lambda: service.get_related_conversations(["x"]),
        "get_or_provision_user_person": lambda: service.get_or_provision_user_person(
            _USER, "probe@example.invalid", None
        ),
        # FRE-2001: the original messages are read through two methods; both are blind.
        "search_message_passages": lambda: service.search_message_passages(
            "x", user_id=_USER, authenticated=True
        ),
        "message_candidate_turns": lambda: service.message_candidate_turns(
            "x", user_id=_USER, authenticated=True
        ),
    }
    return await calls[name]()


_READS = (
    "query_memory",
    "query_memory_broad",
    "suggest_proactive_raw",
    "resolve_message_entity_names",
    "fetch_session_discussed_entity_names",
    "query_claims",
    "query_stance_history",
    "query_current_stances",
    "query_claims_history",
    "get_user_interests",
    "get_related_conversations",
    "get_or_provision_user_person",
    "search_message_passages",
    "message_candidate_turns",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _READS)
async def test_a_memory_read_in_a_probe_context_returns_empty_and_opens_no_session(
    name: str, in_probe_context: None
) -> None:
    """The graph driver is never touched, and the empty result is not an exception."""
    service, driver = _service()

    result = await _read(service, name)

    driver.session.assert_not_called()
    if isinstance(result, dict):
        assert not result.get("entities") and not result.get("sessions")
    elif isinstance(result, list):
        assert result == []
    else:
        assert not result.entities
        assert "probe_turn" in result.arms_failed


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _READS)
async def test_the_same_read_outside_a_probe_context_opens_a_session(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeded negative: the gate is the probe marker and nothing else."""
    service, driver = _service()
    # A real embedding vector, so that the read gets past its own zero-vector early return.
    monkeypatch.setattr(
        "personal_agent.memory.service.generate_embedding", AsyncMock(return_value=[0.1])
    )

    try:
        await _read(service, name)
    except Exception:  # noqa: BLE001 - the mock driver cannot answer; only the attempt matters
        pass

    driver.session.assert_called()


# -- end to end on the test graph -------------------------------------------------------------


@pytest_asyncio.fixture
async def graph() -> AsyncIterator[MemoryService]:
    """Connected MemoryService on the test substrate; skips when Neo4j is not up."""
    service = MemoryService()  # fre-375-allow: test stack only, skips when Neo4j is unavailable
    if not await service.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    await service.ensure_fulltext_index()
    await service.ensure_vector_index()
    yield service
    await service.disconnect()


async def _seed_group_entity(graph: MemoryService, name: str) -> None:
    assert graph.driver is not None
    async with graph.driver.session() as db:
        await db.run(
            """
            MERGE (e:Entity {name: $name})
            SET e.entity_type = 'Concept', e.description = 'seeded group fact',
                e.last_seen = datetime(), e.first_seen = datetime(), e.mention_count = 1,
                e.visibility = 'group'
            MERGE (t:Turn {turn_id: $turn_id})
            SET t.user_message = $msg, t.timestamp = datetime(), t.visibility = 'group'
            MERGE (t)-[:DISCUSSES]->(e)
            """,
            name=name,
            turn_id=f"{name}-t1",
            msg=f"a note about {name}",
        )


async def _purge(graph: MemoryService, prefix: str) -> None:
    assert graph.driver is not None
    async with graph.driver.session() as db:
        await db.run(
            "MATCH (n) WHERE n.name STARTS WITH $p OR n.turn_id STARTS WITH $p DETACH DELETE n",
            p=prefix,
        )


async def _context_text(graph: MemoryService, name: str, user_id: UUID) -> str:
    context = await assemble_context(
        user_message=name,
        session_messages=[],
        intent=_intent(TaskType.MEMORY_RECALL),
        memory_adapter=MemoryServiceAdapter(service=graph),
        trace_id="trace-e2e",
        session_id=str(uuid4()),
        user_id=user_id,
        authenticated=True,
    )
    return repr(context.memory_context)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_group_node_reaches_a_normal_turn_and_never_a_probe_turn(
    graph: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion: with a seeded group node, a normal turn's context holds it; a probe turn's not."""
    prefix = f"fre1886-{uuid.uuid4().hex[:8]}"
    name = f"{prefix}zylophonics"
    for flag, value in (
        ("lexical_arm_enabled", True),
        ("multiquery_arm_enabled", True),
        ("multipath_paraphrase_count", 1),
        ("multipath_recall_enabled", True),
        ("reranker_enabled", False),
        ("broad_recall_relevance_gate_enabled", False),
    ):
        monkeypatch.setattr(settings, flag, value, raising=False)
    await _seed_group_entity(graph, name)
    try:
        normal = await _context_text(graph, name, uuid4())

        token = bind_probe_turn(True)
        try:
            probe = await _context_text(graph, name, uuid4())
        finally:
            reset_probe_turn(token)
    finally:
        await _purge(graph, prefix)

    assert name in normal, "the seeded group node must reach a normal turn (instrument check)"
    assert name not in probe
    assert probe == "None"
