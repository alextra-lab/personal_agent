"""An embedder failure reaches the turn, through the real recall stack (FRE-1120).

FRE-1476 and FRE-1478 (ADR-0148) built the status, the evidence record and the line the model
sees. Their tests inject the failure one layer down (``arms_failed=("dense",)``), so none of them
induces the embedder failure itself. These tests do. Each one fails the embedder in a way the
provider can, then drives a real ``MemoryService`` through the adapter, ``assemble_context`` and
the executor's render, and reads what the model is sent and what the evidence record holds.

The recall path under test is the multipath core (``multipath_recall_enabled``), which is the
live path. The tests make no network call and touch no substrate: the embedder is a mock and the
driver is a stub that returns no rows.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog

from personal_agent.config.settings import get_settings
from personal_agent.memory import embeddings
from personal_agent.memory.protocol import EntityResolutionResult
from personal_agent.memory.protocol_adapter import MemoryServiceAdapter
from personal_agent.memory.service import MemoryService
from personal_agent.request_gateway.context import assemble_context
from personal_agent.request_gateway.memory_status import (
    MEMORY_STATE_LINES,
    MemoryStatus,
    RecallOutcome,
)
from personal_agent.request_gateway.types import Complexity, IntentResult, TaskType
from personal_agent.telemetry.events import MEMORY_RECALL_FAILED
from tests.personal_agent.orchestrator.test_memory_state_line import (
    _dispatched_memory_text,
    _make_ctx,
    _run,
)

_DIMENSIONS = 8


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals():
    """Undo the executor's lazy tool-registry cache.

    ``_run`` drives ``step_llm_call`` with a mocked ``get_default_registry``. The executor
    caches whatever that returns in a module global, so without this restore the mock leaks
    into every later test in the same worker (the same fixture ``test_memory_state_line.py``
    carries for the same reason).
    """
    import personal_agent.orchestrator.executor as _ex

    saved_registry = _ex._tool_registry
    saved_layer = _ex._tool_execution_layer
    yield
    _ex._tool_registry = saved_registry
    _ex._tool_execution_layer = saved_layer


_QUERY = "what do you know about my medication?"


class _EmptyResult:
    """A Cypher result with no rows."""

    async def data(self) -> list[Any]:
        return []

    async def single(self) -> None:
        return None

    def __aiter__(self) -> _EmptyResult:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


class _EmptySession:
    async def run(self, *args: Any, **kwargs: Any) -> _EmptyResult:
        return _EmptyResult()


class _EmptyDriver:
    """A driver whose every query returns no rows, so the store is reachable and empty."""

    def session(self) -> _EmptyDriver:
        return self

    async def __aenter__(self) -> _EmptySession:
        return _EmptySession()

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _service(
    monkeypatch: pytest.MonkeyPatch, *, embed: Callable[..., Awaitable[list[float]]]
) -> MemoryServiceAdapter:
    """A real service on the multipath core, with the embedder as given and an empty store."""
    s = get_settings()
    monkeypatch.setattr(s, "multipath_recall_enabled", True, raising=False)
    monkeypatch.setattr(s, "multiquery_arm_enabled", False, raising=False)
    monkeypatch.setattr(s, "lexical_arm_enabled", True, raising=False)
    monkeypatch.setattr(s, "structural_arm_enabled", False, raising=False)
    monkeypatch.setattr(s, "reranker_enabled", False, raising=False)
    monkeypatch.setattr("personal_agent.memory.service.generate_embedding", embed)
    service = MemoryService()  # fre-375-allow: embedder mocked, driver stub; no substrate touched
    service.connected = True
    service.driver = _EmptyDriver()
    service._lexical_recall_arm_strict = AsyncMock(return_value=[])
    service._dense_vector_search_ranked = AsyncMock(return_value=[])
    return MemoryServiceAdapter(service)


async def _assemble(adapter: MemoryServiceAdapter, task_type: TaskType = TaskType.MEMORY_RECALL):
    return await assemble_context(
        user_message=_QUERY,
        session_messages=[],
        intent=IntentResult(
            task_type=task_type,
            complexity=Complexity.SIMPLE,
            confidence=0.9,
            signals=[],
        ),
        memory_adapter=adapter,
        trace_id="t-1120",
        authenticated=True,
    )


class TestAnEmbedderFailureIsNotAnEmptyRecall:
    """(b) the record on the turn, for each shape an embedder failure takes."""

    @pytest.mark.asyncio
    async def test_a_zero_vector_composes_unavailable_with_a_cause(self, monkeypatch) -> None:
        # generate_embedding swallows every provider error and returns zeros.
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.0] * _DIMENSIONS))

        result = await _assemble(adapter)

        report = result.memory_status
        assert report.recall.outcome is RecallOutcome.FAILED
        assert report.recall.cause == "recall_arms_failed:dense"
        assert report.status is MemoryStatus.UNAVAILABLE

    @pytest.mark.asyncio
    async def test_a_raising_embedder_composes_unavailable_with_a_cause(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(side_effect=RuntimeError("embedder down")))

        result = await _assemble(adapter)

        assert result.memory_status.status is MemoryStatus.UNAVAILABLE
        assert result.memory_status.recall.cause == "recall_arms_failed:dense"

    @pytest.mark.asyncio
    async def test_a_timing_out_embedder_composes_unavailable(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(side_effect=TimeoutError()))

        result = await _assemble(adapter)

        assert result.memory_status.status is MemoryStatus.UNAVAILABLE

    @pytest.mark.asyncio
    async def test_a_real_empty_result_is_nothing_relevant_and_carries_no_cause(
        self, monkeypatch
    ) -> None:
        """(d) The control. The embedder works, every arm completes, nothing is found."""
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.1] * _DIMENSIONS))

        result = await _assemble(adapter)

        report = result.memory_status
        assert report.recall.outcome is RecallOutcome.COMPLETED
        assert report.recall.cause is None
        assert report.status is MemoryStatus.NOTHING_RELEVANT
        assert (
            MEMORY_STATE_LINES[MemoryStatus.NOTHING_RELEVANT]
            != (MEMORY_STATE_LINES[MemoryStatus.UNAVAILABLE])
        )


class TestTheOtherAdmittingPathsReportToo:
    """The proactive path and the entity-match path, each with the embedder dead."""

    @pytest.mark.asyncio
    async def test_the_entity_match_path_composes_unavailable(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.0] * _DIMENSIONS))
        monkeypatch.setattr(get_settings(), "proactive_memory_enabled", False, raising=False)
        adapter.resolve_message_entities = AsyncMock(
            return_value=EntityResolutionResult(names=["Medication"])
        )

        result = await _assemble(adapter, TaskType.CONVERSATIONAL)

        assert result.memory_status.status is MemoryStatus.UNAVAILABLE
        assert result.memory_status.recall.cause == "recall_arms_failed:dense"

    @pytest.mark.asyncio
    async def test_the_proactive_path_composes_unavailable(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.0] * _DIMENSIONS))
        monkeypatch.setattr(get_settings(), "proactive_memory_enabled", True, raising=False)
        monkeypatch.setattr(
            "personal_agent.memory.protocol_adapter.generate_embedding",
            AsyncMock(return_value=[0.0] * _DIMENSIONS),
        )
        adapter.resolve_message_entities = AsyncMock(return_value=EntityResolutionResult(names=[]))

        result = await _assemble(adapter, TaskType.CONVERSATIONAL)

        assert result.memory_status.status is MemoryStatus.UNAVAILABLE
        assert "zero_embedding" in (result.memory_status.recall.cause or "")


class TestTheModelAndTheEvidenceRecordSeeIt:
    """(b) and (c) end to end: the failed embedder to the wire and to the evidence record."""

    @pytest.mark.asyncio
    async def test_a_failed_embedder_sends_the_unavailable_line_and_records_the_cause(
        self, monkeypatch
    ) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(side_effect=RuntimeError("embedder down")))
        assembled = await _assemble(adapter)
        ctx = _make_ctx(memory_context=None, memory_status=assembled.memory_status)

        client = await _run(ctx, monkeypatch)

        text = _dispatched_memory_text(client)
        assert MEMORY_STATE_LINES[MemoryStatus.UNAVAILABLE] in text
        assert MEMORY_STATE_LINES[MemoryStatus.NOTHING_RELEVANT] not in text
        # The line is per-turn, so it stays out of the static system prompt (cache prefix).
        system = [m for m in client.respond.call_args.kwargs["messages"] if m["role"] == "system"]
        assert all(MEMORY_STATE_LINES[MemoryStatus.UNAVAILABLE] not in str(m) for m in system)
        recall = ctx.turn_evidence.recall
        assert recall.memory_state == "unavailable"
        assert recall.memory_state_cause == "recall_arms_failed:dense"

    @pytest.mark.asyncio
    async def test_a_real_empty_result_sends_no_failure_line_and_no_cause(
        self, monkeypatch
    ) -> None:
        """(d) A working embedder that finds nothing says "no usable record", never "failed"."""
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.1] * _DIMENSIONS))
        assembled = await _assemble(adapter)
        ctx = _make_ctx(memory_context=None, memory_status=assembled.memory_status)

        client = await _run(ctx, monkeypatch)

        text = _dispatched_memory_text(client)
        assert MEMORY_STATE_LINES[MemoryStatus.NOTHING_RELEVANT] in text
        assert MEMORY_STATE_LINES[MemoryStatus.UNAVAILABLE] not in text
        recall = ctx.turn_evidence.recall
        assert recall.memory_state == "nothing_relevant"
        assert recall.memory_state_cause is None


class TestTheTurnEmitsOneEventForAFailedRecall:
    """(b) the telemetry half: one event per failed turn, none for a real empty recall."""

    @pytest.mark.asyncio
    async def test_a_failed_embedder_emits_one_event_with_the_cause(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(side_effect=RuntimeError("embedder down")))

        with structlog.testing.capture_logs() as logs:
            result = await _assemble(adapter)

        events = [e for e in logs if e["event"] == MEMORY_RECALL_FAILED]
        assert len(events) == 1
        assert events[0]["trace_id"] == "t-1120"
        assert events[0]["cause"] == "recall_arms_failed:dense"
        # The event and the evidence record read the same cause.
        assert events[0]["cause"] == result.memory_status.recall.cause

    @pytest.mark.asyncio
    async def test_a_zero_vector_emits_the_event_too(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.0] * _DIMENSIONS))

        with structlog.testing.capture_logs() as logs:
            await _assemble(adapter)

        assert [e for e in logs if e["event"] == MEMORY_RECALL_FAILED]

    @pytest.mark.asyncio
    async def test_a_real_empty_result_emits_no_failure_event(self, monkeypatch) -> None:
        adapter = _service(monkeypatch, embed=AsyncMock(return_value=[0.1] * _DIMENSIONS))

        with structlog.testing.capture_logs() as logs:
            result = await _assemble(adapter)

        assert result.memory_status.status is MemoryStatus.NOTHING_RELEVANT
        assert not [e for e in logs if e["event"] == MEMORY_RECALL_FAILED]


class TestARetryRecoversTheRecall:
    """(a) through the real ``generate_embedding``: only the provider call is mocked."""

    @staticmethod
    def _provider(side_effect: object) -> AbstractContextManager[AsyncMock]:
        return patch(
            "personal_agent.memory.embeddings._call_embeddings_api",
            new_callable=AsyncMock,
            side_effect=side_effect,
        )

    @staticmethod
    def _config() -> AbstractContextManager[Any]:
        return patch(
            "personal_agent.memory.embeddings._get_embedding_config",
            return_value=("model", "http://localhost:8503/v1", "unused"),
        )

    @staticmethod
    def _ok() -> MagicMock:
        response = MagicMock()
        response.data = [MagicMock(embedding=[0.5] * get_settings().embedding_dimensions)]
        return response

    @pytest.mark.asyncio
    async def test_one_blip_no_longer_makes_the_turn_unavailable(self, monkeypatch) -> None:
        monkeypatch.setattr(embeddings, "_QUERY_RETRY_DELAY_S", 0.0, raising=False)
        adapter = _service(monkeypatch, embed=embeddings.generate_embedding)

        with self._config(), self._provider([ConnectionError("blip"), self._ok()]) as provider:
            result = await _assemble(adapter)

        assert provider.await_count == 2
        assert result.memory_status.recall.outcome is RecallOutcome.COMPLETED
        assert result.memory_status.status is MemoryStatus.NOTHING_RELEVANT

    @pytest.mark.asyncio
    async def test_a_persistent_failure_still_composes_unavailable_after_one_retry(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(embeddings, "_QUERY_RETRY_DELAY_S", 0.0, raising=False)
        adapter = _service(monkeypatch, embed=embeddings.generate_embedding)

        with self._config(), self._provider(ConnectionError("down")) as provider:
            result = await _assemble(adapter)

        assert provider.await_count == 2
        assert result.memory_status.status is MemoryStatus.UNAVAILABLE
        assert result.memory_status.recall.cause == "recall_arms_failed:dense"
