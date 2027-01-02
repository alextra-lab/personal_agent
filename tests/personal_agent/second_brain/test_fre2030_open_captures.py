"""FRE-2030: a capture stays open while the local model server does not answer, and a pass ends for the chat.

Three rules of ``SecondBrainConsolidator``:

* ``should_stop`` is checked before every capture. When it is true, the pass ends and the captures
  that are left stay open. The call that runs is finished first.
* ``ExtractionUnavailable`` (the Mac is asleep, the model is not loaded) ends the pass. The capture
  gets no attempt row and no count, so the cap of ``consolidator_max_extraction_attempts`` (a stub
  Turn that has lost its facts) cannot burn down over one night.
* A counted fallback (the model answered with text that is not JSON) is as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.captains_log.capture import TaskCapture
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from personal_agent.second_brain.entity_extraction import ExtractionUnavailable

_CAPTURE_MODULE = "personal_agent.second_brain.consolidator"


def _capture(n: int) -> TaskCapture:
    return TaskCapture(
        trace_id=str(uuid.UUID(int=n)),
        timestamp=datetime.now(timezone.utc),
        user_message=f"What is the meaning of life, part {n}?",
        assistant_response="42, of course.",
        session_id=str(uuid.UUID(int=1000 + n)),
        tools_used=[],
        duration_ms=100,
        outcome="completed",
        user_id=uuid.UUID(int=7),
    )


def _memory_service() -> MagicMock:
    svc = MagicMock()
    svc.connected = True
    svc.turn_exists = AsyncMock(return_value=False)
    svc.create_conversation = AsyncMock(return_value=True)
    svc.create_entity = AsyncMock(side_effect=lambda entity, **kw: entity.name)
    svc.create_relationship = AsyncMock(return_value="rel-elem-1")
    svc.fetch_turn_discusses_relationship_element_ids = AsyncMock(return_value=[])
    svc.get_promotion_candidates = AsyncMock(return_value=[])
    return svc


def _ok() -> dict[str, Any]:
    return {
        "entities": [{"name": "Life", "type": "Concept", "description": "abstract"}],
        "relationships": [],
        "entity_names": ["Life"],
        "summary": "Discussion about life",
    }


class TestAPassEndsWhenTheChatIsBusy:
    """AC-3: a turn that starts between two extraction calls holds the next call back."""

    @pytest.mark.asyncio
    async def test_should_stop_ends_the_pass_before_the_next_capture(self) -> None:
        """The first call runs and finishes; the second capture gets no call; it stays open."""
        consolidator = SecondBrainConsolidator(memory_service=_memory_service())
        captures = [_capture(1), _capture(2), _capture(3)]
        calls: list[str] = []
        turn_running = False

        async def process(capture: TaskCapture, **_: Any) -> dict[str, Any]:
            nonlocal turn_running
            calls.append(capture.trace_id)
            turn_running = True  # the owner sends a message while this call runs
            return {"turns_created": 1}

        with (
            patch(f"{_CAPTURE_MODULE}.read_captures", return_value=captures),
            patch.object(consolidator, "_process_capture", side_effect=process),
        ):
            result = await consolidator.consolidate_recent_captures(
                days=7, should_stop=lambda: turn_running
            )

        assert calls == [captures[0].trace_id]
        assert result["stopped_for_chat"] is True
        assert result["turns_created"] == 1

    @pytest.mark.asyncio
    async def test_without_should_stop_every_capture_runs(self) -> None:
        """The cloud path passes no callback and runs to the end, as before."""
        consolidator = SecondBrainConsolidator(memory_service=_memory_service())
        captures = [_capture(1), _capture(2)]
        with (
            patch(f"{_CAPTURE_MODULE}.read_captures", return_value=captures),
            patch.object(
                consolidator, "_process_capture", AsyncMock(return_value={"turns_created": 1})
            ) as process,
        ):
            result = await consolidator.consolidate_recent_captures(days=7)

        assert process.await_count == 2
        assert result["stopped_for_chat"] is False


class TestACaptureStaysOpenWhileTheServerIsDown:
    """AC-6: no paid fallback, no count, no stub Turn; the pass ends."""

    @pytest.mark.asyncio
    async def test_an_unavailable_server_ends_the_pass_and_leaves_the_rest_open(self) -> None:
        """The first call finds no server: no second call, and the capture is reported as open."""
        consolidator = SecondBrainConsolidator(memory_service=_memory_service())
        captures = [_capture(1), _capture(2)]
        with (
            patch(f"{_CAPTURE_MODULE}.read_captures", return_value=captures),
            patch.object(
                consolidator, "_process_capture", AsyncMock(side_effect=ExtractionUnavailable("x"))
            ) as process,
        ):
            result = await consolidator.consolidate_recent_captures(days=7)

        assert process.await_count == 1
        assert result["server_unavailable"] is True
        assert result["captures_left_open"] == 1
        assert result["turns_created"] == 0

    @pytest.mark.asyncio
    async def test_failures_over_a_night_never_write_a_stub_turn(self) -> None:
        """Six failed passes (the cap is five), then a good call: a real Turn with its facts.

        This failed before FRE-2030: a server that does not answer came back as a fallback
        result, every one was counted, and the fifth wrote a stub Turn with no entities.
        """
        memory_service = _memory_service()
        consolidator = SecondBrainConsolidator(memory_service=memory_service)
        capture = _capture(1)
        attempts_recorded = AsyncMock(return_value=1)
        results: list[Any] = [ExtractionUnavailable("down")] * 6 + [_ok()]
        counted = {"rows": 0}

        async def previous_count(**_: Any) -> int:
            return counted["rows"]  # rows that a failure wrote; an unavailable call writes none

        with (
            patch(
                f"{_CAPTURE_MODULE}.extract_entities_and_relationships",
                AsyncMock(side_effect=results),
            ),
            patch(f"{_CAPTURE_MODULE}.previous_attempt_count", side_effect=previous_count),
            patch(f"{_CAPTURE_MODULE}.record_consolidation_attempt", attempts_recorded),
        ):
            for _ in range(6):
                with pytest.raises(ExtractionUnavailable):
                    await consolidator._process_capture(capture)
            memory_service.create_conversation.assert_not_awaited()
            attempts_recorded.assert_not_awaited()
            final = await consolidator._process_capture(capture)

        assert final["turns_created"] == 1
        turn = memory_service.create_conversation.await_args.args[0]
        assert "extraction_outcome" not in turn.properties
        assert turn.key_entities == ["Life"]

    @pytest.mark.asyncio
    async def test_a_counted_fallback_still_reaches_the_cap(self) -> None:
        """A reply that is not usable is a fault of this call: the cap of five still holds."""
        from personal_agent.second_brain.entity_extraction import default_extraction_summary

        memory_service = _memory_service()
        consolidator = SecondBrainConsolidator(memory_service=memory_service)
        capture = _capture(1)
        fallback = {
            "entities": [],
            "relationships": [],
            "entity_names": [],
            "summary": default_extraction_summary(capture.user_message),
        }
        with (
            patch(
                f"{_CAPTURE_MODULE}.extract_entities_and_relationships",
                AsyncMock(return_value=fallback),
            ),
            patch(f"{_CAPTURE_MODULE}.previous_attempt_count", AsyncMock(return_value=4)),
            patch(f"{_CAPTURE_MODULE}.record_consolidation_attempt", AsyncMock()) as record,
        ):
            result = await consolidator._process_capture(capture)

        assert result["turns_created"] == 1
        assert record.await_args.kwargs["outcome"] == "extraction_capped"


class TestAnHttp530FromTheTunnelLeavesTheCaptureOpen:
    """FRE-2041: the whole path, from the HTTP answer to the scheduler wait.

    The address of the model server answers 530 while the Mac is off. The test drives the real
    client and the real error mapping, and stubs only the HTTP transport and the stores.
    """

    @pytest.mark.asyncio
    async def test_a_530_is_no_attempt_no_stub_turn_and_a_wait_of_the_outage(self) -> None:
        """No attempt row, no Turn, the pass ends, and the scheduler waits before the next call."""
        import httpx
        from tests.personal_agent.llm_client.wire_harness import wire_env

        from personal_agent.brainstem.scheduler import BrainstemScheduler
        from personal_agent.config import settings
        from personal_agent.config.model_loader import load_model_config

        async def answer_530(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(530, text="error code: 1033", request=request)

        catalog = load_model_config()
        model_id = catalog.models[catalog.roles["entity_extraction"].deployment].id
        memory_service = _memory_service()
        consolidator = SecondBrainConsolidator(memory_service=memory_service)
        captures = [_capture(1), _capture(2)]
        record = AsyncMock()
        with (
            patch(f"{_CAPTURE_MODULE}.read_captures", return_value=captures),
            patch(f"{_CAPTURE_MODULE}.previous_attempt_count", AsyncMock(return_value=4)),
            patch(f"{_CAPTURE_MODULE}.record_consolidation_attempt", record),
            patch.object(settings, "llm_max_retries", 0),
            wire_env(catalog, [], model_id),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", answer_530),
        ):
            result = await consolidator.consolidate_recent_captures(days=30)

        # Four earlier counted attempts: a counted 530 would have been the fifth and a stub Turn.
        record.assert_not_awaited()
        memory_service.create_conversation.assert_not_awaited()
        assert result["turns_created"] == 0
        assert result["server_unavailable"] is True
        assert result["captures_left_open"] == 1  # the second capture got no call

        scheduler = BrainstemScheduler()
        scheduler._note_local_pass(result, limit=50, trace_id="t-fre2041")
        assert scheduler._memory_retry_not_before is not None
        wait = (scheduler._memory_retry_not_before - datetime.now(timezone.utc)).total_seconds()
        assert wait == pytest.approx(settings.second_brain_local_retry_seconds, abs=5)
        assert scheduler._memory_work_pending is True
