"""Governance of the calendar tools (FRE-1747): approval, sub-agents and the probe user.

* ``calendar_update`` and ``calendar_delete`` ask on every call, with the event's title and time
  on the card, and no stored or session answer lets a later call skip the card.
* ``calendar_list`` and ``calendar_create`` run with no card.
* A sub-agent and the probe user hold none of the four tools.

The real permission rules, the real governance config, the real ``ToolExecutionLayer`` and the
real tools run here. Only Google (a fake) and the approval transport (a mock) are replaced.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import load_governance_config
from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.governance.models import Mode
from personal_agent.governance.permissions import decide_permission, load_permission_rules
from personal_agent.governance.session_rules import (
    add_session_rule,
    clear_session_rules,
    session_rules,
)
from personal_agent.governance.sub_agent_tools import evaluate_sub_agent_tool_grant
from personal_agent.orchestrator.prompt_prefix import primary_tool_definitions
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.orchestrator.worker_types import WORKER_TYPES
from personal_agent.owner_context import bind_owner_turn, reset_owner_turn
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.telemetry import TraceContext
from personal_agent.tools import calendar_tools as ctools
from personal_agent.tools.calendar_tools import CALENDAR_TOOL_NAMES
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision
from tests._helpers.fake_google_calendar import FakeGoogle, install

SESSION = "sess-1747"
_WRITES = ("calendar_update", "calendar_delete")
_READS = ("calendar_list", "calendar_create")


@pytest.fixture(autouse=True)
def _quiet() -> Iterator[None]:
    """No session rules left over, a card UI on, and the card phase span stubbed."""

    @asynccontextmanager
    async def _noop(**_kw: Any) -> AsyncIterator[None]:
        yield None

    clear_session_rules()
    settings_mock = MagicMock()
    settings_mock.approval_ui_enabled = True
    settings_mock.approval_timeout_seconds = 60.0
    with (
        patch("personal_agent.transport.agui.transport.phase_span", _noop),
        patch("personal_agent.tools.executor.settings", settings_mock),
    ):
        yield
    clear_session_rules()


def _turn(monkeypatch: pytest.MonkeyPatch, *, owner: bool) -> Iterator[FakeGoogle]:
    """Install a fake Google and a turn with a request time zone, for the owner or not."""
    fake = install(monkeypatch)
    place = current_turn_place.set(TurnPlace(timezone="Europe/Paris", timezone_source="request"))
    owner_token = bind_owner_turn(owner)
    try:
        yield fake
    finally:
        reset_owner_turn(owner_token)
        current_turn_place.reset(place)


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGoogle]:
    """A fake Google and a turn of the owner, with a request time zone."""
    yield from _turn(monkeypatch, owner=True)


@pytest.fixture
def stranger_google(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGoogle]:
    """A fake Google and a turn of an identity that is not the owner."""
    yield from _turn(monkeypatch, owner=False)


def _transport(*answers: str) -> MagicMock:
    transport = MagicMock()
    transport.request_tool_approval = AsyncMock(
        side_effect=[ApprovalDecision(decision=a) for a in answers]  # type: ignore[arg-type]
    )
    transport.record_approval_decision = AsyncMock(return_value=None)
    return transport


def _layer(transport: MagicMock | None, mode: Mode = Mode.NORMAL) -> ToolExecutionLayer:
    registry = ToolRegistry()
    assert ctools.register_calendar_tools(registry)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = mode
    return ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
        transport=transport,
    )


async def _dispatch(
    layer: ToolExecutionLayer,
    name: str,
    arguments: dict[str, Any],
    *,
    session_id: str | None = SESSION,
    principal: str = "primary",
) -> dict[str, Any]:
    return await dispatch_tool_call(
        tool_call_id="call-1",
        tool_name=name,
        arguments=arguments,
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id=session_id,
        loaded_skills=set(),
        principal=principal,  # type: ignore[arg-type]
    )


def _event(google: FakeGoogle) -> str:
    return google.add_event(
        "Dentist",
        {"dateTime": "2027-06-04T09:00:00+02:00"},
        {"dateTime": "2027-06-04T10:00:00+02:00"},
    )


# ── The permission rules ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", [m.value for m in Mode])
@pytest.mark.parametrize("tool", _WRITES)
def test_a_change_or_delete_asks_in_every_mode_by_an_explicit_rule(tool: str, mode: str) -> None:
    """Update and delete ask in every mode, and the ask is explicit."""
    decision = decide_permission(tool, {"event_id": "abcde12345"}, mode)
    assert decision.decision == "ask"
    assert decision.explicit is True


@pytest.mark.parametrize("tool", _WRITES)
def test_a_session_rule_for_the_exact_call_does_not_skip_the_card(tool: str) -> None:
    """Seeded negative: a session rule for these exact arguments still asks."""
    arguments = {"event_id": "abcde12345", "title": "x"}
    add_session_rule(SESSION, tool, arguments)
    assert session_rules(SESSION)
    decision = decide_permission(tool, arguments, "NORMAL", session_rules=session_rules(SESSION))
    assert decision.decision == "ask"
    assert decision.explicit is True


def test_the_session_rule_would_allow_a_tool_that_has_no_explicit_ask() -> None:
    """The negative above is real: for a tool with no ask rule, the same session rule allows."""
    arguments = {"event_id": "abcde12345"}
    rules = load_permission_rules()
    add_session_rule(SESSION, "calendar_list", arguments)
    decision = decide_permission(
        "calendar_list", arguments, "NORMAL", rules=rules, session_rules=session_rules(SESSION)
    )
    assert decision.decision == "allow"


@pytest.mark.parametrize("tool", _READS)
def test_a_list_or_create_runs_with_no_card(tool: str) -> None:
    """List and create are allowed."""
    assert decide_permission(tool, {}, "NORMAL").decision == "allow"


def test_no_allow_rule_names_a_calendar_write_that_asks() -> None:
    """An allow rule for update or delete would be dead, and a sign of a wrong edit."""
    rules = load_permission_rules()
    assert not {r.tool for r in rules.allow} & set(_WRITES)
    assert {r.tool for r in rules.ask} >= set(_WRITES)


def test_the_four_tools_have_governance_entries_that_match_their_definitions() -> None:
    """tools.yaml and the definitions agree on the modes: reads in three modes, writes in NORMAL."""
    config = load_governance_config()
    for definition in (
        ctools.calendar_list_tool,
        ctools.calendar_create_tool,
        ctools.calendar_update_tool,
        ctools.calendar_delete_tool,
    ):
        policy = config.tools[definition.name]
        assert set(policy.allowed_in_modes) == set(definition.allowed_modes), definition.name
    assert ctools.calendar_update_tool.requires_approval is True
    assert ctools.calendar_delete_tool.requires_approval is True
    assert ctools.calendar_create_tool.requires_approval is False


# ── The card, end to end ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("calendar_update", {"title": "Renamed"}), ("calendar_delete", {})],
)
async def test_the_card_shows_the_title_and_the_time_and_offers_no_session_answer(
    google: FakeGoogle, tool: str, arguments: dict[str, Any]
) -> None:
    """The owner sees the event's own title and time, and only "allow once"."""
    event_id = _event(google)
    transport = _transport("approve")
    result = await _dispatch(_layer(transport), tool, {"event_id": event_id, **arguments})

    card = transport.request_tool_approval.await_args.kwargs
    assert card["tool"] == tool
    assert card["args"]["current_title"] == "Dentist"
    assert card["args"]["current_start"] == "Friday 2027-06-04 09:00 (Europe/Paris)"
    assert card["args"]["current_end"] == "Friday 2027-06-04 10:00 (Europe/Paris)"
    assert card["args"]["event_id"] == event_id
    assert card["session_option"] is False
    assert result["success"] is True
    assert len(google.writes()) == 1


@pytest.mark.asyncio
async def test_a_session_answer_runs_the_call_once_and_the_next_call_asks_again(
    google: FakeGoogle,
) -> None:
    """Answering "allow for this session" to an explicit ask stores no rule."""
    first, second = _event(google), _event(google)
    transport = _transport("approve_session", "approve")
    layer = _layer(transport)
    await _dispatch(layer, "calendar_delete", {"event_id": first})
    assert session_rules(SESSION) == ()
    await _dispatch(layer, "calendar_delete", {"event_id": second})
    assert transport.request_tool_approval.await_count == 2
    assert [w.method for w in google.writes()] == ["DELETE", "DELETE"]


@pytest.mark.asyncio
async def test_the_same_call_twice_asks_twice(google: FakeGoogle) -> None:
    """Two updates with identical arguments each show a card."""
    event_id = _event(google)
    transport = _transport("approve", "approve")
    layer = _layer(transport)
    for _ in range(2):
        await _dispatch(layer, "calendar_update", {"event_id": event_id, "title": "Same"})
    assert transport.request_tool_approval.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["deny", "timeout", "connection_lost"])
@pytest.mark.parametrize("tool", _WRITES)
async def test_a_refused_card_changes_nothing(google: FakeGoogle, tool: str, answer: str) -> None:
    """Deny, timeout and a lost connection all leave the calendar as it was."""
    event_id = _event(google)
    result = await _dispatch(_layer(_transport(answer)), tool, {"event_id": event_id, "title": "x"})
    assert result["success"] is False
    assert google.writes() == []
    assert event_id in google.events


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _WRITES)
async def test_with_no_approval_channel_the_write_is_refused_and_google_is_not_touched(
    google: FakeGoogle, tool: str
) -> None:
    """No transport, no card, no change: a call that cannot ask does not run."""
    event_id = _event(google)
    result = await _dispatch(_layer(None), tool, {"event_id": event_id, "title": "x"})
    assert result["success"] is False
    assert google.requests == []


@pytest.mark.asyncio
async def test_no_session_id_means_no_card_and_no_write(google: FakeGoogle) -> None:
    """A call with no session has nowhere to ask."""
    event_id = _event(google)
    transport = _transport("approve")
    result = await _dispatch(
        _layer(transport), "calendar_delete", {"event_id": event_id}, session_id=None
    )
    assert result["success"] is False
    transport.request_tool_approval.assert_not_awaited()
    assert google.requests == []


@pytest.mark.asyncio
async def test_a_missing_event_refuses_before_the_card(google: FakeGoogle) -> None:
    """The pre-card check reads the event first: a gone event shows no card."""
    transport = _transport("approve")
    result = await _dispatch(_layer(transport), "calendar_delete", {"event_id": "doesnotexist1"})
    assert result["success"] is False
    transport.request_tool_approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_event_id_that_is_a_path_is_refused_before_the_card(google: FakeGoogle) -> None:
    """A bad id shows no card and reaches no URL."""
    transport = _transport("approve")
    result = await _dispatch(
        _layer(transport), "calendar_delete", {"event_id": "../../calendars/other/events/x"}
    )
    assert result["success"] is False
    transport.request_tool_approval.assert_not_awaited()
    assert google.requests == []


@pytest.mark.asyncio
async def test_the_event_changing_after_the_card_is_refused_by_the_tool(
    google: FakeGoogle,
) -> None:
    """The card showed one title. If the event moved before the call ran, nothing is deleted."""
    event_id = _event(google)

    async def edit_then_approve(**_kwargs: Any) -> ApprovalDecision:
        google.events[event_id]["summary"] = "Edited by someone else"
        return ApprovalDecision(decision="approve")

    transport = _transport()
    transport.request_tool_approval = AsyncMock(side_effect=edit_then_approve)
    result = await _dispatch(_layer(transport), "calendar_delete", {"event_id": event_id})
    assert result["success"] is False
    assert json.loads(result["content"])["error"]["code"] == "event_changed"
    assert event_id in google.events


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["calendar_list", "calendar_create"])
async def test_list_and_create_run_with_no_card(google: FakeGoogle, tool: str) -> None:
    """No card for a read, and none for a create."""
    transport = _transport()
    arguments = {"title": "x", "start": "2027-06-04T09:00"} if tool == "calendar_create" else {}
    result = await _dispatch(_layer(transport), tool, arguments)
    assert result["success"] is True
    transport.request_tool_approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["calendar_create", "calendar_update", "calendar_delete"])
async def test_a_write_is_refused_outside_normal_mode(google: FakeGoogle, tool: str) -> None:
    """Writes are for NORMAL mode. A read stays open in ALERT and DEGRADED."""
    event_id = _event(google)
    arguments = {"event_id": event_id, "title": "x", "start": "2027-06-04T09:00"}
    result = await _dispatch(_layer(_transport("approve"), Mode.ALERT), tool, arguments)
    assert result["success"] is False
    assert google.writes() == []
    listing = await _dispatch(_layer(_transport(), Mode.DEGRADED), "calendar_list", {})
    assert listing["success"] is True


# ── Sub-agents ───────────────────────────────────────────────────────────────────────────


def test_no_sub_agent_holds_a_calendar_tool() -> None:
    """The grant filter refuses all four, each with its own recorded reason."""
    config = load_governance_config()
    grant = evaluate_sub_agent_tool_grant(list(CALENDAR_TOOL_NAMES), Mode.NORMAL, config)
    assert grant.granted == ()
    assert set(grant.denied) == set(CALENDAR_TOOL_NAMES)
    assert not set(CALENDAR_TOOL_NAMES) & set(config.granted_sub_agent_tool_names())
    for name in CALENDAR_TOOL_NAMES:
        decision = config.sub_agent_tools[name]
        assert decision.granted is False
        assert "FRE-1747" in decision.reason


def test_no_worker_type_lists_a_calendar_tool() -> None:
    """No worker spec requests one: the grant filter never sees them."""
    for worker, spec in WORKER_TYPES.items():
        assert not set(CALENDAR_TOOL_NAMES) & set(spec.tools), worker


def test_the_planner_is_not_told_that_a_helper_can_use_a_calendar_tool() -> None:
    """The tool surface that the planner prompt lists is the granted subset: no calendar tool."""
    from personal_agent.orchestrator.expansion_controller import _current_sub_agent_tool_surface

    surface = _current_sub_agent_tool_surface("t")
    assert surface
    assert not set(CALENDAR_TOOL_NAMES) & set(surface)


# ── The probe user ───────────────────────────────────────────────────────────────────────


@pytest.fixture
def in_probe_context() -> Iterator[None]:
    """Run the test inside a probe turn."""
    token = bind_probe_turn(True)
    try:
        yield
    finally:
        reset_probe_turn(token)


def test_the_probe_list_names_no_calendar_tool() -> None:
    """probe_tools is a default-deny list, and none of the four is on it."""
    assert not set(CALENDAR_TOOL_NAMES) & set(load_governance_config().probe_tools)


def test_the_model_of_a_probe_turn_is_not_offered_a_calendar_tool(
    google: FakeGoogle,
) -> None:
    """Seeded negative: a normal turn is offered all four from the same registry."""
    registry = _layer(None).registry
    normal = {t["function"]["name"] for t in primary_tool_definitions(registry, Mode.NORMAL, ())}
    probe = {
        t["function"]["name"]
        for t in primary_tool_definitions(
            registry, Mode.NORMAL, (), load_governance_config().probe_tools
        )
    }
    assert set(CALENDAR_TOOL_NAMES) <= normal
    assert not set(CALENDAR_TOOL_NAMES) & probe


@pytest.mark.asyncio
@pytest.mark.usefixtures("in_probe_context")
@pytest.mark.parametrize("tool", CALENDAR_TOOL_NAMES)
async def test_a_probe_call_to_a_calendar_tool_is_refused_before_it_runs(
    google: FakeGoogle, tool: str
) -> None:
    """The executor refuses it for the probe identity, and Google is not touched."""
    event_id = _event(google)
    result = await _dispatch(
        _layer(_transport("approve")),
        tool,
        {"event_id": event_id, "title": "x", "start": "2027-06-04T09:00"},
    )
    assert result["success"] is False
    assert "not_available_to_probe" in json.dumps(result)
    assert google.requests == []


@pytest.mark.asyncio
async def test_the_same_call_outside_a_probe_context_runs(google: FakeGoogle) -> None:
    """Seeded negative for the refusal above."""
    result = await _dispatch(_layer(_transport()), "calendar_list", {})
    assert result["success"] is True
    assert google.api_requests()


# ── The owner only ───────────────────────────────────────────────────────────────────────

_OWNER = "owner@example.invalid"


def test_the_four_tools_are_marked_owner_only() -> None:
    """The mark that the registry and the execution layer read."""
    for definition in (
        ctools.calendar_list_tool,
        ctools.calendar_create_tool,
        ctools.calendar_update_tool,
        ctools.calendar_delete_tool,
    ):
        assert definition.owner_only is True, definition.name


def test_a_stranger_is_not_offered_the_tools_and_the_owner_is(
    stranger_google: FakeGoogle,
) -> None:
    """Every listing of the registry hides the four tools outside an owner turn."""
    from personal_agent.orchestrator.prompt_prefix import prompt_tool_names

    registry = _layer(None).registry
    probe_tools = load_governance_config().probe_tools

    def listed() -> set[str]:
        return {t.name for t in registry.list_tools(Mode.NORMAL)}

    assert not set(CALENDAR_TOOL_NAMES) & listed()
    offered = {t["function"]["name"] for t in primary_tool_definitions(registry, Mode.NORMAL, ())}
    assert not set(CALENDAR_TOOL_NAMES) & offered
    assert not set(CALENDAR_TOOL_NAMES) & set(prompt_tool_names(registry, Mode.NORMAL))
    assert not set(CALENDAR_TOOL_NAMES) & set(probe_tools)

    token = bind_owner_turn(True)
    try:
        assert set(CALENDAR_TOOL_NAMES) <= listed()
        assert set(CALENDAR_TOOL_NAMES) <= {
            t["function"]["name"] for t in primary_tool_definitions(registry, Mode.NORMAL, ())
        }
        assert set(CALENDAR_TOOL_NAMES) <= set(prompt_tool_names(registry, Mode.NORMAL))
    finally:
        reset_owner_turn(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", CALENDAR_TOOL_NAMES)
async def test_a_call_from_another_identity_is_refused_and_touches_nothing(
    stranger_google: FakeGoogle, tool: str
) -> None:
    """Even when the model names the tool, the execution layer refuses it: no card, no request."""
    event_id = _event(stranger_google)
    transport = _transport("approve")
    result = await _dispatch(
        _layer(transport),
        tool,
        {"event_id": event_id, "title": "x", "start": "2027-06-04T09:00"},
    )
    assert result["success"] is False
    assert "not_available_to_identity" in json.dumps(result)
    transport.request_tool_approval.assert_not_awaited()
    assert stranger_google.requests == []


@pytest.mark.asyncio
async def test_a_sub_agent_of_another_identity_is_refused_too(stranger_google: FakeGoogle) -> None:
    """The one execution path covers the sub-agent principal as well."""
    result = await _dispatch(_layer(_transport()), "calendar_list", {}, principal="sub_agent")
    assert result["success"] is False
    assert stranger_google.requests == []


@pytest.mark.parametrize(
    ("auth_enabled", "owner_email", "email", "expected"),
    [
        (True, _OWNER, _OWNER, True),
        (True, _OWNER, _OWNER.upper(), True),
        (True, _OWNER, "other@example.invalid", False),
        (True, _OWNER, None, False),
        (True, None, _OWNER, False),
        (True, "", "", False),
        (False, _OWNER, _OWNER, False),
    ],
)
def test_the_owner_rule_agrees_with_the_settings_editor(
    monkeypatch: pytest.MonkeyPatch,
    auth_enabled: bool,
    owner_email: str | None,
    email: str | None,
    expected: bool,
) -> None:
    """`is_owner_email` and `settings_edit.is_owner` are one rule, on one table."""
    from types import SimpleNamespace
    from uuid import uuid4

    from personal_agent import owner_context
    from personal_agent.service import settings_edit
    from personal_agent.service.auth import RequestUser

    fake = SimpleNamespace(gateway_auth_enabled=auth_enabled, agent_owner_email=owner_email)
    monkeypatch.setattr(owner_context, "settings", fake)
    monkeypatch.setattr(settings_edit, "settings", fake)
    assert owner_context.is_owner_email(email) is expected
    assert settings_edit.is_owner(RequestUser(user_id=uuid4(), email=email or "")) is expected


def test_a_context_that_no_ingress_marked_is_not_an_owner_turn() -> None:
    """The default is no: a background task or a script holds none of the tools."""
    from personal_agent.owner_context import is_owner_turn

    assert is_owner_turn() is False
    token = bind_owner_turn(False)
    assert is_owner_turn() is False
    reset_owner_turn(token)


@pytest.mark.asyncio
async def test_the_card_of_one_occurrence_says_what_it_is(google: FakeGoogle) -> None:
    """Through the real layer: the card of a series' occurrence names it, and the master is refused."""
    master = google.add_event(
        "Standup",
        {"dateTime": "2027-06-04T09:00:00+02:00"},
        {"dateTime": "2027-06-04T10:00:00+02:00"},
        recurrence=["RRULE:FREQ=DAILY"],
    )
    occurrence = google.add_event(
        "Standup",
        {"dateTime": "2027-06-04T09:00:00+02:00"},
        {"dateTime": "2027-06-04T10:00:00+02:00"},
        recurringEventId=master,
    )
    refused_transport = _transport("approve")
    refused = await _dispatch(_layer(refused_transport), "calendar_delete", {"event_id": master})
    assert refused["success"] is False
    assert json.loads(refused["content"])["error"]["code"] == "recurring_series"
    refused_transport.request_tool_approval.assert_not_awaited()

    transport = _transport("approve")
    result = await _dispatch(_layer(transport), "calendar_delete", {"event_id": occurrence})
    assert result["success"] is True
    card = transport.request_tool_approval.await_args.kwargs["args"]
    assert "one occurrence of a repeating event" in card["occurrence_of_repeating_event"].lower()
    assert master in google.events


def test_a_context_that_inherits_an_owner_turn_can_bind_a_turn_that_is_not() -> None:
    """Binding False sets False: a turn of another identity in an owner context is not owner."""
    from personal_agent.owner_context import is_owner_turn

    outer = bind_owner_turn(True)
    try:
        inner = bind_owner_turn(False)
        assert is_owner_turn() is False
        reset_owner_turn(inner)
        assert is_owner_turn() is True
    finally:
        reset_owner_turn(outer)
    assert is_owner_turn() is False


@pytest.mark.asyncio
async def test_a_stranger_turn_inside_an_owner_context_is_refused(google: FakeGoogle) -> None:
    """Seeded negative: in the owner context the call runs. After binding False it is refused."""
    assert (await _dispatch(_layer(_transport()), "calendar_list", {}))["success"] is True
    token = bind_owner_turn(False)
    try:
        refused = await _dispatch(_layer(_transport()), "calendar_list", {})
    finally:
        reset_owner_turn(token)
    assert refused["success"] is False
    assert "not_available_to_identity" in json.dumps(refused)
