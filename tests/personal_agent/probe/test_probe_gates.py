"""FRE-1886: each write path that a probe turn can reach is closed, and each has a negative.

The end-to-end proof is ``test_probe_isolation_stack.py``. These unit tests name each gate, so
that one gate that fails shows its own name. Each test has a seeded negative: the same call outside
a probe context writes.
"""

from __future__ import annotations

import asyncio
import inspect
import pathlib
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog

from personal_agent.captains_log.capture import (
    SubAgentCapture,
    TaskCapture,
    write_sub_agent_capture,
)
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.memory.service import MemoryService
from personal_agent.orchestrator import Channel, Orchestrator
from personal_agent.orchestrator.executor import _write_task_capture
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.probe_context import (
    bind_probe_turn,
    is_probe_turn,
    reset_probe_turn,
)
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from personal_agent.service.auth import RequestUser
from personal_agent.service.turn_place_ingress import build_turn_place
from personal_agent.telemetry.context_quality import (
    CompactionQualityIncident,
    record_incident,
    reset_incident_tracker,
)
from personal_agent.telemetry.queries import TelemetryQueries
from personal_agent.transport.agui import ws_endpoint


@pytest.fixture
def in_probe_context() -> Iterator[None]:
    """Run the test inside a probe turn."""
    token = bind_probe_turn(True)
    try:
        yield
    finally:
        reset_probe_turn(token)


# -- the marker ------------------------------------------------------------------------------


def test_the_marker_is_off_by_default_and_binding_false_changes_nothing() -> None:
    """A normal turn binds nothing."""
    assert is_probe_turn() is False
    assert bind_probe_turn(False) is None
    assert is_probe_turn() is False
    assert "probe_turn" not in structlog.contextvars.get_contextvars()


def test_the_marker_marks_every_log_line_and_reset_clears_it() -> None:
    """Bound, the marker reaches the log context (so the ES queries can exclude it); reset clears."""
    token = bind_probe_turn(True)
    try:
        assert is_probe_turn() is True
        assert structlog.contextvars.get_contextvars()["probe_turn"] is True
    finally:
        reset_probe_turn(token)
    assert is_probe_turn() is False
    assert "probe_turn" not in structlog.contextvars.get_contextvars()


@pytest.mark.asyncio
async def test_the_marker_reaches_a_background_task_and_a_thread() -> None:
    """A task or thread that a probe turn starts inherits the marker by context copy."""
    token = bind_probe_turn(True)
    try:
        in_task = await asyncio.create_task(_read_marker())
        in_thread = await asyncio.to_thread(is_probe_turn)
    finally:
        reset_probe_turn(token)
    assert (in_task, in_thread) == (True, True)
    assert await asyncio.create_task(_read_marker()) is False


async def _read_marker() -> bool:
    return is_probe_turn()


def test_handle_user_request_has_no_default_for_probe_turn() -> None:
    """A caller that forgets the flag fails at the call, not silently as a normal turn."""
    parameter = inspect.signature(Orchestrator.handle_user_request).parameters["probe_turn"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


@pytest.mark.asyncio
async def test_a_marked_context_forces_the_turn_to_probe_even_when_the_caller_says_no() -> None:
    """Fail closed: a caller flag of False cannot unmark a context that is already marked."""
    seen: list[bool] = []

    async def _execute(ctx: ExecutionContext, *_args: Any, **_kwargs: Any) -> ExecutionContext:
        seen.append(ctx.probe_turn)
        raise RuntimeError("stop here")

    token = bind_probe_turn(True)
    try:
        with (
            patch("personal_agent.orchestrator.orchestrator.execute_task_safe", _execute),
            pytest.raises(RuntimeError),
        ):
            await Orchestrator().handle_user_request(
                session_id=str(uuid4()),
                user_message="hi",
                mode=Mode.NORMAL,
                channel=Channel.CHAT,
                probe_turn=False,
            )
    finally:
        reset_probe_turn(token)
    assert seen == [True]


# -- captures ---------------------------------------------------------------------------------


def _ctx(*, probe_turn: bool) -> ExecutionContext:
    return ExecutionContext(
        session_id=str(uuid4()),
        trace_id="trace-gate",
        user_id=uuid4(),
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        probe_turn=probe_turn,
    )


@pytest.mark.parametrize(("probe_turn", "writes"), [(True, 0), (False, 1)])
def test_a_probe_turn_writes_no_capture(probe_turn: bool, writes: int) -> None:
    """The capture writer is the gate: no call to ``write_capture`` for a probe turn."""
    with patch("personal_agent.captains_log.capture.write_capture") as write_capture:
        _write_task_capture(_ctx(probe_turn=probe_turn), outcome="completed")
    assert write_capture.call_count == writes


def test_a_probe_context_alone_also_writes_no_capture() -> None:
    """The ambient marker holds even when the context object does not carry the flag."""
    token = bind_probe_turn(True)
    try:
        with patch("personal_agent.captains_log.capture.write_capture") as write_capture:
            _write_task_capture(_ctx(probe_turn=False), outcome="completed")
    finally:
        reset_probe_turn(token)
    write_capture.assert_not_called()


def _sub_agent_capture() -> SubAgentCapture:
    capture: Any = MagicMock(trace_id="trace-sub", timestamp=datetime.now(timezone.utc))
    return capture  # type: ignore[no-any-return]


def test_a_probe_turn_indexes_no_sub_agent_capture(in_probe_context: None) -> None:
    """The ES-only sub-agent record is skipped too."""
    handler = MagicMock()
    write_sub_agent_capture(_sub_agent_capture(), es_handler=handler)
    handler.assert_not_called()
    assert handler.mock_calls == []


# -- consolidation ----------------------------------------------------------------------------


def _task_capture(*, probe_turn: bool) -> TaskCapture:
    return TaskCapture(
        trace_id=str(uuid4()),
        timestamp=datetime.now(timezone.utc),
        user_message="What is the capital of France?",
        assistant_response="Paris.",
        session_id=str(uuid4()),
        tools_used=[],
        duration_ms=1,
        outcome="completed",
        user_id=uuid4(),
        probe_turn=probe_turn,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("probe_turn", "extractions"), [(True, 0), (False, 1)])
async def test_the_consolidator_skips_a_capture_that_carries_the_probe_mark(
    probe_turn: bool, extractions: int
) -> None:
    """The second guard: a marked capture that reaches the reader is never extracted."""
    mod = "personal_agent.second_brain.consolidator"
    extract = AsyncMock(
        return_value={"entities": [], "relationships": [], "entity_names": [], "summary": "s"}
    )
    memory = AsyncMock()
    memory.connected = True
    memory.turn_exists.return_value = False
    with (
        patch(f"{mod}.read_captures", return_value=[_task_capture(probe_turn=probe_turn)]),
        patch(f"{mod}.extract_entities_and_relationships", extract),
        patch(f"{mod}.previous_attempt_count", AsyncMock(return_value=0)),
        patch(f"{mod}.record_consolidation_attempt", AsyncMock(return_value=None)),
        patch(f"{mod}.run_promotion_pipeline", AsyncMock(return_value=MagicMock(promoted_count=0))),
    ):
        consolidator = SecondBrainConsolidator(memory_service=memory)
        await consolidator.consolidate_recent_captures()
    assert extract.await_count == extractions


# -- location ---------------------------------------------------------------------------------


def _memory_with_driver() -> tuple[MemoryService, MagicMock]:
    service = MemoryService.__new__(MemoryService)
    service.connected = True
    driver = MagicMock()
    session = AsyncMock()
    driver.session.return_value.__aenter__ = AsyncMock(return_value=session)
    driver.session.return_value.__aexit__ = AsyncMock(return_value=False)
    service.driver = driver
    return service, session


async def _update_location(service: MemoryService) -> None:
    await service.update_person_location(
        user_id=str(uuid4()),
        latitude=1.0,
        longitude=2.0,
        timezone="UTC",
        source="test",
        trace_id="trace-loc",
    )


@pytest.mark.asyncio
async def test_a_probe_turn_writes_no_position_and_no_visited_edge(in_probe_context: None) -> None:
    """``update_person_location`` returns before it opens a session."""
    service, session = _memory_with_driver()
    await _update_location(service)
    session.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_normal_turn_writes_its_position() -> None:
    """Seeded negative: the same call outside a probe context runs the write."""
    service, session = _memory_with_driver()
    await _update_location(service)
    session.run.assert_awaited_once()


def _place_memory() -> MagicMock:
    memory = MagicMock()
    memory.connected = True
    memory.get_person_location_consent = AsyncMock(return_value=True)
    memory.get_person_location = AsyncMock(return_value=None)
    memory.update_person_location = AsyncMock()
    return memory


_FIX = '{"latitude": 10.123, "longitude": 20.456, "accuracy_m": 5.0}'


async def _place(memory: MagicMock) -> Any:
    # Location is on, so the only thing that can stop the store is the probe marker.
    with patch.object(settings, "location_enabled", True):
        return await _place_unforced(memory)


async def _place_unforced(memory: MagicMock) -> Any:
    return await build_turn_place(
        user_id=uuid4(),
        trace_id="trace-place",
        client_timezone="America/Chicago",
        client_position=_FIX,
        memory=memory,
    )


@pytest.mark.asyncio
async def test_a_probe_turn_still_gets_its_place_but_touches_no_store(
    in_probe_context: None,
) -> None:
    """The prompt still knows the zone and the position; no consent read, no write."""
    memory = _place_memory()

    place = await _place(memory)

    assert place.timezone == "America/Chicago"
    assert place.latitude is not None
    memory.get_person_location_consent.assert_not_awaited()
    memory.get_person_location.assert_not_awaited()
    memory.update_person_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_normal_turn_reads_consent_and_stores_its_position() -> None:
    """Seeded negative: the owner's turn reads consent and, with a fix, stores it."""
    memory = _place_memory()

    await _place(memory)

    memory.get_person_location_consent.assert_awaited()
    memory.update_person_location.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("location_enabled", "has_position"), [(False, False), (True, True)])
async def test_a_probe_turn_carries_coordinates_only_when_location_is_on(
    location_enabled: bool, has_position: bool, in_probe_context: None
) -> None:
    """With location off, the probe keeps its zone and no coordinates; with it on, it has them."""
    memory = _place_memory()

    with patch.object(settings, "location_enabled", location_enabled):
        place = await _place_unforced(memory)

    assert place.timezone == "America/Chicago"
    assert place.position_known is has_position
    assert (place.latitude is not None) is has_position
    memory.update_person_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_probe_turn_with_no_user_carries_no_coordinates(in_probe_context: None) -> None:
    """No user id means no position, as for a normal turn."""
    with patch.object(settings, "location_enabled", True):
        place = await build_turn_place(
            user_id=None,
            trace_id="trace-place",
            client_timezone="America/Chicago",
            client_position=_FIX,
            memory=_place_memory(),
        )
    assert place.position_known is False


# -- Captain's Log handler (compaction incident) ----------------------------------------------


def _incident() -> CompactionQualityIncident:
    return CompactionQualityIncident(
        fingerprint="fp0123456789abcd",
        trace_id="trace-inc",
        session_id="session-inc",
        noun_phrase="phrase",
        dropped_entity="entity",
        recall_cue="cue",
        tier_affected="episodic",
        tokens_removed=1,
        detected_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_a_probe_incident_reaches_neither_the_file_nor_the_bus(
    tmp_path: pathlib.Path, in_probe_context: None
) -> None:
    """No JSONL line and no event for the Captain's Log handler."""
    reset_incident_tracker()
    bus = MagicMock()
    bus.publish = AsyncMock()

    await record_incident(_incident(), bus, output_dir=tmp_path)

    assert list(tmp_path.rglob("*")) == []
    bus.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_normal_incident_reaches_the_file_and_the_bus(tmp_path: pathlib.Path) -> None:
    """Seeded negative: outside a probe context both writes happen."""
    reset_incident_tracker()
    bus = MagicMock()
    bus.publish = AsyncMock()

    await record_incident(_incident(), bus, output_dir=tmp_path)

    assert len(list(tmp_path.rglob("*.jsonl"))) == 1
    bus.publish.assert_awaited_once()


# -- the log readers --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_error_reader_excludes_log_lines_of_a_probe_turn() -> None:
    """The ES query that feeds error monitoring and insights drops lines marked ``probe_turn``."""
    client = AsyncMock()
    client.search.return_value = {"hits": {"hits": []}}

    await TelemetryQueries(es_client=client).get_error_events(days=1)

    query = client.search.await_args.kwargs["query"]
    assert {"term": {"probe_turn": True}} in query["bool"]["must_not"]


# -- WebSocket --------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email", "admitted"), [("probe@example.invalid", False), ("o@example.invalid", True)]
)
async def test_a_websocket_ticket_that_names_the_probe_is_refused(
    email: str, admitted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe never holds a socket, even with a ticket that names it."""
    monkeypatch.setattr(settings, "probe_user_email", "probe@example.invalid")
    monkeypatch.setattr(settings, "agent_owner_email", "o@example.invalid")
    user = RequestUser(user_id=uuid4(), email=email)
    with patch.object(ws_endpoint, "_authenticate_ws_identity", AsyncMock(return_value=user)):
        result = await ws_endpoint._authenticate_ws(MagicMock(), str(uuid4()))
    assert (result is not None) is admitted
