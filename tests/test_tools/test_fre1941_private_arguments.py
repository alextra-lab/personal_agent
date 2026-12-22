"""A tool parameter can be private: the log holds its type and length, not its value (FRE-1941).

Each test uses invented values that are easy to find. A test fails when one of them is in any log
record of the call. The tool and the loop gate still get the real value.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Iterator, MutableMapping
from contextlib import asynccontextmanager
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import load_governance_config
from personal_agent.governance.models import Mode, ToolPolicy
from personal_agent.governance.session_rules import clear_session_rules
from personal_agent.telemetry import TraceContext
from personal_agent.telemetry.redaction import redact_mapping
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.private_arguments import (
    mask_arguments,
    mask_value,
    private_names,
    scrub_text,
)
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision
from tests._helpers.log_capture import capture_log_records
from tests._helpers.permissions import use_rules

SESSION = "sess-1941"
TITLE = "ZQXJ-title-1941"
NOTES = "ZQXJ-notes-1941"
LAT = 12.3456789
LON = 98.7654321
SEARCH = "visible-search-1941"
_ALL_MODES = ["NORMAL", "ALERT", "DEGRADED"]
_SECRETS = (TITLE, NOTES, str(LAT), str(LON), "ZQXJ")


class _ProbeError(ToolError[Literal["probe_failed"]]):
    """A typed failure of the probe tool."""


def _param(name: str, kind: Literal["string", "number"], *, private: bool) -> ToolParameter:
    return ToolParameter(
        name=name,
        type=kind,
        description=name,
        required=False,
        private=private,
    )


def _definition(name: str = "probe") -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description="probe",
        category="read_only",
        parameters=[
            _param("title", "string", private=True),
            _param("notes", "string", private=True),
            _param("latitude", "number", private=True),
            _param("longitude", "number", private=True),
            _param("query", "string", private=False),
        ],
        risk_level="low",
        allowed_modes=_ALL_MODES,
        error_codes=error_codes(_ProbeError),
    )


class _Tool:
    """Records what the executor receives and fails on demand."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.fail_with: Exception | None = None

    def run(
        self,
        title: str = "",
        notes: str = "",
        latitude: float | None = None,
        longitude: float | None = None,
        query: str = "",
    ) -> dict[str, Any]:
        self.received.append(
            {
                "title": title,
                "notes": notes,
                "latitude": latitude,
                "longitude": longitude,
                "query": query,
            }
        )
        if self.fail_with is not None:
            raise self.fail_with
        return {"done": True}


def _layer(tool: _Tool, transport: MagicMock | None = None) -> ToolExecutionLayer:
    registry = ToolRegistry()
    registry.register(_definition(), tool.run)
    config = copy.deepcopy(load_governance_config())
    config.tools["probe"] = ToolPolicy(allowed_in_modes=_ALL_MODES)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=registry,
        governance_config=config,
        mode_manager=mode_manager,
        transport=transport,
    )


def _transport(*answers: str) -> MagicMock:
    transport = MagicMock()
    transport.request_tool_approval = AsyncMock(
        side_effect=[ApprovalDecision(decision=a) for a in answers]  # type: ignore[arg-type]
    )
    transport.record_approval_decision = AsyncMock(return_value=None)
    return transport


@pytest.fixture(autouse=True)
def _quiet() -> Iterator[None]:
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


def _arguments() -> dict[str, Any]:
    return {
        "title": TITLE,
        "notes": NOTES,
        "latitude": LAT,
        "longitude": LON,
        "query": SEARCH,
    }


def _leaks(logs: list[MutableMapping[str, Any]]) -> list[str]:
    """Return the events of the records that hold a private value in any form."""
    return [
        str(entry.get("event"))
        for entry in logs
        if any(secret in json.dumps(entry, default=str) for secret in _SECRETS)
    ]


async def _run(
    layer: ToolExecutionLayer, arguments: dict[str, Any] | None = None
) -> tuple[Any, list[MutableMapping[str, Any]]]:
    with capture_log_records() as logs:
        result = await layer.execute_tool(
            "probe",
            _arguments() if arguments is None else arguments,
            TraceContext.new_trace(),
            session_id=SESSION,
        )
    return result, logs


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def test_a_mask_holds_the_type_and_the_length() -> None:
    """A mask names the type and the length of a value, never the value."""
    assert mask_value("abcde") == "[private:str:5]"
    assert mask_value(12.5) == "[private:float:4]"
    assert mask_value(7) == "[private:int:1]"
    assert mask_value(["a", "b"]) == "[private:list:2]"


def test_a_mask_is_always_text() -> None:
    """The log index maps ``arguments.title`` as a keyword: an object there would be refused."""
    masked = mask_arguments(_arguments(), frozenset({"title", "notes", "latitude", "longitude"}))
    assert all(isinstance(masked[name], str) for name in ("title", "notes", "latitude"))
    assert masked["query"] == SEARCH
    # The same call as the log writer makes: a mask survives the redaction unchanged.
    assert redact_mapping({"arguments": masked})["arguments"] == masked


def test_masking_does_not_change_the_arguments_that_the_call_uses() -> None:
    """Masking copies: the tool and the loop gate keep the real arguments."""
    arguments = _arguments()
    before = json.dumps(arguments, sort_keys=True)
    mask_arguments(arguments, frozenset({"title"}))
    assert json.dumps(arguments, sort_keys=True) == before


def test_a_text_is_scrubbed_of_the_private_values_in_each_written_form() -> None:
    """An error text loses each private value, in plain and in JSON-escaped form."""
    arguments = {"title": 'café "x" 1941', "latitude": 48.8566, "query": "kept-query"}
    names = frozenset({"title", "latitude"})
    text = (
        'bad café "x" 1941; json "caf\\u00e9 \\"x\\" 1941"; '
        'json2 café \\"x\\" 1941; got 48.8566; kept-query'
    )
    scrubbed = scrub_text(text, arguments, names)
    assert "1941" not in scrubbed
    assert "48.8566" not in scrubbed
    assert "kept-query" in scrubbed


def test_a_short_value_is_not_cut_out_of_a_text() -> None:
    """A value of one or two characters would mangle the text and tells nothing."""
    assert scrub_text("a big error", {"title": "a"}, frozenset({"title"})) == "a big error"


def test_the_names_come_from_the_definition() -> None:
    """The private names are the parameters that the definition marks."""
    assert private_names(_definition()) == frozenset({"title", "notes", "latitude", "longitude"})


# ---------------------------------------------------------------------------
# AC-1 and AC-2: start, end, failure, policy violation, approval events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_and_end_hold_no_private_value_and_keep_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1, AC-2: start and end records mask the private values and keep the others."""
    use_rules(monkeypatch, allow=["probe"])
    tool = _Tool()
    result, logs = await _run(_layer(tool))

    assert result.success is True
    assert _leaks(logs) == []
    started = [e for e in logs if e.get("event") == "tool_call_started"]
    assert len(started) == 1
    arguments = started[0]["arguments"]
    assert arguments["query"] == SEARCH
    assert arguments["title"] == mask_value(TITLE)
    assert arguments["latitude"] == mask_value(LAT)
    assert any(e.get("event") == "tool_call_completed" for e in logs)
    # The tool itself got the real values.
    assert tool.received == [_arguments()]


@pytest.mark.asyncio
async def test_a_typed_failure_that_repeats_the_value_is_not_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: a typed failure whose text repeats the values is logged without them."""
    use_rules(monkeypatch, allow=["probe"])
    tool = _Tool()
    tool.fail_with = _ProbeError(
        "probe_failed",
        f"invalid title {TITLE}; latitude must be a number, got {LAT!r}",
        retryable=False,
        next_action="Do not retry.",
    )
    result, logs = await _run(_layer(tool))

    assert result.success is False
    assert any(e.get("event") == "tool_call_failed" for e in logs)
    assert _leaks(logs) == []
    # The log keeps the shape of the error.
    failed = next(e for e in logs if e.get("event") == "tool_call_failed")
    assert "invalid title" in failed["error"]


@pytest.mark.asyncio
async def test_an_untyped_failure_leaves_no_value_in_its_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: an untyped failure logs a traceback without the values."""
    use_rules(monkeypatch, allow=["probe"])
    tool = _Tool()
    tool.fail_with = ValueError(f"bad title {TITLE} at {LAT}")
    result, logs = await _run(_layer(tool))

    assert result.success is False
    failed = next(e for e in logs if e.get("event") == "tool_call_failed")
    assert _leaks(logs) == []
    # The traceback stays: it is how the fault is found.
    assert "ValueError" in str(failed.get("exception"))


@pytest.mark.asyncio
async def test_a_schema_failure_holds_no_private_value_in_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: the log of a schema failure holds the failed rule and not the value."""
    use_rules(monkeypatch, allow=["probe"])
    tool = _Tool()
    arguments = {**_arguments(), "latitude": "ZQXJ-not-a-number"}
    result, logs = await _run(_layer(tool), arguments)

    assert result.success is False
    assert tool.received == []
    failed = next(e for e in logs if e.get("event") == "tool_schema_validation_failed")
    assert _leaks(logs) == []
    # The log still says which parameter failed, and why.
    assert any("latitude" in err and "number" in err for err in failed["schema_errors"])
    # The model reads the full text, so it can correct its call. Only the log is scrubbed.
    assert "latitude" in (result.error or "")
    assert "ZQXJ-not-a-number" in (result.error or "")
    assert failed["arguments_preview"]["query"].strip("'") == SEARCH


@pytest.mark.asyncio
async def test_a_policy_violation_holds_no_private_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: a refused ask logs its subject with the private values masked."""
    use_rules(monkeypatch, ask=["probe"])
    tool = _Tool()
    result, logs = await _run(_layer(tool, transport=None))

    assert result.success is False
    assert tool.received == []
    assert any(e.get("event") == "policy_violation" for e in logs)
    assert any(e.get("event") == "permission_evaluated" for e in logs)
    assert _leaks(logs) == []
    evaluated = next(e for e in logs if e.get("event") == "permission_evaluated")
    assert SEARCH in str(evaluated["refused_subject"])


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["approve", "approve_session", "deny"])
async def test_the_approval_events_hold_no_private_value(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """No rule matches, so the call asks. ``approve_session`` logs the new session rule."""
    use_rules(monkeypatch)
    tool = _Tool()
    transport = _transport(answer)
    result, logs = await _run(_layer(tool, transport=transport))

    assert _leaks(logs) == []
    card = transport.request_tool_approval.await_args.kwargs
    # The card that the owner sees is unchanged: it shows the real values.
    assert card["args"]["title"] == TITLE
    assert card["args"]["latitude"] == LAT
    if answer == "approve_session":
        assert any(e.get("event") == "approval_session_rule_added" for e in logs)
    if answer != "deny":
        assert result.success is True
        assert tool.received == [_arguments()]


@pytest.mark.asyncio
async def test_a_session_rule_still_matches_the_real_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule keeps the real values: only its log text is masked."""
    use_rules(monkeypatch)
    tool = _Tool()
    transport = _transport("approve_session")
    layer = _layer(tool, transport=transport)
    await _run(layer)
    result, logs = await _run(layer)

    assert result.success is True
    assert transport.request_tool_approval.await_count == 1
    assert _leaks(logs) == []


# ---------------------------------------------------------------------------
# A wrong or invented argument does not carry a private value into the log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_misnamed_private_argument_is_dropped_and_never_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrong or invented name is dropped. Only its name is logged."""
    use_rules(monkeypatch, allow=["probe"])
    tool = _Tool()
    arguments = {"lat": LAT, "event_title": TITLE, "query": SEARCH}
    result, logs = await _run(_layer(tool), arguments)

    assert result.success is True
    assert tool.received[0]["latitude"] is None
    assert _leaks(logs) == []
    # Only the names of the dropped keys are logged.
    dropped = next(e for e in logs if e.get("event") == "tool_call_invalid_parameters_filtered")
    assert sorted(dropped["invalid_parameters"]) == ["event_title", "lat"]


# ---------------------------------------------------------------------------
# The loop gate, the model schema and the real tools
# ---------------------------------------------------------------------------


def test_the_flag_does_not_reach_the_schema_of_the_model() -> None:
    """The tool schema of the model, and so the prompt and its cache, does not change."""
    plain = _definition()
    flagged_registry = ToolRegistry()
    flagged_registry.register(plain, _Tool().run)
    plain_copy = plain.model_copy(
        update={"parameters": [p.model_copy(update={"private": False}) for p in plain.parameters]}
    )
    plain_registry = ToolRegistry()
    plain_registry.register(plain_copy, _Tool().run)

    flagged = flagged_registry.get_tool_definitions_for_llm(mode=Mode.NORMAL)
    unflagged = plain_registry.get_tool_definitions_for_llm(mode=Mode.NORMAL)

    assert json.dumps(flagged, sort_keys=True) == json.dumps(unflagged, sort_keys=True)
    assert "private" not in json.dumps(flagged)


def test_the_loop_gate_hash_reads_the_real_value() -> None:
    """The loop gate hashes the real value, so two titles stay two calls."""
    from personal_agent.orchestrator.loop_gate import stable_hash

    arguments = _arguments()
    mask_arguments(arguments, frozenset({"title"}))
    assert stable_hash(arguments) != stable_hash({**arguments, "title": TITLE + "x"})


def test_only_the_agreed_parameters_are_marked() -> None:
    """The owner's words: hide, but do not go overboard. Searches, commands and dates stay."""
    from personal_agent.tools import calendar_tools, weather

    marked = {
        tool.name: sorted(p.name for p in tool.parameters if p.private)
        for tool in (
            weather.weather_tool,
            calendar_tools.calendar_list_tool,
            calendar_tools.calendar_create_tool,
            calendar_tools.calendar_update_tool,
            calendar_tools.calendar_delete_tool,
        )
    }
    assert marked == {
        "weather": ["latitude", "longitude"],
        "calendar_list": [],
        "calendar_create": ["description", "location", "title"],
        "calendar_update": ["description", "location", "title"],
        "calendar_delete": [],
    }


def test_no_other_registered_tool_is_marked() -> None:
    """Only the agreed tools mark a parameter."""
    from personal_agent.tools import get_default_registry

    registry = get_default_registry()
    marked = {
        (tool.name, p.name) for tool in registry.list_tools() for p in tool.parameters if p.private
    }
    names = {name for name, _ in marked}
    assert names <= {"weather", "calendar_create", "calendar_update"}


@pytest.mark.asyncio
async def test_the_weather_tool_error_that_repeats_a_coordinate_is_not_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``weather`` words its refusal with ``got <value>``: the log holds the text without it."""
    from personal_agent.tools.weather import weather_executor, weather_tool

    use_rules(monkeypatch, allow=["weather"])
    registry = ToolRegistry()
    registry.register(weather_tool, weather_executor)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
    )
    with capture_log_records() as logs:
        result = await layer.execute_tool(
            "weather",
            {"latitude": 91.2345678, "longitude": 10.8765432},
            TraceContext.new_trace(),
            session_id=SESSION,
        )

    assert result.success is False
    assert result.error_detail is not None
    assert result.error_detail.code == "invalid_coordinates"
    assert logs
    assert not [e for e in logs if "91.2345678" in json.dumps(e, default=str)]
    assert not [e for e in logs if "10.8765432" in json.dumps(e, default=str)]
    started = next(e for e in logs if e.get("event") == "tool_call_started")
    assert started["arguments"] == {
        "latitude": "[private:float:10]",
        "longitude": "[private:float:10]",
    }


@pytest.mark.asyncio
async def test_a_short_whole_number_coordinate_is_cut_out_of_the_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``latitude=95`` is two characters. A number is cut out as a whole number."""
    from personal_agent.tools.weather import weather_executor, weather_tool

    use_rules(monkeypatch, allow=["weather"])
    registry = ToolRegistry()
    registry.register(weather_tool, weather_executor)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
    )
    with capture_log_records() as logs:
        await layer.execute_tool(
            "weather", {"latitude": 95, "longitude": 10}, TraceContext.new_trace(), session_id="s"
        )

    failed = next(e for e in logs if e.get("event") == "tool_call_failed")
    assert "got 95" not in failed["error"]
    assert "[private:int:2]" in failed["error"]
    # The bounds that the message names are not private and stay readable.
    assert "-90 to 90" in failed["error"]


def test_a_number_is_cut_out_only_as_a_whole_number() -> None:
    """A coordinate of 95 does not eat the digits of 1950 or 95.5."""
    text = "got 95. year 1950 and 95.5 and 195"
    assert scrub_text(text, {"latitude": 95}, {"latitude"}) == (
        "got [private:int:2]. year 1950 and 95.5 and 195"
    )


@pytest.mark.asyncio
async def test_the_real_transport_logs_no_private_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """The card holds the real values for the owner. No log record of the transport does."""
    from personal_agent.transport.agui import transport as agui

    async def waiter(*, on_registered: Any = None, **_kw: Any) -> ApprovalDecision:
        if on_registered is not None:
            await on_registered()
        return ApprovalDecision(decision="approve_session")

    pushed = AsyncMock(return_value=True)
    monkeypatch.setattr(agui, "register_waiter", waiter)
    monkeypatch.setattr(agui, "_push_event", pushed)
    monkeypatch.setattr(agui.AGUITransport, "record_approval_decision", AsyncMock())
    use_rules(monkeypatch)
    tool = _Tool()
    result, logs = await _run(_layer(tool, transport=agui.AGUITransport()))  # type: ignore[arg-type]

    assert result.success is True
    assert any(e.get("event") == "transport.approval_request_queued" for e in logs)
    assert _leaks(logs) == []
    card = pushed.await_args_list[0].args[0]
    assert card.args["title"] == TITLE
    assert card.args["latitude"] == LAT
