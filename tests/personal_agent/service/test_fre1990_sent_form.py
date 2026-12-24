"""FRE-1990 (PR 2) — a turn is stored as it was sent.

The local server keeps the prompt of the last request. A later request reuses it up to the first
byte that differs. With the switch on, the stored turn keeps the user message of the turn (with
its block), the reasoning and the results exactly as the last request sent them, so the prefix of
the next request is that request. These tests pin the rules of the stored form. The proof against
the real orchestrator is in ``tests/scripts/test_fre1990_sent_form_flow.py``.

The text is synthetic.
"""

from __future__ import annotations

import json
from typing import Any

from personal_agent.llm_client.litellm_client import declared_chat_template_kwargs
from personal_agent.orchestrator.prompts import render_current_datetime_block
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    PLAIN_CONTENT_KEY,
    REPLAY_HEADER,
    RetainedCall,
    SentTurn,
    StoredExchange,
    capture_sent_turn,
    evict_replayed_results,
    load_history,
    store_turn,
    withhold_history,
    without_replayed_exchanges,
)
from personal_agent.orchestrator.time_anchor import stamp_replayed_turns
from personal_agent.orchestrator.untrusted_channel import MEMORY_RECALL_TOOL

_FENCE = "<turn_context>\nDate of this turn: 2026-12-24\n</turn_context>\n\nWhat is the page about?"
_THOUGHT = "I will fetch the page first. " * 40


def _assistant(call_id: str, name: str, arguments: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": extra.pop("content", ""),
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
                "index": 0,
            }
        ],
        **extra,
    }


def _tool(call_id: str, name: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


def _turn_messages() -> list[dict[str, Any]]:
    """The messages of a turn as the last request sent them: user, memory, two rounds."""
    return [
        {"role": "user", "content": _FENCE},
        _assistant("mem_1", MEMORY_RECALL_TOOL, {}),
        _tool("mem_1", MEMORY_RECALL_TOOL, "Recalled: the owner likes tea."),
        _assistant(
            "call_t0_0_a",
            "fetch_url",
            {"url": "https://example.org/a"},
            content="Reading page a.",
            reasoning_content=_THOUGHT,
        ),
        _tool("call_t0_0_a", "fetch_url", "PAGE-A " * 200),
        _assistant(
            "call_t1_0_b",
            "fetch_url",
            {"url": "https://example.org/b"},
            reasoning_content=_THOUGHT,
        ),
        _tool("call_t1_0_b", "fetch_url", "PAGE-B " * 200),
    ]


def _rounds() -> list[list[RetainedCall]]:
    return [
        [
            RetainedCall(
                "fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 200, "call_t0_0_a"
            )
        ],
        [
            RetainedCall(
                "fetch_url", {"url": "https://example.org/b"}, "PAGE-B " * 200, "call_t1_0_b"
            )
        ],
    ]


def _sent() -> SentTurn:
    messages = _turn_messages()
    sent = capture_sent_turn(messages, 0)
    assert sent is not None
    return sent


def _rows(trace: str, notes: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    answer: dict[str, Any] = {"role": "assistant", "content": "It is about tea.", "trace_id": trace}
    if notes:
        answer["notes"] = notes
    return [
        {"role": "user", "content": "What is the page about?", "trace_id": trace},
        answer,
    ]


class TestCapture:
    """What the capture takes from the messages of the turn."""

    def test_it_takes_the_user_message_and_every_round_up_to_the_last_result(self) -> None:
        """The answer and anything after the last tool result stay out."""
        messages = [*_turn_messages(), {"role": "assistant", "content": "The answer."}]
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        assert sent.user == _FENCE
        assert [m["role"] for m in sent.messages] == [
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
            "tool",
        ]

    def test_a_harness_note_as_a_user_message_ends_the_capture(self) -> None:
        """The bytes after a note differ from what a later request sends."""
        messages = [
            *_turn_messages()[:5],
            {"role": "user", "content": "Be brief."},
            *_turn_messages()[5:],
        ]
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        assert len(sent.messages) == 4

    def test_a_user_message_without_the_block_is_not_captured(self) -> None:
        """A message that does not open with the block is not the form of the executor."""
        assert capture_sent_turn([{"role": "user", "content": "Hello"}], 0) is None
        assert capture_sent_turn(_turn_messages(), None) is None
        assert capture_sent_turn([{"role": "user", "content": [{"type": "text"}]}], 0) is None


class TestStoredForm:
    """``store_turn`` with the sent turn."""

    def test_the_user_message_comes_first_and_the_memory_exchange_is_kept(self) -> None:
        """The memory exchange sits between the user message and the first round, as sent."""
        exchange = store_turn(_rounds(), "trace-1", _sent())
        assert exchange is not None
        assert exchange.sent_user == _FENCE
        names = [
            call["function"]["name"] for m in exchange.body for call in m.get("tool_calls") or []
        ]
        assert names == [MEMORY_RECALL_TOOL, "fetch_url", "fetch_url"]

    def test_text_and_reasoning_are_stored_as_sent(self) -> None:
        """The text before a call and the reasoning of the round stay with the message."""
        exchange = store_turn(_rounds(), "trace-1", _sent())
        assert exchange is not None
        first_round = [m for m in exchange.body if m["role"] == "assistant"][1]
        assert first_round["content"] == "Reading page a."
        assert first_round["reasoning_content"] == _THOUGHT

    def test_the_ids_are_rewritten_and_the_results_stay_whole(self) -> None:
        """No id of the executor is stored, and a result has no header in the stored form."""
        exchange = store_turn(_rounds(), "trace-1", _sent())
        assert exchange is not None
        ids = [c["id"] for m in exchange.body for c in m.get("tool_calls") or []]
        assert len(set(ids)) == 3 and all(i.startswith("call_") for i in ids)
        assert not any("call_t0" in i or "mem_1" in i for i in ids)
        assert [m["content"] for m in exchange.body if m["role"] == "tool"][1] == "PAGE-A " * 200

    def test_a_call_that_is_not_retained_ends_the_exact_form(self) -> None:
        """The group of a call that the tool does not keep is not stored, and nothing after it."""
        messages = _turn_messages()
        messages[5] = _assistant("call_t1_0_b", "search_logs", {"action": "search"})
        messages[6] = _tool("call_t1_0_b", "search_logs", "LOG-LINE " * 50)
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        exchange = store_turn(_rounds()[:1], "trace-1", sent)
        assert exchange is not None
        assert "LOG-LINE" not in json.dumps(exchange.messages)
        assert len([m for m in exchange.body if m["role"] == "tool"]) == 2

    def test_a_retained_call_after_the_cut_follows_in_the_plain_form(self) -> None:
        """It keeps its result, with the replay header, and no reasoning."""
        messages = _turn_messages()
        messages[3] = _assistant("call_t0_0_a", "search_logs", {"action": "search"})
        messages[4] = _tool("call_t0_0_a", "search_logs", "LOG-LINE")
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        exchange = store_turn(_rounds()[1:], "trace-1", sent)
        assert exchange is not None
        loaded = load_history(_rows("trace-1"), [exchange], limit_tokens=100_000).messages
        results = [m["content"] for m in loaded if m["role"] == "tool"]
        assert results[0].startswith("Recalled")
        assert results[1].startswith(REPLAY_HEADER)
        assert not any("reasoning_content" in m for m in loaded if m["role"] == "assistant")

    def test_a_turn_with_no_retained_call_is_stored_for_its_block(self) -> None:
        """A plain turn keeps its user message and its memory exchange."""
        messages = _turn_messages()[:3]
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        exchange = store_turn([], "trace-plain", sent)
        assert exchange is not None
        assert exchange.sent_user == _FENCE and len(exchange.body) == 2

    def test_a_turn_with_nothing_to_keep_stores_only_its_user_message(self) -> None:
        """No tool message at all: the exchange holds the user message alone and is valid."""
        sent = capture_sent_turn(_turn_messages()[:1], 0)
        assert sent is not None
        exchange = store_turn([], "trace-bare", sent)
        assert exchange is not None and exchange.body == ()
        loaded = load_history(_rows("trace-bare"), [exchange], limit_tokens=100_000).messages
        assert [m["content"] for m in loaded][0] == _FENCE
        assert loaded[1]["content"] == "It is about tea."

    def test_the_secret_filter_runs_over_text_and_reasoning(self) -> None:
        """A key in the reasoning does not reach the store."""
        messages = _turn_messages()
        messages[3]["reasoning_content"] = "The key is sk-ant-api03-" + "A" * 40
        sent = capture_sent_turn(messages, 0)
        assert sent is not None
        exchange = store_turn(_rounds(), "trace-1", sent)
        assert exchange is not None
        assert "sk-ant-api03-" + "A" * 40 not in json.dumps(exchange.messages)

    def test_without_the_sent_turn_the_form_is_the_plain_one(self) -> None:
        """The call with two arguments gives what it gave before."""
        exchange = store_turn(_rounds(), "trace-1")
        assert exchange is not None
        assert exchange.sent_user is None
        assert all("reasoning_content" not in m for m in exchange.messages)


class TestReplay:
    """The history that a later turn starts from."""

    def _history(self, limit: int = 100_000, notes: list[dict[str, Any]] | None = None) -> Any:
        exchange = store_turn(_rounds(), "trace-1", _sent())
        assert exchange is not None
        return load_history(_rows("trace-1", notes), [exchange], limit_tokens=limit)

    def test_the_replay_has_the_bytes_of_the_sent_request(self) -> None:
        """User message, memory exchange and both rounds, then the answer. No header, no stamp."""
        history = self._history().messages
        sent = _turn_messages()
        assert history[0]["content"] == sent[0]["content"]
        for stored, original in zip(history[1:7], sent[1:], strict=True):
            assert stored["role"] == original["role"]
            assert stored["content"] == original["content"]
            assert stored.get("reasoning_content") == original.get("reasoning_content")
            if original.get("tool_calls"):
                assert [c["function"] for c in stored["tool_calls"]] == [
                    c["function"] for c in original["tool_calls"]
                ]
        assert history[7]["content"] == "It is about tea."

    def test_the_time_stamp_does_not_touch_a_sent_user_message(self) -> None:
        """The block holds the time of its turn. A stamp line would change the bytes."""
        history = self._history().messages
        history[0]["timestamp"] = "2026-12-24T10:00:00+00:00"
        assert stamp_replayed_turns(history)[0]["content"] == _FENCE

    def test_the_notes_of_an_exact_turn_are_not_added_to_the_answer_again(self) -> None:
        """The text before a call is in the exchange. The answer row keeps its own text."""
        history = self._history(notes=[{"text": "Reading page a."}]).messages
        assert "notes" not in history[-1]

    def test_a_reader_without_the_right_gets_the_stored_user_text(self) -> None:
        """A helper reads the user text, with no block, and no exchange."""
        history = self._history().messages
        plain = without_replayed_exchanges(history)
        assert [m["content"] for m in plain] == ["What is the page about?", "It is about tea."]
        assert all(PLAIN_CONTENT_KEY not in m for m in plain)
        mutable = list(history)
        withhold_history(mutable, len(mutable), 0)
        assert mutable[0]["content"] == "What is the page about?"

    def test_the_stored_user_text_stays_in_the_history_for_the_estimate(self) -> None:
        """The size counts the sent user message, which is longer than the stored text."""
        loaded = self._history()
        assert loaded.estimated_tokens > 0
        assert loaded.messages[0]["content"] == _FENCE


class TestEvictionTakesTheThoughts:
    """The reasoning of a call goes with its result."""

    def _exchange(self) -> StoredExchange:
        exchange = store_turn(_rounds(), "trace-1", _sent())
        assert exchange is not None
        return exchange

    def test_a_stub_removes_the_reasoning_of_its_call_and_the_others_stay(self) -> None:
        """Only the round whose results are all stubs loses its thought."""
        exchange = self._exchange()
        first_id = [c["id"] for m in exchange.body for c in m.get("tool_calls") or []][1]
        marked = StoredExchange(
            trace_id=exchange.trace_id,
            messages=exchange.messages,
            tokens=exchange.tokens,
            evicted=frozenset({first_id}),
        )
        history = load_history(_rows("trace-1"), [marked], limit_tokens=1_000_000).messages
        rounds = [m for m in history if m["role"] == "assistant" and "tool_calls" in m]
        assert "reasoning_content" not in rounds[1]
        assert rounds[2]["reasoning_content"] == _THOUGHT
        assert [m["content"] for m in history if m["role"] == "tool"][1].startswith(EVICTED_PREFIX)

    def test_the_limit_evicts_old_results_and_their_thoughts_and_the_size_falls(self) -> None:
        """The size that the limit uses counts the thought, so dropping it counts."""
        whole = self._exchange()
        history = load_history(_rows("trace-1"), [whole], limit_tokens=1_000_000)
        small = load_history(_rows("trace-1"), [whole], limit_tokens=1_300)
        assert small.newly_evicted
        assert small.estimated_tokens < history.estimated_tokens
        thoughts = [m for m in small.messages if m.get("reasoning_content")]
        assert len(thoughts) < 2

    def test_the_in_turn_eviction_does_the_same(self) -> None:
        """A replayed result that becomes a stub in the turn takes its thought."""
        history = self._history_messages()
        messages = [*history, {"role": "user", "content": "And now?"}]
        done = evict_replayed_results(messages, len(history))
        assert done
        stubbed = [
            m for m in messages if m["role"] == "tool" and m["content"].startswith(EVICTED_PREFIX)
        ]
        assert stubbed
        first_round = [m for m in messages if m["role"] == "assistant" and "tool_calls" in m][1]
        assert "reasoning_content" not in first_round

    def _history_messages(self) -> list[dict[str, Any]]:
        return load_history(_rows("trace-1"), [self._exchange()], limit_tokens=1_000_000).messages

    def test_a_result_without_the_header_is_still_found_in_the_turn(self) -> None:
        """The in-turn eviction no longer looks for the header: the stub marks what is done."""
        history = self._history_messages()
        assert not history[2]["content"].startswith(REPLAY_HEADER)
        messages = [*history, {"role": "user", "content": "And now?"}]
        first = evict_replayed_results(messages, len(history))
        second = evict_replayed_results(messages, len(history))
        assert first and second == []


class TestSwitchedParts:
    """The two parts of the request that follow the switch."""

    def test_the_block_names_the_time_of_its_turn(self) -> None:
        """With the kept turns, the block does not claim to be the present."""
        from datetime import UTC, datetime

        instant = datetime(2026, 12, 24, 10, 30, 0, tzinfo=UTC)
        today = render_current_datetime_block(instant)
        kept = render_current_datetime_block(instant, of_this_turn=True)
        assert "Current time:" in today and "Time of this turn:" in kept
        assert "Current time" not in kept
        assert "newest turn_context block" in kept

    def test_preserve_thinking_follows_the_switch(self) -> None:
        """True only with the switch on, only with thinking on, only for the Qwen4 dialect."""
        from personal_agent.config import settings
        from personal_agent.llm_client.models import Dialect, ModeSpec

        thinking = ModeSpec(enable_thinking=True, reasoning_effort="high")
        quiet = ModeSpec(enable_thinking=False, reasoning_effort=None)
        before = settings.conversation_keep_tool_results
        try:
            settings.conversation_keep_tool_results = False
            off = declared_chat_template_kwargs(Dialect.LLAMACPP_QWEN4, thinking)
            settings.conversation_keep_tool_results = True
            on = declared_chat_template_kwargs(Dialect.LLAMACPP_QWEN4, thinking)
            on_quiet = declared_chat_template_kwargs(Dialect.LLAMACPP_QWEN4, quiet)
        finally:
            settings.conversation_keep_tool_results = before
        assert off is not None and off["preserve_thinking"] is False
        assert on is not None and on["preserve_thinking"] is True
        assert on_quiet is not None and on_quiet["preserve_thinking"] is False
