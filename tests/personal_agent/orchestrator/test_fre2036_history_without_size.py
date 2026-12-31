"""FRE-2036: an older ``web_search`` call shows no ``size`` to the model, and the bytes are stable.

Glimmer copies its older calls. With ``size="full"`` in the history it asked for full in 19 of 33
normal searches; with no ``size`` in the older calls, in 0 of 27. The text that goes to the model
loses the argument. The stored message keeps it. The text is a pure function of the stored rows,
so every later turn and the early read of the conversation send the same bytes, and the prompt
cache of the model server stays valid.

Only made-up text.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent.orchestrator.session_history import (
    RetainedCall,
    StoredExchange,
    load_history,
    store_turn,
)


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": f"question {n}", "trace_id": f"t{n}"},
        {"role": "assistant", "content": f"answer {n}", "trace_id": f"t{n}"},
    ]


def _exchange(n: int, calls: list[RetainedCall]) -> StoredExchange:
    exchange = store_turn([calls], f"t{n}")
    assert exchange is not None
    return exchange


def _sent_arguments(loaded: Any) -> list[tuple[str, dict[str, Any]]]:
    """The ``(tool name, arguments)`` of each call in the loaded history."""
    return [
        (call["function"]["name"], json.loads(call["function"]["arguments"]))
        for message in loaded.messages
        for call in message.get("tool_calls") or []
    ]


def test_an_older_web_search_call_loses_size_in_the_history() -> None:
    """The model reads the call without ``size``; the other arguments stay."""
    exchange = _exchange(
        1,
        [
            RetainedCall(
                "web_search",
                {"query": "lyon rainfall", "categories": "news", "size": "full"},
                "results",
            )
        ],
    )

    loaded = load_history(_rows(1), [exchange], limit_tokens=50_000)

    assert _sent_arguments(loaded) == [
        ("web_search", {"query": "lyon rainfall", "categories": "news"})
    ]


def test_the_stored_message_keeps_size() -> None:
    """The store is not changed: only the text for the model loses the argument."""
    exchange = _exchange(1, [RetainedCall("web_search", {"query": "q", "size": "full"}, "results")])
    before = json.dumps(exchange.messages, sort_keys=True)

    load_history(_rows(1), [exchange], limit_tokens=50_000)

    stored = [
        json.loads(call["function"]["arguments"])
        for message in exchange.messages
        for call in message.get("tool_calls") or []
    ]
    assert stored == [{"query": "q", "size": "full"}]
    assert json.dumps(exchange.messages, sort_keys=True) == before


def test_two_loads_give_the_same_bytes() -> None:
    """The prompt cache needs the same bytes in every turn and in the early read."""
    exchanges = [
        _exchange(1, [RetainedCall("web_search", {"query": "a", "size": "full"}, "r1")]),
        _exchange(2, [RetainedCall("web_search", {"query": "b", "size": "brief"}, "r2")]),
    ]
    rows = _rows(1) + _rows(2)

    first = load_history(rows, exchanges, limit_tokens=50_000)
    second = load_history(rows, exchanges, limit_tokens=50_000)

    assert json.dumps(first.messages, sort_keys=True) == json.dumps(second.messages, sort_keys=True)
    assert _sent_arguments(first) == [
        ("web_search", {"query": "a"}),
        ("web_search", {"query": "b", "size": "brief"}),
    ]


def test_a_call_of_another_tool_keeps_its_arguments_byte_for_byte() -> None:
    """A tool with an argument named ``size`` is not touched, and no other call is re-encoded."""
    exchange = _exchange(
        1,
        [
            RetainedCall("search_logs", {"index": "x", "size": 5}, "r1"),
            RetainedCall("web_search", {"query": "no size here"}, "r2"),
        ],
    )
    stored = [
        call["function"]["arguments"]
        for message in exchange.messages
        for call in message.get("tool_calls") or []
    ]

    loaded = load_history(_rows(1), [exchange], limit_tokens=50_000)

    sent = [
        call["function"]["arguments"]
        for message in loaded.messages
        for call in message.get("tool_calls") or []
    ]
    assert sent == stored


def test_a_stub_names_the_query_and_never_a_size_of_full() -> None:
    """An evicted result shows the first argument; ``size="full"`` written first must not be it."""
    big = "word " * 6_000
    exchanges = [
        _exchange(1, [RetainedCall("web_search", {"size": "full", "query": "old query"}, big)]),
        _exchange(2, [RetainedCall("web_search", {"query": "new query"}, big)]),
    ]

    loaded = load_history(_rows(1) + _rows(2), exchanges, limit_tokens=9_000)

    stubs = [m["content"] for m in loaded.messages if m["role"] == "tool"]
    assert 'web_search "old query"' in stubs[0]


def _arguments_text(loaded: Any) -> list[str]:
    return [
        call["function"]["arguments"]
        for message in loaded.messages
        for call in message.get("tool_calls") or []
    ]


def test_a_call_with_size_brief_keeps_its_stored_text_byte_for_byte() -> None:
    """Glimmer writes ``size="brief"`` itself. The next request must show that call as it was sent."""
    exchange = _exchange(
        1,
        [
            RetainedCall("web_search", {"query": "a", "size": "brief"}, "r1"),
            RetainedCall("web_search", {"size": "BRIEF", "query": "b"}, "r2"),
        ],
    )
    stored = [
        call["function"]["arguments"]
        for message in exchange.messages
        for call in message.get("tool_calls") or []
    ]

    loaded = load_history(_rows(1), [exchange], limit_tokens=50_000)

    assert _arguments_text(loaded) == stored
    assert all("size" in text for text in stored)


def test_a_turn_with_only_brief_calls_gives_the_next_turn_the_same_bytes() -> None:
    """The prompt cache holds: the history of turn 2 starts with the history of turn 1, whole."""
    first = _exchange(1, [RetainedCall("web_search", {"query": "a", "size": "brief"}, "r1")])
    second = _exchange(2, [RetainedCall("web_search", {"query": "b"}, "r2")])

    after_one = load_history(_rows(1), [first], limit_tokens=50_000)
    after_two = load_history(_rows(1) + _rows(2), [first, second], limit_tokens=50_000)

    one = json.dumps(after_one.messages, sort_keys=True)
    assert json.dumps(after_two.messages[: len(after_one.messages)], sort_keys=True) == one


@pytest.mark.parametrize("value", ["full", "FULL", " Full "])
def test_size_full_is_read_as_the_tool_reads_it(value: str) -> None:
    """Any case and spaces: the executor runs such a call as full, so the history hides it."""
    exchange = _exchange(1, [RetainedCall("web_search", {"query": "a", "size": value}, "r1")])

    loaded = load_history(_rows(1), [exchange], limit_tokens=50_000)

    assert _sent_arguments(loaded) == [("web_search", {"query": "a"})]


def test_a_call_that_asked_for_full_keeps_the_form_of_the_store_for_non_ascii_text() -> None:
    """A French query is encoded as the store encodes it, so the form does not depend on ``size``."""
    plain = _exchange(1, [RetainedCall("web_search", {"query": "pluie à Lyon, été"}, "r1")])
    full = _exchange(
        2, [RetainedCall("web_search", {"query": "pluie à Lyon, été", "size": "full"}, "r2")]
    )

    loaded = load_history(_rows(1) + _rows(2), [plain, full], limit_tokens=50_000)

    texts = _arguments_text(loaded)
    assert texts[0] == texts[1] == '{"query": "pluie \\u00e0 Lyon, \\u00e9t\\u00e9"}'
