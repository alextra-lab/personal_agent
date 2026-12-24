"""FRE-1978: a whole-number tool field is ``integer`` in the schema the model reads.

With ``number`` a model wrote ``82.0`` (28 of 40 calls in the 2026-12-23 measurement). With
``integer`` it wrote none. The tool still takes ``82.0`` as 82, and refuses ``82.5`` with a text
that says what to send.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from personal_agent.brainstem.mode_manager import ModeManager
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.personal_history import recall_personal_history_tool
from personal_agent.tools.primitives.read import read_tool
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.schema_validator import coerce_whole_numbers, validate_tool_arguments
from personal_agent.tools.types import ToolDefinition, ToolParameter, ToolResult
from personal_agent.tools.weather import weather_tool
from tests._helpers.permissions import use_rules

# The fixture that builds the registry of the largest owner turn (every gated tool on).
from tests.personal_agent.orchestrator.test_fre1944_base_prompt_size import (  # noqa: F401
    owner_registry,
)

#: The only fields that stay ``number``, each with the reason. A field that is not here and is a
#: ``number`` fails the test: name its use first, and make it ``integer`` when it holds a count,
#: a line, a page, a day, a second or a priority.
FRACTION_FIELDS: dict[tuple[str, str], str] = {
    ("weather", "latitude"): "A coordinate in degrees. A place has a fraction of a degree.",
    ("weather", "longitude"): "A coordinate in degrees. A place has a fraction of a degree.",
}


def _walk(schema: Any, path: str) -> Iterator[tuple[str, Any]]:
    """Yield the path and the ``type`` of every schema node, nested ones too."""
    if isinstance(schema, dict):
        if "type" in schema:
            yield path, schema["type"]
        for key, value in schema.items():
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            yield from _walk(value, f"{path}[{index}]")


def _model_schema_fields(registry: ToolRegistry) -> dict[tuple[str, str], Any]:
    """Return each parameter of each tool as the model reads it: ``(tool, field) -> schema``."""
    fields: dict[tuple[str, str], Any] = {}
    for definition in registry.get_tool_definitions_for_llm(
        mode=None, include_worker_only=True, revealed=None
    ):
        function = definition["function"]
        for name, schema in function["parameters"]["properties"].items():
            fields[(function["name"], name)] = schema
    return fields


def test_no_whole_number_field_is_a_number_in_the_schema_of_any_tool(
    owner_registry: ToolRegistry,  # noqa: F811
) -> None:
    """Criterion 1: a ``number`` field is on the list of fractions, or the test fails."""
    fields = _model_schema_fields(owner_registry)
    assert len(fields) > 40, "the registry looks empty"
    numbers = {
        key for key, schema in fields.items() for _, kind in _walk(schema, "") if kind == "number"
    }
    assert numbers == set(FRACTION_FIELDS), (
        "A field is a number in the schema. Make it an integer when it holds a whole number, or "
        f"add it to FRACTION_FIELDS with the reason. Found: {sorted(numbers)}"
    )


def test_the_whole_number_fields_that_the_ticket_names_are_integers(
    owner_registry: ToolRegistry,  # noqa: F811
) -> None:
    """Spot check: the integer type reached the schema of a field of each kind."""
    fields = _model_schema_fields(owner_registry)
    for key in [
        ("read", "offset"),
        ("read", "tail_lines"),
        ("search_memory", "limit"),
        ("recall_personal_history", "days_ago"),
        ("weather", "days"),
        ("bash", "timeout_seconds"),
        ("create_linear_issue", "priority"),
    ]:
        assert fields[key]["type"] == "integer", key


def test_a_fraction_field_keeps_its_fractions() -> None:
    """A coordinate stays a number: ``52.52`` is valid and is not changed."""
    args = {"latitude": 52.52, "longitude": 13.405}
    assert validate_tool_arguments(weather_tool, args) == []
    assert coerce_whole_numbers(weather_tool, args) == args


def _tool(*parameters: ToolParameter) -> ToolDefinition:
    return ToolDefinition(
        name="fre_1978_probe",
        description="probe",
        category="read_only",
        parameters=list(parameters),
        risk_level="low",
        allowed_modes=["NORMAL"],
    )


_COUNT = ToolParameter(name="count", type="integer", description="c", required=True)


def test_a_float_with_no_fraction_becomes_an_int() -> None:
    """``82.0`` is accepted, and the tool gets 82 as an ``int``."""
    out = coerce_whole_numbers(_tool(_COUNT), {"count": 82.0})
    assert out == {"count": 82}
    assert type(out["count"]) is int
    assert validate_tool_arguments(_tool(_COUNT), out) == []


def test_82_and_82_0_both_validate_and_82_5_is_refused_with_what_to_send() -> None:
    """Criterion 2, at the validator."""
    tool = _tool(_COUNT)
    assert validate_tool_arguments(tool, coerce_whole_numbers(tool, {"count": 82})) == []
    assert validate_tool_arguments(tool, coerce_whole_numbers(tool, {"count": 82.0})) == []
    errors = validate_tool_arguments(tool, coerce_whole_numbers(tool, {"count": 82.5}))
    assert len(errors) == 1
    assert "count" in errors[0]
    assert "82.5" in errors[0]
    assert "whole number" in errors[0]
    assert "integer" in errors[0]


@pytest.mark.parametrize("value", [float("inf"), float("nan"), True, "82"])
def test_a_value_that_is_not_a_whole_number_is_still_refused(value: object) -> None:
    """``inf``, ``nan``, a bool and a string do not pass, and the refusal does not raise."""
    tool = _tool(_COUNT)
    errors = validate_tool_arguments(tool, coerce_whole_numbers(tool, {"count": value}))
    assert errors


def test_a_bool_is_not_turned_into_a_number() -> None:
    """``True`` stays ``True`` (and is refused); the coercion reads floats only."""
    assert coerce_whole_numbers(_tool(_COUNT), {"count": True}) == {"count": True}


def test_a_missing_optional_field_and_an_unknown_field_pass_through() -> None:
    """The coercion adds nothing and leaves other fields as they are."""
    tool = _tool(_COUNT, ToolParameter(name="q", type="string", description="q", required=False))
    assert coerce_whole_numbers(tool, {"q": "x"}) == {"q": "x"}
    assert coerce_whole_numbers(tool, {"count": 3, "extra": 1.0}) == {"count": 3, "extra": 1.0}


# -- The call path: the execution layer, with the real definitions of three native tools --------


@pytest.fixture
def probe_layer(monkeypatch: pytest.MonkeyPatch) -> tuple[ToolExecutionLayer, list[dict[str, Any]]]:
    """An execution layer with three real tool definitions and executors that record the call."""
    use_rules(monkeypatch, allow=["read", "weather", "recall_personal_history"])
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()

    def make(name: str) -> Any:
        def executor(**kwargs: Any) -> dict[str, Any]:
            calls.append({"tool": name, **kwargs})
            return {"done": True}

        return executor

    for definition in (read_tool, weather_tool, recall_personal_history_tool):
        registry.register(
            definition.model_copy(update={"owner_only": False}), make(definition.name)
        )
    config = load_governance_config()
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=config,
        mode_manager=ModeManager(governance_config=config),
    )
    return layer, calls


# One tool for each way an argument reaches the executor: an optional field of a primitive
# (``read``), an optional field next to fraction fields (``weather``), a required field
# (``recall_personal_history``).
_PATHS = [
    ("read", {"path": "/app/src/x.py"}, "offset"),
    ("weather", {"latitude": 52.52, "longitude": 13.405}, "days"),
    ("recall_personal_history", {}, "days_ago"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "base", "field"), _PATHS)
@pytest.mark.parametrize("sent", [5, 5.0])
async def test_an_executor_gets_an_int_for_5_and_5_0(
    probe_layer: tuple[ToolExecutionLayer, list[dict[str, Any]]],
    tool: str,
    base: dict[str, Any],
    field: str,
    sent: float,
) -> None:
    """Criterion 2: ``5`` and ``5.0`` both reach the executor as the ``int`` 5."""
    layer, calls = probe_layer
    result = await layer.execute_tool(
        tool, {**base, field: sent}, TraceContext.new_trace(), session_id="s"
    )
    assert isinstance(result, ToolResult)
    assert result.success, result.error
    assert calls[-1][field] == 5
    assert type(calls[-1][field]) is int
    if "latitude" in base:
        assert calls[-1]["latitude"] == 52.52


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "base", "field"), _PATHS)
async def test_an_executor_is_not_called_for_5_5(
    probe_layer: tuple[ToolExecutionLayer, list[dict[str, Any]]],
    tool: str,
    base: dict[str, Any],
    field: str,
) -> None:
    """Criterion 2: ``5.5`` is refused, the refusal names the field and what to send."""
    layer, calls = probe_layer
    result = await layer.execute_tool(
        tool, {**base, field: 5.5}, TraceContext.new_trace(), session_id="s"
    )
    assert not result.success
    assert calls == []
    assert result.error is not None
    assert field in result.error
    assert "5.5" in result.error
    assert "whole number" in result.error
