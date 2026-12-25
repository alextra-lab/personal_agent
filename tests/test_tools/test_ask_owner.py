# ruff: noqa: D101, D102, D103
"""The ``ask_owner`` tool: arguments, answers and the pause through the approval path (FRE-1874).

The pause tests run the real layer, the real transport and the real waiter registry. Only the
event push, the phase span and the decision write are replaced, so nothing leaves the process.
The owner is simulated: the patched push resolves the waiter as the WebSocket handler would.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.telemetry import TraceContext
from personal_agent.tools.ask_owner import (
    MAX_CHOICES,
    MAX_LABEL_CHARS,
    MAX_OTHER_CHARS,
    MAX_QUESTION_CHARS,
    AskOwnerError,
    ask_owner_executor,
    ask_owner_tool,
    parse_answers,
    parse_questions,
)
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.transport import AGUITransport
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b11"


def _q(
    text: str = "Which month?", labels: tuple[str, ...] = ("May", "June"), **kw: Any
) -> dict[str, Any]:
    return {"text": text, "choices": [{"label": label} for label in labels], **kw}


QUESTIONS = [
    _q("When do you travel?", ("January", "February")),
    _q("What do you like?", ("Museums", "Food", "Beaches"), multi_select=True),
]


class TestArguments:
    def test_one_to_four_questions_pass(self) -> None:
        for count in (1, 4):
            assert len(parse_questions([_q() for _ in range(count)]).questions) == count

    @pytest.mark.parametrize(
        "bad",
        [
            [],
            [_q() for _ in range(5)],
            [_q(labels=("only",))],
            [_q(labels=tuple(f"c{i}" for i in range(MAX_CHOICES + 1)))],
            [_q(labels=("same", "same"))],
            [_q(text="x" * (MAX_QUESTION_CHARS + 1))],
            [_q(text="")],
            [_q(labels=("x" * (MAX_LABEL_CHARS + 1), "ok"))],
            [{**_q(), "extra": 1}],
            "not a list",
        ],
    )
    def test_a_count_or_length_that_breaks_a_rule_is_refused(self, bad: object) -> None:
        with pytest.raises(AskOwnerError) as raised:
            parse_questions(bad)
        assert raised.value.code == "invalid_arguments"
        assert raised.value.retryable is True

    def test_the_tool_schema_states_the_same_bounds(self) -> None:
        schema = ask_owner_tool.parameters[0].json_schema or {}
        assert (schema["minItems"], schema["maxItems"]) == (1, 4)
        assert schema["items"]["properties"]["choices"]["maxItems"] == 4

    def test_the_description_says_when_to_ask(self) -> None:
        text = ask_owner_tool.description
        assert "only when an answer changes what you do" in text
        assert "numbered list" in text


class TestAnswers:
    def _set(self) -> Any:
        return parse_questions(QUESTIONS)

    def test_a_single_choice_a_multi_select_and_other(self) -> None:
        result = parse_answers(
            self._set(),
            [
                {"selected": ["January"], "other": None},
                {"selected": ["Museums", "Food"], "other": "  and hiking  "},
            ],
        )
        assert result == [
            {"question": "When do you travel?", "selected": ["January"], "other": None},
            {
                "question": "What do you like?",
                "selected": ["Museums", "Food"],
                "other": "and hiking",
            },
        ]

    def test_other_alone_answers_a_question_and_is_bounded(self) -> None:
        result = parse_answers(
            self._set(),
            [{"selected": [], "other": "x" * (MAX_OTHER_CHARS + 50)}, {"selected": []}],
        )
        assert result[0]["selected"] == []
        assert len(str(result[0]["other"])) == MAX_OTHER_CHARS
        assert result[1]["other"] is None

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "text",
            [{"selected": ["January"]}],
            [{"selected": ["March"]}, {"selected": []}],
            [{"selected": ["January", "February"]}, {"selected": []}],
            [{"selected": ["Museums", "Museums"]}, {"selected": []}],
            [5, {"selected": []}],
            [{"selected": [], "html": "<b>"}, {"selected": []}],
        ],
    )
    def test_an_answer_that_does_not_match_the_questions_is_refused(self, bad: object) -> None:
        with pytest.raises(AskOwnerError) as raised:
            parse_answers(self._set(), bad)
        assert raised.value.code == "invalid_answer"


class TestExecutorOutcomes:
    async def _run(self, decision: ApprovalDecision) -> dict[str, object]:
        approve = AsyncMock(return_value=decision)
        result = await ask_owner_executor(QUESTIONS, approve)
        assert approve.await_args is not None
        kwargs = approve.await_args.kwargs
        assert [q["text"] for q in kwargs["args"]["questions"]] == [
            "When do you travel?",
            "What do you like?",
        ]
        return result

    @pytest.mark.asyncio
    async def test_an_answered_card_returns_each_question_with_the_answer(self) -> None:
        result = await self._run(
            ApprovalDecision(
                decision="approve",
                answers=[{"selected": ["February"]}, {"selected": ["Food"], "other": "fado"}],
            )
        )
        assert result["status"] == "answered"
        assert result["answers"] == [
            {"question": "When do you travel?", "selected": ["February"], "other": None},
            {"question": "What do you like?", "selected": ["Food"], "other": "fado"},
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decision", ["timeout", "deny"])
    async def test_no_answer_is_a_clear_result_that_ends_the_turn(self, decision: str) -> None:
        result = await self._run(ApprovalDecision(decision=decision))  # type: ignore[arg-type]
        assert result["status"] == "no_answer"
        assert "End your turn" in str(result["next_action"])
        assert "do not call ask_owner again" in str(result["next_action"]).lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "decision",
        [
            ApprovalDecision(decision="connection_lost", reason="no active WS connection"),
            ApprovalDecision(decision="deny", reason="no_transport"),
            ApprovalDecision(decision="deny", reason="ui_disabled"),
        ],
    )
    async def test_with_no_form_to_show_the_model_is_told_to_ask_in_text(
        self, decision: ApprovalDecision
    ) -> None:
        with pytest.raises(AskOwnerError) as raised:
            await self._run(decision)
        assert raised.value.code == "not_available"
        assert "numbered list" in raised.value.next_action


# ── the pause and the resume through the real approval path ─────────────────


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Replace the push with an owner who answers with ``state['message']`` (or never)."""
    state: dict[str, Any] = {"message": None, "events": []}

    async def push(event: Any, session_id: str) -> bool:
        if type(event).__name__ == "ToolApprovalResolvedEvent":
            return True  # the answered-card event (FRE-1998 part C) is not a card
        state["events"].append(event)
        message = state["message"]
        if message is not None:
            conn = MagicMock()
            conn.session_id = session_id
            # The WebSocket handler calls _resolve_waiter with the whole inbound message.
            ws_endpoint._resolve_waiter(conn, event.request_id, message)
        return True

    @asynccontextmanager
    async def no_phase(**_kw: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(transport_mod, "_push_event", push)
    monkeypatch.setattr(transport_mod, "phase_span", no_phase)
    ws_endpoint._get_or_create_cancel_event(SESSION)  # the session has had a socket
    yield state
    ws_endpoint._session_cancel_events.pop(SESSION, None)
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)


def _layer(transport: Any) -> ToolExecutionLayer:
    registry = ToolRegistry()
    registry.register(ask_owner_tool, ask_owner_executor)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
        transport=transport,
    )


def _settings(timeout: float = 5.0) -> MagicMock:
    s = MagicMock()
    s.approval_ui_enabled = True
    s.approval_timeout_seconds = timeout
    s.approval_push_delay_seconds = 60.0
    return s


async def _call(layer: ToolExecutionLayer, timeout: float = 5.0) -> Any:
    with (
        patch("personal_agent.tools.executor.settings", _settings(timeout)),
        patch("personal_agent.transport.agui.transport.settings", _settings(timeout)),
    ):
        return await layer.execute_tool(
            "ask_owner",
            {"questions": QUESTIONS},
            TraceContext.new_trace(),
            session_id=SESSION,
            tool_call_id="call-1",
        )


def _transport() -> AGUITransport:
    transport = AGUITransport()
    transport.record_approval_decision = AsyncMock()  # type: ignore[method-assign]
    return transport


class TestThePauseUsesTheApprovalPath:
    @pytest.mark.asyncio
    async def test_one_card_the_owner_answers_and_the_turn_continues(
        self, owner: dict[str, Any]
    ) -> None:
        owner["message"] = {
            "type": "APPROVAL_DECISION",
            "decision": "approve",
            "answers": [{"selected": ["January"]}, {"selected": ["Museums"], "other": "fado"}],
        }
        transport = _transport()
        record = AsyncMock()
        transport.record_approval_decision = record  # type: ignore[method-assign]
        result = await _call(_layer(transport))

        assert result.success is True
        assert result.output["status"] == "answered"
        assert result.output["answers"][1] == {
            "question": "What do you like?",
            "selected": ["Museums"],
            "other": "fado",
        }
        # One card, the question card: the permission layer showed no "Allow ask_owner?" card.
        assert [e.tool for e in owner["events"]] == ["ask_owner"]
        assert owner["events"][0].args["questions"][0]["choices"][0] == {"label": "January"}
        # The decision is recorded through the existing path (a background write).
        for _ in range(5):
            await asyncio.sleep(0)
        record.assert_awaited_once()
        assert record.await_args is not None
        recorded = record.await_args.kwargs
        assert (recorded["tool"], recorded["decision"]) == ("ask_owner", "approve")

    @pytest.mark.asyncio
    async def test_no_answer_before_the_timeout_returns_the_no_answer_result(
        self, owner: dict[str, Any]
    ) -> None:
        result = await asyncio.wait_for(_call(_layer(_transport()), timeout=0.05), timeout=5)

        assert result.success is True
        assert result.output["status"] == "no_answer"
        assert ws_endpoint._session_approval_waiters.get(SESSION) is None

    @pytest.mark.asyncio
    async def test_a_session_with_no_socket_ever_is_told_to_ask_in_text(
        self, owner: dict[str, Any]
    ) -> None:
        ws_endpoint._session_cancel_events.pop(SESSION, None)
        result = await _call(_layer(_transport()))

        assert result.success is False
        assert result.error_detail is not None
        assert result.error_detail.code == "not_available"

    @pytest.mark.asyncio
    async def test_a_layer_with_no_transport_is_told_to_ask_in_text(
        self, owner: dict[str, Any]
    ) -> None:
        result = await _call(_layer(None))

        assert result.error_detail is not None
        assert result.error_detail.code == "not_available"
        assert owner["events"] == []


def test_the_tool_is_primary_only_and_governed() -> None:
    config: Callable[[], Any] = load_governance_config
    governance = config()
    assert "ask_owner" in governance.tools
    assert "ask_owner" not in governance.granted_sub_agent_tool_names()
