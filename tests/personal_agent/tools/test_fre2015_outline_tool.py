"""FRE-2015: the ``outline`` tool as the model and the capture see it (no database)."""

# ruff: noqa: D103

from __future__ import annotations

import json
from typing import Any

import pytest

from personal_agent import conversation_outline as ol
from personal_agent.orchestrator.executor import _capture_view
from personal_agent.tools import ToolRegistry, register_mvp_tools
from personal_agent.tools.outline import OPERATIONS, outline_tool
from personal_agent.tools.schema_validator import read_json_text, validate_tool_arguments

SECRET = "Wilma's private plan"


def test_the_tool_is_skill_provided_and_names_each_operation() -> None:
    assert outline_tool.skill_provided
    for op in OPERATIONS:
        assert f"op={op}" in outline_tool.description
    assert {p.name for p in outline_tool.parameters if p.private} == {"text", "items", "start"}


def test_the_registry_holds_the_tool_and_hides_it_until_a_skill_reveals_it() -> None:
    registry = ToolRegistry()
    register_mvp_tools(registry)
    shown = {
        d["function"]["name"]
        for d in registry.get_tool_definitions_for_llm(mode=None, revealed=set())
    }
    revealed = {
        d["function"]["name"]
        for d in registry.get_tool_definitions_for_llm(mode=None, revealed={"outline"})
    }
    assert "outline" not in shown and "outline" in revealed
    assert "outline_read" not in revealed and "outline_change" not in revealed


@pytest.mark.parametrize(
    "arguments",
    [
        {"op": "build", "items": ["A", "- A1"]},
        {"op": "add", "items": ["B"], "under": "1", "at": 2},
        {"op": "add", "items": ["B"], "under": 1},
        {"op": "mark", "n": "1.1, 2"},
        {"op": "mark", "n": 2, "done": False},
        {"op": "mark", "n": 1.2},
        {"op": "mark", "n": "1", "start": "how were the pyramids"},
        {"op": "remove", "n": "all"},
        {"op": "change", "n": "2", "text": "New"},
        {"op": "move", "n": "3", "under": "1"},
        {"op": "show"},
    ],
)
def test_the_schema_accepts_the_forms_that_a_model_sends(arguments: dict[str, Any]) -> None:
    assert validate_tool_arguments(outline_tool, arguments) == []


@pytest.mark.parametrize(
    "arguments",
    [{}, {"op": "burn"}, {"op": "add", "items": []}, {"op": "move", "n": "1", "at": 0}],
)
def test_the_schema_refuses_a_call_that_cannot_work(arguments: dict[str, Any]) -> None:
    assert validate_tool_arguments(outline_tool, arguments) != []


def test_a_list_that_arrives_as_json_text_is_read() -> None:
    arguments, problems = read_json_text(outline_tool, {"op": "build", "items": '["A", "B"]'})
    assert problems == [] and arguments["items"] == ["A", "B"]


def test_the_capture_holds_no_word_of_the_person() -> None:
    arguments, output, error = _capture_view(
        "outline",
        {"op": "build", "items": [SECRET, "- sub"], "text": SECRET, "start": SECRET},
        {"op": "build", "lines": ["Outline made."], "list": f"1. {SECRET}"},
        f"refused: {SECRET}",
    )
    blob = json.dumps([arguments, output, error], default=str)
    assert "Wilma" not in blob and "private plan" not in blob
    assert arguments["op"] == "build"


def test_the_model_reads_one_rendering_of_the_list() -> None:
    outline = ol.build(None, ["A", "- A1"]).outline
    assert outline is not None
    assert ol.render(outline) == "1. A\n   - 1.1 A1"
