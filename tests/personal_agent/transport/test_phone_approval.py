# ruff: noqa: D101, D102, D103
"""Answer an approval card from the phone notification (FRE-1998): the codes and the stream.

The reply topic is on a public server, so every message on it is untrusted. These tests feed the
registry hostile messages (seeded negatives) and run its stream against a fake ntfy server on
127.0.0.1. No test touches a real topic.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
import structlog

from personal_agent.config import settings
from personal_agent.transport.agui import phone_approval as pa
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.phone_approval import (
    PhoneApprovalRegistry,
    build_actions,
    safe_tool_name,
    tool_note,
    usable_reply_url,
)
from tests.personal_agent.transport.fake_ntfy import FakeNtfy

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
OTHER_SESSION = "0f9e7c2a-8b7d-4c64-9e0e-1b6a1f9d3c11"
URL = "https://ntfy.test.invalid/reply-topic-secret"
PUSH_URL = "https://ntfy.test.invalid/push-topic-secret"


class _Calls:
    """The resolver of a registry: it records what the registry asked it to resolve."""

    def __init__(self, *, resolves: bool = True) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.resolves = resolves

    def __call__(self, session_id: str, request_id: str, decision: str) -> bool:
        self.calls.append((session_id, request_id, decision))
        return self.resolves


def _line(message: str, *, at: int | None = None, event: str = "message") -> str:
    return json.dumps(
        {
            "id": "abc123",
            "time": int(time.time()) if at is None else at,
            "event": event,
            "topic": "t",
            "message": message,
        }
    )


@pytest.fixture
def calls() -> _Calls:
    return _Calls()


@pytest_asyncio.fixture
async def registry(
    calls: _Calls, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[PhoneApprovalRegistry]:
    """A registry whose stream never starts a real connection: the stream is replaced."""
    reg = PhoneApprovalRegistry(resolver=calls)

    async def _no_stream() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(reg, "_run", _no_stream)
    yield reg
    await reg.stop()


# ── the codes ────────────────────────────────────────────────────────────────


class TestCodes:
    @pytest.mark.asyncio
    async def test_the_codes_are_random_single_purpose_and_at_least_128_bits(
        self, registry: PhoneApprovalRegistry
    ) -> None:
        first = registry.issue(SESSION, "req-1", URL)
        second = registry.issue(SESSION, "req-2", URL)

        codes = {first.allow, first.deny, second.allow, second.deny}
        assert len(codes) == 4  # one code for allow and one for deny, and none is reused
        for code in codes:
            assert len(code) >= 32  # hex: 4 bits a character, so 128 bits or more
            int(code, 16)

    @pytest.mark.asyncio
    async def test_the_allow_code_approves_and_the_deny_code_denies(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        a = registry.issue(SESSION, "req-a", URL)
        d = registry.issue(SESSION, "req-d", URL)

        registry.handle_line(_line(a.allow))
        registry.handle_line(_line(d.deny))

        assert calls.calls == [(SESSION, "req-a", "approve"), (SESSION, "req-d", "deny")]

    @pytest.mark.asyncio
    async def test_allow_once_is_never_a_session_approval(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow))

        assert {decision for _s, _r, decision in calls.calls} == {"approve"}
        assert "approve_session" not in repr(calls.calls)


class TestSeededNegatives:
    """AC-2: a replayed, wrong or late code never runs a call."""

    @pytest.mark.asyncio
    async def test_a_replayed_code_changes_nothing(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow))
        registry.handle_line(_line(codes.allow))

        assert calls.calls == [(SESSION, "req-1", "approve")]

    @pytest.mark.asyncio
    async def test_the_other_code_of_a_used_card_is_dead_too(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow))
        registry.handle_line(_line(codes.deny))

        assert calls.calls == [(SESSION, "req-1", "approve")]
        assert registry.live_codes == 0

    @pytest.mark.asyncio
    async def test_a_wrong_code_changes_nothing_and_keeps_the_live_codes(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line("0" * len(codes.allow)))
        registry.handle_line(_line(codes.allow[:-1]))
        registry.handle_line(_line(""))

        assert calls.calls == []
        assert registry.live_codes == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["\n", " ", " please", "x", "\u0000"])
    async def test_a_code_with_extra_text_is_not_a_code(
        self, registry: PhoneApprovalRegistry, calls: _Calls, suffix: str
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow + suffix))
        registry.handle_line(_line(suffix + codes.deny))

        assert calls.calls == []

    @pytest.mark.asyncio
    async def test_a_code_after_the_card_ended_changes_nothing(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.revoke(SESSION, "req-1")  # the card ended: answer, timeout or cancel
        registry.handle_line(_line(codes.allow))
        registry.handle_line(_line(codes.deny))

        assert calls.calls == []

    @pytest.mark.asyncio
    async def test_a_code_binds_to_its_own_card_only(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        mine = registry.issue(SESSION, "req-1", URL)
        theirs = registry.issue(OTHER_SESSION, "req-1", URL)  # same request id, other session

        registry.handle_line(_line(mine.allow))

        assert calls.calls == [(SESSION, "req-1", "approve")]
        assert registry.live_codes == 1  # the other card keeps its codes
        registry.handle_line(_line(theirs.deny))
        assert calls.calls[-1] == (OTHER_SESSION, "req-1", "deny")

    @pytest.mark.asyncio
    async def test_a_message_older_than_the_card_is_ignored_and_keeps_the_codes(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow, at=int(time.time()) - 3600))

        assert calls.calls == []
        assert registry.live_codes == 1
        registry.handle_line(_line(codes.allow))  # the real tap still works
        assert calls.calls == [(SESSION, "req-1", "approve")]

    @pytest.mark.asyncio
    async def test_a_message_older_than_the_gateway_start_is_ignored(
        self, calls: _Calls, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1_000_000.0
        reg = PhoneApprovalRegistry(resolver=calls, clock=lambda: now)

        async def _idle() -> None:
            await asyncio.sleep(3600)

        monkeypatch.setattr(reg, "_run", _idle)
        # The card is "older" than the start in this setup: its issue time is forced back.
        codes = reg.issue(SESSION, "req-1", URL)
        reg._entries[0].issued_at = now - 7200
        reg.handle_line(_line(codes.allow, at=int(now) - 3600))
        await reg.stop()

        assert calls.calls == []

    @pytest.mark.asyncio
    async def test_a_code_the_resolver_refuses_is_used_up_and_logged_as_ended(
        self, calls: _Calls, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls.resolves = False  # the card was answered in the app a moment before
        reg = PhoneApprovalRegistry(resolver=calls)
        monkeypatch.setattr(reg, "_run", lambda: asyncio.sleep(3600))
        codes = reg.issue(SESSION, "req-1", URL)

        with structlog.testing.capture_logs() as logs:
            reg.handle_line(_line(codes.allow))

        assert [e["reason"] for e in logs if e["event"] == "phone_approval_message_ignored"] == [
            "card_ended"
        ]
        assert reg.live_codes == 0
        await reg.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "line",
        [
            "not json",
            "[]",
            "null",
            '"text"',
            "{}",
            json.dumps({"event": "message", "message": 5, "time": 1}),
            json.dumps({"event": "message", "message": "x"}),
            json.dumps({"event": "message", "message": "x", "time": True}),
            json.dumps({"event": "message", "message": "x" * 5000, "time": 1}),
            "x" * 10000,
        ],
    )
    async def test_junk_on_the_topic_is_ignored_without_an_error(
        self, registry: PhoneApprovalRegistry, calls: _Calls, line: str
    ) -> None:
        registry.issue(SESSION, "req-1", URL)
        registry.handle_line(line)

        assert calls.calls == []
        assert registry.live_codes == 1

    @pytest.mark.asyncio
    async def test_open_and_keepalive_events_are_not_messages(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        registry.handle_line(_line(codes.allow, event="keepalive"))
        registry.handle_line(_line(codes.allow, event="open"))

        assert calls.calls == []


class TestTheLogNeverHoldsASecret:
    @pytest.mark.asyncio
    async def test_no_log_line_holds_a_code_a_topic_or_the_message_body(
        self, registry: PhoneApprovalRegistry
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        junk = "JUNK-BODY-5d1c"
        with structlog.testing.capture_logs() as logs:
            registry.handle_line(_line(junk))
            registry.handle_line(_line(codes.deny))  # a real answer
            registry.handle_line(_line(codes.allow))  # a replay

        text = json.dumps(logs, default=str)
        for secret in (codes.allow, codes.deny, junk, "reply-topic-secret", URL):
            assert secret not in text
        assert {e["event"] for e in logs} <= {
            "phone_approval_applied",
            "phone_approval_message_ignored",
        }

    @pytest.mark.asyncio
    async def test_a_flood_of_junk_makes_one_log_line(
        self, registry: PhoneApprovalRegistry
    ) -> None:
        registry.issue(SESSION, "req-1", URL)
        with structlog.testing.capture_logs() as logs:
            for n in range(200):
                registry.handle_line(_line(f"junk-{n}"))

        assert len([e for e in logs if e["event"] == "phone_approval_message_ignored"]) == 1


class TestConstantTimeMatch:
    @pytest.mark.asyncio
    async def test_the_match_compares_against_every_live_code(
        self, registry: PhoneApprovalRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first code matches, and the loop still compares all of them (no early exit)."""
        first = registry.issue(SESSION, "req-1", URL)
        for n in range(4):
            registry.issue(SESSION, f"req-x{n}", URL)
        seen: list[bytes] = []
        real = hmac.compare_digest

        def _spy(a: bytes, b: bytes) -> bool:
            seen.append(b)
            return real(a, b)

        monkeypatch.setattr(pa.hmac, "compare_digest", _spy)
        registry.handle_line(_line(first.allow))

        assert len(seen) == 2 * 5  # an allow and a deny code for each of the five cards


# ── the buttons and the URL ──────────────────────────────────────────────────


class TestTheButtons:
    def test_the_header_has_two_http_actions_with_the_codes_and_one_view(self) -> None:
        codes = pa.IssuedCodes(allow="a" * 48, deny="d" * 48)
        header = build_actions(reply_url=URL, codes=codes, open_link="https://pwa.test.invalid/c/x")

        assert header is not None
        actions = header.split("; ")
        assert actions == [
            f"http, Allow once, {URL}, method=POST, body={'a' * 48}, clear=true",
            f"http, Deny, {URL}, method=POST, body={'d' * 48}, clear=true",
            "view, Open, https://pwa.test.invalid/c/x",
        ]

    def test_without_codes_the_header_is_the_open_button_only(self) -> None:
        header = build_actions(reply_url=URL, codes=None, open_link="https://pwa.test.invalid/c/x")

        assert header == "view, Open, https://pwa.test.invalid/c/x"

    @pytest.mark.parametrize("link", ["https://x.test/a,b", "https://x.test/a b", "javascript:1"])
    def test_a_link_that_could_split_an_action_gets_no_header(self, link: str) -> None:
        assert build_actions(reply_url=URL, codes=None, open_link=link) is None


class TestTheReplyUrl:
    def test_unset_means_no_buttons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", None)

        assert usable_reply_url() is None

    def test_a_set_url_is_used_without_its_trailing_slash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", URL + "/")
        monkeypatch.setattr(settings, "owner_ntfy_url", PUSH_URL)

        assert usable_reply_url() == URL

    @pytest.mark.parametrize(
        "bad",
        [
            "ftp://x.test/t",
            "not a url",
            "https://x.test/t,body=x",
            "https://x.test/t;view",
            "https://x.test/t\nHeader: x",
            'https://x.test/"t"',
        ],
    )
    def test_an_unsafe_url_gives_no_buttons(
        self, monkeypatch: pytest.MonkeyPatch, bad: str
    ) -> None:
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", bad)

        assert usable_reply_url() is None

    def test_the_reply_topic_must_differ_from_the_push_topic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "owner_ntfy_reply_url", PUSH_URL)
        monkeypatch.setattr(settings, "owner_ntfy_url", PUSH_URL + "/")

        assert usable_reply_url() is None


class TestThePhoneTable:
    """The allow list fails closed: a tool that is not on it gets "Open" only."""

    @pytest.mark.parametrize(
        "tool",
        [
            "start_dev_job",
            "ask_owner",
            "calendar_update",
            "calendar_delete",
            "bash",
            "run_python",
            "write",
            "edit",
            "artifact_write",
            "artifact_draft",
            "workspace_publish",
            "a_tool_added_next_year",
            "",
        ],
    )
    def test_these_tools_get_no_answer_buttons(self, tool: str) -> None:
        assert tool_note(tool).kind != "answer"

    def test_the_list_is_exactly_the_proposed_one(self) -> None:
        assert sorted(t for t, n in pa._TOOL_NOTES.items() if n.kind == "answer") == [
            "create_linear_issue",
            "create_linear_project",
        ]

    def test_every_reason_is_a_fixed_plain_sentence(self) -> None:
        for note in [*pa._TOOL_NOTES.values(), pa._UNKNOWN_NOTE]:
            assert note.reason.endswith(".")
            assert "\n" not in note.reason

    @pytest.mark.parametrize("name", ["bash; rm -rf /", "x" * 80, "a b", "ok\nname", ""])
    def test_a_tool_name_that_is_not_a_plain_word_is_not_echoed(self, name: str) -> None:
        assert safe_tool_name(name) == "a tool"

    def test_a_plain_tool_name_is_echoed(self) -> None:
        assert safe_tool_name("create_linear_issue") == "create_linear_issue"


# ── what a command card may show (the owner's decision of 2026-12-25) ────────


def _offer(tool: str, args: dict[str, object], *, show: bool = True, choice: bool = False) -> Any:
    return pa.plan_offer(tool, args, has_model_choice=choice, show_command=show)


class TestACommandIsShownOnlyWhenItIsSafeToShow:
    def test_a_plain_command_is_shown_whole_with_the_three_buttons(self) -> None:
        offer = _offer("bash", {"command": "ls -la /tmp/work"})

        assert offer.kind == "answer"
        assert offer.command == "ls -la /tmp/work"
        assert offer.line == "It runs this command:"

    def test_the_network_word_is_added_for_a_run_with_network(self) -> None:
        with_net = _offer("run_python", {"script": "print(1)", "network": True})
        without = _offer("run_python", {"script": "print(1)", "network": False})

        assert with_net.line == "It runs this command with network:"
        assert without.line == "It runs this command:"

    def test_a_command_of_150_characters_is_shown_and_151_is_not(self) -> None:
        assert _offer("bash", {"command": "a" * 150}).kind == "answer"
        offer = _offer("bash", {"command": "a" * 151})

        assert offer.kind == "deny_only"
        assert offer.command is None
        assert "too long" in offer.line

    def test_with_the_switch_off_no_command_is_shown_and_there_is_no_allow(self) -> None:
        offer = _offer("bash", {"command": "ls /tmp"}, show=False)

        assert offer.kind == "deny_only"
        assert offer.command is None
        assert "ls /tmp" not in offer.line

    @pytest.mark.parametrize(
        "command",
        [
            "ls\nrm -rf x",  # a newline
            "ls\rrm",  # a carriage return
            "ls\tx",  # a tab
            "ls \u202e/tmp",  # a right-to-left override (bidi)
            "ls \u2066x\u2069",  # a bidi isolate
            "l\u200bs /tmp",  # a zero-width space
            "l\u200ds",  # a zero-width joiner
            "\ufeffls",  # a byte order mark
            "echo caf\u00e9",  # not ASCII
            "ls \x00",  # a control character
            "ls \x7f",  # DEL
            "",  # nothing
            "   ",  # blank
        ],
    )
    def test_a_command_that_is_not_one_line_of_printable_ascii_is_not_shown(
        self, command: str
    ) -> None:
        offer = _offer("bash", {"command": command})

        assert offer.kind == "deny_only"
        assert offer.command is None
        assert command.strip() == "" or command not in offer.line

    @pytest.mark.parametrize(
        "command",
        [
            'curl -H "Authorization: Basic abc123" https://x.test',
            "curl -H 'authorization: x' https://x.test",
            "echo bearer abc123",
            "API_KEY=abc123 ./run",
            "export MY_TOKEN=abc",
            "SECRET=x ls",
            "DB_PASSWORD=hunter2 ls",
            "mysql --password hunter2",
            "tool --api-key abc",
            "echo AKIAIOSFODNN7EXAMPLE",
            "echo ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
            "echo user@example.com",
        ],
    )
    def test_a_command_with_a_secret_shape_is_not_shown(self, command: str) -> None:
        offer = _offer("bash", {"command": command})

        assert offer.kind == "deny_only"
        assert offer.command is None
        assert command not in offer.line
        assert "secret" in offer.line

    @pytest.mark.parametrize("value", [None, 5, ["ls"], {"a": 1}])
    def test_a_command_that_is_not_text_is_not_shown(self, value: object) -> None:
        assert _offer("bash", {"command": value}).kind == "deny_only"
        assert _offer("bash", {}).kind == "deny_only"

    def test_a_card_with_a_model_choice_has_no_allow_button_for_a_command(self) -> None:
        assert _offer("bash", {"command": "ls"}, choice=True).kind == "open"

    def test_a_tool_that_runs_no_command_is_not_changed_by_the_switch(self) -> None:
        assert _offer("write", {"command": "ls"}).kind == "open"
        assert _offer("start_dev_job", {"command": "ls"}).kind == "open"
        assert _offer("new_tool", {"command": "ls"}).kind == "open"
        assert _offer("create_linear_issue", {}).kind == "answer"


class TestACardWithNoAllowButtonHasNoAllowCode:
    @pytest.mark.asyncio
    async def test_no_allow_code_exists_and_an_invented_one_is_ignored(
        self, registry: PhoneApprovalRegistry, calls: _Calls
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL, allow=False)

        assert codes.allow is None
        assert registry._entries[0].allow is None
        header = build_actions(reply_url=URL, codes=codes, open_link="https://p.test/c/x")
        assert header is not None
        assert "Allow once" not in header
        assert [a.split(", ")[1] for a in header.split("; ")] == ["Deny", "Open"]
        for invented in ("None", "null", "", "0" * 48, "a" * 48, codes.deny.upper() + "0"):
            registry.handle_line(_line(invented))
        assert calls.calls == []
        registry.handle_line(_line(codes.deny))
        assert calls.calls == [(SESSION, "req-1", "deny")]


class TestAMessageNeverStopsTheStream:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", ["\ud800", "ab\udfffcd", "\ud83d", "x" * 20 + "\ud800"])
    async def test_a_lone_surrogate_is_a_wrong_code_and_the_position_moves(
        self, registry: PhoneApprovalRegistry, calls: _Calls, body: str
    ) -> None:
        codes = registry.issue(SESSION, "req-1", URL)
        line = json.dumps(
            {"id": "m1", "event": "message", "time": int(time.time()), "message": body}
        )

        with structlog.testing.capture_logs() as logs:
            seen = registry.handle_line(line)

        assert seen == "m1"  # the stream moves its position past this message
        assert calls.calls == []
        assert registry.live_codes == 1
        assert [e["reason"] for e in logs if "reason" in e] == ["unknown_code"]
        registry.handle_line(_line(codes.allow))  # the real tap still works
        assert calls.calls == [(SESSION, "req-1", "approve")]

    @pytest.mark.asyncio
    async def test_a_message_that_raises_still_returns_its_id(self, calls: _Calls) -> None:
        def _boom(*_a: object) -> bool:
            raise RuntimeError("resolver broke")

        reg = PhoneApprovalRegistry(resolver=_boom)  # type: ignore[arg-type]

        async def _idle() -> None:
            await asyncio.sleep(3600)

        reg._run = _idle  # type: ignore[method-assign]
        codes = reg.issue(SESSION, "req-1", URL)
        line = json.dumps(
            {"id": "m9", "event": "message", "time": int(time.time()), "message": codes.allow}
        )

        assert reg.handle_line(line) == "m9"
        await reg.stop()

    @pytest.mark.asyncio
    async def test_a_deeply_nested_line_is_ignored(self, registry: PhoneApprovalRegistry) -> None:
        registry.issue(SESSION, "req-1", URL)

        assert registry.handle_line("[" * 3000 + "]" * 3000) is None
        assert registry.live_codes == 1

    @pytest.mark.asyncio
    async def test_a_server_that_sends_data_with_no_newline_is_dropped_at_the_limit(
        self, calls: _Calls
    ) -> None:
        pauses: list[float] = []

        async def _fake_sleep(seconds: float) -> None:
            pauses.append(seconds)
            await asyncio.sleep(0.01)

        async with FakeNtfy(mode="no_newline") as server:
            reg = PhoneApprovalRegistry(resolver=calls, sleep=_fake_sleep)
            with structlog.testing.capture_logs() as logs:
                reg.issue(SESSION, "req-1", server.url("reply"))
                await _until(lambda: any(e["event"] == "phone_approval_stream_lost" for e in logs))
                await reg.stop()

        lost = [e for e in logs if e["event"] == "phone_approval_stream_lost"]
        assert lost[0]["failure"] == "_LineTooLongError"
        assert pauses  # the stream reconnects with a pause, as after any other loss

    @pytest.mark.asyncio
    async def test_stop_returns_within_its_limit_when_the_task_ignores_the_cancel(
        self, calls: _Calls, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pa, "_STOP_TIMEOUT_S", 0.2)
        release = asyncio.Event()
        reg = PhoneApprovalRegistry(resolver=calls)

        async def _stubborn() -> None:
            while not release.is_set():
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue  # a task that will not end

        reg._run = _stubborn  # type: ignore[method-assign]
        reg.issue(SESSION, "req-1", URL)
        await asyncio.sleep(0.01)

        started = time.monotonic()
        await reg.stop()

        assert time.monotonic() - started < 1.0
        release.set()
        await asyncio.sleep(0.1)


# ── the resolver in the websocket module ─────────────────────────────────────


class TestResolveFromPhone:
    @pytest.fixture(autouse=True)
    def _clean(self) -> Iterator[None]:
        yield
        ws_endpoint._session_approval_waiters.pop(SESSION, None)

    def _waiter(self) -> ws_endpoint._ApprovalWaiter:
        waiter = ws_endpoint._ApprovalWaiter(event=asyncio.Event(), payload={})
        ws_endpoint._session_approval_waiters[SESSION] = {"req-1": waiter}
        return waiter

    @pytest.mark.asyncio
    async def test_approve_resolves_the_waiter_with_approve_and_nothing_else(self) -> None:
        waiter = self._waiter()

        assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "approve") is True

        assert waiter.event.is_set()
        assert waiter.payload["decision"] == "approve"
        # no model, no answers, no scope; the source is set by the server (FRE-1998 part C)
        assert set(waiter.payload) == {"decision", "reason", "answered_from"}
        assert waiter.payload["answered_from"] == "phone"

    @pytest.mark.asyncio
    async def test_deny_resolves_the_waiter_with_deny(self) -> None:
        waiter = self._waiter()

        assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "deny") is True
        assert waiter.payload["decision"] == "deny"

    @pytest.mark.asyncio
    async def test_a_waiter_that_is_already_resolved_is_not_overwritten(self) -> None:
        waiter = self._waiter()
        waiter.payload = {"decision": "deny"}
        waiter.event.set()

        assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "approve") is False
        assert waiter.payload == {"decision": "deny"}

    @pytest.mark.asyncio
    async def test_an_unknown_card_returns_false(self) -> None:
        assert ws_endpoint.resolve_approval_from_phone(SESSION, "nope", "approve") is False
        assert ws_endpoint.resolve_approval_from_phone("other", "req-1", "approve") is False


# ── the stream, against the fake server ──────────────────────────────────────


async def _until(predicate: Any, *, seconds: float = 3.0) -> None:
    """Wait until ``predicate()`` is true. A bounded wait with short steps, not a sleep timer."""
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not come true in time")
        await asyncio.sleep(0.01)


class TestTheStream:
    @pytest.mark.asyncio
    async def test_a_tap_on_the_reply_topic_resolves_the_card_and_ends_the_stream(
        self, calls: _Calls
    ) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            codes = reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.open_streams == 1)

            server.inject("reply", codes.allow)  # the phone's POST, as the server relays it
            await _until(lambda: calls.calls != [])
            await _until(lambda: server.open_streams == 0)  # the last code went: no stream is left

            assert calls.calls == [(SESSION, "req-1", "approve")]
            assert reg.live_codes == 0
            await reg.stop()

    @pytest.mark.asyncio
    async def test_a_tap_made_before_the_connection_opens_is_not_lost(self, calls: _Calls) -> None:
        """The phone can be faster than the stream: the request asks for the messages since."""
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            codes = reg.issue(SESSION, "req-1", server.url("reply"))
            server.inject("reply", codes.deny)  # cached before the stream task runs

            await _until(lambda: calls.calls != [])

            assert calls.calls == [(SESSION, "req-1", "deny")]
            await reg.stop()

    @pytest.mark.asyncio
    async def test_the_request_asks_for_messages_since_the_card_and_never_for_all(
        self, calls: _Calls
    ) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            before = int(time.time())
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.gets != [])

            query = server.gets[0].split("?", 1)[1]
            assert query.startswith("since=")
            since = int(query.removeprefix("since="))
            assert before - 60 <= since <= int(time.time())
            await reg.stop()

    @pytest.mark.asyncio
    async def test_a_message_that_is_not_a_code_never_resolves_a_card(self, calls: _Calls) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.open_streams == 1)

            for body in ("hello", "allow", "approve", "0" * 48):
                server.inject("reply", body)
            await asyncio.sleep(0.1)  # the stream has read them; there is nothing to wait for

            assert calls.calls == []
            assert reg.live_codes == 1
            await reg.stop()

    @pytest.mark.asyncio
    async def test_no_stream_starts_when_no_card_holds_a_code(self) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=_Calls())
            await asyncio.sleep(0.05)

            assert reg._task is None
            assert server.gets == []

    @pytest.mark.asyncio
    async def test_revoking_the_last_code_ends_the_stream(self, calls: _Calls) -> None:
        async with FakeNtfy(mode="silent") as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.open_streams == 1)

            reg.revoke(SESSION, "req-1")
            await _until(lambda: server.open_streams == 0)

            await reg.stop()

    @pytest.mark.asyncio
    async def test_one_stream_serves_two_cards(self, calls: _Calls) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            a = reg.issue(SESSION, "req-a", server.url("reply"))
            b = reg.issue(OTHER_SESSION, "req-b", server.url("reply"))
            await _until(lambda: server.open_streams == 1)

            server.inject("reply", b.allow)
            await _until(lambda: len(calls.calls) == 1)
            assert server.open_streams == 1  # card a still holds codes
            server.inject("reply", a.deny)
            await _until(lambda: len(calls.calls) == 2)

            assert calls.calls == [
                (OTHER_SESSION, "req-b", "approve"),
                (SESSION, "req-a", "deny"),
            ]
            await reg.stop()


class TestTheStreamSurvivesTrouble:
    @pytest.mark.asyncio
    async def test_the_pause_grows_at_each_failure_up_to_a_limit(self, calls: _Calls) -> None:
        pauses: list[float] = []

        async def _fake_sleep(seconds: float) -> None:
            pauses.append(seconds)
            await asyncio.sleep(0)

        async with FakeNtfy(mode="error") as server:
            reg = PhoneApprovalRegistry(resolver=calls, sleep=_fake_sleep)
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: len(pauses) >= 9)
            await reg.stop()

        assert pauses[:9] == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]

    @pytest.mark.asyncio
    async def test_the_pause_starts_again_after_a_good_connection(self, calls: _Calls) -> None:
        pauses: list[float] = []
        clock = {"t": 0.0}

        async def _fake_sleep(seconds: float) -> None:
            pauses.append(seconds)
            await asyncio.sleep(0)

        def _monotonic() -> float:
            clock["t"] += 100.0  # every connection looks as if it lasted a long time
            return clock["t"]

        async with FakeNtfy(mode="error") as server:
            reg = PhoneApprovalRegistry(resolver=calls, sleep=_fake_sleep, monotonic=_monotonic)
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: len(pauses) >= 4)
            await reg.stop()

        assert set(pauses[:4]) == {1.0}

    @pytest.mark.asyncio
    async def test_a_server_that_is_down_costs_a_log_line_and_no_exception(
        self, calls: _Calls
    ) -> None:
        async def _fake_sleep(_seconds: float) -> None:
            await asyncio.sleep(0.01)

        async with FakeNtfy() as server:
            url = server.url("reply")
        # The server is closed now: every connection is refused.
        reg = PhoneApprovalRegistry(resolver=calls, sleep=_fake_sleep)
        with structlog.testing.capture_logs() as logs:
            reg.issue(SESSION, "req-1", url)
            await _until(lambda: any(e["event"] == "phone_approval_stream_lost" for e in logs))
            await reg.stop()

        lost = [e for e in logs if e["event"] == "phone_approval_stream_lost"]
        assert lost[0]["failure"]
        assert "127.0.0.1" not in json.dumps(logs, default=str)
        assert "reply" not in json.dumps([{k: v for k, v in e.items()} for e in logs], default=str)

    @pytest.mark.asyncio
    async def test_issue_does_not_block_and_a_card_works_before_the_stream_connects(
        self, calls: _Calls
    ) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            started = time.monotonic()
            reg.issue(SESSION, "req-1", server.url("reply"))
            assert time.monotonic() - started < 0.05  # a plain call: the stream runs in a task
            await reg.stop()

    @pytest.mark.asyncio
    async def test_stop_returns_at_once_even_when_the_stream_is_silent(self, calls: _Calls) -> None:
        """Shutdown must not wait for the read limit of an idle connection."""
        async with FakeNtfy(mode="silent") as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.open_streams == 1)

            started = time.monotonic()
            await reg.stop()

            assert time.monotonic() - started < 1.0
            await _until(lambda: server.open_streams == 0)
            assert reg.live_codes == 0

    @pytest.mark.asyncio
    async def test_a_new_card_after_a_stop_starts_a_new_stream(self, calls: _Calls) -> None:
        async with FakeNtfy() as server:
            reg = PhoneApprovalRegistry(resolver=calls)
            first = reg.issue(SESSION, "req-1", server.url("reply"))
            await _until(lambda: server.open_streams == 1)
            reg.revoke(SESSION, "req-1")
            second = reg.issue(SESSION, "req-2", server.url("reply"))  # at once, while ending
            await _until(lambda: server.open_streams == 1)
            server.inject("reply", first.allow)  # the dead card's code: nothing
            server.inject("reply", second.allow)
            await _until(lambda: calls.calls != [])

            assert calls.calls == [(SESSION, "req-2", "approve")]
            await reg.stop()
