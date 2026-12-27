"""FRE-1997 (stage 2) — a message that the owner sent during a turn, in the stored history.

The turn stores two user rows with one trace id: the owner's request, and the message that the
running turn read after a tool result (``mid_turn``). Three readers of ``session_history`` assumed
one user row for each trace: the exchange went to the second user row and replaced its text, the
question of a turn was the last user row, and a reader that has no exchange saw two user messages.
These tests pin the rule: each text appears one time, in the order that the owner sent it, for a
local reader and for a reader that gets the rows only.

The text is synthetic.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent.orchestrator.session_history import (
    MID_TURN_KEY,
    RetainedCall,
    StoredExchange,
    capture_sent_turn,
    load_history,
    pending_results,
    store_turn,
    withhold_history,
    without_replayed_exchanges,
)

_TRACE = "t0000000000000000000000000000001"
_FIRST = "Please read page a and tell me what it says."
_MID = "Also check the date on that page."
_ANSWER = "Page a says tea. The date is 2026-12-27."
_FENCE = f"<turn_context>\nDate of this turn: 2026-12-27\n</turn_context>\n\n{_FIRST}"
_LIMIT = 100_000


def _assistant(call_id: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "fetch_url",
                    "arguments": json.dumps({"url": "https://x.test/a"}),
                },
            }
        ],
    }


def _tool(call_id: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": "fetch_url",
        "content": "PAGE-A " * 3000,
    }


def _rows(*, answer: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"role": "user", "content": _FIRST, "trace_id": _TRACE},
        {
            "role": "user",
            "content": _MID,
            "trace_id": _TRACE,
            MID_TURN_KEY: True,
            "metadata": {"queued_message_ids": ["q1"]},
        },
    ]
    if answer:
        rows.append({"role": "assistant", "content": _ANSWER, "trace_id": _TRACE})
    return rows


def _rounds() -> list[list[RetainedCall]]:
    return [
        [RetainedCall("fetch_url", {"url": "https://x.test/a"}, "PAGE-A " * 3000, "call_a")],
        [RetainedCall("fetch_url", {"url": "https://x.test/a"}, "PAGE-A " * 3000, "call_b")],
    ]


def _sent_exchange() -> StoredExchange:
    """The turn as the last request sent it: user, round 1, the mid-turn message, round 2."""
    messages = [
        {"role": "user", "content": _FENCE},
        _assistant("call_a"),
        _tool("call_a"),
        {"role": "user", "content": _MID},
        _assistant("call_b"),
        _tool("call_b"),
    ]
    sent = capture_sent_turn(messages, 0)
    assert sent is not None
    # The capture stops at the mid-turn message: only round 1 is as sent.
    assert [m["role"] for m in sent.messages] == ["assistant", "tool"]
    exchange = store_turn(_rounds(), _TRACE, sent)
    assert exchange is not None
    return exchange


def _plain_exchange() -> StoredExchange:
    exchange = store_turn(_rounds(), _TRACE)
    assert exchange is not None
    return exchange


def _user_texts(messages: list[dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content")) for m in messages if m.get("role") == "user")


def _assert_each_once_in_order(messages: list[dict[str, Any]]) -> None:
    text = _user_texts(messages)
    assert text.count(_FIRST) == 1
    assert text.count(_MID) == 1
    assert text.index(_FIRST) < text.index(_MID)
    # The answer comes after both user texts.
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    answer = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "assistant" and m.get("content") == _ANSWER
    ]
    if answer:
        assert max(users) < answer[0]


@pytest.mark.parametrize("kind", ["sent", "plain", "none"])
def test_a_local_reader_gets_each_text_one_time_in_order(kind: str) -> None:
    """With the exchange stored as sent, in the plain form, or not at all."""
    exchanges = {"sent": [_sent_exchange()], "plain": [_plain_exchange()], "none": []}[kind]
    loaded = load_history(_rows(), exchanges, limit_tokens=_LIMIT)
    _assert_each_once_in_order(loaded.messages)
    if kind != "none":
        assert loaded.exchange_count == 1
        # The exchange sits between the owner's messages and the answer, whole.
        roles = [m["role"] for m in loaded.messages]
        assert roles.count("tool") == 2


def test_the_sent_form_replaces_the_first_row_only() -> None:
    """The sent user message (with its block) takes the place of the request, not of the mid-turn text."""
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=_LIMIT)
    users = [m for m in loaded.messages if m.get("role") == "user"]
    assert str(users[0]["content"]).startswith("<turn_context>")
    assert users[1]["content"] == _MID


def test_a_turn_that_ended_before_its_answer_is_whole_too() -> None:
    """The crash shape: both user rows are stored, the answer is not."""
    loaded = load_history(_rows(answer=False), [_sent_exchange()], limit_tokens=_LIMIT)
    text = _user_texts(loaded.messages)
    assert text.count(_FIRST) == 1
    assert text.count(_MID) == 1


@pytest.mark.parametrize("kind", ["sent", "plain", "none"])
def test_a_reader_that_gets_the_rows_only_sees_each_text_one_time(kind: str) -> None:
    """A paid model, a helper and the paid compressor read no kept result."""
    exchanges = {"sent": [_sent_exchange()], "plain": [_plain_exchange()], "none": []}[kind]
    loaded = load_history(_rows(), exchanges, limit_tokens=_LIMIT)
    rows_only = without_replayed_exchanges(loaded.messages)
    _assert_each_once_in_order(rows_only)
    assert not any(m.get("role") == "tool" for m in rows_only)
    # The same holds when a request index is known: the history is cut from the front only.
    cut = [*loaded.messages, {"role": "user", "content": "next question"}]
    removed = withhold_history(cut, len(cut) - 1, max_rows=20)
    assert removed >= 0
    _assert_each_once_in_order(cut[:-1])


def test_the_question_of_a_turn_is_the_request_not_the_mid_turn_message() -> None:
    """The short-version writer asks for the question of each trace. The first user row is it."""
    pending = pending_results(_rows(), [_plain_exchange()])
    assert pending
    assert all(item.question == _FIRST for item in pending)


def test_an_exchange_never_attaches_to_a_mid_turn_row() -> None:
    """The old reading took the second user row of the trace as the owner of the exchange."""
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=_LIMIT)
    kinds = [(m["role"], str(m.get("content"))[:12]) for m in loaded.messages]
    first_user = next(i for i, (role, _) in enumerate(kinds) if role == "user")
    last_tool = max(i for i, (role, _) in enumerate(kinds) if role == "tool")
    mid_user = next(i for i, m in enumerate(loaded.messages) if m.get("content") == _MID)
    assert first_user < last_tool < mid_user
