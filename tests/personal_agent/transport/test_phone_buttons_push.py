# ruff: noqa: D101, D102, D103
"""The buttons of the approval push (FRE-1998): what the push holds, and how a tap resolves a card.

The tests drive the clock like ``test_approval_push.py``: the patched sleep stands for the push
delay. The push itself is a mock, except in the last class, where it goes through the real sender
to a fake ntfy server on 127.0.0.1. No test sends anything to a real topic.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
import structlog

from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode, ToolPolicy
from personal_agent.governance.session_rules import clear_session_rules, session_rules
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.phone_approval import PhoneApprovalRegistry
from personal_agent.transport.agui.transport import AGUITransport, notify_owner_of_budget_question
from tests._helpers.permissions import use_rules
from tests.personal_agent.transport.fake_ntfy import FakeNtfy

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
MARKER = "ARG-MARKER-7f3a91c4"
REASON_MARKER = "REASON-MARKER-2b9e66d0"
ORIGIN = "https://pwa.test.invalid"
LINK = f"{ORIGIN}/c/{SESSION}"
REPLY = "https://ntfy.test.invalid/reply-topic-secret"
PUSH = "https://ntfy.test.invalid/push-topic-secret"
_PHONE_TOOL = "create_linear_issue"


class _Clock:
    def __init__(self) -> None:
        self.requested: list[float] = []
        self._gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        await self._gate.wait()

    def release(self) -> None:
        self._gate.set()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    fake = _Clock()
    monkeypatch.setattr(transport_mod, "_approval_push_sleep", fake.sleep, raising=False)
    monkeypatch.setattr(transport_mod, "_push_event", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    monkeypatch.setattr(settings, "owner_ntfy_url", PUSH)
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", None)
    yield fake
    ws_endpoint._session_cancel_events.pop(SESSION, None)
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)


@pytest_asyncio.fixture
async def registry(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PhoneApprovalRegistry]:
    """A registry for the transport. Its stream is a stub: the codes are fed by hand."""
    reg = PhoneApprovalRegistry()

    async def _idle() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(reg, "_run", _idle)
    monkeypatch.setattr(transport_mod, "phone_approvals", reg)
    yield reg
    await reg.stop()


def _buttons_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", REPLY)


def _mock_push(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> AsyncMock:
    push = AsyncMock(**kwargs) if kwargs else AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)
    return push


async def _let_tasks_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _drain() -> None:
    for _ in range(3):
        await asyncio.gather(*list(transport_mod._approval_push_tasks), return_exceptions=True)
        await _let_tasks_run()


def _start(
    *,
    tool: str = _PHONE_TOOL,
    window: float = 180.0,
    args: dict[str, Any] | None = None,
    **extra: Any,
) -> asyncio.Task[Any]:
    ws_endpoint._get_or_create_cancel_event(SESSION)  # the session has opened a socket
    return asyncio.create_task(
        AGUITransport().request_tool_approval(
            request_id="req-1",
            trace_id="trace-1",
            session_id=SESSION,
            tool=tool,
            args=args
            if args is not None
            else {"title": MARKER, "path": f"/x/{MARKER}", "url": f"https://{MARKER}.invalid"},
            risk_level="high",
            reason=f"command: {REASON_MARKER}",
            timeout_seconds=window,
            **extra,
        )
    )


def _answer_in_the_app(decision: str) -> None:
    waiter = ws_endpoint._session_approval_waiters[SESSION]["req-1"]
    waiter.payload = {"decision": decision}
    waiter.event.set()


def _call_parts(push: AsyncMock) -> tuple[str, str | None, str]:
    """Return the message, the Actions header and everything the push call held, as one text."""
    assert push.await_args is not None
    message = push.await_args.args[0]
    actions = push.await_args.kwargs.get("actions")
    everything = " ".join(str(a) for a in push.await_args.args) + str(push.await_args.kwargs)
    return message, actions, everything


# ── no setting, no change ────────────────────────────────────────────────────


class TestWithTheSettingUnsetThePushIsAsBefore:
    @pytest.mark.asyncio
    async def test_the_push_is_the_plain_one_and_no_code_exists(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        push = _mock_push(monkeypatch)

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert push.await_count == 1
        assert push.await_args is not None
        assert push.await_args.args == (
            f"Seshat needs your approval for {_PHONE_TOOL}. "
            f"The card stays open for 2 minutes. {LINK}",
        )
        assert set(push.await_args.kwargs) == {"trace_id"}  # no actions, no new argument
        assert registry.live_codes == 0
        _answer_in_the_app("approve")
        await task

    @pytest.mark.asyncio
    async def test_a_bad_reply_url_is_the_same_as_unset(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", "https://x.test/a,b")
        push = _mock_push(monkeypatch)

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert set(push.await_args.kwargs) == {"trace_id"}  # type: ignore[union-attr]
        assert registry.live_codes == 0
        _answer_in_the_app("approve")
        await task


# ── what the push holds ──────────────────────────────────────────────────────


class TestTheButtons:
    @pytest.mark.asyncio
    async def test_a_listed_tool_gets_allow_once_deny_and_open(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        message, actions, _ = _call_parts(push)
        assert actions is not None
        parts = actions.split("; ")
        assert [p.split(", ")[0:2] for p in parts] == [
            ["http", "Allow once"],
            ["http", "Deny"],
            ["view", "Open"],
        ]
        assert parts[2] == f"view, Open, {LINK}"
        assert registry.live_codes == 1
        assert _PHONE_TOOL in message
        assert "It creates one Linear issue." in message
        assert LINK in message
        _answer_in_the_app("approve")
        await task

    @pytest.mark.asyncio
    async def test_ac3_the_push_holds_no_argument_path_address_reason_or_text(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        """Seeded values in the arguments and in the card's reason never reach the push."""
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        _message, _actions, everything = _call_parts(push)
        assert MARKER not in everything
        assert REASON_MARKER not in everything
        assert "/x/" not in everything
        _answer_in_the_app("deny")
        await task

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool",
        [
            "start_dev_job",
            "ask_owner",
            "calendar_update",
            "calendar_delete",
            "write",
            "edit",
            "a_tool_added_next_year",
        ],
    )
    async def test_any_other_tool_gets_open_only_and_no_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
        clock: _Clock,
        registry: PhoneApprovalRegistry,
        tool: str,
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start(tool=tool)
        await _let_tasks_run()
        clock.release()
        await _drain()

        message, actions, everything = _call_parts(push)
        assert actions == f"view, Open, {LINK}"
        assert registry.live_codes == 0
        assert MARKER not in everything and REASON_MARKER not in everything
        assert REPLY not in everything  # nothing to answer with: the reply topic is not named
        if tool == "ask_owner":
            assert message.startswith("Seshat has a question for you.")
        _answer_in_the_app("approve")
        await task

    @pytest.mark.asyncio
    async def test_a_card_with_a_model_choice_gets_open_only_whatever_the_tool(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        """A phone "approve" names no model, so it would pick the default one silently."""
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start(tool=_PHONE_TOOL, model_choice=MagicMock())
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert _call_parts(push)[1] == f"view, Open, {LINK}"
        assert registry.live_codes == 0
        _answer_in_the_app("deny")
        await task

    @pytest.mark.asyncio
    async def test_a_tool_name_that_is_not_a_plain_word_is_not_put_in_the_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start(tool="x; Actions: http, Allow once, https://evil.invalid")
        await _let_tasks_run()
        clock.release()
        await _drain()

        message, actions, _ = _call_parts(push)
        assert "evil.invalid" not in message
        assert "a tool" in message
        assert actions == f"view, Open, {LINK}"
        _answer_in_the_app("deny")
        await task

    @pytest.mark.asyncio
    async def test_the_budget_question_has_open_only(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = notify_owner_of_budget_question(
            session_id=SESSION,
            step=3,
            extend_usd="2.50",
            window_seconds=900.0,
            trace_id="t",
            still_pending=lambda: True,
        )
        await _let_tasks_run()
        clock.release()
        await task

        assert _call_parts(push)[1] == f"view, Open, {LINK}"
        assert registry.live_codes == 0

    @pytest.mark.asyncio
    async def test_the_budget_question_is_unchanged_with_the_setting_unset(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        push = _mock_push(monkeypatch)

        task = notify_owner_of_budget_question(
            session_id=SESSION,
            step=3,
            extend_usd="2.50",
            window_seconds=900.0,
            trace_id="t",
            still_pending=lambda: True,
        )
        await _let_tasks_run()
        clock.release()
        await task

        assert set(push.await_args.kwargs) == {"trace_id"}  # type: ignore[union-attr]


# ── a command card: shown whole, or not at all ───────────────────────────────


def _show_command(monkeypatch: pytest.MonkeyPatch, on: bool = True) -> None:
    monkeypatch.setattr(settings, "approval_push_show_command", on)


class TestACommandCard:
    async def _push_for(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, tool: str, args: dict[str, Any]
    ) -> tuple[asyncio.Task[Any], AsyncMock]:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)
        task = _start(tool=tool, args=args)
        await _let_tasks_run()
        clock.release()
        await _drain()
        return task, push

    @pytest.mark.asyncio
    async def test_the_default_is_off(self) -> None:
        assert type(settings).model_fields["approval_push_show_command"].default is False

    @pytest.mark.asyncio
    async def test_a_safe_command_is_in_the_body_only_and_the_card_has_three_buttons(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _show_command(monkeypatch)
        command = "ls -la /tmp/work"
        with structlog.testing.capture_logs() as logs:
            task, push = await self._push_for(monkeypatch, clock, "bash", {"command": command})
            message, actions, _ = _call_parts(push)

            assert command in message
            assert message.count(command) == 1
            assert "It runs this command:" in message
            assert actions is not None
            assert command not in actions  # never in a header
            assert [a.split(", ")[1] for a in actions.split("; ")] == [
                "Allow once",
                "Deny",
                "Open",
            ]
            assert registry._entries[0].allow is not None
            _answer_in_the_app("deny")
            await task

        assert command not in json.dumps(logs, default=str)  # never in a log

    @pytest.mark.asyncio
    async def test_the_phone_allow_approves_the_call_that_the_card_holds(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _show_command(monkeypatch)
        task, push = await self._push_for(monkeypatch, clock, "bash", {"command": "df -h"})
        allow = _call_parts(push)[1].split("; ")[0].split("body=")[1].split(",")[0]  # type: ignore[union-attr]

        registry.handle_line(json.dumps({"event": "message", "message": allow, "time": _now()}))

        assert (await asyncio.wait_for(task, timeout=2.0)).decision == "approve"

    @pytest.mark.asyncio
    async def test_a_run_with_network_says_so_in_one_fixed_phrase(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _show_command(monkeypatch)
        task, push = await self._push_for(
            monkeypatch, clock, "run_python", {"script": "print(1)", "network": True}
        )

        message, actions, _ = _call_parts(push)
        assert "It runs this command with network:" in message
        assert "print(1)" in message
        assert actions is not None and "Allow once" in actions
        _answer_in_the_app("deny")
        await task

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("label", "command", "show"),
        [
            ("switch off", "ls /tmp", False),
            ("newline", "ls /tmp\nrm -rf /tmp/x", True),
            ("bidi override", "ls \u202e/tmp", True),
            ("zero width", "l\u200bs /tmp", True),
            ("151 characters", "a" * 151, True),
            ("a token", "curl -H 'Authorization: Bearer abc123def' https://x.test", True),
            ("a secret assignment", "API_TOKEN=abc123 ./run", True),
            ("a known key shape", "echo AKIAIOSFODNN7EXAMPLE", True),
            ("not ASCII", "echo caf\u00e9", True),
        ],
    )
    async def test_every_other_command_gets_deny_and_open_and_no_allow_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
        clock: _Clock,
        registry: PhoneApprovalRegistry,
        label: str,
        command: str,
        show: bool,
    ) -> None:
        _show_command(monkeypatch, show)
        with structlog.testing.capture_logs() as logs:
            task, push = await self._push_for(monkeypatch, clock, "bash", {"command": command})
            message, actions, everything = _call_parts(push)

            assert actions is not None, label
            assert [a.split(", ")[1] for a in actions.split("; ")] == ["Deny", "Open"], label
            assert "Allow once" not in actions, label
            assert command not in everything, label  # the command is never cut and never shown
            assert "It runs a shell command." in message, label
            assert registry.live_codes == 1
            entry = registry._entries[0]
            assert entry.allow is None, label  # no allow code exists for this card
            deny = actions.split("; ")[0].split("body=")[1].split(",")[0]
            assert entry.deny == deny
            # An invented allow code, and the deny code of another card, change nothing.
            for invented in ("0" * 48, "allow", "None"):
                registry.handle_line(
                    json.dumps({"event": "message", "message": invented, "time": _now()})
                )
            assert not task.done(), label
            registry.handle_line(json.dumps({"event": "message", "message": deny, "time": _now()}))
            assert (await asyncio.wait_for(task, timeout=2.0)).decision == "deny", label

        assert command not in json.dumps(logs, default=str), label

    @pytest.mark.asyncio
    async def test_the_reason_for_not_showing_is_a_fixed_general_line(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _show_command(monkeypatch)
        task, push = await self._push_for(monkeypatch, clock, "bash", {"command": "a" * 151})

        assert "The command is too long to show here." in _call_parts(push)[0]
        _answer_in_the_app("deny")
        await task

    @pytest.mark.asyncio
    async def test_without_the_reply_topic_a_command_is_never_in_the_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _show_command(monkeypatch)
        push = _mock_push(monkeypatch)
        task = _start(tool="bash", args={"command": "ls /tmp"})
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert "ls /tmp" not in _call_parts(push)[2]
        assert registry.live_codes == 0
        _answer_in_the_app("deny")
        await task


# ── a tap resolves the card, and the codes end with it ───────────────────────


class TestATapAndTheEndOfTheCard:
    async def _pushed(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> tuple[asyncio.Task[Any], AsyncMock]:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)
        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()
        return task, push

    @staticmethod
    def _codes(push: AsyncMock) -> tuple[str, str]:
        actions = _call_parts(push)[1]
        assert actions is not None
        allow, deny, _open = actions.split("; ")
        return (
            allow.split("body=")[1].split(",")[0],
            deny.split("body=")[1].split(",")[0],
        )

    @pytest.mark.asyncio
    async def test_allow_once_returns_approve_and_never_approve_session(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        task, push = await self._pushed(monkeypatch, clock)
        allow, _deny = self._codes(push)

        registry.handle_line(json.dumps({"event": "message", "message": allow, "time": _now()}))
        decision = await asyncio.wait_for(task, timeout=2.0)

        assert decision.decision == "approve"
        assert decision.model is None and decision.answers is None
        assert registry.live_codes == 0

    @pytest.mark.asyncio
    async def test_deny_returns_deny(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        task, push = await self._pushed(monkeypatch, clock)
        _allow, deny = self._codes(push)

        registry.handle_line(json.dumps({"event": "message", "message": deny, "time": _now()}))
        decision = await asyncio.wait_for(task, timeout=2.0)

        assert decision.decision == "deny"

    @pytest.mark.asyncio
    async def test_ac2_a_second_tap_after_the_first_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        task, push = await self._pushed(monkeypatch, clock)
        allow, deny = self._codes(push)

        line = json.dumps({"event": "message", "message": allow, "time": _now()})
        registry.handle_line(line)
        registry.handle_line(line)
        registry.handle_line(json.dumps({"event": "message", "message": deny, "time": _now()}))
        decision = await asyncio.wait_for(task, timeout=2.0)

        assert decision.decision == "approve"

    @pytest.mark.asyncio
    async def test_ac2_a_code_after_an_answer_in_the_app_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        task, push = await self._pushed(monkeypatch, clock)
        allow, _deny = self._codes(push)

        _answer_in_the_app("deny")
        decision = await asyncio.wait_for(task, timeout=2.0)
        registry.handle_line(json.dumps({"event": "message", "message": allow, "time": _now()}))

        assert decision.decision == "deny"
        assert registry.live_codes == 0  # the codes went with the card

    @pytest.mark.asyncio
    async def test_ac2_a_code_after_the_timeout_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)
        task = _start(window=0.2)
        await _let_tasks_run()
        clock.release()
        await _drain()
        allow, _deny = self._codes(push)

        decision = await asyncio.wait_for(task, timeout=2.0)
        assert decision.decision == "timeout"
        registry.handle_line(json.dumps({"event": "message", "message": allow, "time": _now()}))

        assert registry.live_codes == 0

    @pytest.mark.asyncio
    async def test_a_cancelled_turn_removes_the_codes(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        task, _push = await self._pushed(monkeypatch, clock)
        assert registry.live_codes == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert registry.live_codes == 0

    @pytest.mark.asyncio
    async def test_a_push_that_ntfy_refused_leaves_no_code(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch, return_value=False)  # ntfy is down

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert push.await_count == 1
        assert registry.live_codes == 0
        _answer_in_the_app("approve")  # AC-4: the card in the app works as before
        assert (await asyncio.wait_for(task, timeout=2.0)).decision == "approve"

    @pytest.mark.asyncio
    async def test_a_push_that_raises_leaves_no_code_and_the_card_still_works(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        _mock_push(monkeypatch, side_effect=RuntimeError("ntfy down"))

        task = _start()
        await _let_tasks_run()
        clock.release()
        await _drain()

        assert registry.live_codes == 0
        _answer_in_the_app("deny")
        assert (await asyncio.wait_for(task, timeout=2.0)).decision == "deny"

    @pytest.mark.asyncio
    async def test_a_card_answered_before_the_delay_makes_no_code(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        _buttons_on(monkeypatch)
        push = _mock_push(monkeypatch)

        task = _start()
        await _let_tasks_run()
        _answer_in_the_app("approve")
        await task
        clock.release()
        await _drain()

        push.assert_not_awaited()
        assert registry.live_codes == 0


# ── "allow once" runs one call and adds no session rule ──────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run(self, x: str = "") -> dict[str, Any]:
        self.calls.append(x)
        return {"ran": True}


@pytest.fixture
def no_phase_events() -> Iterator[None]:
    @asynccontextmanager
    async def _noop(**_kw: Any) -> AsyncIterator[None]:
        yield None

    with patch("personal_agent.transport.agui.transport.phase_span", _noop):
        yield


@pytest.mark.usefixtures("no_phase_events")
class TestAllowOnceThroughTheExecutor:
    @pytest.mark.asyncio
    async def test_a_phone_approval_runs_this_call_once_and_adds_no_session_rule(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        use_rules(monkeypatch)  # no rule: the call asks, and the card offers "for this session"
        clear_session_rules()
        recorder = _Recorder()
        tool_def = ToolDefinition(
            name="probe",
            description="probe tool",
            category="system_dangerous",
            parameters=[ToolParameter(name="x", type="string", description="x", required=False)],
            risk_level="high",
            allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
        )
        registry = ToolRegistry()
        registry.register(tool_def, recorder.run)
        mode_manager = MagicMock()
        mode_manager.get_current_mode.return_value = Mode.NORMAL
        governance = load_governance_config().model_copy(deep=True)
        governance.tools["probe"] = ToolPolicy(allowed_in_modes=["NORMAL", "ALERT", "DEGRADED"])
        layer = ToolExecutionLayer(
            registry=registry,
            governance_config=governance,
            mode_manager=mode_manager,
            transport=AGUITransport(),
        )
        executor_settings = MagicMock()
        executor_settings.approval_ui_enabled = True
        executor_settings.approval_timeout_seconds = 30.0
        ws_endpoint._get_or_create_cancel_event(SESSION)

        async def _call(x: str) -> dict[str, Any]:
            return await dispatch_tool_call(
                tool_call_id="c1",
                tool_name="probe",
                arguments={"x": x},
                tool_layer=layer,
                trace_ctx=TraceContext.new_trace(),
                trace_id="t",
                session_id=SESSION,
                loaded_skills=set(),
                principal="primary",
                worker=None,
            )

        async def _the_owner_taps_allow_once() -> None:
            while not ws_endpoint._session_approval_waiters.get(SESSION):
                await asyncio.sleep(0.005)
            request_id = next(iter(ws_endpoint._session_approval_waiters[SESSION]))
            assert ws_endpoint.resolve_approval_from_phone(SESSION, request_id, "approve")

        with patch("personal_agent.tools.executor.settings", executor_settings):
            first_tap = asyncio.create_task(_the_owner_taps_allow_once())
            first = await asyncio.wait_for(_call("1"), timeout=5.0)
            await first_tap
            assert not session_rules(SESSION)  # "once" added no rule
            second_tap = asyncio.create_task(_the_owner_taps_allow_once())
            second = await asyncio.wait_for(_call("1"), timeout=5.0)  # the same call asks again
            await second_tap

        assert first["success"] is True and second["success"] is True
        assert recorder.calls == ["1", "1"]
        clear_session_rules()


def _now() -> int:
    return int(time.time())


# ── the whole chain, over real sockets to a fake ntfy ────────────────────────


def _post_as_the_phone(action: str) -> None:
    """Do what the ntfy app does for an ``http`` action: POST its body to its URL."""
    fields = [f.strip() for f in action.split(", ")]
    url = fields[2]
    body = next(f.removeprefix("body=") for f in fields if f.startswith("body="))
    request = urllib.request.Request(url, data=body.encode(), method="POST")  # noqa: S310
    with urllib.request.urlopen(request, timeout=5):  # noqa: S310
        pass


class TestTheWholeChainThroughAFakeNtfy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("button", ["Allow once", "Deny"])
    async def test_a_tap_on_the_phone_button_resolves_the_card(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, button: str
    ) -> None:
        async with FakeNtfy() as server:
            monkeypatch.setattr(settings, "owner_ntfy_url", server.url("push-topic"))
            monkeypatch.setattr(settings, "owner_ntfy_reply_url", server.url("reply-topic"))
            reg = PhoneApprovalRegistry()
            monkeypatch.setattr(transport_mod, "phone_approvals", reg)

            task = _start()
            await _let_tasks_run()
            clock.release()  # the push delay passes
            for _ in range(500):
                if server.posts:
                    break
                await asyncio.sleep(0.01)

            assert len(server.posts) == 1
            push = server.posts[0]
            assert push.topic == "push-topic"
            assert push.headers["Priority"] == "high"
            actions = push.headers["Actions"].split("; ")
            assert len(actions) == 3
            assert MARKER not in json.dumps(push.headers) + push.body
            assert REASON_MARKER not in json.dumps(push.headers) + push.body

            wanted = next(a for a in actions if f", {button}, " in a)
            await asyncio.to_thread(_post_as_the_phone, wanted)
            decision = await asyncio.wait_for(task, timeout=5.0)

            assert decision.decision == ("approve" if button == "Allow once" else "deny")
            assert reg.live_codes == 0
            await reg.stop()

    @pytest.mark.asyncio
    async def test_ntfy_down_the_card_works_as_before(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """AC-4: nothing listens on the topic URLs, the push fails, and the card still answers."""
        async with FakeNtfy() as server:
            dead = server.url("x")
        monkeypatch.setattr(settings, "owner_ntfy_url", dead)
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", dead + "-reply")
        reg = PhoneApprovalRegistry()
        monkeypatch.setattr(transport_mod, "phone_approvals", reg)

        with structlog.testing.capture_logs() as logs:
            task = _start()
            await _let_tasks_run()
            clock.release()
            await _drain()
            _answer_in_the_app("approve")
            decision = await asyncio.wait_for(task, timeout=5.0)

        assert decision.decision == "approve"
        assert reg.live_codes == 0
        assert any(e["event"] == "owner_ntfy_failed" for e in logs)
        await reg.stop()
