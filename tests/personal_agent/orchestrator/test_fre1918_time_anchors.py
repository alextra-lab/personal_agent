"""FRE-1918 — each replayed earlier turn and each recalled memory carries its time.

Covers the ticket's acceptance criteria:

- AC-1: the messages the model gets for turn 2 hold the time of turn 1.
- AC-2: a recalled past conversation and a recalled entity show a date, taken from the
  stored timestamps (never the current time), on every producer path.
- AC-3: the cached prefix of a later turn matches the earlier turn's. No per-request
  time enters the system prompt, and a replayed turn reads the same on every later turn.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import ExecutionContext

_TURN_1_ISO = "2026-12-21T05:43:26.123456+00:00"
_TURN_1_STAMP = "[earlier turn, 2026-12-21 05:43 UTC]"


def _history() -> list[dict[str, Any]]:
    """What the database holds after turn 1: raw user message and reply, each with its time."""
    return [
        {"role": "user", "content": "first question", "timestamp": _TURN_1_ISO, "trace_id": "t1"},
        {
            "role": "assistant",
            "content": "first answer",
            "timestamp": "2026-12-21T05:43:40+00:00",
            "trace_id": "t1",
        },
    ]


def _ctx(message: str, instant: datetime) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="sess-1918",
        trace_id="trace-1918",
        user_message=message,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        gateway_output=None,
    )
    ctx.turn_started_at = instant
    return ctx


async def _run_step_init(ctx: ExecutionContext, history: list[dict[str, Any]]) -> None:
    from personal_agent.config import settings
    from personal_agent.orchestrator.executor import step_init
    from personal_agent.telemetry.trace import TraceContext

    manager = SessionManager()
    manager.create_session(Mode.NORMAL, Channel.CHAT, session_id=ctx.session_id)
    manager.update_session(ctx.session_id, messages=history)
    with patch.object(settings, "enable_memory_graph", False):
        await step_init(ctx, manager, TraceContext(trace_id="trace-1918", session_id="sess-1918"))


def _mock_llm() -> MagicMock:
    client = MagicMock()
    client.respond = AsyncMock(
        return_value={
            "content": "ok",
            "tool_calls": [],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )
    client.model_configs = {}
    return client


async def _model_input(ctx: ExecutionContext) -> tuple[str, list[dict[str, Any]]]:
    """Drive one model call and return the system prompt and the messages it received."""
    import personal_agent.orchestrator.executor as ex
    from personal_agent.telemetry.trace import TraceContext

    client = _mock_llm()
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    # patch.object restores the executor's cached registry, so the mock registry with no
    # tools does not leak into the tests that run after this one in the same process.
    with (
        patch.object(ex, "_tool_registry", None),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
    ):
        await ex.step_llm_call(ctx, session, TraceContext.new_trace())
    kwargs = client.respond.call_args.kwargs
    return kwargs.get("system_prompt") or "", kwargs["messages"]


def _text(message: dict[str, Any]) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(str(b.get("text", "")) for b in content)


# ---------------------------------------------------------------------------
# AC-1 — the replayed earlier turn holds its time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac1_turn_two_messages_hold_the_time_of_turn_one() -> None:
    ctx = _ctx("second question", datetime(2026, 12, 21, 5, 56, tzinfo=UTC))

    await _run_step_init(ctx, _history())

    first_user = ctx.messages[0]
    assert first_user["role"] == "user"
    assert _TURN_1_STAMP in _text(first_user)
    assert "first question" in _text(first_user)


@pytest.mark.asyncio
async def test_ac1_the_current_message_and_the_replies_carry_no_stamp() -> None:
    ctx = _ctx("second question", datetime(2026, 12, 21, 5, 56, tzinfo=UTC))

    await _run_step_init(ctx, _history())

    assert _text(ctx.messages[1]) == "first answer"
    assert "[earlier turn" not in _text(ctx.messages[-1])
    assert _text(ctx.messages[-1]) == "second question"


@pytest.mark.asyncio
async def test_ac1_the_stored_history_is_not_mutated() -> None:
    history = _history()
    ctx = _ctx("second question", datetime(2026, 12, 21, 5, 56, tzinfo=UTC))

    await _run_step_init(ctx, history)

    assert history[0]["content"] == "first question"


def test_ac1_a_stamp_is_added_once_and_skipped_without_a_stored_time() -> None:
    from personal_agent.orchestrator.time_anchor import stamp_replayed_turns

    once = stamp_replayed_turns(_history())
    twice = stamp_replayed_turns(once)
    assert twice == once

    untimed = stamp_replayed_turns([{"role": "user", "content": "no time stored"}])
    assert untimed[0]["content"] == "no time stored"

    garbled = stamp_replayed_turns(
        [{"role": "user", "content": "bad time", "timestamp": "not a time"}]
    )
    assert garbled[0]["content"] == "bad time"


def test_ac1_a_block_form_message_gets_a_leading_text_block() -> None:
    from personal_agent.orchestrator.time_anchor import stamp_replayed_turns

    blocks = [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "x"}}]
    out = stamp_replayed_turns([{"role": "user", "content": blocks, "timestamp": _TURN_1_ISO}])

    assert out[0]["content"][0] == {"type": "text", "text": _TURN_1_STAMP}
    assert out[0]["content"][1:] == blocks


def test_ac1_a_zone_naive_stored_time_reads_as_utc() -> None:
    from personal_agent.orchestrator.time_anchor import stamp_replayed_turns

    out = stamp_replayed_turns(
        [{"role": "user", "content": "q", "timestamp": "2026-12-21T05:43:26"}]
    )
    assert out[0]["content"].startswith(_TURN_1_STAMP)


# ---------------------------------------------------------------------------
# AC-2 — a recalled conversation and a recalled entity show a date
# ---------------------------------------------------------------------------


def _render(items: list[dict[str, Any]]) -> str:
    from personal_agent.orchestrator.executor import _render_memory_section_with_ids

    text, _ids, _report = _render_memory_section_with_ids(items)
    return text


def test_ac2_a_recalled_conversation_shows_its_own_time() -> None:
    text = _render(
        [
            {
                "type": "episode",
                "conversation_id": "turn-a",
                "summary": "we compared two espresso machines",
                "timestamp": "2026-11-03T18:02:09+00:00",
            }
        ]
    )
    assert "2026-11-03 18:02 UTC" in text
    assert "we compared two espresso machines" in text


def test_ac2_a_recalled_entity_shows_the_dates_it_was_stored_with() -> None:
    text = _render(
        [
            {
                "type": "entity",
                "name": "Espresso",
                "entity_type": "CONCEPT",
                "description": "a coffee drink",
                "first_seen": "2026-10-01T09:00:00+00:00",
                "last_seen": datetime(2026, 11, 3, 18, 2, tzinfo=UTC),
            }
        ]
    )
    assert "first seen 2026-10-01" in text
    assert "last seen 2026-11-03" in text


def test_ac2_an_item_without_a_stored_time_shows_no_date_and_no_current_time() -> None:
    text = _render(
        [
            {"type": "entity", "name": "E", "entity_type": "C", "description": "d"},
            {"type": "episode", "conversation_id": "t", "summary": "s"},
        ]
    )
    today = datetime.now(UTC).strftime("%Y")
    assert "seen" not in text.split("Relevant Past Conversations")[0].split("Known Entities")[1]
    assert today not in text


def test_ac2_the_gateway_episode_payload_keeps_the_episode_time() -> None:
    from personal_agent.memory.proactive import _split_row_payloads

    payloads = _split_row_payloads(
        {
            "name": "Espresso",
            "entity_type": "CONCEPT",
            "description": "a coffee drink",
            "turn_id": "turn-a",
            "user_message": "tell me about espresso",
            "summary": "espresso talk",
            "timestamp_iso": "2026-11-03T18:02:09+00:00",
            "first_seen": "2026-10-01T09:00:00+00:00",
            "last_seen": "2026-11-03T18:02:09+00:00",
        }
    )
    by_kind = {kind: payload for kind, payload in payloads}
    assert by_kind["episode"]["timestamp"] == "2026-11-03T18:02:09+00:00"
    assert by_kind["entity"]["first_seen"] == "2026-10-01T09:00:00+00:00"
    assert by_kind["entity"]["last_seen"] == "2026-11-03T18:02:09+00:00"


@pytest.mark.asyncio
async def test_ac2_the_recall_adapter_carries_the_stored_entity_dates() -> None:
    from personal_agent.memory.models import EntityNode, MemoryQueryResult
    from personal_agent.memory.protocol import MemoryRecallQuery
    from personal_agent.memory.protocol_adapter import MemoryServiceAdapter

    service = MagicMock()
    service.query_memory = AsyncMock(
        return_value=MemoryQueryResult(
            entities=[
                EntityNode(
                    entity_id="Espresso",
                    name="Espresso",
                    entity_type="CONCEPT",
                    description="a coffee drink",
                    first_seen=datetime(2026, 10, 1, 9, 0, tzinfo=UTC),
                    last_seen=datetime(2026, 11, 3, 18, 2, tzinfo=UTC),
                )
            ]
        )
    )
    adapter = MemoryServiceAdapter(service)

    result = await adapter.recall(MemoryRecallQuery(entity_names=["Espresso"]), trace_id="t")

    entity = result.entities[0]
    assert entity["first_seen"] == "2026-10-01T09:00:00+00:00"
    assert entity["last_seen"] == "2026-11-03T18:02:00+00:00"


def test_ac2_an_entity_node_without_stored_dates_says_so_instead_of_claiming_now() -> None:
    from personal_agent.memory.service import _entity_node_from_record

    stored = _entity_node_from_record(
        {"name": "A", "first_seen": "2026-10-01T09:00:00+00:00", "last_seen": "2026-11-03T18:02:00"}
    )
    missing = _entity_node_from_record({"name": "B"})

    assert stored.dates_stored is True
    assert missing.dates_stored is False


# ---------------------------------------------------------------------------
# AC-3 — the cached prefix does not move; a replayed turn reads the same later
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac3_the_system_prompt_and_the_replayed_turn_are_the_same_on_a_later_turn() -> None:
    # Turn 2 and turn 3 run minutes apart, so a per-request time anywhere in the prefix, or a
    # "N min ago" part in a replayed turn, would make the two inputs differ.
    ctx_2 = _ctx("second question", datetime(2026, 12, 21, 5, 56, tzinfo=UTC))
    await _run_step_init(ctx_2, _history())
    system_2, messages_2 = await _model_input(ctx_2)

    history_3 = [
        *_history(),
        {
            "role": "user",
            "content": "second question",
            "timestamp": "2026-12-21T05:56:00+00:00",
            "trace_id": "t2",
        },
        {
            "role": "assistant",
            "content": "second answer",
            "timestamp": "2026-12-21T05:56:20+00:00",
            "trace_id": "t2",
        },
    ]
    ctx_3 = _ctx("third question", datetime(2026, 12, 21, 6, 41, tzinfo=UTC))
    await _run_step_init(ctx_3, history_3)
    system_3, messages_3 = await _model_input(ctx_3)

    assert system_2 == system_3
    assert system_2  # the prefix is not empty, so the equality means something
    # No clock reading of any turn sits in the static prefix.
    assert "2026-12-21" not in system_2
    # Turn 1 replays byte for byte as it did one turn earlier, and carries its time.
    assert messages_2[0] == messages_3[0]
    assert _TURN_1_STAMP in _text(messages_3[0])
    # Turn 2's own message replays with its time on turn 3 (it was the current message before).
    assert "[earlier turn, 2026-12-21 05:56 UTC]" in _text(messages_3[2])


def test_ac3_the_time_sentence_is_in_the_volatile_block_and_covers_earlier_turns() -> None:
    from personal_agent.orchestrator.prompts import render_current_datetime_block

    block = render_current_datetime_block(datetime(2026, 12, 21, 5, 56, tzinfo=UTC))
    assert "earlier turn" in block
    assert "memor" in block
    assert "UTC" in block
