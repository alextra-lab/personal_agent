"""FRE-1314: pin the premise behind the "latent" rows of the block-form guard audit.

Several ``isinstance(content, str)`` guards are safe only because block-form content (a list of
typed blocks, ADR-0101/0102) never reaches them. Two facts carry that claim:

1. Block form lives in the current turn's ``ctx.messages`` only. A turn rebuilds its history from
   the stored string messages, so an attachment turn never comes back as blocks.
2. The compaction paths keep the current request out of the band they hand to the summariser, so
   ``context_compressor._format_messages_for_compression`` never meets a block list.

If one of these tests fails, a latent row of the audit is live: re-read the audit on FRE-1314.
The summariser is mocked: the real compressor role is a paid API.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from personal_agent.orchestrator import within_session_compression as wsc
from personal_agent.orchestrator.orchestrator import Orchestrator

_IMAGE_BLOCK = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
_BLOCK_REQUEST: list[dict[str, Any]] = [
    {"type": "text", "text": "what is in this image?"},
    _IMAGE_BLOCK,
]
_WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet " * 400


def _msg(role: str, content: Any, **extra: Any) -> dict[str, Any]:
    return {"role": role, "content": content, **extra}


def _tool_round(i: int) -> list[dict[str, Any]]:
    call = {"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    return [
        _msg("assistant", "", tool_calls=[call]),
        _msg("tool", f"result {i} {_WORDS}", tool_call_id=f"c{i}", name="read"),
    ]


def _block_messages(summariser_input: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in summariser_input if not isinstance(m.get("content"), str)]


def test_each_orchestrator_owns_its_session_manager() -> None:
    """Block-form ``ctx.messages`` written back by one turn cannot reach the next turn's session."""
    first, second = Orchestrator(), Orchestrator()
    assert first.session_manager is not second.session_manager


@pytest.mark.asyncio
async def test_compact_turn_in_place_never_summarises_a_block_form_request() -> None:
    """The request is held out of ``middle``, so the compressor never formats a block list."""
    messages = [
        _msg("system", "system prompt"),
        _msg("user", "an earlier question"),
        _msg("assistant", "an earlier answer"),
        _msg("user", _BLOCK_REQUEST),
    ]
    for i in range(5):
        messages.extend(_tool_round(i))
    summarise = AsyncMock(return_value=("## Conversation Summary\n- read files", 1))

    with patch.object(wsc, "summarize_middle", summarise):
        turn = await wsc.compact_turn_in_place(
            messages,
            trace_id="t-fre1314",
            session_id="s-fre1314",
            bus=None,
            tail_tokens=500,
            request_index=3,
        )

    assert turn is not None
    summarise.assert_awaited()
    for call in summarise.await_args_list:
        assert _block_messages(call.args[0]) == []
    assert _BLOCK_REQUEST in [m["content"] for m in turn.messages]


@pytest.mark.asyncio
async def test_compress_in_place_never_summarises_a_block_form_request() -> None:
    """When the list ends on the request, the request sits in the tail, not in ``middle``."""
    messages = [_msg("system", "system prompt"), _msg("user", "task: gather logs")]
    for i in range(7):
        messages.extend(_tool_round(i))
    messages.append(_msg("user", _BLOCK_REQUEST))
    seen: list[list[dict[str, Any]]] = []

    async def fake_compress_turns(msgs: list[dict[str, Any]], **_: Any) -> str:
        seen.append(list(msgs))
        return "## Conversation Summary\n- ran queries"

    with patch(
        "personal_agent.orchestrator.context_compressor.compress_turns",
        side_effect=fake_compress_turns,
    ):
        compressed, record = await wsc.compress_in_place(
            messages,
            trace_id="t-fre1314",
            session_id="s-fre1314",
            trigger="hard",
            bus=None,
            pre_pass_threshold_tokens=200,
            min_tail_tokens=30,
            min_tail_turns=2,
        )

    assert record.summariser_called is True
    assert seen, "the summariser was expected to run"
    assert all(_block_messages(batch) == [] for batch in seen)
    assert compressed[-1]["content"] == _BLOCK_REQUEST
