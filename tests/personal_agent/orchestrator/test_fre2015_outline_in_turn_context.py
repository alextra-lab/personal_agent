"""FRE-2015: the present outline rides the turn context, after the cached start.

* A conversation with no outline sends the same request as before (system prompt and messages).
* A conversation with an outline sends the same system prompt and the same tool definitions. The list
  sits in the fence of the last user message, after the block of the date.
* Every model call of one turn renders the same block.
"""

# ruff: noqa: D103

from __future__ import annotations

import copy
from typing import Any

import pytest

from personal_agent import conversation_outline as ol
from tests.personal_agent.orchestrator.test_current_datetime_injection import (
    _drive_step_llm_call,
    _make_ctx,
    _mock_llm,
)

SECRET = "Wilma's private plan"


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Any:
    import personal_agent.orchestrator.executor as _ex

    saved = (_ex._tool_registry, _ex._tool_execution_layer)
    yield
    _ex._tool_registry, _ex._tool_execution_layer = saved


def _block() -> str:
    outline = ol.build(None, ["The pyramids", f"- {SECRET}", "Religion"]).outline
    assert outline is not None
    return ol.turn_block(ol.mark(outline, "1.1").outline or outline)


async def _request(outline_block: str) -> dict[str, Any]:
    ctx: Any = _make_ctx()
    ctx.outline_block = outline_block
    llm = _mock_llm()
    await _drive_step_llm_call(ctx, llm)
    return llm.respond.call_args.kwargs  # type: ignore[no-any-return]


def _user(kwargs: dict[str, Any]) -> str:
    return next(str(m["content"]) for m in reversed(kwargs["messages"]) if m["role"] == "user")


@pytest.mark.asyncio
async def test_a_conversation_without_an_outline_sends_the_same_request_as_before() -> None:
    without = await _request("")
    assert "Outline of this conversation" not in _user(without)
    assert "[ ]" not in _user(without)
    # The block of the date and the question are all that the fence holds.
    assert _user(without).startswith("<turn_context>\n## Current Date & Time")
    assert _user(without).endswith("what is today's date")


@pytest.mark.asyncio
async def test_an_outline_changes_the_last_user_message_only_and_after_the_date() -> None:
    without = await _request("")
    with_outline = await _request(_block())
    assert with_outline["system_prompt"] == without["system_prompt"]
    assert with_outline.get("tools") == without.get("tools")
    text = _user(with_outline)
    # Take the block out, and the two requests are the same, message for message.
    stripped = copy.deepcopy(with_outline["messages"])
    for message in stripped:
        if message["role"] == "user":
            message["content"] = message["content"].replace("\n\n" + _block(), "")
    assert stripped == without["messages"]
    assert text.index("## Current Date & Time") < text.index("## Outline of this conversation")
    assert "1.1 [x] " + SECRET in text and "2 [ ] Religion" in text
    # The cached start does not hold the list or its words.
    assert SECRET not in with_outline["system_prompt"]
    # Nothing but the block differs.
    assert text.replace("\n\n" + _block(), "") == _user(without)


@pytest.mark.asyncio
async def test_the_first_hundred_characters_of_the_message_never_reach_the_list() -> None:
    """The debug log of a call shows the first 100 characters of a message: the list is after them."""
    text = _user(await _request(_block()))
    assert SECRET not in text[:300]


@pytest.mark.asyncio
async def test_two_calls_of_one_turn_render_the_same_block() -> None:
    ctx: Any = _make_ctx()
    ctx.outline_block = _block()
    llm = _mock_llm()
    await _drive_step_llm_call(ctx, llm)
    first = _user(llm.respond.call_args.kwargs)
    await _drive_step_llm_call(ctx, llm)
    assert _user(llm.respond.call_args.kwargs) == first
    assert first.count("## Outline of this conversation") == 1
