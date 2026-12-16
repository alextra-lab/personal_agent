"""FRE-1863 AC-2: the token estimate counts ``reasoning_content``.

FRE-1138 states that the estimator cannot see an assistant message's reasoning. On a local
model with thinking on, the reasoning of a tool round is thousands of tokens and the chat
template renders it back into the prompt inside the turn, so an estimate that skips it
under-counts the prompt that the compaction gate is meant to bound.
"""

from __future__ import annotations

from personal_agent.orchestrator.context_window import (
    estimate_message_tokens,
    estimate_messages_tokens,
)

_REASONING = "Let me think about which file holds the setting. " * 400


def test_the_estimate_includes_reasoning_content() -> None:
    plain = {"role": "assistant", "content": "ok"}
    thinking = {**plain, "reasoning_content": _REASONING}
    assert estimate_message_tokens(thinking) > estimate_message_tokens(plain) + 3000


def test_the_estimate_of_a_list_includes_reasoning_content() -> None:
    plain = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "ok"}]
    thinking = [plain[0], {**plain[1], "reasoning_content": _REASONING}]
    assert estimate_messages_tokens(thinking) > estimate_messages_tokens(plain) + 3000


def test_empty_or_missing_reasoning_adds_nothing() -> None:
    base = {"role": "assistant", "content": "ok"}
    assert estimate_message_tokens({**base, "reasoning_content": ""}) == estimate_message_tokens(
        base
    )
    assert estimate_message_tokens({**base, "reasoning_content": None}) == (
        estimate_message_tokens(base)
    )
