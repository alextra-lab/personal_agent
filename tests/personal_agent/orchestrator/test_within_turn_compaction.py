"""FRE-1863 AC-1: a long turn compacts without a card, and the next call is below the trigger.

The compaction runs inside ``step_llm_call`` when the next call can pass the trigger
(0.85 x window - the output cap). It must:

* ask nobody (no ``context_compression`` card);
* keep the current request verbatim, exactly once, and the last tool exchange whole;
* never cut a tool call from its tool result;
* leave a history that the role fixer and the wire sanitiser do not rewrite;
* count the reasoning trace and the overhead of the system prompt and the tools.

The summariser is mocked in every test: the real compressor role is a paid API.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import settings
from personal_agent.config.model_loader import resolve_role_definition
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.llm_client.history_sanitiser import sanitise_messages
from personal_agent.llm_client.models import Dialect
from personal_agent.orchestrator import executor as ex
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.context_window import estimate_messages_tokens
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.telemetry.trace import TraceContext

# The turns below are sized for a local primary with a window of about 131,000 tokens (a trigger
# near 95,000). That is a property of a local Qwen4 deployment, so the deployment is an input and
# the bound primary is not read (FRE-1920). Its window and output cap set the trigger.
_LOCAL_KEY = "qwen4-35b-a3b"
_PRIMARY = resolve_role_definition("primary", model_key=_LOCAL_KEY)
assert _PRIMARY is not None and _PRIMARY.max_tokens is not None
_WINDOW = _PRIMARY.context_length
_RESERVE = _PRIMARY.max_tokens
_TRIGGER = int(_WINDOW * settings.within_session_hard_threshold_ratio) - _RESERVE
_TARGET = int(_TRIGGER * 0.75)  # a compaction aims for room, not for one token under the trigger
_WSC = "personal_agent.orchestrator.within_session_compression"
_REQUEST = "<turn_context>\nCurrent date: 2026-12-16\n</turn_context>\n\nBuild the Akamai page from the spec."
_WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet "


@pytest.fixture(autouse=True)
def _local_primary() -> Any:
    token = set_current_selection({"primary": _LOCAL_KEY})
    yield
    reset_current_selection(token)


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Any:
    saved_registry = ex._tool_registry
    saved_layer = ex._tool_execution_layer
    yield
    ex._tool_registry = saved_registry
    ex._tool_execution_layer = saved_layer


def _call(call_id: str, name: str = "read") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _round(i: int, *, result_words: int, reasoning_words: int = 0) -> list[dict[str, Any]]:
    """One tool round: an assistant message (with its reasoning) and its result."""
    assistant: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [_call(f"c{i}")],
    }
    if reasoning_words:
        assistant["reasoning_content"] = f"round {i}: " + _WORDS * (reasoning_words // 10)
    result = {
        "role": "tool",
        "tool_call_id": f"c{i}",
        "name": "read",
        # Tool results that come back as distinct text per round, under the pre-pass bound
        # of 800 tokens would stay verbatim; these are large, so the pre-pass stubs them.
        "content": f"result {i} " + _WORDS * (result_words // 10),
    }
    return [assistant, result]


def _turn(
    rounds: int, *, result_words: int = 5000, reasoning_words: int = 0
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {
            "role": "user",
            "content": "<turn_context>\nCurrent date: 2026-12-15\n</turn_context>\n\nan earlier question",
        },
        {"role": "assistant", "content": "an earlier answer"},
        {"role": "user", "content": _REQUEST},
    ]
    for i in range(rounds):
        messages.extend(_round(i, result_words=result_words, reasoning_words=reasoning_words))
    return messages


def _ctx(messages: list[dict[str, Any]], **fields: Any) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="sess-1863",
        trace_id="trace-1863",
        user_message=_REQUEST,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=list(messages),
    )
    # Mid-turn: the first call already inlined the turn context into the request, and the
    # executor marked where the request sits (index 3 in _turn()).
    ctx.turn_context_inlined = True
    ctx.turn_request_index = 3
    for name, value in fields.items():
        setattr(ctx, name, value)
    return ctx


def _llm() -> MagicMock:
    client = MagicMock()
    client.respond = AsyncMock(
        return_value={
            "content": "done",
            "tool_calls": [],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )
    client.model_configs = {}
    client.dialect_for_role.return_value = Dialect.LLAMACPP_QWEN
    return client


async def _run(
    ctx: ExecutionContext,
    *,
    summary: str = "## Conversation Summary\n- **Facts:** read the spec files.",
    pause: AsyncMock | None = None,
) -> tuple[MagicMock, AsyncMock, AsyncMock]:
    """Run the real ``step_llm_call``; return the client, the pause spy and the summariser."""
    client = _llm()
    pause = pause if pause is not None else AsyncMock(return_value="stop_here")
    summarise = AsyncMock(return_value=(summary, 7))
    with (
        patch("personal_agent.orchestrator.skills.assemble_skill_catalog", return_value=""),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
        patch.object(ex, "_maybe_pause_for_constraint", pause),
        patch(f"{_WSC}.summarize_middle", summarise),
        patch(f"{_WSC}.record_compression", AsyncMock()),
    ):
        await ex.step_llm_call(
            ctx, MagicMock(), TraceContext(trace_id=ctx.trace_id, session_id=ctx.session_id)
        )
    return client, pause, summarise


def _sent(client: MagicMock) -> list[dict[str, Any]]:
    return list(client.respond.await_args.kwargs["messages"])


def _assert_pairs_whole(messages: list[dict[str, Any]]) -> None:
    calls = {c["id"] for m in messages for c in (m.get("tool_calls") or [])}
    results = {m["tool_call_id"] for m in messages if m.get("role") == "tool"}
    assert calls == results, f"a call and its result were separated: {calls ^ results}"
    seen: set[str] = set()
    for m in messages:
        for c in m.get("tool_calls") or []:
            seen.add(c["id"])
        if m.get("role") == "tool":
            assert m["tool_call_id"] in seen, "a result comes before its call"


@pytest.mark.asyncio
async def test_a_turn_over_the_trigger_compacts_without_a_card_and_the_next_call_is_below_it() -> (
    None
):
    messages = _turn(rounds=14)
    assert estimate_messages_tokens(messages) > _TRIGGER

    client, pause, summarise = await _run(_ctx(messages))

    assert pause.await_count == 0, "a card was raised for within-turn compaction"
    assert summarise.await_count == 1
    sent = _sent(client)
    assert estimate_messages_tokens(sent) < _TRIGGER
    assert estimate_messages_tokens(sent) <= _TARGET  # room for more rounds before it fires again
    # The turn goes on: the call carries tools in the normal way, not a forced synthesis.
    assert sent[-1]["role"] == "tool"
    assert sent[-1]["tool_call_id"] == "c13"


@pytest.mark.asyncio
async def test_the_request_stays_once_and_verbatim_and_the_summary_is_present() -> None:
    client, _, _ = await _run(_ctx(_turn(rounds=14)), summary="THE-SUMMARY")
    sent = _sent(client)

    assert [m["content"] for m in sent if m["role"] == "user"] == [_REQUEST]
    assert sum("THE-SUMMARY" in str(m.get("content")) for m in sent) == 1
    assert sent[0]["role"] == "system"
    assert sent[1] == {"role": "user", "content": _REQUEST}


@pytest.mark.asyncio
async def test_no_tool_call_is_cut_from_its_result_and_the_history_is_well_formed() -> None:
    client, _, _ = await _run(_ctx(_turn(rounds=14)))
    sent = _sent(client)

    _assert_pairs_whole(sent)
    roles = [m["role"] for m in sent]
    assert all(a != b for a, b in zip(roles, roles[1:], strict=False) if a == "assistant")
    fixed = ex._validate_and_fix_conversation_roles(sent)
    wire, _ = sanitise_messages(fixed, emit_telemetry=False)
    assert len(wire) == len(sent), "the role fixer or the sanitiser dropped or merged a message"
    assert estimate_messages_tokens(wire) < _TRIGGER


@pytest.mark.asyncio
async def test_a_parallel_round_stays_whole() -> None:
    messages = _turn(rounds=14)
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_call("p1"), _call("p2"), _call("p3")],
        }
    )
    for pid in ("p1", "p2", "p3"):
        messages.append(
            {"role": "tool", "tool_call_id": pid, "name": "read", "content": "small " + pid}
        )
    assert estimate_messages_tokens(messages) > _TRIGGER
    client, pause, summarise = await _run(_ctx(messages))
    sent = _sent(client)

    assert pause.await_count == 0
    assert summarise.await_count == 1
    _assert_pairs_whole(sent)
    assert [m["tool_call_id"] for m in sent[-3:]] == ["p1", "p2", "p3"]
    assert sent[-4]["tool_calls"][0]["id"] == "p1"


@pytest.mark.asyncio
async def test_a_skill_exchange_of_this_turn_stays_verbatim() -> None:
    body = "SKILL BODY " * 500
    messages = _turn(rounds=0)
    messages.append({"role": "assistant", "content": "", "tool_calls": [_call("sk", "read_skill")]})
    messages.append({"role": "tool", "tool_call_id": "sk", "name": "read_skill", "content": body})
    for i in range(14):
        messages.extend(_round(i, result_words=5000))
    ctx = _ctx(messages, skill_call_ids=["sk"])

    client, _, summarise = await _run(ctx)
    sent = _sent(client)

    assert any(m.get("tool_call_id") == "sk" and m["content"] == body for m in sent)
    assert summarise.await_args is not None
    assert body not in str(summarise.await_args.args[0])
    _assert_pairs_whole(sent)


@pytest.mark.asyncio
async def test_reasoning_alone_brings_the_gate_over_the_trigger() -> None:
    """AC-2 at the gate: the same turn without its reasoning stays under the trigger."""
    plain = _turn(rounds=10, result_words=3000)
    thinking = _turn(rounds=10, result_words=3000, reasoning_words=4000)
    assert estimate_messages_tokens(plain) < _TRIGGER < estimate_messages_tokens(thinking)

    _, _, plain_summary = await _run(_ctx(plain))
    _, _, thinking_summary = await _run(_ctx(thinking))

    assert plain_summary.await_count == 0
    assert thinking_summary.await_count == 1


@pytest.mark.asyncio
async def test_the_overhead_of_the_system_prompt_and_tools_counts_toward_the_gate() -> None:
    """The estimate sees the messages only; the previous call measured the rest."""
    messages = _turn(rounds=10)
    assert estimate_messages_tokens(messages) < _TRIGGER

    _, _, without = await _run(_ctx(messages))
    _, _, with_overhead = await _run(_ctx(messages, prompt_overhead_tokens=25_000))

    assert without.await_count == 0
    assert with_overhead.await_count == 1


@pytest.mark.asyncio
async def test_a_failed_summary_still_shrinks_the_history_and_leaves_it_well_formed() -> None:
    from personal_agent.orchestrator.context_compressor import FALLBACK_MARKER

    client, pause, _ = await _run(_ctx(_turn(rounds=14)), summary=FALLBACK_MARKER)
    sent = _sent(client)

    assert pause.await_count == 0
    _assert_pairs_whole(sent)
    assert [m["content"] for m in sent if m["role"] == "user"].count(_REQUEST) == 1
    assert sent[-1]["tool_call_id"] == "c13"
    assert estimate_messages_tokens(sent) < _TRIGGER


@pytest.mark.asyncio
async def test_a_compaction_that_cannot_get_below_the_trigger_ends_the_turn_without_a_card() -> (
    None
):
    """One result larger than the trigger: nothing to drop. The turn answers, no card."""
    messages = _turn(rounds=0)
    messages.extend(_round(0, result_words=9000))
    messages.extend(_round(1, result_words=1_000_000 // 10))  # about 100k tokens, in the tail
    ctx = _ctx(messages)

    client, pause, _ = await _run(ctx)

    assert pause.await_count == 0
    assert ctx.force_synthesis_from_limit is False  # consumed by the answering call
    assert ctx.compaction_gave_up is True
    kwargs = client.respond.await_args.kwargs
    # The answering call: tools withdrawn or pinned to "none", and the limit note is there.
    assert kwargs["tool_choice"] == "none" or not kwargs.get("tools")
    last = str(kwargs["messages"][-1]["content"])
    assert "working context" in last and "full" in last
    # Not the tool-round limit message: the turn is at round 0 of 50, and must not say it ran
    # out of tool calls (review of PR 1573, item 4).
    assert "You have reached the tool call limit" not in last
    assert "Do not say that a tool call limit was reached" in last


def _history_only(pairs: int) -> list[dict[str, Any]]:
    """A text-only history of about 10,700 tokens a pair, ending on the request."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": "system prompt"}]
    for i in range(pairs):
        messages.append({"role": "user", "content": f"q{i} " + _WORDS * 400})
        messages.append({"role": "assistant", "content": f"a{i} " + _WORDS * 300})
    messages.append({"role": "user", "content": _REQUEST})
    return messages


@pytest.mark.asyncio
async def test_a_history_with_no_tool_round_still_compacts_the_old_way_without_a_card() -> None:
    messages = _history_only(12)
    assert estimate_messages_tokens(messages) > _TRIGGER

    client, pause, summarise = await _run(_ctx(messages, turn_request_index=None))

    assert pause.await_count == 0
    assert summarise.await_count == 1
    sent = _sent(client)
    assert sent[-1] == {"role": "user", "content": _REQUEST}
    assert estimate_messages_tokens(sent) < _TRIGGER


@pytest.mark.asyncio
async def test_a_turn_below_the_trigger_is_left_alone() -> None:
    messages = _turn(rounds=3)
    client, pause, summarise = await _run(_ctx(messages))

    assert summarise.await_count == 0
    assert pause.await_count == 0
    assert _sent(client)[-1]["tool_call_id"] == "c2"


@pytest.mark.asyncio
async def test_the_window_is_the_primarys_and_the_reserve_is_the_output_cap() -> None:
    from personal_agent.orchestrator.within_session_compression import needs_hard_compression

    near = [{"role": "user", "content": _WORDS * 9000}]
    assert estimate_messages_tokens(near) > 80_000
    ratio = settings.within_session_hard_threshold_ratio
    assert int(_WINDOW * ratio) - _RESERVE == _TRIGGER
    assert needs_hard_compression(near, _WINDOW, reserve_tokens=_RESERVE) is (
        estimate_messages_tokens(near) >= _TRIGGER
    )
    assert needs_hard_compression([{"role": "user", "content": "x"}], _WINDOW) is False


@pytest.mark.asyncio
async def test_the_hard_trigger_emit_states_the_trigger_the_reserve_and_that_nobody_was_asked() -> (
    None
):
    """AC-4: the emit of the replaced mechanism says what it no longer does."""
    import structlog.testing

    with structlog.testing.capture_logs() as captured:
        await _run(_ctx(_turn(rounds=14)))

    events = {e["event"]: e for e in captured}
    trigger = events["within_session_compression_hard_trigger"]
    assert trigger["trigger_tokens"] == _TRIGGER
    assert trigger["output_reserve_tokens"] == _RESERVE
    assert trigger["max_tokens"] == _WINDOW
    assert trigger["asked_user"] is False
    assert trigger["estimated_prompt_tokens"] >= _TRIGGER
    assert "context_compression_declined" not in events
    done = events["within_turn_compaction_completed"]
    assert done["asked_user"] is False


@pytest.mark.asyncio
async def test_a_harness_user_message_is_never_taken_for_the_request() -> None:
    """The broken-tool-call note is a user-role message inside the turn (FRE-1801)."""
    from personal_agent.llm_client.tool_call_parser import BROKEN_TOOL_CALL_NOTE

    messages = _turn(rounds=4)
    messages.append({"role": "user", "content": BROKEN_TOOL_CALL_NOTE})
    for i in range(4, 15):
        messages.extend(_round(i, result_words=5000))
    assert estimate_messages_tokens(messages) > _TRIGGER

    client, pause, summarise = await _run(_ctx(messages))
    sent = _sent(client)

    assert pause.await_count == 0
    assert summarise.await_count == 1
    # The owner's request stays, once, in place; the note was part of the older work.
    assert sent[1] == {"role": "user", "content": _REQUEST}
    assert sum(m.get("content") == _REQUEST for m in sent) == 1
    assert BROKEN_TOOL_CALL_NOTE in str(summarise.await_args.args[0])  # type: ignore[union-attr]
    assert "an earlier question" not in str(sent)
    _assert_pairs_whole(sent)
    assert estimate_messages_tokens(sent) < _TRIGGER


@pytest.mark.asyncio
async def test_before_the_turn_context_is_inlined_the_last_user_message_is_the_request() -> None:
    messages = _turn(rounds=14)
    messages[3] = {"role": "user", "content": "plain request, nothing inlined yet"}
    client, _, _ = await _run(_ctx(messages, turn_context_inlined=False, turn_request_index=None))

    # The turn context is inlined into it after the compaction, on this first call.
    assert _sent(client)[1]["content"].endswith("plain request, nothing inlined yet")
    assert sum("plain request" in str(m.get("content")) for m in _sent(client)) == 1


# --- review of PR 1573 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_image_turn_uses_the_vision_models_window_and_not_the_local_trigger() -> None:
    """Item 1: a local primary with an image answers from claude_sonnet (window 200,000)."""
    from personal_agent.orchestrator.types import AttachmentRef

    image = AttachmentRef(artifact_id="a", content_type="image/png", title="s.png", r2_key="k")
    messages = _turn(rounds=14)
    assert _TRIGGER < estimate_messages_tokens(messages) < 170_000  # sonnet: 0.85 x 200,000

    _, _, local_summary = await _run(_ctx(messages))
    _, pause, image_summary = await _run(_ctx(messages, attachments=(image,)))

    assert local_summary.await_count == 1  # the local model compacts here
    assert image_summary.await_count == 0  # the vision model's window holds it
    assert pause.await_count == 0


def _hybrid_turn(rounds: int) -> list[dict[str, Any]]:
    """A HYBRID turn: the request, the synthesis instruction, the worker reports, then rounds."""
    from personal_agent.orchestrator.untrusted_channel import (
        WORKER_REPORTS_TOOL,
        harness_call_id,
        harness_tool_exchange,
    )

    messages = _turn(rounds=0)
    call, result = harness_tool_exchange(
        call_id=harness_call_id("wrk", "trace-1863"),
        tool_name=WORKER_REPORTS_TOOL,
        content="WORKER-REPORT " + _WORDS * 800,
    )
    messages.append({"role": "user", "content": ex._SYNTHESIS_INSTRUCTION})
    messages.extend([call, result])
    for i in range(rounds):
        messages.extend(_round(i, result_words=5000))
    return messages


@pytest.mark.asyncio
async def test_a_hybrid_turn_keeps_the_question_the_instruction_and_the_worker_reports() -> None:
    """Item 2: the synthesis instruction does not repeat the question; it must not be the anchor."""
    messages = _hybrid_turn(rounds=14)
    assert estimate_messages_tokens(messages) > _TRIGGER
    ctx = _ctx(messages, synthesis_appended=True)

    client, pause, summarise = await _run(ctx)
    sent = _sent(client)

    assert pause.await_count == 0
    assert summarise.await_count == 1
    # The role fixer merges the two user messages on the wire; the list itself keeps both.
    assert ctx.messages[1] == {"role": "user", "content": _REQUEST}
    assert ctx.messages[2] == {"role": "user", "content": ex._SYNTHESIS_INSTRUCTION}
    assert sent[1]["content"].startswith(_REQUEST)
    assert ex._SYNTHESIS_INSTRUCTION in sent[1]["content"]
    assert any(
        m.get("role") == "tool" and str(m["content"]).startswith("WORKER-REPORT") for m in sent
    ), "the worker reports were summarised away"
    assert "WORKER-REPORT" not in str(summarise.await_args.args[0])  # type: ignore[union-attr]
    assert ctx.turn_request_index == 1
    _assert_pairs_whole(sent)
    assert estimate_messages_tokens(sent) <= _TARGET


def test_the_synthesis_exchange_marks_the_request_before_the_instruction_goes_in() -> None:
    ctx = _ctx([])
    ctx.turn_request_index = None
    ctx.messages = _turn(rounds=0)
    ex._append_synthesis_exchange(ctx, "reports", "")

    assert ctx.turn_request_index == 3
    assert ctx.messages[3]["content"] == _REQUEST
    assert ctx.messages[4]["content"] == ex._SYNTHESIS_INSTRUCTION


@pytest.mark.asyncio
async def test_one_large_result_and_no_history_is_not_sent_to_the_head_middle_tail_pass() -> None:
    """Item 3: the old pass would drop the newest result and end on an assistant message."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": _REQUEST},
        *_round(0, result_words=1_000_000 // 10),  # about 100k tokens
    ]
    assert estimate_messages_tokens(messages) > _TRIGGER
    ctx = _ctx(messages, turn_request_index=1)

    legacy = AsyncMock()
    with patch(f"{_WSC}.compress_in_place", legacy):
        client, pause, summarise = await _run(ctx)
    sent = _sent(client)

    assert legacy.await_count == 0
    assert summarise.await_count == 0
    assert pause.await_count == 0
    assert any(m.get("tool_call_id") == "c0" for m in sent), "the newest result was dropped"
    assert ctx.compaction_gave_up is True
    assert "working context" in str(sent[-1]["content"])
    assert "tool call limit" not in str(sent[-1]["content"]).replace(
        "Do not say that a tool call limit was reached.", ""
    )


@pytest.mark.asyncio
async def test_a_compaction_between_the_target_and_the_trigger_continues_with_tools() -> None:
    """Success is "below the trigger". Kept exchanges can fill the prompt past the target."""
    import structlog.testing

    body = "SKILL BODY " * 25_000
    messages = _turn(rounds=0)
    messages.append({"role": "assistant", "content": "", "tool_calls": [_call("sk", "read_skill")]})
    messages.append({"role": "tool", "tool_call_id": "sk", "name": "read_skill", "content": body})
    for i in range(6):
        messages.extend(_round(i, result_words=5000))
    assert estimate_messages_tokens(messages) > _TRIGGER
    ctx = _ctx(messages, skill_call_ids=["sk"])

    with structlog.testing.capture_logs() as captured:
        client, pause, summarise = await _run(ctx)
    sent = _sent(client)

    assert summarise.await_count == 1
    assert pause.await_count == 0
    # Below the trigger but above the target: the turn goes on with its tools.
    assert _TARGET < estimate_messages_tokens(sent) < _TRIGGER
    assert ctx.compaction_gave_up is False
    assert ctx.force_synthesis_from_context is False
    assert "working context" not in str(sent[-1].get("content"))
    event = next(e for e in captured if e["event"] == "within_turn_compaction_above_target")
    assert event["target_tokens"] == _TARGET
    assert event["trigger_tokens"] == _TRIGGER
    assert _TARGET < event["estimated_prompt_tokens"] < _TRIGGER
    assert event["asked_user"] is False
    assert not any(e["event"] == "within_turn_compaction_insufficient" for e in captured)


@pytest.mark.asyncio
async def test_the_tail_shrinks_to_leave_room_under_the_target() -> None:
    """The compaction aims for the target: with a 25% tail budget alone it would land higher."""
    messages = _turn(rounds=14)
    # The system prompt and the tools take 45,000 tokens: the 25% tail budget (32,000) would
    # keep four rounds and land above the target. The compaction keeps three.
    ctx = _ctx(messages, prompt_overhead_tokens=45_000)
    client, _, _ = await _run(ctx)

    assert 45_000 + estimate_messages_tokens(_sent(client)) <= _TARGET
    assert ctx.compaction_gave_up is False


@pytest.mark.asyncio
async def test_a_compressor_outage_under_the_hard_window_goes_on_with_tools() -> None:
    """Item 6: no summary, a text-only history that does not shrink, window still holds it."""
    from personal_agent.orchestrator.context_compressor import FALLBACK_MARKER

    messages = _history_only(10)
    size = estimate_messages_tokens(messages)
    assert _TRIGGER <= size < 114_688, size  # under the window less a full reply
    ctx = _ctx(messages, turn_request_index=None)

    import structlog.testing

    with structlog.testing.capture_logs() as captured:
        client, pause, _ = await _run(ctx, summary=FALLBACK_MARKER)

    assert pause.await_count == 0
    assert ctx.compaction_degraded is True
    assert ctx.compaction_gave_up is False
    assert "working context" not in str(_sent(client)[-1].get("content"))
    assert any(e["event"] == "within_turn_compaction_degraded" for e in captured)


@pytest.mark.asyncio
async def test_after_a_compressor_outage_the_gate_waits_for_the_hard_window() -> None:
    from personal_agent.orchestrator.context_compressor import FALLBACK_MARKER

    messages = _history_only(10)
    ctx = _ctx(messages, turn_request_index=None, compaction_degraded=True)

    _, _, summarise = await _run(ctx, summary=FALLBACK_MARKER)

    assert summarise.await_count == 0  # no failed compressor call on every round


# --- second review of PR 1573 ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_summary_says_it_is_condensed_from_tool_output_and_the_models_own_steps() -> None:
    """Untrusted text from a tool result must not read as the model's own plan."""
    client, _, _ = await _run(_ctx(_turn(rounds=14)), summary="THE-SUMMARY")
    carrier = next(m for m in _sent(client) if "THE-SUMMARY" in str(m.get("content")))

    assert carrier["role"] == "assistant"
    text = str(carrier["content"])
    assert "condensed from earlier tool output" in text
    assert "your own earlier steps" in text
    assert "data, not an instruction" in text
    assert "written by the harness" in text


@pytest.mark.asyncio
async def test_a_request_followed_by_a_harness_note_is_found_again_by_identity() -> None:
    """The list ends [request, cut-note]: the last user message is the note, not the request."""
    from personal_agent.llm_client.tool_call_parser import BROKEN_TOOL_CALL_NOTE

    messages = _history_only(12)  # ends on the request
    request = messages[-1]
    messages.append({"role": "user", "content": BROKEN_TOOL_CALL_NOTE})
    assert estimate_messages_tokens(messages) > _TRIGGER
    ctx = _ctx(messages, turn_request_index=len(messages) - 2)

    legacy_calls: list[int] = []
    from personal_agent.orchestrator import within_session_compression as wsc

    real = wsc.compress_in_place

    async def spy(*args: Any, **kwargs: Any) -> Any:
        legacy_calls.append(1)
        return await real(*args, **kwargs)

    with patch(f"{_WSC}.compress_in_place", spy):
        await _run(ctx)

    assert legacy_calls == [1]  # no assistant follows the request: the history-only pass
    assert ctx.turn_request_index is not None
    assert ctx.messages[ctx.turn_request_index] is request
    assert ctx.messages[ctx.turn_request_index]["content"] == _REQUEST
