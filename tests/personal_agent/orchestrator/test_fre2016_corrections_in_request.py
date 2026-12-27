"""FRE-2016: a correction of the person reaches the next request of the conversation.

Real ``step_llm_call`` with a fake model. Invented data only. The statement and the value carry marker words
that no other text of the turn holds, so a leak into a log or a preview is found by a plain search.
"""

# ruff: noqa: D103

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import structlog

from personal_agent.config import settings
from personal_agent.fact_check import conversation_note as cn
from personal_agent.fact_check.conversation_note import DecidedItem
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import Dialect
from personal_agent.orchestrator import executor as ex
from personal_agent.orchestrator import session_history as sh
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.orchestrator.untrusted_channel import USER_CORRECTIONS_TOOL
from personal_agent.telemetry.trace import TraceContext

_FIXED_INSTANT = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
ITEM = "00000000-0000-4000-8000-0000000000a1"
STATEMENT = "The Zorblax Tower opened in 1887."
VALUE = "Quillfeather says it opened in 1889."
OWNER = UUID("00000000-0000-4000-8000-000000000042")


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Any:
    saved = (ex._tool_registry, ex._tool_execution_layer)
    yield
    ex._tool_registry, ex._tool_execution_layer = saved


def _item(decision: str = "corrected", value: str | None = VALUE, trace: str = "t1") -> DecidedItem:
    return DecidedItem(ITEM, trace, STATEMENT, decision, value)


def _llm() -> MagicMock:
    client = MagicMock()
    client.respond = AsyncMock(
        return_value={
            "content": "done",
            "tool_calls": [],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )
    client.model_configs = {}
    client.dialect_for_role.return_value = Dialect.LLAMACPP_QWEN
    return client


def _history(*traces: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for trace in traces:
        out.append({"role": "user", "content": f"question {trace}", "trace_id": trace})
        out.append({"role": "assistant", "content": f"answer {trace}", "trace_id": trace})
    return out


async def _turn(
    history: list[dict[str, Any]],
    decisions: tuple[DecidedItem, ...],
    *,
    trace: str = "t2",
    question: str = "and now?",
) -> tuple[list[dict[str, Any]], ExecutionContext]:
    """Run the first call of one turn. Return the messages that the model got and the context."""
    ctx = ExecutionContext(
        session_id="sess-2016",
        trace_id=trace,
        user_message=question,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[*copy.deepcopy(history), {"role": "user", "content": question}],
    )
    ctx.fact_decisions = decisions
    ctx.turn_started_at = (
        _FIXED_INSTANT  # the fence holds the time: a fixed clock keeps requests equal
    )
    client = _llm()
    ex._tool_registry = None
    with (
        patch("personal_agent.orchestrator.skills.assemble_skill_catalog", return_value=""),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
    ):
        await ex.step_llm_call(ctx, MagicMock(), TraceContext.new_trace())
    return list(client.respond.await_args.kwargs["messages"]), ctx


def _notes(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m.get("name") == USER_CORRECTIONS_TOOL]


def _answered(request: list[dict[str, Any]], trace: str) -> list[dict[str, Any]]:
    """The history of the next turn: the last request, the answer of the turn."""
    return [*request, {"role": "assistant", "content": f"answer {trace}", "trace_id": trace}]


@pytest.mark.asyncio
async def test_ac1_the_next_request_holds_one_note_after_the_user_message_and_nothing_earlier_moves() -> (
    None
):
    history = _history("t1")
    before, _ = await _turn(history, ())
    after, _ = await _turn(history, (_item(),))
    assert not _notes(before)
    notes = _notes(after)
    assert len(notes) == 1
    # Every message of the request without the note is byte-equal in the request with it.
    assert after[: len(before)] == before
    assert len(after) == len(before) + 2
    # The exchange sits after the user message of the turn and after the memory exchange.
    user_at = max(i for i, m in enumerate(after) if m["role"] == "user")
    assert after.index(notes[0]) > user_at
    assert after[-2]["tool_calls"][0]["function"]["name"] == USER_CORRECTIONS_TOOL
    assert STATEMENT in notes[0]["content"] and VALUE in notes[0]["content"]
    # The words are not in the text of the user message.
    assert "Quillfeather" not in str(after[user_at]["content"])


@pytest.mark.asyncio
async def test_ac2_the_turn_after_adds_no_note_and_extends_the_request_byte_for_byte() -> None:
    first, _ = await _turn(_history("t1"), (_item(),))
    second, _ = await _turn(_answered(first, "t2"), (_item(),), trace="t3")
    assert len(_notes(second)) == 1, "only the note of the first turn"
    assert second[: len(first)] == first
    assert second[len(first)]["role"] == "assistant"  # the answer, then the new question
    assert second[len(first) + 1]["role"] == "user"


@pytest.mark.asyncio
async def test_ac2_the_stored_note_replays_byte_equal_in_a_fresh_process() -> None:
    """The sent turn is stored, the history is loaded again from the rows, and the note has the same bytes."""
    settings.conversation_keep_tool_results = True
    try:
        request, ctx = await _turn(_history("t1"), (_item(),))
        sent = sh.capture_sent_turn(request, len(_history("t1")))
        assert sent is not None
        exchange = sh.store_turn([], "t2", sent)
        assert exchange is not None and exchange.sent_complete
    finally:
        settings.conversation_keep_tool_results = False
    stored = json.loads(json.dumps(exchange.messages))  # what Postgres returns
    fresh = sh.StoredExchange("t2", tuple(stored), exchange.tokens)
    rows = [*_history("t1"), *_history("t2")]
    loaded = sh.load_history(rows, [fresh], limit_tokens=500_000).messages
    original = _notes(request)[0]["content"]
    assert [m["content"] for m in _notes(loaded)] == [original]
    # And the turn after that, in a process that knows nothing, adds no note.
    again, _ = await _turn(loaded, (_item(),), trace="t3")
    assert len(_notes(again)) == 1


@pytest.mark.asyncio
async def test_ac3_a_second_value_gives_a_new_note_and_a_withdrawal_follows_a_note_in_view() -> (
    None
):
    first, _ = await _turn(_history("t1"), (_item(),))
    second, _ = await _turn(_answered(first, "t2"), (_item(value="A newer value."),), trace="t3")
    new = _notes(second)
    assert len(new) == 2 and "A newer value." in new[1]["content"]
    assert "Quillfeather" not in new[1]["content"]
    for decision in ("kept", "open", "unimportant"):
        third, _ = await _turn(_answered(first, "t2"), (_item(decision, None),), trace="t3")
        assert len(_notes(third)) == 2, decision
        assert "withdrew the correction" in _notes(third)[1]["content"]
        assert "Quillfeather" not in _notes(third)[1]["content"]


@pytest.mark.asyncio
async def test_ac3_no_withdrawal_note_without_a_correction_note_in_view() -> None:
    plain, _ = await _turn(_history("t1"), ())
    for decision in ("kept", "open", "unimportant"):
        request, _ = await _turn(_history("t1"), (_item(decision, None),))
        assert request == plain


@pytest.mark.asyncio
async def test_ac4_no_decisions_or_an_answer_out_of_view_sends_the_request_of_today() -> None:
    plain, _ = await _turn(_history("t1"), ())
    gone, _ = await _turn(_history("t1"), (_item(trace="not-in-this-conversation"),))
    assert gone == plain


@pytest.mark.asyncio
async def test_ac4_the_reads_are_off_for_a_probe_turn_and_with_the_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boom = AsyncMock(side_effect=AssertionError("no read may happen"))
    monkeypatch.setattr("personal_agent.fact_check.store.decided_items", boom)
    ctx = ExecutionContext(
        session_id="00000000-0000-4000-8000-000000000007",
        trace_id="t",
        user_message="x",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[],
    )
    ctx.user_id = OWNER
    monkeypatch.setattr(settings, "fact_check_enabled", False)
    assert await ex._load_fact_decisions(ctx) == ()
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    ctx.probe_turn = True
    assert await ex._load_fact_decisions(ctx) == ()
    ctx.probe_turn = False
    ctx.session_id = "not-a-uuid"  # no durable session
    assert await ex._load_fact_decisions(ctx) == ()
    boom.assert_not_awaited()


@pytest.mark.asyncio
async def test_ac4_the_read_asks_for_the_conversation_and_the_user_of_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[UUID, UUID]] = []

    async def decided(user_id: UUID, session_id: UUID) -> list[DecidedItem]:
        asked.append((user_id, session_id))
        return [_item()]

    monkeypatch.setattr("personal_agent.fact_check.store.decided_items", decided)
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    sid = UUID("00000000-0000-4000-8000-000000000007")
    ctx = ExecutionContext(
        session_id=str(sid),
        trace_id="t",
        user_message="x",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[],
    )
    ctx.user_id = OWNER
    assert await ex._load_fact_decisions(ctx) == (_item(),)
    assert asked == [(OWNER, sid)]


@pytest.mark.asyncio
async def test_ac9_a_failed_read_never_fails_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(user_id: UUID, session_id: UUID) -> list[DecidedItem]:
        raise RuntimeError(f"database down while reading {STATEMENT}")

    monkeypatch.setattr("personal_agent.fact_check.store.decided_items", down)
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    ctx = ExecutionContext(
        session_id="00000000-0000-4000-8000-000000000007",
        trace_id="t",
        user_message="x",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[],
    )
    ctx.user_id = OWNER
    with structlog.testing.capture_logs() as logs:
        assert await ex._load_fact_decisions(ctx) == ()
    assert [e["event"] for e in logs] == ["fact_decisions_load_failed"]
    assert STATEMENT not in str(logs), "the log holds the type of the error, never its text"
    # The turn itself runs on, with the request of before.
    plain, _ = await _turn(_history("t1"), ())
    assert not _notes(plain)


@pytest.mark.asyncio
async def test_ac5_no_log_event_holds_the_statement_or_the_value() -> None:
    with structlog.testing.capture_logs() as logs:
        request, _ = await _turn(_history("t1"), (_item(),))
    assert _notes(request), "the control: the note was sent"
    text = json.dumps(logs, default=str)
    for word in ("Zorblax", "Quillfeather", STATEMENT, VALUE):
        assert word not in text, word
    previews = [e for e in logs if e["event"] == "llm_call_messages_debug"]
    assert previews, "the control: the preview event ran"
    assert any(p["content_preview"] is None for e in previews for p in e["messages_preview"])


@pytest.mark.asyncio
async def test_ac6_a_hard_compaction_keeps_the_note_verbatim_and_a_later_turn_has_it_in_view() -> (
    None
):
    from tests.personal_agent.orchestrator import test_within_turn_compaction as wtc

    request_note = cn.note_text([_item()], _history("t1")) or ""
    from personal_agent.orchestrator.untrusted_channel import (
        harness_call_id,
        harness_tool_exchange,
        user_corrections_result,
    )

    note_call_id = harness_call_id("cor", "trace-1863")
    exchange = harness_tool_exchange(
        call_id=note_call_id,
        tool_name=USER_CORRECTIONS_TOOL,
        content=user_corrections_result(request_note),
    )
    messages = wtc._turn(rounds=0)
    messages.extend(exchange)
    for i in range(14):
        messages.extend(wtc._round(i, result_words=5000))
    ctx = wtc._ctx(messages)
    token = wtc.set_current_selection({"primary": wtc._LOCAL_KEY})
    try:
        client, _, summarise = await wtc._run(ctx)
    finally:
        wtc.reset_current_selection(token)
    sent = wtc._sent(client)
    assert summarise.await_count == 1, "the control: the compaction ran"
    kept = [m for m in sent if m.get("name") == USER_CORRECTIONS_TOOL]
    assert len(kept) == 1 and kept[0]["content"] == exchange[1]["content"]
    assert request_note not in str(summarise.await_args.args[0])
    wtc._assert_pairs_whole(sent)
    # The compaction rewrote the messages of this turn, so the turn is not stored as it was sent.
    assert ctx.turn_rewritten is True
    # The next turn builds its history from the stored rows, not from this compacted list: it has no
    # note in view, and it writes the correction again.
    rows = [*_history("t1"), *_history("t2")]
    later = sh.load_history(rows, [], limit_tokens=500_000).messages
    assert not _notes(later)
    again, _ = await _turn(later, (_item(),), trace="t3")
    assert len(_notes(again)) == 1 and VALUE in _notes(again)[0]["content"]
