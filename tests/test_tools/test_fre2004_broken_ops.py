"""A list that a model sent as JSON text (FRE-2004, kept by FRE-2015).

The texts come from runs 9 and 10 of an offline interview (an invented story): the model sent `ops`
as a string in which one key lacked its opening quote (`places": [...]`). The schema check refused the
whole call with "is not of type 'array'" and named no fault. The tool that these texts came from is
gone (FRE-2015). A stub tool with the same kind of parameter keeps the repair and its tests.
"""

# ruff: noqa: D103

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import structlog.testing

from personal_agent.brainstem.mode_manager import ModeManager
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.json_text import parse_json_text, repair_missing_key_quotes
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.schema_validator import read_json_text, validate_tool_arguments
from personal_agent.tools.types import ToolDefinition, ToolParameter, ToolResult
from tests._helpers.permissions import use_rules

_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "fre2004_broken_ops.json").read_text()
)
BROKEN: dict[str, str] = _FIXTURE["broken_texts"]
LONE_V_ZERO: list[dict[str, Any]] = _FIXTURE["lone_v_zero"]
SECRET_TITLE = "Wilma was born at home on Wick Street"

#: A stub with the one parameter that the repair serves: a list of objects that the tool checks itself.
_OPS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["op", "reason"],
        "properties": {
            "op": {"type": "string"},
            "reason": {"type": "string"},
            "v": {"type": "integer", "minimum": 1},
            "n": {"type": "integer"},
            "basis": {"type": "string"},
            "section": {"type": "string"},
            "title": {"type": "string"},
            "when": {"type": "string"},
            "places": {"type": "array", "items": {"type": "string"}},
            "people": {"type": "array", "items": {"type": "string"}},
        },
    },
}
stub_change_tool = ToolDefinition(
    name="stub_change",
    description="A stub that takes a list of small operations.",
    category="memory",
    parameters=[
        ToolParameter(
            name="ops",
            type="array",
            description="The operations.",
            required=True,
            json_schema=_OPS_SCHEMA,
            private=True,
            items_checked_by_tool=True,
        )
    ],
    risk_level="medium",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=30,
    skill_provided=True,
)


def test_the_real_texts_are_broken_json_and_the_schema_alone_refused_them() -> None:
    for text in BROKEN.values():
        with pytest.raises(json.JSONDecodeError):
            json.loads(text)
        errors = validate_tool_arguments(stub_change_tool, {"ops": text})
        assert "is not of type 'array'" in errors[0]


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_a_missing_opening_quote_of_a_key_is_repaired_and_the_list_is_read(name: str) -> None:
    arguments, problems = read_json_text(stub_change_tool, {"ops": BROKEN[name]})
    assert problems == []
    assert isinstance(arguments["ops"], list) and arguments["ops"]
    assert all(isinstance(op, dict) and "op" in op for op in arguments["ops"])
    # The words of the person are not touched.
    assert validate_tool_arguments(stub_change_tool, arguments) == []


def test_the_repair_reads_the_places_and_the_people_of_the_real_text() -> None:
    arguments, _ = read_json_text(stub_change_tool, {"ops": BROKEN["run9_one_op"]})
    assert arguments["ops"] == [
        {
            "op": "add",
            "section": "Family",
            "title": SECRET_TITLE,
            "when": "2010",
            "places": ["Wick Street"],
            "basis": "said",
            "reason": "the person said it in this turn",
        }
    ]


def test_the_scanner_repairs_only_a_key_after_a_brace_or_a_comma_and_outside_a_string() -> None:
    inside_string = '[{"text": "He said: , name\\": ok, size\\": 3", "op": "add"}]'
    assert repair_missing_key_quotes(inside_string) == (inside_string, [])
    fixed, inserted = repair_missing_key_quotes('[{op": "add", "n": 1, reason": "r"}]')
    assert json.loads(fixed) == [{"op": "add", "n": 1, "reason": "r"}]
    assert len(inserted) == 2
    # A value that is not a key is left alone, and a missing closing quote is not guessed.
    assert repair_missing_key_quotes('[{"a": true, "b": null, "c": 1}]')[1] == []
    assert repair_missing_key_quotes('[{"a": 1, b: 2}]')[1] == []
    assert repair_missing_key_quotes('[{"a": 1, "b: 2}]')[1] == []


@pytest.mark.parametrize(
    "text",
    [
        '[{"op": "add"',  # cut off
        '[{"op": "add", "reason": }]',  # a value is missing
        "[{'op': 'add'}]",  # single quotes are not guessed
        '[{"op": "add", "reason" "r"}]',  # a colon is missing
    ],
)
def test_a_text_with_any_other_fault_is_not_repaired_and_says_where(text: str) -> None:
    value, error = parse_json_text(text, list)
    assert value == text and error is not None
    assert error.position >= 1 and error.reason


def test_a_fault_after_a_repair_is_placed_in_the_text_that_the_model_sent() -> None:
    text = '[{"op": "add", "reason": "r", places": ["x"]}, {"op": "add" "reason": "r"}]'
    _, error = parse_json_text(text, list)
    assert error is not None
    assert text[error.position - 1 : error.position - 1 + len(error.near)] == error.near
    assert error.near.startswith('"reason"')


def test_json_of_another_type_and_a_plain_text_are_left_for_the_schema_check() -> None:
    assert parse_json_text('{"op": "add"}', list) == ('{"op": "add"}', None)
    assert parse_json_text("5", list) == ("5", None)


# ── the call path ───────────────────────────────────────────────────────────


@pytest.fixture
def layer(monkeypatch: pytest.MonkeyPatch) -> tuple[ToolExecutionLayer, list[dict[str, Any]]]:
    use_rules(monkeypatch, allow=["stub_change"])
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()

    async def executor(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"done": True}

    registry.register(stub_change_tool.model_copy(update={"owner_only": False}), executor)
    config = load_governance_config()
    return (
        ToolExecutionLayer(
            registry=registry,
            governance_config=config,
            mode_manager=ModeManager(governance_config=config),
        ),
        calls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BROKEN))
async def test_the_executor_gets_a_list_when_the_model_sent_broken_text(
    layer: tuple[ToolExecutionLayer, list[dict[str, Any]]], name: str
) -> None:
    execution, calls = layer
    result = await execution.execute_tool(
        "stub_change", {"ops": BROKEN[name]}, TraceContext.new_trace(), session_id="s"
    )
    assert isinstance(result, ToolResult) and result.success, result.error
    assert isinstance(calls[-1]["ops"], list) and calls[-1]["ops"]


@pytest.mark.asyncio
async def test_a_text_that_is_not_json_is_refused_with_the_reason_and_the_position(
    layer: tuple[ToolExecutionLayer, list[dict[str, Any]]],
) -> None:
    execution, calls = layer
    text = BROKEN["run9_one_op"].replace('"basis": "said", ', '"basis" "said", ')
    with structlog.testing.capture_logs() as logs:
        result = await execution.execute_tool(
            "stub_change", {"ops": text}, TraceContext.new_trace(), session_id="s"
        )
    assert not result.success and calls == []
    assert result.error_detail is not None
    message = result.error_detail.message
    assert "Expecting ':' delimiter" in message and "character " in message and "near `" in message
    assert "is not of type" not in message
    # The log and the durable error hold the reason and the position, and no word of the text.
    durable = result.error or ""
    assert "character " in durable and "near" not in durable
    for line in [json.dumps(log, default=str) for log in logs] + [durable]:
        assert "Wick" not in line and "Wilma" not in line and '"basis"' not in line


@pytest.mark.asyncio
async def test_one_bad_operation_does_not_refuse_the_call(
    layer: tuple[ToolExecutionLayer, list[dict[str, Any]]],
) -> None:
    execution, calls = layer
    assert [op.get("v") for op in LONE_V_ZERO if "v" in op] == [1, 0, 1]
    result = await execution.execute_tool(
        "stub_change", {"ops": LONE_V_ZERO}, TraceContext.new_trace(), session_id="s"
    )
    assert result.success, result.error
    assert calls[-1]["ops"] == LONE_V_ZERO


def test_the_model_still_reads_the_full_schema_of_an_operation() -> None:
    registry = ToolRegistry()

    async def executor(**kwargs: Any) -> dict[str, Any]:
        return {}

    registry.register(stub_change_tool, executor)
    schema = registry.get_tool_definitions_for_llm(
        mode=None, include_worker_only=True, revealed=None
    )[0]["function"]["parameters"]["properties"]["ops"]
    assert schema["items"]["properties"]["v"]["minimum"] == 1
    assert schema["items"]["additionalProperties"] is False
    assert "items_checked_by_tool" not in json.dumps(schema)
