"""FRE-1990 (PR 3) — the findings of the second review and the search over removed results.

F1: a turn that a compaction rewrote is not stored as sent. F3: a tool result that carries a
harness note or an advice is not stored as sent. F4: the recalled-memory result is never evicted
and never the protected newest result. F5 and F6: a reader without kept results still gets the time
stamp and the notes. F7: a short failed result is stored as it was sent. The line "result not kept".
The search over the results that the limit removed, and what happens to its pieces in a later turn.

The text is synthetic.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent.orchestrator import evicted_search, session_history
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    PLAIN_CONTENT_KEY,
    REPLAY_HEADER,
    RetainedCall,
    StoredExchange,
    capture_sent_turn,
    evict_replayed_results,
    load_history,
    not_kept_line,
    render_evicted,
    store_turn,
    without_replayed_exchanges,
)
from personal_agent.orchestrator.time_anchor import stamp_replayed_turns
from personal_agent.orchestrator.untrusted_channel import (
    EARLIER_RESULTS_TOOL,
    MEMORY_RECALL_TOOL,
)

_FENCE = "<turn_context>\nDate of this turn: 2026-12-24\n</turn_context>\n\nWhat is the page about?"


def _call(call_id: str, name: str, arguments: dict[str, Any], **extra: Any) -> dict[str, Any]:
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


def _result(call_id: str, name: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


def _page(word: str, size: int = 400) -> str:
    return " ".join(f"{word} sentence {n} says things." for n in range(size))


def _rows(trace: str, question: str = "Read the page.") -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": question, "trace_id": trace},
        {"role": "assistant", "content": f"Answer {trace}.", "trace_id": trace},
    ]


def _plain(trace: str, name: str, content: str, args: dict[str, Any] | None = None) -> Any:
    exchange = store_turn(
        [[RetainedCall(name, args or {"url": f"https://example.org/{trace}"}, content)]], trace
    )
    assert exchange is not None
    return exchange


class TestAFailedResult:
    """F7: a short failed result keeps the bytes that were sent."""

    def _failed(self, size: int) -> str:
        return json.dumps(
            {"ok": False, "error": {"code": "not_found", "message": "x" * size}}, sort_keys=True
        )

    def _sent_turn(self, raw: str) -> StoredExchange:
        messages = [
            {"role": "user", "content": _FENCE},
            _call("c1", "fetch_url", {"url": "https://example.org/a"}),
            _result("c1", "fetch_url", raw),
        ]
        sent = capture_sent_turn(messages, 0)
        rounds = [[RetainedCall("fetch_url", {"url": "https://example.org/a"}, raw, "c1")]]
        exchange = store_turn(rounds, "t1", sent)
        assert exchange is not None
        return exchange

    def test_a_short_failed_result_is_stored_as_it_was_sent(self) -> None:
        """A short failed result is stored as it was sent."""
        raw = self._failed(100)
        exchange = self._sent_turn(raw)
        tool = next(m for m in exchange.body if m["role"] == "tool")
        assert tool["content"] == raw
        loaded = load_history(_rows("t1"), [exchange], limit_tokens=100_000)
        shown = next(m for m in loaded.messages if m["role"] == "tool")
        assert shown["content"] == raw
        assert exchange.sent_complete

    def test_a_long_failed_result_becomes_one_line_and_gets_the_header(self) -> None:
        """A long failed result becomes one line and gets the header."""
        exchange = self._sent_turn(self._failed(2_000))
        tool = next(m for m in exchange.body if m["role"] == "tool")
        assert tool["content"] == "[fetch_url failed: not_found]"
        loaded = load_history(_rows("t1"), [exchange], limit_tokens=100_000)
        shown = next(m for m in loaded.messages if m["role"] == "tool")
        assert shown["content"].startswith(REPLAY_HEADER)

    def test_the_plain_form_keeps_the_one_line_for_every_failure(self) -> None:
        """The plain form keeps the one line for every failure."""
        exchange = _plain("t1", "fetch_url", self._failed(100))
        tool = next(m for m in exchange.body if m["role"] == "tool")
        assert tool["content"] == "[fetch_url failed: not_found]"


class TestAHarnessNote:
    """F3: a result that carries a note or an advice of the harness is not stored as sent."""

    def _messages(self) -> list[dict[str, Any]]:
        return [
            {"role": "user", "content": _FENCE},
            _call("c1", "fetch_url", {"url": "https://example.org/a"}),
            _result("c1", "fetch_url", "PAGE-A " * 100),
            _call("c2", "fetch_url", {"url": "https://example.org/b"}),
            _result("c2", "fetch_url", "PAGE-B " * 100),
        ]

    def _rounds(self) -> list[list[RetainedCall]]:
        return [
            [RetainedCall("fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 100, "c1")],
            [RetainedCall("fetch_url", {"url": "https://example.org/b"}, "PAGE-B " * 100, "c2")],
        ]

    def test_a_noted_result_ends_the_sent_form_at_its_round(self) -> None:
        """A noted result ends the sent form at its round."""
        messages = self._messages()
        messages[4] = {**messages[4], "content": messages[4]["content"] + "\n\nBudget note."}
        sent = capture_sent_turn(messages, 0, noted={"c2"})
        exchange = store_turn(self._rounds(), "t1", sent)
        assert exchange is not None
        assert not exchange.sent_complete
        text = json.dumps(exchange.messages)
        assert "Budget note" not in text
        assert text.count("PAGE-A") >= 1 and text.count("PAGE-B") >= 1  # still stored, plain
        shown = [m for m in exchange.body if m["role"] == "tool"]
        assert len(shown) == 2

    def test_the_round_before_the_note_stays_as_sent(self) -> None:
        """The round before the note stays as sent."""
        messages = self._messages()
        sent = capture_sent_turn(messages, 0, noted={"c2"})
        exchange = store_turn(self._rounds(), "t1", sent)
        assert exchange is not None
        first = next(m for m in exchange.body if m["role"] == "tool")
        assert first.get("exact") is True
        second = [m for m in exchange.body if m["role"] == "tool"][1]
        assert second.get("exact") is not True

    def test_gate_advice_inside_a_json_result_ends_the_sent_form(self) -> None:
        """Gate advice inside a json result ends the sent form."""
        messages = self._messages()
        advised = json.dumps({"ok": True, "text": "PAGE-B", "_gate_warning": "Try another tool."})
        messages[4] = {**messages[4], "content": advised}
        sent = capture_sent_turn(messages, 0)
        exchange = store_turn(self._rounds(), "t1", sent)
        assert exchange is not None
        assert "Try another tool" not in json.dumps(exchange.messages)
        assert not exchange.sent_complete

    def test_a_citation_marker_stays_as_sent(self) -> None:
        """A citation marker stays as sent."""
        messages = self._messages()
        messages[4] = {**messages[4], "content": "PAGE-B\n\n[S1@abc123]"}
        sent = capture_sent_turn(messages, 0)
        exchange = store_turn(self._rounds(), "t1", sent)
        assert exchange is not None
        assert "[S1@abc123]" in json.dumps(exchange.messages)
        assert exchange.sent_complete

    def test_a_turn_with_no_note_is_complete(self) -> None:
        """A turn with no note is complete."""
        exchange = store_turn(self._rounds(), "t1", capture_sent_turn(self._messages(), 0))
        assert exchange is not None and exchange.sent_complete


class TestTheCaptureChecksItsIndex:
    """F1: the capture refuses an index that does not point at the newest turn block."""

    def test_an_older_block_after_the_index_means_a_stale_index(self) -> None:
        """An older block after the index means a stale index."""
        older = {"role": "user", "content": "<turn_context>\nold\n</turn_context>\n\nold question"}
        newer = {"role": "user", "content": _FENCE}
        messages = [older, _call("c1", "x", {}), _result("c1", "x", "r"), newer]
        assert capture_sent_turn(messages, 0) is None
        assert capture_sent_turn(messages, 3) is not None

    def test_an_index_outside_the_messages_captures_nothing(self) -> None:
        """An index outside the messages captures nothing."""
        assert capture_sent_turn([{"role": "user", "content": _FENCE}], 5) is None

    def test_a_plain_user_message_captures_nothing(self) -> None:
        """A plain user message captures nothing."""
        assert capture_sent_turn([{"role": "user", "content": "no block"}], 0) is None


class TestNotKept:
    """A call of a read tool that does not keep its result leaves the call and one line."""

    def _exchange(self) -> StoredExchange:
        rounds = [
            [
                RetainedCall("search_logs", {"q": "x"}, "", "c1", kept=False),
                RetainedCall("fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 50, "c2"),
            ]
        ]
        exchange = store_turn(rounds, "t1")
        assert exchange is not None
        return exchange

    def test_the_line_stands_in_for_the_result(self) -> None:
        """The line stands in for the result."""
        exchange = self._exchange()
        tool = next(m for m in exchange.body if m.get("name") == "search_logs")
        assert tool["content"] == "[search_logs result not kept; call it again if you need it]"
        assert tool["content"] == not_kept_line("search_logs")

    def test_the_line_has_no_replay_header(self) -> None:
        """The line has no replay header."""
        loaded = load_history(_rows("t1"), [self._exchange()], limit_tokens=100_000)
        line = next(m for m in loaded.messages if m.get("name") == "search_logs")
        assert not line["content"].startswith(REPLAY_HEADER)
        assert "line" not in line

    def test_the_line_is_never_evicted(self) -> None:
        """The line is never evicted."""
        exchange = store_turn(
            [[RetainedCall("search_logs", {"q": "x"}, "", "c1", kept=False)]]
            + [
                [RetainedCall("fetch_url", {"url": f"u{n}"}, _page("w", 200), f"d{n}")]
                for n in range(3)
            ],
            "t1",
        )
        assert exchange is not None
        loaded = load_history(_rows("t1"), [exchange], limit_tokens=500)
        line = next(m for m in loaded.messages if m.get("name") == "search_logs")
        assert line["content"] == not_kept_line("search_logs")

    def test_the_arguments_of_a_kept_false_call_are_stored_through_the_filter(self) -> None:
        """The arguments of a kept false call are stored through the filter."""
        rounds = [
            [
                RetainedCall(
                    "search_logs", {"api_key": "sk-secret-value-1234567890"}, "", "c1", kept=False
                )
            ]
        ]
        exchange = store_turn(rounds, "t1")
        assert exchange is not None
        assert "sk-secret-value-1234567890" not in json.dumps(exchange.messages)

    def test_a_call_that_is_not_kept_ends_the_sent_form(self) -> None:
        """A call that is not kept ends the sent form."""
        messages = [
            {"role": "user", "content": _FENCE},
            _call("c1", "search_logs", {"q": "x"}),
            _result("c1", "search_logs", "LOG LINES " * 50),
            _call("c2", "fetch_url", {"url": "https://example.org/a"}),
            _result("c2", "fetch_url", "PAGE-A " * 50),
        ]
        rounds = [
            [RetainedCall("search_logs", {"q": "x"}, "", "c1", kept=False)],
            [RetainedCall("fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 50, "c2")],
        ]
        exchange = store_turn(rounds, "t1", capture_sent_turn(messages, 0))
        assert exchange is not None
        assert "LOG LINES" not in json.dumps(exchange.messages)
        assert not exchange.sent_complete


class TestTheMemoryResult:
    """F4: the memory result is never a candidate and never the protected newest result."""

    def _memory_turn(self, trace: str) -> StoredExchange:
        messages = [
            {"role": "user", "content": _FENCE},
            _call("m1", MEMORY_RECALL_TOOL, {}),
            _result("m1", MEMORY_RECALL_TOOL, "Recalled: the owner likes tea. " * 20),
        ]
        exchange = store_turn([], trace, capture_sent_turn(messages, 0))
        assert exchange is not None
        return exchange

    def test_a_turn_with_only_a_memory_exchange_is_stored(self) -> None:
        """A turn with only a memory exchange is stored."""
        exchange = self._memory_turn("t1")
        assert any(m.get("name") == MEMORY_RECALL_TOOL for m in exchange.body)

    def _three(self, memory_first: bool) -> tuple[list[dict[str, Any]], list[StoredExchange]]:
        memory = self._memory_turn("t1" if memory_first else "t3")
        pages = [_plain("t1" if not memory_first else "t2", "fetch_url", _page("a", 200))]
        if memory_first:
            exchanges = [memory, *pages, _plain("t3", "fetch_url", _page("b", 200))]
        else:
            exchanges = [pages[0], _plain("t2", "fetch_url", _page("b", 200)), memory]
        order = ["t1", "t2", "t3"]
        return [r for t in order for r in _rows(t)], exchanges

    def test_the_memory_result_is_not_evicted_when_the_history_is_over_the_limit(self) -> None:
        """The memory result is not evicted when the history is over the limit."""
        rows, exchanges = self._three(memory_first=True)
        whole = load_history(rows, exchanges, limit_tokens=1_000_000)
        loaded = load_history(rows, exchanges, limit_tokens=int(whole.estimated_tokens * 0.8))
        assert loaded.newly_evicted and loaded.dropped_rows == 0
        memory = [m for m in loaded.messages if m.get("name") == MEMORY_RECALL_TOOL]
        assert memory and all(not m["content"].startswith(EVICTED_PREFIX) for m in memory)
        assert all(trace != "t1" for trace, _ in loaded.newly_evicted)

    def test_the_memory_result_does_not_take_the_protection_of_the_newest_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The newest memory result comes last. The newest page must still be the one that stays."""
        monkeypatch.setattr(session_history, "PROTECT_NEWEST_RATIO", 1.0)
        rows, exchanges = self._three(memory_first=False)
        whole = load_history(rows, exchanges, limit_tokens=1_000_000)
        loaded = load_history(rows, exchanges, limit_tokens=int(whole.estimated_tokens * 0.8))
        pages = [m for m in loaded.messages if m.get("name") == "fetch_url"]
        assert pages[0]["content"].startswith(EVICTED_PREFIX)
        assert not pages[-1]["content"].startswith(EVICTED_PREFIX)
        memory = [m for m in loaded.messages if m.get("name") == MEMORY_RECALL_TOOL]
        assert memory and not memory[0]["content"].startswith(EVICTED_PREFIX)

    def test_the_stub_of_a_harness_result_has_no_call_again_text(self) -> None:
        """The stub of a harness result has no call again text."""
        text = render_evicted(
            trace_id="t1",
            tool_call_id="m1",
            name=MEMORY_RECALL_TOOL,
            arguments_json="{}",
            content="x" * 4000,
        )
        assert text.startswith(EVICTED_PREFIX)
        assert "again" not in text and "tr_" not in text

    def test_the_stub_of_a_real_tool_still_says_to_call_it_again(self) -> None:
        """The stub of a real tool still says to call it again."""
        text = render_evicted(
            trace_id="t1",
            tool_call_id="c1",
            name="fetch_url",
            arguments_json='{"url": "u"}',
            content="x" * 4000,
        )
        assert "call the tool again" in text

    def test_in_turn_eviction_leaves_the_memory_result_alone(self) -> None:
        """In turn eviction leaves the memory result alone."""
        marked = {"trace_id": "t1"}
        messages = [
            _call("m1", MEMORY_RECALL_TOOL, {}) | marked,
            _result("m1", MEMORY_RECALL_TOOL, "Recalled: tea. " * 400) | marked,
            _call("c1", "fetch_url", {"url": "u"}) | marked,
            _result("c1", "fetch_url", _page("a")) | marked,
            _call("c2", "fetch_url", {"url": "v"}) | marked,
            _result("c2", "fetch_url", _page("b")) | marked,
            {"role": "user", "content": _FENCE},
        ]
        done = evict_replayed_results(messages, 6)
        assert done == [("t1", "c1")]
        assert messages[1]["content"].startswith("Recalled: tea.")
        assert messages[3]["content"].startswith(EVICTED_PREFIX)
        assert not messages[5]["content"].startswith(EVICTED_PREFIX)


class TestTheNotesAndTheTime:
    """F5 and F6: a reader that does not see kept results still gets the time and the notes."""

    def _complete(self) -> StoredExchange:
        messages = [
            {"role": "user", "content": _FENCE},
            _call("c1", "fetch_url", {"url": "https://example.org/a"}, content="Reading page a."),
            _result("c1", "fetch_url", "PAGE-A " * 50),
        ]
        rounds = [
            [RetainedCall("fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 50, "c1")]
        ]
        exchange = store_turn(rounds, "t1", capture_sent_turn(messages, 0))
        assert exchange is not None and exchange.sent_complete
        return exchange

    def _rows_with_notes(self) -> list[dict[str, Any]]:
        rows = _rows("t1")
        rows[0]["timestamp"] = "2026-12-24T10:00:00+00:00"
        rows[1]["notes"] = [{"text": "Reading page a."}]
        return rows

    def test_a_complete_turn_hands_its_notes_to_the_plain_reader(self) -> None:
        """A complete turn hands its notes to the plain reader."""
        history = load_history(
            self._rows_with_notes(), [self._complete()], limit_tokens=100_000
        ).messages
        assert "notes" not in history[-1]
        plain = without_replayed_exchanges(history)
        assert "Reading page a." in plain[-1]["content"]
        assert plain[-1]["content"].endswith("Answer t1.")

    def test_an_incomplete_turn_keeps_its_notes_on_the_answer_row(self) -> None:
        """An incomplete turn keeps its notes on the answer row."""
        messages = [
            {"role": "user", "content": _FENCE},
            _call("c1", "search_logs", {"q": "x"}, content="Reading page a."),
            _result("c1", "search_logs", "LOGS " * 20),
        ]
        rounds = [[RetainedCall("search_logs", {"q": "x"}, "", "c1", kept=False)]]
        exchange = store_turn(rounds, "t1", capture_sent_turn(messages, 0))
        assert exchange is not None and not exchange.sent_complete
        history = load_history(self._rows_with_notes(), [exchange], limit_tokens=100_000).messages
        assert history[-1].get("notes") == [{"text": "Reading page a."}]

    def test_the_stamp_reaches_the_plain_text_of_a_sent_user_message(self) -> None:
        """The stamp reaches the plain text of a sent user message."""
        history = load_history(
            self._rows_with_notes(), [self._complete()], limit_tokens=100_000
        ).messages
        stamped = stamp_replayed_turns(history)
        assert stamped[0]["content"] == _FENCE  # the sent bytes stay
        assert stamped[0][PLAIN_CONTENT_KEY].startswith("[earlier turn, 2026-12-24 10:00 UTC]")
        plain = without_replayed_exchanges(stamped)
        assert plain[0]["content"].startswith("[earlier turn, 2026-12-24 10:00 UTC]")


class TestTheSearchInTheLoad:
    """The search block, its corpus and the room that it needs."""

    def _long(self, n: int = 5) -> tuple[list[dict[str, Any]], list[StoredExchange]]:
        exchanges = [
            _plain(f"t{k}", "fetch_url", _page(f"topic{k}" if k != 2 else "walnut", 200))
            for k in range(1, n + 1)
        ]
        rows = [r for k in range(1, n + 1) for r in _rows(f"t{k}", f"Read page {k}.")]
        return rows, exchanges

    def test_no_question_means_no_search(self) -> None:
        """No question means no search."""
        rows, exchanges = self._long()
        loaded = load_history(rows, exchanges, limit_tokens=4_000)
        assert loaded.search_block is None and loaded.search_results == ()

    def test_the_block_holds_a_piece_of_a_result_that_is_a_stub(self) -> None:
        """The block holds a piece of a result that is a stub."""
        rows, exchanges = self._long()
        loaded = load_history(rows, exchanges, limit_tokens=9_000, question="walnut sentence 150")
        assert loaded.newly_evicted
        assert loaded.search_block is not None and "walnut sentence" in loaded.search_block
        assert loaded.search_block.count("<piece from=") <= evicted_search.TOP_PIECES

    def test_a_result_that_is_whole_in_the_history_is_not_in_the_corpus(self) -> None:
        """A result that is whole in the history is not in the corpus."""
        rows, exchanges = self._long(2)
        loaded = load_history(rows, exchanges, limit_tokens=500_000, question="walnut")
        assert loaded.search_results == () and loaded.search_block is None

    def test_a_result_of_a_dropped_turn_is_in_the_corpus(self) -> None:
        """A result of a dropped turn is in the corpus."""
        rows, exchanges = self._long(16)
        loaded = load_history(rows, exchanges, limit_tokens=6_900, question="walnut")
        assert loaded.dropped_rows > 0
        assert any("walnut" in r.content for r in loaded.search_results)

    def test_the_memory_result_the_line_and_earlier_pieces_are_not_in_the_corpus(self) -> None:
        """The memory result the line and earlier pieces are not in the corpus."""
        memory = [
            {"role": "user", "content": _FENCE},
            _call("m1", MEMORY_RECALL_TOOL, {}),
            _result("m1", MEMORY_RECALL_TOOL, "Recalled: the owner likes tea. " * 40),
            _call("p1", EARLIER_RESULTS_TOOL, {}),
            _result("p1", EARLIER_RESULTS_TOOL, "<piece>old piece</piece> " * 40),
        ]
        exchange = store_turn(
            [[RetainedCall("search_logs", {"q": "x"}, "", "c9", kept=False)]],
            "t1",
            capture_sent_turn(memory, 0),
        )
        assert exchange is not None
        rows = _rows("t1")
        later = [_plain(f"t{k}", "fetch_url", _page("w", 200)) for k in (2, 3)]
        rows += [r for k in (2, 3) for r in _rows(f"t{k}")]
        loaded = load_history(rows, [exchange, *later], limit_tokens=2_500, question="owner tea")
        blob = json.dumps([r.content for r in loaded.search_results])
        assert "owner likes tea" not in blob and "old piece" not in blob
        assert "not kept" not in blob

    def test_the_stub_id_of_a_piece_is_the_id_in_the_stub(self) -> None:
        """The stub id of a piece is the id in the stub."""
        rows, exchanges = self._long()
        loaded = load_history(rows, exchanges, limit_tokens=9_000, question="walnut")
        stub_ids = {
            part.split("id ")[1].split(".")[0]
            for m in loaded.messages
            if m["role"] == "tool" and m["content"].startswith(EVICTED_PREFIX)
            for part in [m["content"]]
        }
        assert stub_ids
        for result in loaded.search_results:
            assert result.result_id.startswith("tr_")
        assert {r.result_id for r in loaded.search_results} >= stub_ids

    def test_the_limit_leaves_room_for_the_pieces(self) -> None:
        """The limit leaves room for the pieces."""
        rows, exchanges = self._long()
        plain = load_history(rows, exchanges, limit_tokens=12_000)
        with_search = load_history(rows, exchanges, limit_tokens=12_000, question="walnut")
        assert with_search.estimated_tokens <= 12_000 - evicted_search.SEARCH_RESERVE_TOKENS
        assert with_search.estimated_tokens < plain.estimated_tokens


class TestTheSearchReadsTheDecodedText:
    """A result is stored as JSON. The search reads its text, not the escaped form."""

    def _json_page(self) -> str:
        lines = [f"Row {n}\tTank volume {n} m\u00b3\tfee {n}" for n in range(300)]
        return json.dumps({"ok": True, "text": "\n".join(lines)})

    def test_the_corpus_holds_the_decoded_text_with_real_line_ends(self) -> None:
        """No backslash-n and no u-escape in the text that the search splits."""
        exchanges = [_plain(f"t{k}", "fetch_url", self._json_page()) for k in (1, 2, 3)]
        rows = [r for k in (1, 2, 3) for r in _rows(f"t{k}")]
        loaded = load_history(rows, exchanges, limit_tokens=9_000, question="tank volume")
        assert loaded.search_results
        text = loaded.search_results[0].content
        assert "\\n" not in text and "\\u00b3" not in text
        assert "m\u00b3" in text and text.count("\n") > 100
        assert len(evicted_search.split_pieces(text)) > 3

    def test_a_pattern_with_a_non_ascii_character_matches_a_piece(self) -> None:
        """The value 149 m3 with its sign is found in the pieces that the model reads."""
        exchanges = [_plain(f"t{k}", "fetch_url", self._json_page()) for k in (1, 2, 3)]
        rows = [r for k in (1, 2, 3) for r in _rows(f"t{k}")]
        loaded = load_history(rows, exchanges, limit_tokens=9_000, question="Tank volume 149")
        assert loaded.search_block is not None
        assert "Tank volume 149 m\u00b3" in loaded.search_block

    def test_a_result_with_the_replay_header_is_read_without_it(self) -> None:
        """The plain form of a stored result has the header. It is no part of the text."""
        from personal_agent.orchestrator.session_history import _searchable_text

        assert _searchable_text(REPLAY_HEADER + self._json_page()).startswith("Row 0")

    def test_a_payload_with_no_text_is_read_by_its_string_values(self) -> None:
        """A payload with a stdout field is decoded. A payload with no string stays as stored."""
        from personal_agent.orchestrator.session_history import _searchable_text

        raw = json.dumps({"ok": True, "stdout": "a b\nc", "exit_code": 0})
        assert _searchable_text(raw) == "a b\nc"
        numbers = json.dumps({"ok": True, "n": 3})
        assert _searchable_text(numbers) == numbers
        assert _searchable_text("plain words") == "plain words"


class TestABashResultInItsStoredForm:
    """A command result is JSON with stdout. The search decodes it and keeps the pieces small."""

    def _listing(self) -> str:
        files = "\n".join(f"./dir{n % 40}/file{n}.csv {n * 13} bytes" for n in range(4_000))
        return json.dumps({"exit_code": 0, "stdout": files, "stderr": "", "command": "ls -R"})

    def test_every_string_value_of_the_payload_is_decoded(self) -> None:
        """The stdout has real line ends in the text that the search reads."""
        from personal_agent.orchestrator.session_history import _searchable_text

        text = _searchable_text(self._listing())
        assert "\\n" not in text
        assert text.count("\n") > 3_000
        assert "ls -R" in text

    def test_a_listing_gives_small_pieces_and_a_block_in_the_reserve(self) -> None:
        """No piece is longer than the size, and the block fits the reserve."""
        from personal_agent.request_gateway.budget import estimate_tokens

        exchanges = [
            _plain(f"t{k}", "bash", self._listing(), {"command": "ls -R"}) for k in (1, 2, 3)
        ]
        rows = [r for k in (1, 2, 3) for r in _rows(f"t{k}")]
        loaded = load_history(rows, exchanges, limit_tokens=20_000, question="file1234.csv bytes")
        assert loaded.search_block
        assert "file1234.csv 16042 bytes" in loaded.search_block
        assert estimate_tokens(loaded.search_block) <= evicted_search.SEARCH_RESERVE_TOKENS
        assert all(
            len(body) <= evicted_search.PIECE_CHARS + 130
            for body in evicted_search.seen_pieces([loaded.search_block])
        )

    def test_a_csv_on_one_line_in_a_json_payload_is_cut(self) -> None:
        """A value with no line end at all still becomes small pieces."""
        csv = ",".join(f"{n}" for n in range(30_000))
        raw = json.dumps({"exit_code": 0, "stdout": csv, "stderr": ""})
        exchanges = [_plain(f"t{k}", "bash", raw, {"command": "seq"}) for k in (1, 2, 3)]
        rows = [r for k in (1, 2, 3) for r in _rows(f"t{k}")]
        loaded = load_history(rows, exchanges, limit_tokens=20_000, question="29999 seq")
        assert loaded.search_block
        assert loaded.search_block.count("<piece from=") <= evicted_search.TOP_PIECES
        assert len(loaded.search_block) < 20_000


class TestTheRelevanceFloorInTheLoad:
    """A question that matches nothing brings no block, and no piece comes twice."""

    def _long(self) -> tuple[list[dict[str, Any]], list[StoredExchange]]:
        exchanges = [_plain(f"t{k}", "fetch_url", _page("walnut", 200)) for k in range(1, 6)]
        rows = [r for k in range(1, 6) for r in _rows(f"t{k}")]
        return rows, exchanges

    def test_thanks_brings_no_block(self) -> None:
        """A question with no word of the stubs brings nothing."""
        rows, exchanges = self._long()
        loaded = load_history(rows, exchanges, limit_tokens=9_000, question="Thanks.")
        assert loaded.newly_evicted
        assert loaded.search_block is None

    def test_a_piece_in_view_is_not_added_again(self) -> None:
        """A piece that an earlier earlier_results block holds stays out of the new block."""
        from dataclasses import replace

        rows, exchanges = self._long()
        first = load_history(rows, exchanges, limit_tokens=9_000, question="walnut sentence 150")
        assert first.search_block and first.newly_evicted
        stubbed = [
            replace(e, evicted=e.evicted | {c for t, c in first.newly_evicted if t == e.trace_id})
            for e in exchanges
        ]
        shown = store_turn(
            [[RetainedCall("fetch_url", {"url": "u"}, _page("fresh", 100), "c1")]],
            "t6",
            capture_sent_turn(
                [
                    {"role": "user", "content": _FENCE},
                    _call("p1", EARLIER_RESULTS_TOOL, {}),
                    _result("p1", EARLIER_RESULTS_TOOL, first.search_block),
                    _call("c1", "fetch_url", {"url": "u"}),
                    _result("c1", "fetch_url", _page("fresh", 100)),
                ],
                0,
            ),
        )
        assert shown is not None
        again = load_history(
            [*rows, *_rows("t6")],
            [*stubbed, shown],
            limit_tokens=100_000,
            question="walnut sentence 150",
        )
        assert any(
            m.get("name") == EARLIER_RESULTS_TOOL and not m["content"].startswith(EVICTED_PREFIX)
            for m in again.messages
        ), "the earlier block is whole in the history"
        held = evicted_search.seen_pieces([first.search_block])
        block = again.search_block or ""
        assert held and block, "other pieces still match, so a block comes back"
        assert not held & evicted_search.seen_pieces([block])


class TestTurnDropsGoDownToTheTarget:
    """A cut of whole turns ends at the target, so the next turn does not cut again."""

    def test_the_history_after_a_drop_is_at_or_under_the_target(self) -> None:
        """Dropped turns leave the history at the target, not just under the limit."""
        exchanges = [_plain(f"t{k}", "fetch_url", _page(f"w{k}", 60)) for k in range(1, 13)]
        rows = [r for k in range(1, 13) for r in _rows(f"t{k}")]
        limit = 1_500
        loaded = load_history(rows, exchanges, limit_tokens=limit)
        assert loaded.dropped_rows > 0
        assert loaded.estimated_tokens <= int(limit * 0.7)


class TestACompleteTurnHasNoPlainRoundAfterIt:
    """The notes leave the answer row only when the whole turn is stored as sent."""

    def test_a_retained_call_that_the_sent_turn_does_not_hold_makes_it_incomplete(self) -> None:
        """A round that follows in the plain form leaves the notes on the answer row."""
        messages = [
            {"role": "user", "content": _FENCE},
            _call("c1", "fetch_url", {"url": "https://example.org/a"}, content="Reading a."),
            _result("c1", "fetch_url", "PAGE-A " * 50),
        ]
        rounds = [
            [RetainedCall("fetch_url", {"url": "https://example.org/a"}, "PAGE-A " * 50, "c1")],
            [RetainedCall("fetch_url", {"url": "https://example.org/b"}, "PAGE-B " * 50, "c2")],
        ]
        exchange = store_turn(rounds, "t1", capture_sent_turn(messages, 0))
        assert exchange is not None
        assert not exchange.sent_complete
        assert sum(1 for m in exchange.body if m["role"] == "tool") == 2
        rows = _rows("t1")
        rows[1]["notes"] = [{"text": "Reading a."}]
        history = load_history(rows, [exchange], limit_tokens=100_000).messages
        assert history[-1].get("notes") == [{"text": "Reading a."}]


class TestOldPiecesInALaterTurn:
    """The pieces of an earlier turn stay while there is room and go first when there is not."""

    def _pieces_turn(self, trace: str) -> StoredExchange:
        messages = [
            {"role": "user", "content": _FENCE},
            _call("p1", EARLIER_RESULTS_TOOL, {}),
            _result("p1", EARLIER_RESULTS_TOOL, "<piece>walnut piece</piece>\n" * 300),
        ]
        exchange = store_turn(
            [[RetainedCall("fetch_url", {"url": "u"}, _page("fresh", 200), "c1")]],
            trace,
            capture_sent_turn(messages, 0),
        )
        assert exchange is not None
        return exchange

    def test_within_the_limit_the_pieces_stay_as_sent(self) -> None:
        """Within the limit the pieces stay as sent."""
        loaded = load_history(_rows("t1"), [self._pieces_turn("t1")], limit_tokens=100_000)
        piece = next(m for m in loaded.messages if m.get("name") == EARLIER_RESULTS_TOOL)
        assert "walnut piece" in piece["content"] and not piece["content"].startswith(REPLAY_HEADER)

    def test_over_the_limit_the_pieces_go_before_any_real_result(self) -> None:
        """Over the limit the pieces go before any real result."""
        exchanges = [
            self._pieces_turn("t1"),
            _plain("t2", "fetch_url", _page("late", 200)),
            _plain("t3", "fetch_url", _page("last", 200)),
        ]
        rows = [r for t in ("t1", "t2", "t3") for r in _rows(t)]
        loaded = load_history(rows, exchanges, limit_tokens=6_000)
        marks = [call for _, call in loaded.newly_evicted]
        assert marks, "something must be evicted"
        first_trace, first_call = loaded.newly_evicted[0]
        assert first_trace == "t1"
        shown = next(m for m in loaded.messages if m.get("name") == EARLIER_RESULTS_TOOL)
        assert shown["content"].startswith(EVICTED_PREFIX)
        assert "call" not in shown["content"].lower().replace("earlier", "")

    def test_the_pieces_never_take_the_protection_of_the_newest_result(self) -> None:
        """The pieces never take the protection of the newest result."""
        exchanges = [_plain("t1", "fetch_url", _page("old", 200)), self._pieces_turn("t2")]
        rows = [r for t in ("t1", "t2") for r in _rows(t)]
        loaded = load_history(rows, exchanges, limit_tokens=3_500)
        newest = [m for m in loaded.messages if m.get("name") == "fetch_url"][-1]
        assert not newest["content"].startswith(EVICTED_PREFIX)


@pytest.mark.asyncio
class TestTheServiceAsksTheSearch:
    """The service passes the question on only with the search setting on."""

    async def _load(self, monkeypatch: Any, *, search: bool, question: str | None) -> Any:
        from unittest.mock import AsyncMock, MagicMock, patch

        from personal_agent.config import settings
        from personal_agent.config.model_loader import ActiveDeployment
        from personal_agent.service import session_exchanges

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        monkeypatch.setattr(settings, "conversation_search_evicted_results", search)
        monkeypatch.setattr(settings, "conversation_history_limit_tokens", 9_000)
        exchanges = [_plain(f"t{k}", "fetch_url", _page(f"topic{k}", 200)) for k in range(1, 6)]
        rows = [r for k in range(1, 6) for r in _rows(f"t{k}", f"Read page {k}.")]
        repo = MagicMock()
        repo.list_tool_exchanges = AsyncMock(return_value=exchanges)
        repo.mark_tool_results_evicted = AsyncMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=False)
        local = ActiveDeployment("local-model", True, 131_072, 16_384)
        with (
            patch.object(session_exchanges, "AsyncSessionLocal", return_value=context),
            patch.object(session_exchanges, "SessionRepository", return_value=repo),
            patch.object(session_exchanges, "resolve_active_deployment", return_value=local),
        ):
            import uuid

            return await session_exchanges.load_turn_history(
                uuid.uuid4(), rows, trace_id="t6", question=question
            )

    async def test_the_setting_off_gives_no_block(self, monkeypatch: Any) -> None:
        """The default: nothing is searched, and the limit has no reserve."""
        loaded = await self._load(monkeypatch, search=False, question="topic1 figure")
        assert loaded is not None and loaded.search_block is None

    async def test_the_setting_on_gives_a_block_for_the_question(self, monkeypatch: Any) -> None:
        """With the setting on and a question, the block holds pieces of the removed pages."""
        loaded = await self._load(monkeypatch, search=True, question="topic1 figure")
        assert loaded is not None and loaded.search_block
        assert "topic1" in loaded.search_block

    async def test_the_setting_on_without_a_question_gives_no_block(self, monkeypatch: Any) -> None:
        """A caller with no question (an old path) gets today's history."""
        loaded = await self._load(monkeypatch, search=True, question=None)
        assert loaded is not None and loaded.search_block is None


@pytest.mark.asyncio
async def test_the_history_of_the_service_hands_the_block_to_the_orchestrator() -> None:
    """The third value of ``_history_for_orchestrator`` is what ``handle_user_request`` gets."""
    import uuid
    from unittest.mock import AsyncMock, patch

    from personal_agent.orchestrator.session_history import LoadedHistory
    from personal_agent.service import app

    loaded = LoadedHistory(messages=[{"role": "user", "content": "x"}], search_block="<piece/>")
    with patch.object(app, "load_turn_history", AsyncMock(return_value=loaded)) as load:
        history, dropped, block = await app._history_for_orchestrator(
            uuid.uuid4(), [], [], 0, trace_id="t", question="q?"
        )
    assert (history, dropped, block) == (loaded.messages, 0, "<piece/>")
    assert load.await_args.kwargs["question"] == "q?"
    with patch.object(app, "load_turn_history", AsyncMock(return_value=None)):
        assert await app._history_for_orchestrator(
            uuid.uuid4(), [], [{"a": 1}], 3, trace_id="t"
        ) == (
            [{"a": 1}],
            3,
            None,
        )
