"""Count the turns in which the prefix of the request breaks (FRE-1990, PR 3).

A long conversation fills the history limit. Then ``load_history`` turns old results into stubs, or
drops old turns. Each of these changes a message that an earlier request already sent, and the
local server re-reads the prompt from that message on. This tool replays a synthetic conversation
through the real ``store_turn`` and ``load_history``, turn by turn, with the marks that the service
would store. A turn "breaks" when the history of the turn before is not the start of the history of
this turn. The cost of a break is the number of tokens after the first message that changed.

No model runs. The text is synthetic, so the tool is safe for the repository.

Run from the repository root::

    uv run python -m scripts.eval.fre1990.prefix_breaks
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from personal_agent.config import settings
from personal_agent.orchestrator import session_history
from personal_agent.orchestrator.context_window import estimate_message_tokens
from personal_agent.orchestrator.session_history import (
    RetainedCall,
    StoredExchange,
    capture_sent_turn,
    load_history,
    store_turn,
)
from personal_agent.orchestrator.untrusted_channel import (
    EARLIER_RESULTS_TOOL,
    MEMORY_RECALL_TOOL,
    earlier_results_result,
    harness_tool_exchange,
    recalled_memory_result,
)

_FENCE = "<turn_context>\nDate of this turn: 2026-12-24\n</turn_context>\n\n"


@dataclass
class Simulation:
    """The outcome of one simulated conversation.

    Attributes:
        turns: The number of turns that loaded a history.
        breaks: The index of each turn whose prefix broke.
        reread_tokens: For each break, the tokens after the first changed message.
        history_tokens: The estimated size of the history at each turn.
        dropped_rows: The rows that the limit left out at each turn.
        total_tokens: The size of the history at the end, if it had never been cut.
    """

    turns: int
    breaks: list[int] = field(default_factory=list)
    reread_tokens: list[int] = field(default_factory=list)
    history_tokens: list[int] = field(default_factory=list)
    dropped_rows: list[int] = field(default_factory=list)
    total_tokens: int = 0

    @property
    def consecutive(self) -> int:
        """The number of breaks that follow a break in the very next turn."""
        return sum(1 for a, b in zip(self.breaks, self.breaks[1:], strict=False) if b == a + 1)


def _page(topic: str, chars: int) -> str:
    """Return a synthetic page of about ``chars`` characters about one topic."""
    sentence = f"The {topic} report number {{n}} says that the {topic} figure changed. "
    text = "".join(sentence.format(n=n) for n in range(chars // 60 + 1))
    return text[:chars]


def _first_difference(old: Sequence[dict[str, Any]], new: Sequence[dict[str, Any]]) -> int | None:
    """Return the index of the first message of ``old`` that ``new`` does not start with."""
    for index, message in enumerate(old):
        if index >= len(new) or json.dumps(message, sort_keys=True) != json.dumps(
            new[index], sort_keys=True
        ):
            return index
    return None


def pages_of(tokens: Sequence[int]) -> tuple[int, ...]:
    """Return the page sizes, in characters, that the estimate counts as ``tokens`` tokens."""
    probe = _page("topic", 20_000)
    chars_per_token = len(probe) / max(1, estimate_message_tokens({"content": probe}))
    return tuple(int(t * chars_per_token) for t in tokens)


def simulate(
    *,
    turns: int = 40,
    page_chars: int | Sequence[int] = 6_000,
    limit_tokens: int = 60_000,
    search: bool = False,
    target_ratio: float | None = None,
    memory_chars: int = 0,
    reasoning_chars: int = 0,
) -> Simulation:
    """Replay a conversation of ``turns`` turns, each with one page, and count the breaks.

    Args:
        turns: How many turns.
        page_chars: The size of each page, in characters. A sequence gives the size of each
            turn in turn, and repeats.
        memory_chars: The size of the recalled-memory result of each turn, 0 for none.
        reasoning_chars: The size of the reasoning that the call carries, 0 for none.
        limit_tokens: The history limit.
        search: Turn the search on. Each turn then also carries an ``earlier_results`` exchange
            from the search, the way the executor adds it.
        target_ratio: The share of the limit that an eviction goes down to, with and without the
            search. ``None`` keeps the values in the code.

    Returns:
        The breaks and their cost.
    """
    before = (
        session_history.EVICT_TARGET_RATIO,
        session_history.EVICT_TARGET_RATIO_WITH_SEARCH,
        settings.conversation_keep_tool_results,
        settings.conversation_search_evicted_results,
    )
    if target_ratio is not None:
        session_history.EVICT_TARGET_RATIO = target_ratio
        session_history.EVICT_TARGET_RATIO_WITH_SEARCH = target_ratio
    settings.conversation_keep_tool_results = True
    settings.conversation_search_evicted_results = search
    try:
        sizes = (page_chars,) if isinstance(page_chars, int) else tuple(page_chars)
        return _simulate(turns, sizes, limit_tokens, search, memory_chars, reasoning_chars)
    finally:
        (
            session_history.EVICT_TARGET_RATIO,
            session_history.EVICT_TARGET_RATIO_WITH_SEARCH,
            settings.conversation_keep_tool_results,
            settings.conversation_search_evicted_results,
        ) = before


def _simulate(
    turns: int,
    sizes: Sequence[int],
    limit_tokens: int,
    search: bool,
    memory_chars: int,
    reasoning_chars: int,
) -> Simulation:
    result = Simulation(turns=turns)
    rows: list[dict[str, Any]] = []
    exchanges: dict[str, StoredExchange] = {}
    previous: list[dict[str, Any]] | None = None
    for n in range(turns):
        trace = f"sim-{n:03d}"
        # A question about a topic of an earlier turn: the search has something to find.
        asked_about = f"topic{max(0, n - 7):03d}"
        question = f"What did the report say about {asked_about} figure?"
        loaded = load_history(
            rows,
            list(exchanges.values()),
            limit_tokens=limit_tokens,
            trace_id=trace,
            question=question if search else None,
        )
        for trace_id, call_id in loaded.newly_evicted:
            current = exchanges.get(trace_id)
            if current is not None:
                exchanges[trace_id] = replace(current, evicted=current.evicted | {call_id})
        result.history_tokens.append(loaded.estimated_tokens)
        result.dropped_rows.append(loaded.dropped_rows)
        if previous is not None:
            changed = _first_difference(previous, loaded.messages)
            if changed is not None:
                result.breaks.append(n)
                result.reread_tokens.append(
                    sum(estimate_message_tokens(m) for m in loaded.messages[changed:])
                )
        previous = loaded.messages
        call = RetainedCall(
            "fetch_url",
            {"url": f"https://example.org/{n}"},
            _page(f"topic{n:03d}", sizes[n % len(sizes)]),
            call_id=f"c{n}",
        )
        sent_messages: list[dict[str, Any]] = [{"role": "user", "content": _FENCE + question}]
        if memory_chars:
            sent_messages += harness_tool_exchange(
                call_id=f"m{n}",
                tool_name=MEMORY_RECALL_TOOL,
                content=recalled_memory_result(_page(f"memory{n:03d}", memory_chars)),
            )
        if loaded.search_block:
            sent_messages += [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "p1",
                            "type": "function",
                            "function": {"name": EARLIER_RESULTS_TOOL, "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "p1",
                    "name": EARLIER_RESULTS_TOOL,
                    "content": earlier_results_result(loaded.search_block),
                },
            ]
        thinking = (
            {"reasoning_content": _page(f"reasoning{n:03d}", reasoning_chars)}
            if reasoning_chars
            else {}
        )
        sent_messages += [
            {
                "role": "assistant",
                "content": "",
                **thinking,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "fetch_url",
                            "arguments": json.dumps(dict(call.arguments)),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "fetch_url", "content": call.content},
        ]
        sent = capture_sent_turn(sent_messages, 0)
        retained = RetainedCall(call.name, call.arguments, call.content, call_id="c1")
        exchange = store_turn([[retained]], trace, sent)
        if exchange is not None:
            exchanges[trace] = exchange
        rows += [
            {"role": "user", "content": question, "trace_id": trace},
            {"role": "assistant", "content": f"Answer {n}.", "trace_id": trace},
        ]
        result.total_tokens += (
            sum(estimate_message_tokens(m) for m in exchange.messages) if exchange else 0
        )
    return result


def _line(name: str, sim: Simulation) -> str:
    cost = sum(sim.reread_tokens)
    return (
        f"{name:34} turns {sim.turns}  prefix breaks {len(sim.breaks):2d} "
        f"({sim.consecutive} in the turn after a break)  tokens re-read {cost:,}"
    )


#: The conversations that ``main`` runs: the size of the page of each turn, in estimated tokens.
SCENARIOS: dict[str, tuple[int, ...]] = {
    "pages of 1,500 tokens": (1_500,),
    "18,000 and 25,000, alternating": (18_000, 25_000),
    "one of 25,000 in three": (2_000, 2_000, 25_000),
    "18,000 and 25,000, then four of 1,000": (18_000, 25_000, 1_000, 1_000, 1_000, 1_000),
}


def main(argv: Sequence[str] | None = None) -> int:
    """Print the breaks for the conversations in ``SCENARIOS``, with and without the search.

    Every turn carries a recalled-memory exchange and reasoning, as a real turn does.

    Args:
        argv: The arguments, or ``None`` for ``sys.argv``.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--turns", type=int, default=60)
    parser.add_argument("--limit", type=int, default=60_000)
    parser.add_argument("--memory-chars", type=int, default=6_000)
    parser.add_argument("--reasoning-chars", type=int, default=3_000)
    args = parser.parse_args(argv)
    for search in (False, True):
        for name, tokens in SCENARIOS.items():
            sim = simulate(
                turns=args.turns,
                page_chars=pages_of(tokens),
                limit_tokens=args.limit,
                search=search,
                memory_chars=args.memory_chars,
                reasoning_chars=args.reasoning_chars,
            )
            print(_line(f"{'search' if search else 'no search'}: {name}", sim))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
