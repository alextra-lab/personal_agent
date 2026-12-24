"""FRE-1990 (PR 2) — the stored turn extends the last request of the turn, in the real flow.

Two real orchestrator turns, the real history code and the real client (only the model and the
tools are fake). Turn one runs two tool rounds with reasoning. The product code stores it. Turn
two loads the history. The first request of turn two must start with every message of the last
request of turn one, in the keys that the server renders. Without the sent form, it diverges at
the user message.

The text is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from scripts.eval.fre1990 import offline, wait

from personal_agent.config import settings
from personal_agent.orchestrator import Orchestrator
from personal_agent.orchestrator.session_history import REPLAY_HEADER, load_history, store_turn

_THOUGHT = "I will read the next page and compare it with the first. " * 30


@pytest.fixture(autouse=True)
def _switch_on() -> Iterator[None]:
    keep, limit = (
        settings.conversation_keep_tool_results,
        settings.conversation_history_limit_tokens,
    )
    settings.conversation_keep_tool_results = True
    settings.conversation_history_limit_tokens = 200_000
    try:
        yield
    finally:
        settings.conversation_keep_tool_results = keep
        settings.conversation_history_limit_tokens = limit


async def _two_turns(*, sent: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Any]:
    texts = iter(("PAGE ONE " * 300, "PAGE TWO " * 300))
    registry = offline.build_registry({"fetch_url": lambda _args: next(texts)})
    orchestrator = Orchestrator()
    session_id = f"fre1990-sent-{sent}"
    rows_0 = [
        offline.history_row("user", "Hello.", "t0"),
        offline.history_row("assistant", "Hello. How can I help?", "t0"),
    ]
    offline.seed_session(orchestrator, session_id, rows_0)
    steps = [
        offline.ScriptedStep(
            calls=(("fetch_url", {"url": f"https://example.org/{n}"}),), reasoning=_THOUGHT
        )
        for n in range(2)
    ]
    turn_1 = await offline.run_turn(
        orchestrator, session_id, "Compare the two pages.", "t1", steps, "They differ.", registry
    )
    rows_1 = [
        *rows_0,
        offline.history_row("user", "Compare the two pages.", "t1"),
        offline.history_row("assistant", str(turn_1.result["reply"]), "t1"),
    ]
    exchange = store_turn(
        turn_1.result.get("tool_rounds", ()), "t1", turn_1.result.get("sent_turn") if sent else None
    )
    assert exchange is not None
    history = load_history(rows_1, [exchange], limit_tokens=200_000).messages
    offline.seed_session(orchestrator, session_id, history)
    turn_2 = await offline.run_turn(
        orchestrator, session_id, "Which is longer?", "t2", [], "ok", registry
    )
    return list(turn_1.requests[-1].messages), list(turn_2.requests[0].messages), turn_1.result


def _rendered(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop what the chat template does not render: the ids of the calls and their index."""
    out: list[dict[str, Any]] = []
    for message in messages:
        copy = {k: v for k, v in message.items() if k != "tool_call_id"}
        if copy.get("tool_calls"):
            copy["tool_calls"] = [{"function": c["function"]} for c in copy["tool_calls"]]
        out.append(copy)
    return out


class TestRealFlow:
    """The next request starts with the last request of the turn before."""

    @pytest.mark.asyncio
    async def test_the_result_carries_the_sent_turn_when_the_switch_is_on(self) -> None:
        """The orchestrator hands the service the bytes that it sent."""
        _, _, result = await _two_turns(sent=True)
        sent = result["sent_turn"]
        assert sent.user.startswith("<turn_context>")
        assert [m["role"] for m in sent.messages][-1] == "tool"

    @pytest.mark.asyncio
    async def test_the_stored_turn_extends_the_last_request(self) -> None:
        """No message of the last request differs in the next one."""
        last, next_first, _ = await _two_turns(sent=True)
        assert wait.first_divergence(_rendered(last), _rendered(next_first)) is None
        thoughts = [m.get("reasoning_content") for m in last]
        assert any(thoughts), "the scripted reasoning must reach the last request"
        assert thoughts == [m.get("reasoning_content") for m in next_first[: len(last)]]
        assert next_first[-1]["content"].endswith("Which is longer?")
        assert not any(REPLAY_HEADER in str(m.get("content", "")) for m in next_first)

    @pytest.mark.asyncio
    async def test_the_plain_form_diverges_at_the_user_message(self) -> None:
        """The control: the form of before breaks the prefix at message 2 (the user message)."""
        last, next_first, _ = await _two_turns(sent=False)
        assert wait.first_divergence(_rendered(last), _rendered(next_first)) == 2

    @pytest.mark.asyncio
    async def test_the_block_of_the_turn_names_its_own_time(self) -> None:
        """The label does not say 'current' in a block that a later turn reads."""
        last, _, _ = await _two_turns(sent=True)
        user = next(
            m for m in last if m["role"] == "user" and "<turn_context>" in str(m["content"])
        )
        assert "Time of this turn:" in user["content"]
        assert "Current time:" not in user["content"]
