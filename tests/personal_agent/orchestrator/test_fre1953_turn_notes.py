"""FRE-1953 — notes: the filter and the history form that the model reads.

The history form is a pure function of the stored message. The tests pin its exact bytes, and
they show that an earlier turn renders to the same bytes in every later request (the local
prompt cache keeps its prefix).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent.orchestrator.executor import _validate_and_fix_conversation_roles
from personal_agent.orchestrator.time_anchor import stamp_replayed_turns
from personal_agent.orchestrator.turn_notes import (
    NOTE_SEPARATOR,
    clean_note_text,
    history_with_turn_notes,
)

# ── the text filter ──────────────────────────────────────────────────────


def test_plain_text_is_kept_and_stripped() -> None:
    assert clean_note_text("  I will check the file first.\n") == "I will check the file first."


def test_think_blocks_never_become_a_note() -> None:
    text = "<think>the owner wants x</think>I will look at the logs."
    assert clean_note_text(text) == "I will look at the logs."


def test_an_unclosed_think_block_takes_the_rest_with_it() -> None:
    assert clean_note_text("Checking now. <think>and then I should") == "Checking now."


def test_tool_call_markup_is_not_a_note() -> None:
    text = 'Let me search.\n<tool_call>{"name": "web_search", "arguments": {}}</tool_call>'
    assert clean_note_text(text) == "Let me search."


def test_a_reply_of_only_markup_leaves_nothing() -> None:
    assert clean_note_text("<tool_call>web_search") == ""
    assert clean_note_text('[TOOL_REQUEST]{"name": "x"}[END_TOOL_REQUEST]') == ""


def test_an_unclosed_request_tag_and_control_tokens_are_removed() -> None:
    assert clean_note_text('One moment.<|im_end|> [TOOL_REQUEST]{"na') == "One moment."


# ── the history form ─────────────────────────────────────────────────────


def _stored(content: str, *notes: str, trace: str = "t") -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "trace_id": trace,
        "timestamp": "2026-12-23T10:00:00+00:00",
    }
    if notes:
        message["notes"] = [{"text": n, "tools_before": i} for i, n in enumerate(notes)]
    return message


def test_the_wire_form_is_the_notes_then_the_answer_joined_by_a_blank_line() -> None:
    stored = _stored("It is not installed.", "I will check the tool.", "Trying the other path.")

    (rendered,) = history_with_turn_notes([stored])

    assert rendered["content"] == (
        "I will check the tool.\n\nTrying the other path.\n\nIt is not installed."
    )
    assert NOTE_SEPARATOR == "\n\n"
    assert "notes" not in rendered


def test_one_stored_message_stays_one_history_message() -> None:
    stored = [{"role": "user", "content": "q"}, _stored("a", "n1", "n2")]

    assert len(history_with_turn_notes(stored)) == len(stored)


def test_a_message_without_notes_is_the_same_object() -> None:
    plain = _stored("answer")
    user = {"role": "user", "content": "q"}

    assert history_with_turn_notes([user, plain]) == [user, plain]
    assert history_with_turn_notes([user, plain])[1] is plain


def test_the_input_is_not_changed_and_a_second_pass_changes_nothing() -> None:
    stored = _stored("answer", "note")
    before = json.dumps(stored, sort_keys=True)

    once = history_with_turn_notes([stored])
    twice = history_with_turn_notes(once)

    assert json.dumps(stored, sort_keys=True) == before
    assert twice == once


def test_a_turn_with_notes_and_no_answer_keeps_the_notes() -> None:
    (rendered,) = history_with_turn_notes([_stored("", "I started on it.")])

    assert rendered["content"] == "I started on it."


def test_malformed_notes_are_skipped_and_never_raise() -> None:
    stored = _stored("answer")
    stored["notes"] = [None, 5, {"text": 7}, {"text": "  "}, {"text": "kept"}, "x"]

    (rendered,) = history_with_turn_notes([stored])

    assert rendered["content"] == "kept\n\nanswer"
    stored["notes"] = "not a list"
    (rendered,) = history_with_turn_notes([stored])
    assert rendered["content"] == "answer"


def test_a_block_content_is_left_alone() -> None:
    stored = _stored("x", "note")
    stored["content"] = [{"type": "text", "text": "blocks"}]

    (rendered,) = history_with_turn_notes([stored])

    assert rendered["content"] == [{"type": "text", "text": "blocks"}]


def _request_bytes(stored: list[dict[str, Any]], *, new_user: str) -> list[str]:
    """What the model gets for a history: each message as the request builder serialises it."""
    messages = stamp_replayed_turns(history_with_turn_notes(stored))
    messages = [*messages, {"role": "user", "content": new_user}]
    fixed = _validate_and_fix_conversation_roles(messages)
    return [json.dumps({"role": m["role"], "content": m["content"]}) for m in fixed]


def test_an_earlier_turn_has_the_same_bytes_in_every_later_request() -> None:
    """The prompt cache holds: the prefix of turn N is unchanged byte for byte in turn N+1, N+2."""
    turn_1 = [
        {"role": "user", "content": "one", "timestamp": "2026-12-23T09:00:00+00:00"},
        _stored("Answer one.", "Looking it up.", "Second look."),
    ]
    turn_2 = [
        {"role": "user", "content": "two", "timestamp": "2026-12-23T09:05:00+00:00"},
        _stored("Answer two.", "Checking two."),
    ]
    first = _request_bytes(turn_1, new_user="two")
    second = _request_bytes([*turn_1, *turn_2], new_user="three")
    third = _request_bytes([*turn_1, *turn_2, {"role": "user", "content": "three"}], new_user="x")

    assert second[: len(first) - 1] == first[:-1]  # all of turn 1, up to the new user message
    assert third[: len(second) - 1] == second[:-1]
    assert "Looking it up.\\n\\nSecond look.\\n\\nAnswer one." in first[1]


def test_the_extra_input_of_the_first_later_turn_is_only_the_notes() -> None:
    """Against today: the same history, and the notes plus the separators on top."""
    notes = ("Looking it up.", "Second look.")
    stored = [{"role": "user", "content": "one"}, _stored("Answer one.", *notes)]
    without = [{"role": "user", "content": "one"}, _stored("Answer one.")]

    with_len = sum(len(m["content"]) for m in history_with_turn_notes(stored))
    without_len = sum(len(m["content"]) for m in history_with_turn_notes(without))

    assert with_len - without_len == sum(len(n) for n in notes) + 2 * len(NOTE_SEPARATOR)


@pytest.mark.parametrize(
    "notes", [("note-1",), ("note-1", "note-2"), ("note-1", "note-2", "note-3")]
)
def test_every_note_is_sent_once(notes: tuple[str, ...]) -> None:
    (rendered,) = history_with_turn_notes([_stored("final", *notes)])

    for note in notes:
        assert rendered["content"].count(note) == 1


# ── the request of a real turn ───────────────────────────────────────────


async def _model_messages(history: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    """Run ``step_init`` and ``step_llm_call`` for one turn and return what the model got."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock, patch

    import personal_agent.orchestrator.executor as ex
    from personal_agent.config import settings
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator.channels import Channel
    from personal_agent.orchestrator.session import SessionManager
    from personal_agent.orchestrator.types import ExecutionContext
    from personal_agent.telemetry.trace import TraceContext

    ctx = ExecutionContext(
        session_id="sess-1953",
        trace_id="trace-1953",
        user_message=message,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        gateway_output=None,
    )
    ctx.turn_started_at = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    manager = SessionManager()
    manager.create_session(Mode.NORMAL, Channel.CHAT, session_id=ctx.session_id)
    manager.update_session(ctx.session_id, messages=history)
    with patch.object(settings, "enable_memory_graph", False):
        await ex.step_init(
            ctx, manager, TraceContext(trace_id="trace-1953", session_id="sess-1953")
        )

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
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    with (
        patch.object(ex, "_tool_registry", None),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
    ):
        await ex.step_llm_call(ctx, session, TraceContext.new_trace())
    sent: list[dict[str, Any]] = client.respond.call_args.kwargs["messages"]
    # The list is the turn's own, and the stand-in reply is appended to it: keep up to the request.
    last_user = max(i for i, m in enumerate(sent) if m["role"] == "user")
    return [dict(m) for m in sent[: last_user + 1]]


def _body(message: dict[str, Any]) -> str:
    content = message["content"]
    return content if isinstance(content, str) else json.dumps(content)


@pytest.mark.asyncio
async def test_the_model_reads_the_notes_of_an_earlier_turn_once_and_in_order() -> None:
    history = [
        {"role": "user", "content": "one", "timestamp": "2026-12-23T09:00:00+00:00"},
        _stored("It is not installed.", "I will check the tool.", "Trying the other path."),
    ]

    sent = await _model_messages(history, "two")

    replies = [m for m in sent if m["role"] == "assistant"]
    assert [_body(m) for m in replies] == [
        "I will check the tool.\n\nTrying the other path.\n\nIt is not installed."
    ]
    assert len([m for m in sent if m["role"] == "user"]) == 2  # no extra rows: the window is intact


@pytest.mark.asyncio
async def test_the_request_of_the_next_turn_repeats_the_bytes_of_the_turn_before() -> None:
    first_turn = [
        {"role": "user", "content": "one", "timestamp": "2026-12-23T09:00:00+00:00"},
        _stored("Answer one.", "Looking it up."),
    ]
    second_turn = [
        {"role": "user", "content": "two", "timestamp": "2026-12-23T09:10:00+00:00"},
        _stored("Answer two.", "Checking two.", "Second look."),
    ]

    sent_two = await _model_messages(first_turn, "two")
    sent_three = await _model_messages([*first_turn, *second_turn], "three")

    prefix = [json.dumps(m, sort_keys=True) for m in sent_two[:-1]]  # all but the new request
    assert [json.dumps(m, sort_keys=True) for m in sent_three[: len(prefix)]] == prefix
