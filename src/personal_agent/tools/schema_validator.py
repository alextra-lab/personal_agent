"""Validate tool arguments against ToolDefinition parameter schemas.

Uses the ``jsonschema`` library (already a transitive dependency of ``mcp``)
for spec-complete JSON Schema validation.  Error messages are compressed to
concise retry-safe hints per ADR-0032 error depoisoning; full details are
available in structured logs.

Usage::

    from personal_agent.tools.schema_validator import validate_tool_arguments

    errors = validate_tool_arguments(tool_def, {"messages": [...]})
    if errors:
        # reject with retry hint
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import jsonschema  # type: ignore[import-untyped]

from personal_agent.tools.json_text import JsonTextError, parse_json_text
from personal_agent.tools.types import ToolDefinition


def _build_json_schema(tool_def: ToolDefinition) -> dict[str, Any]:
    """Build a JSON Schema object from a ToolDefinition.

    Mirrors the schema construction in ``ToolRegistry.get_tool_definitions_for_llm``
    so validation applies the same rules the LLM sees.

    Args:
        tool_def: Registered tool definition.

    Returns:
        A JSON Schema ``object`` dict suitable for ``jsonschema.validate``.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []

    for param in tool_def.parameters:
        if param.json_schema and param.items_checked_by_tool:
            # FRE-2004: only the outer shape. The tool refuses a bad item alone (a lone `v: 0`
            # must not refuse the other operations of the call).
            properties[param.name] = {k: v for k, v in param.json_schema.items() if k != "items"}
        elif param.json_schema:
            properties[param.name] = param.json_schema
        else:
            properties[param.name] = {
                "type": param.type,
            }
        if param.required:
            required.append(param.name)

    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required

    return schema


def coerce_whole_numbers(tool_def: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    """Turn a float without a fraction into an ``int`` for each ``integer`` parameter (FRE-1978).

    A model can write ``82.0`` for a whole-number field, and so can an old call. The tool gets 82.
    A float with a fraction (``82.5``), a bool and a string stay as they are, and
    :func:`validate_tool_arguments` refuses them.

    Args:
        tool_def: The tool's registered definition.
        arguments: The argument dict from the LLM.

    Returns:
        The arguments, with each whole-number float of an ``integer`` parameter as an ``int``.
    """
    whole = {p.name for p in tool_def.parameters if p.type == "integer" and not p.json_schema}
    return {
        name: int(value)
        if name in whole and isinstance(value, float) and value.is_integer()
        else value
        for name, value in arguments.items()
    }


@dataclass(frozen=True)
class JsonTextProblem:
    """A parameter that arrived as text, and the text is not JSON (FRE-2004).

    Attributes:
        parameter: The parameter name.
        error: Why, and where, in the coordinates of the text that the model sent.
    """

    parameter: str
    error: JsonTextError

    def for_model(self) -> str:
        """Return the sentence for the model: the reason, the position and a short excerpt."""
        where = f"character {self.error.position}"
        if self.error.near:
            where += f", near `{self.error.near}`"
        else:
            where += ", the end of the text"
        return (
            f"{self.parameter} was sent as text, and the text is not valid JSON: "
            f"{self.error.reason} at {where}. Send {self.parameter} as a JSON value, not as text, "
            "and give every key both of its quotes."
        )

    def for_record(self) -> str:
        """Return the sentence for the log and the capture: no excerpt, so no word of the value."""
        return (
            f"{self.parameter} was sent as text, and the text is not valid JSON: "
            f"{self.error.reason} at character {self.error.position}."
        )


def _top_type(param: Any) -> str:
    """Return the top-level JSON type of a parameter, as the schema says it."""
    schema = param.json_schema
    kind = schema.get("type") if isinstance(schema, dict) else None
    return str(kind) if isinstance(kind, str) else str(param.type)


def read_json_text(
    tool_def: ToolDefinition, arguments: dict[str, Any]
) -> tuple[dict[str, Any], list[JsonTextProblem]]:
    """Parse each array or object parameter that arrived as a string of JSON (FRE-2004).

    A missing opening quote of a key is repaired (see :mod:`personal_agent.tools.json_text`). A
    string that is not JSON stays as it is and is reported, with the reason and the position. A
    string that holds JSON of another type stays, and the schema check refuses it as before.

    Args:
        tool_def: The tool's registered definition.
        arguments: The argument dict from the LLM.

    Returns:
        ``(arguments, problems)``: the arguments with each readable text replaced by its value, and
        one problem for each text that is not JSON.
    """
    result = dict(arguments)
    problems: list[JsonTextProblem] = []
    for param in tool_def.parameters:
        value = result.get(param.name)
        kind = _top_type(param)
        if not isinstance(value, str) or kind not in ("array", "object"):
            continue
        parsed, error = parse_json_text(value, list if kind == "array" else dict)
        if error is not None:
            problems.append(JsonTextProblem(param.name, error))
        else:
            result[param.name] = parsed
    return result, problems


def _refusal(err: jsonschema.ValidationError, path: str) -> str:
    """Return the text of one schema error. A fraction in a whole-number field says what to send."""
    if err.validator == "type" and err.validator_value == "integer":
        value = err.instance
        if isinstance(value, float) and not isinstance(value, bool):
            example = f", for example {round(value)}" if math.isfinite(value) else ""
            return (
                f"{path}: {value} is not a whole number. "
                f"Send an integer with no decimal part{example}."
            )
    return f"{path}: {err.message}"


def validate_tool_arguments(
    tool_def: ToolDefinition,
    arguments: dict[str, Any],
) -> list[str]:
    """Validate *arguments* against *tool_def* parameter schemas.

    Args:
        tool_def: The tool's registered definition.
        arguments: Parsed argument dict from the LLM.

    Returns:
        List of concise human-readable error strings.  Empty list means valid.
    """
    schema = _build_json_schema(tool_def)

    validator = jsonschema.Draft7Validator(schema)
    raw_errors = sorted(validator.iter_errors(arguments), key=lambda e: list(e.path))

    errors: list[str] = []
    for err in raw_errors:
        path = ".".join(str(p) for p in err.absolute_path) if err.absolute_path else "(root)"
        errors.append(_refusal(err, path))

    return errors
