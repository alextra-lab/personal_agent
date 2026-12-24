"""FRE-1990 (PR 3) — the real flow: memory, harness notes, a rewritten turn and the search.

Real orchestrator turns, the real history code and the real client path (only the model and the
tools are fake). The text is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from scripts.eval.fre1990 import offline, prefix_breaks, wait

from personal_agent.config import settings
from personal_agent.orchestrator import Orchestrator, evicted_search
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    LoadedHistory,
    load_history,
    store_turn,
)
from personal_agent.orchestrator.untrusted_channel import (
    EARLIER_RESULTS_PROVENANCE,
    EARLIER_RESULTS_TOOL,
    MEMORY_RECALL_TOOL,
)

_MEMORY = [{"type": "entity", "name": "Ortiz", "description": "A cannery on the coast."}]


@pytest.fixture(autouse=True)
def _switch_on() -> Iterator[None]:
    before = (
        settings.conversation_keep_tool_results,
        settings.conversation_history_limit_tokens,
        settings.conversation_search_evicted_results,
    )
    settings.conversation_keep_tool_results = True
    settings.conversation_history_limit_tokens = 200_000
    settings.conversation_search_evicted_results = False
    try:
        yield
    finally:
        (
            settings.conversation_keep_tool_results,
            settings.conversation_history_limit_tokens,
            settings.conversation_search_evicted_results,
        ) = before


def _rendered(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop what the chat template does not render: the ids of the calls and their index."""
    out: list[dict[str, Any]] = []
    for message in messages:
        copy = {k: v for k, v in message.items() if k != "tool_call_id"}
        if copy.get("tool_calls"):
            copy["tool_calls"] = [{"function": c["function"]} for c in copy["tool_calls"]]
        out.append(copy)
    return out


def _rows(trace: str, question: str, answer: str) -> list[dict[str, Any]]:
    return [
        offline.history_row("user", question, trace),
        offline.history_row("assistant", answer, trace),
    ]


async def _turn(
    orchestrator: Orchestrator,
    session_id: str,
    history: list[dict[str, Any]],
    question: str,
    trace: str,
    registry: Any,
    *,
    pages: int = 1,
    memory: list[dict[str, Any]] | None = None,
    pieces: str | None = None,
) -> Any:
    offline.seed_session(orchestrator, session_id, history)
    steps = [
        offline.ScriptedStep(calls=(("fetch_url", {"url": f"https://example.org/{trace}/{n}"}),))
        for n in range(pages)
    ]
    return await offline.run_turn(
        orchestrator,
        session_id,
        question,
        trace,
        steps,
        f"Answer to {question}",
        registry,
        memory=memory or (),
        retrieved_pieces=pieces,
    )


class TestMemoryThroughTheRealStore:
    """F8: a turn with a memory exchange goes through the real store and the real load."""

    @pytest.mark.asyncio
    async def test_the_next_request_extends_the_last_request_of_a_turn_with_memory(self) -> None:
        """The memory exchange is stored as sent, and the prefix of the next request holds."""
        registry = offline.build_registry({"fetch_url": lambda _a: "PAGE ONE " * 200})
        orchestrator = Orchestrator()
        session_id = "fre1990-mem"
        turn_1 = await _turn(
            orchestrator, session_id, [], "Tell me about Ortiz.", "t1", registry, memory=_MEMORY
        )
        last = list(turn_1.requests[-1].messages)
        assert any(m.get("name") == MEMORY_RECALL_TOOL for m in last)
        exchange = store_turn(
            turn_1.result.get("tool_rounds", ()), "t1", turn_1.result.get("sent_turn")
        )
        assert exchange is not None and exchange.sent_complete
        rows = _rows("t1", "Tell me about Ortiz.", str(turn_1.result["reply"]))
        history = load_history(rows, [exchange], limit_tokens=200_000).messages
        turn_2 = await _turn(
            orchestrator, session_id, history, "And the weather?", "t2", registry, memory=_MEMORY
        )
        first = list(turn_2.requests[0].messages)
        assert wait.first_divergence(_rendered(last), _rendered(first)) is None
        memory_messages = [m for m in first if m.get("name") == MEMORY_RECALL_TOOL]
        assert len(memory_messages) == 2  # the stored one and the one of this turn
        assert not memory_messages[0]["content"].startswith(EVICTED_PREFIX)

    @pytest.mark.asyncio
    async def test_a_memory_turn_with_no_tool_call_is_stored_and_replayed(self) -> None:
        """The stored turn holds the user message and the memory exchange, and nothing else."""
        registry = offline.build_registry({"fetch_url": lambda _a: "x"})
        orchestrator = Orchestrator()
        offline.seed_session(orchestrator, "fre1990-mem0", [])
        turn_1 = await offline.run_turn(
            orchestrator, "fre1990-mem0", "Who is Ortiz?", "t1", [], "A cannery.", registry,
            memory=_MEMORY,
        )  # fmt: skip
        exchange = store_turn(
            turn_1.result.get("tool_rounds", ()), "t1", turn_1.result["sent_turn"]
        )
        assert exchange is not None
        names = [m.get("name") for m in exchange.body if m["role"] == "tool"]
        assert names == [MEMORY_RECALL_TOOL]


class TestAHarnessNoteInTheRealFlow:
    """F3: a turn that got a note of the harness is not stored as sent from that round."""

    @pytest.mark.asyncio
    async def test_the_note_is_not_in_the_next_request_and_the_form_ends_at_the_round(self) -> None:
        """With the budget warning on the first round, no round of the turn is stored as sent."""
        registry = offline.build_registry({"fetch_url": lambda _a: "PAGE " * 200})
        orchestrator = Orchestrator()
        with patch("personal_agent.orchestrator.executor._resolve_max_iterations", return_value=4):
            turn_1 = await _turn(
                orchestrator, "fre1990-note", [], "Read two.", "t1", registry, pages=2
            )
        sent = turn_1.result["sent_turn"]
        assert sent.noted, "the executor must report the result that carries the note"
        exchange = store_turn(turn_1.result["tool_rounds"], "t1", sent)
        assert exchange is not None and not exchange.sent_complete
        history = load_history(
            _rows("t1", "Read two.", str(turn_1.result["reply"])), [exchange], limit_tokens=200_000
        ).messages
        warning_words = "tool call"
        noted_text = next(
            m["content"]
            for m in turn_1.requests[-1].messages
            if m["role"] == "tool" and "\n\n" in m["content"]
        )
        note = noted_text.split("\n\n", 1)[1]
        assert note and all(note not in str(m.get("content")) for m in history), warning_words


class TestARewrittenTurn:
    """F1: a turn that a compaction rewrote in the middle is not stored as sent."""

    @pytest.mark.asyncio
    async def test_no_sent_turn_after_an_in_turn_compaction(self) -> None:
        """The summary sits in the first kept message, so the capture would store a summary."""
        registry = offline.build_registry({"fetch_url": lambda _a: "PAGE " * 200})
        orchestrator = Orchestrator()

        async def _compact(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            return SimpleNamespace(
                messages=messages,
                request_index=kwargs.get("request_index"),
                record=SimpleNamespace(middle_tokens_in=0),
                summarised=False,
            )

        with (
            patch(
                "personal_agent.orchestrator.within_session_compression.needs_hard_compression",
                return_value=True,
            ),
            patch(
                "personal_agent.orchestrator.executor._evict_replayed_results", return_value=False
            ),
            patch("personal_agent.orchestrator.executor._withhold_history", return_value=False),
            patch(
                "personal_agent.orchestrator.within_session_compression.compact_turn_in_place",
                side_effect=_compact,
            ),
        ):
            turn = await _turn(
                orchestrator, "fre1990-rewrite", [], "Read two.", "t1", registry, pages=2
            )
        assert "sent_turn" not in turn.result
        assert turn.result["tool_rounds"], "the plain form of the rounds is still stored"

    @pytest.mark.asyncio
    async def test_a_turn_with_no_compaction_still_carries_the_sent_turn(self) -> None:
        """The control: the same turn without the patch has a sent turn."""
        registry = offline.build_registry({"fetch_url": lambda _a: "PAGE " * 200})
        turn = await _turn(
            Orchestrator(), "fre1990-norewrite", [], "Read two.", "t1", registry, pages=2
        )
        assert turn.result["sent_turn"].messages


class TestTheSearchInTheRealFlow:
    """The pieces ride a harness exchange, are part of the sent form, and keep the prefix."""

    def _pages(self) -> Any:
        texts = {
            "t1": " ".join(
                f"Harbour sheet {n}: the fee for berth {n} is {n} euros." for n in range(220)
            ),
            "t2": " ".join(f"Cannery log {n}: shift {n} packed {n} crates." for n in range(220)),
            "t3": " ".join(f"Orchard note {n}: tree {n} gave {n} kilos." for n in range(220)),
        }
        return lambda args: texts[str(args["url"]).split("/")[-2]]

    @pytest.mark.asyncio
    async def test_the_pieces_of_a_removed_result_reach_the_model_and_the_next_prefix(self) -> None:
        """A turn after an eviction gets pieces of the stub, and the turn after that extends it."""
        settings.conversation_search_evicted_results = True
        registry = offline.build_registry({"fetch_url": self._pages()})
        orchestrator = Orchestrator()
        sid = "fre1990-search"
        rows: list[dict[str, Any]] = []
        exchanges = []
        loaded: LoadedHistory | None = None
        last: list[dict[str, Any]] = []
        for trace, question in (
            ("t1", "Read harbour."),
            ("t2", "Read cannery."),
            ("t3", "Read orchard."),
        ):
            loaded = load_history(rows, exchanges, limit_tokens=200_000, question=question)
            turn = await _turn(orchestrator, sid, loaded.messages, question, trace, registry)
            last = list(turn.requests[-1].messages)
            exchange = store_turn(turn.result["tool_rounds"], trace, turn.result["sent_turn"])
            assert exchange is not None
            exchanges.append(exchange)
            rows += _rows(trace, question, str(turn.result["reply"]))
        whole = load_history(rows, exchanges, limit_tokens=200_000)
        # A limit that is under the history of the three pages, with the room for the pieces.
        limit = evicted_search.SEARCH_RESERVE_TOKENS + int(whole.estimated_tokens * 0.8)
        question = "What is the fee for berth 150 in the harbour sheet?"
        loaded = load_history(rows, exchanges, limit_tokens=limit, question=question)
        assert loaded.newly_evicted and loaded.dropped_rows == 0
        assert loaded.search_block and "fee for berth 150 is 150 euros" in loaded.search_block
        turn_4 = await _turn(
            orchestrator, sid, loaded.messages, question, "t4", registry, pieces=loaded.search_block
        )
        first = list(turn_4.requests[0].messages)
        pieces = [m for m in first if m.get("name") == EARLIER_RESULTS_TOOL]
        assert len(pieces) == 1
        assert pieces[0]["content"].startswith(EARLIER_RESULTS_PROVENANCE)
        # The exchange sits after the user message of the turn, before the first round.
        user_at = max(i for i, m in enumerate(first) if m["role"] == "user")
        assert first.index(pieces[0]) > user_at
        sent = turn_4.result["sent_turn"]
        assert any(m.get("name") == EARLIER_RESULTS_TOOL for m in sent.messages)
        # Turn 5 starts with the last request of turn 4, pieces included.
        exchange_4 = store_turn(turn_4.result["tool_rounds"], "t4", sent)
        assert exchange_4 is not None and exchange_4.sent_complete
        rows += _rows("t4", question, str(turn_4.result["reply"]))
        marks = {(t, c) for t, c in loaded.newly_evicted}
        stored = [
            e.__class__(
                **{**e.__dict__, "evicted": e.evicted | {c for t, c in marks if t == e.trace_id}}
            )
            for e in exchanges
        ]
        history_5 = load_history(rows, [*stored, exchange_4], limit_tokens=10_000_000).messages
        turn_5 = await _turn(orchestrator, sid, history_5, "Thanks.", "t5", registry)
        last_4 = list(turn_4.requests[-1].messages)
        first_5 = list(turn_5.requests[0].messages)
        assert wait.first_divergence(_rendered(last_4), _rendered(first_5)) is None
        assert last  # the earlier turns ran


class TestThePrefixOfALongConversation:
    """What the code does when the history is full: how often the prefix breaks."""

    def test_without_the_search_a_conversation_of_100k_tokens_breaks_rarely(self) -> None:
        """72 turns, about 100,000 tokens if never cut: the prefix breaks in at most 3 turns."""
        result = prefix_breaks.simulate(turns=72, limit_tokens=60_000, search=False)
        assert result.total_tokens > 95_000
        assert len(result.breaks) <= 3

    def test_with_the_search_the_prefix_does_not_break_in_every_turn(self) -> None:
        """The pieces grow the history, so the eviction leaves more room: no two breaks in a row."""
        result = prefix_breaks.simulate(turns=72, limit_tokens=60_000, search=True)
        assert len(result.breaks) <= 4
        assert all(b - a > 3 for a, b in zip(result.breaks, result.breaks[1:], strict=False))
