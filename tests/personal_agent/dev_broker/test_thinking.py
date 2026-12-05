# ruff: noqa: D101, D102, D103
"""The store of Sonnet's thinking blocks between the calls of a tool loop (FRE-1808 review, D)."""

from __future__ import annotations

from personal_agent.dev_broker.thinking import ThinkingStore

from .fakes import llm_response

_BLOCK = {"type": "thinking", "thinking": "plan", "signature": "sig"}


def _answer(call_ids: list[str], *blocks: dict[str, str]) -> object:
    return llm_response(
        content="",
        tool_calls=[{"id": call_id, "name": "bash", "arguments": "{}"} for call_id in call_ids],
        raw={"choices": [{"message": {"thinking_blocks": list(blocks)}}]},
    )


def _turn(call_id: str) -> list[dict[str, object]]:
    return [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "a", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": "ok"},
    ]


def test_the_store_is_bounded_and_drops_the_oldest_entry_first() -> None:
    store = ThinkingStore(max_entries=2)
    for call_id in ("a", "b", "c"):
        store.remember("job", _answer([call_id], _BLOCK))  # type: ignore[arg-type]

    assert store.prepare("job", _turn("a"))[1] is True
    assert store.prepare("job", _turn("b"))[1] is False
    assert store.prepare("job", _turn("c"))[1] is False


def test_a_read_keeps_an_entry_alive() -> None:
    store = ThinkingStore(max_entries=2)
    store.remember("job", _answer(["a"], _BLOCK))  # type: ignore[arg-type]
    store.remember("job", _answer(["b"], _BLOCK))  # type: ignore[arg-type]
    store.prepare("job", _turn("a"))
    store.remember("job", _answer(["c"], _BLOCK))  # type: ignore[arg-type]

    assert store.prepare("job", _turn("a"))[1] is False
    assert store.prepare("job", _turn("b"))[1] is True


def test_a_response_without_tool_calls_stores_nothing() -> None:
    store = ThinkingStore(max_entries=4)
    store.remember(
        "job", llm_response(raw={"choices": [{"message": {"thinking_blocks": [_BLOCK]}}]})
    )

    assert len(store) == 0


def test_every_call_of_a_parallel_turn_finds_the_blocks() -> None:
    store = ThinkingStore(max_entries=8)
    store.remember("job", _answer(["a", "b"], _BLOCK))  # type: ignore[arg-type]

    for call_id in ("a", "b"):
        messages, off = store.prepare("job", _turn(call_id))
        assert off is False
        assert messages[1]["thinking_blocks"] == [_BLOCK]


def test_a_stored_block_is_a_copy() -> None:
    store = ThinkingStore(max_entries=8)
    response = _answer(["a"], _BLOCK)
    store.remember("job", response)  # type: ignore[arg-type]
    response["raw"]["choices"][0]["message"]["thinking_blocks"][0]["signature"] = "changed"  # type: ignore[index]

    messages, _ = store.prepare("job", _turn("a"))

    assert messages[1]["thinking_blocks"][0]["signature"] == "sig"  # type: ignore[index]


def test_a_response_with_a_malformed_raw_body_stores_an_empty_entry() -> None:
    store = ThinkingStore(max_entries=8)
    store.remember("job", llm_response(tool_calls=[{"id": "a", "name": "n", "arguments": "{}"}]))

    messages, off = store.prepare("job", _turn("a"))

    assert off is False
    assert "thinking_blocks" not in messages[1]


def test_a_loop_that_started_with_thinking_off_stays_off() -> None:
    """Its tool turns have no thinking block, and Anthropic needs one when thinking is on."""
    store = ThinkingStore(max_entries=8)
    store.remember("job", _answer(["a"]), thinking_was_off=True)  # type: ignore[arg-type]

    messages, off = store.prepare("job", _turn("a"))

    assert off is True
    assert "thinking_blocks" not in messages[1]


def test_a_user_note_after_the_tool_results_does_not_end_the_loop() -> None:
    """litellm merges a user text that follows tool messages into the tool_result turn.

    Anthropic then still counts the assistant tool turn before it as part of the current loop.
    """
    store = ThinkingStore(max_entries=8)  # a broker that restarted: nothing is stored
    messages: list[dict[str, object]] = [*_turn("a"), {"role": "user", "content": "note"}]

    prepared, off = store.prepare("job", messages)

    assert off is True
    assert all("thinking_blocks" not in m for m in prepared)


def test_a_user_message_after_an_assistant_answer_ends_the_loop() -> None:
    store = ThinkingStore(max_entries=8)
    messages: list[dict[str, object]] = [
        *_turn("a"),
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "next"},
    ]

    assert store.prepare("job", messages)[1] is False


def test_the_note_case_still_gets_its_blocks_when_they_are_stored() -> None:
    store = ThinkingStore(max_entries=8)
    store.remember("job", _answer(["a"], _BLOCK))  # type: ignore[arg-type]
    messages: list[dict[str, object]] = [*_turn("a"), {"role": "user", "content": "note"}]

    prepared, off = store.prepare("job", messages)

    assert off is False
    assert prepared[1]["thinking_blocks"] == [_BLOCK]


def test_a_null_or_empty_tool_calls_field_is_not_a_tool_turn() -> None:
    store = ThinkingStore(max_entries=8)
    messages: list[dict[str, object]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "a", "tool_calls": None},
        {"role": "assistant", "content": "b", "tool_calls": []},
    ]

    assert store.prepare("job", messages)[1] is False
