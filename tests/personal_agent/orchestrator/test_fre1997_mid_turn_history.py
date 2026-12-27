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


def _request() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": _FENCE},
        _assistant("call_a"),
        _tool("call_a"),
        {"role": "user", "content": _MID},
        _assistant("call_b"),
        _tool("call_b"),
    ]


def _sent_exchange(noted: tuple[str, ...] = ()) -> StoredExchange:
    """The turn as the last request sent it: user, round 1, the mid-turn message, round 2."""
    sent = capture_sent_turn(_request(), 0, noted, (_MID,))
    assert sent is not None
    # The capture keeps the place of the mid-turn message among the rounds.
    assert [m["role"] for m in sent.messages] == ["assistant", "tool", "user", "assistant", "tool"]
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


def _shape(messages: list[dict[str, Any]]) -> list[str]:
    """The order of the history: u(ser), m(id-turn message), a(ssistant with calls), t(ool), A(nswer)."""
    out: list[str] = []
    for m in messages:
        if m["role"] == "tool":
            out.append("t")
        elif m["role"] == "assistant":
            out.append("a" if m.get("tool_calls") else "A")
        else:
            out.append("m" if m.get("content") == _MID else "u")
    return out


def test_the_exchange_keeps_the_mid_turn_message_at_its_place() -> None:
    """The next turn reads: request, round 1, the message, round 2, answer. Not the message last."""
    exchange = _sent_exchange()
    assert exchange.sent_complete
    loaded = load_history(_rows(), [exchange], limit_tokens=_LIMIT)
    assert _shape(loaded.messages) == ["u", "a", "t", "m", "a", "t", "A"]
    _assert_each_once_in_order(loaded.messages)
    # The stored text of the exchange is the row, not a second copy.
    assert _user_texts(loaded.messages).count(_MID) == 1


def test_a_prefix_of_the_sent_request_is_a_prefix_of_the_next_one() -> None:
    """The bytes of the rounds before and after the message are those that the turn sent."""
    sent_request = _request()
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=_LIMIT)
    got = [(m["role"], m.get("content")) for m in loaded.messages[:-1]]
    want = [(m["role"], m.get("content")) for m in sent_request]
    assert [r for r, _ in got] == [r for r, _ in want]
    assert got[0] == want[0]  # the request with its block, as it was sent
    assert got[3] == want[3]  # the mid-turn message, byte for byte


def test_a_round_that_is_not_kept_as_sent_ends_the_sent_form_and_the_rest_follows_in_order() -> (
    None
):
    """Round 2 carries a note of the harness: it is stored plain, after the message."""
    exchange = _sent_exchange(noted=("call_b",))
    assert not exchange.sent_complete
    loaded = load_history(_rows(), [exchange], limit_tokens=_LIMIT)
    assert _shape(loaded.messages) == ["u", "a", "t", "m", "a", "t", "A"]
    _assert_each_once_in_order(loaded.messages)


def test_a_message_after_an_unkept_round_follows_the_exchange_and_shows_once() -> None:
    """Round 1 is not kept as sent, so the message is not in the exchange: the row stands alone."""
    exchange = _sent_exchange(noted=("call_a",))
    loaded = load_history(_rows(), [exchange], limit_tokens=_LIMIT)
    assert _shape(loaded.messages) == ["u", "a", "t", "a", "t", "m", "A"]
    _assert_each_once_in_order(loaded.messages)


def test_with_no_exchange_the_row_alone_is_enough() -> None:
    """With no exchange the row alone is enough."""
    loaded = load_history(_rows(), [], limit_tokens=_LIMIT)
    assert _shape(loaded.messages) == ["u", "m", "A"]


def test_after_an_eviction_the_message_keeps_its_place_and_shows_once() -> None:
    """The limit turns old results into stubs. The text of the message is not one of them."""
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=9_000)
    assert loaded.newly_evicted
    assert _shape(loaded.messages) == ["u", "a", "t", "m", "a", "t", "A"]
    _assert_each_once_in_order(loaded.messages)


def test_a_reader_with_rows_only_gets_the_message_after_the_request_and_before_the_answer() -> None:
    """A reader with rows only gets the message after the request and before the answer."""
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=_LIMIT)
    rows_only = without_replayed_exchanges(loaded.messages)
    assert _shape(rows_only) == ["u", "m", "A"]


def test_the_replayed_message_is_not_stamped_with_a_time() -> None:
    """A stamp line would change the bytes that the turn sent after the first request."""
    from personal_agent.orchestrator.time_anchor import stamp_replayed_turns

    rows = [{**r, "timestamp": "2026-12-27T10:00:00+00:00"} for r in _rows()]
    stamped = stamp_replayed_turns(rows)
    mid = next(m for m in stamped if m.get(MID_TURN_KEY) is True)
    assert mid["content"] == _MID
    assert stamped[0]["content"].startswith("[earlier turn")


def test_an_exchange_never_attaches_to_a_mid_turn_row() -> None:
    """The old reading took the second user row of the trace as the owner of the exchange."""
    loaded = load_history(_rows(), [_sent_exchange()], limit_tokens=_LIMIT)
    users = [m for m in loaded.messages if m["role"] == "user"]
    assert str(users[0]["content"]).startswith("<turn_context>")
    assert users[1]["content"] == _MID
