"""FRE-2036: the size paragraph of ``web_search`` names Glimmer's reading speed for Glimmer only.

The tool text is part of the prompt start. The turn and the warm-up (and so the early read) build it
with one function, from the primary of the session. The tests give the primary as an explicit input:
the property under test belongs to the deployment (its dialect), not to a role binding.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.prefix_warmup import _build_start
from personal_agent.orchestrator.prompt_prefix import primary_tool_definitions
from personal_agent.tools import get_default_registry
from personal_agent.tools.web import SIZE_TEXT, SIZE_TEXT_GLIMMER

GLIMMER = "muse-glimmer-1.5"  # dialect splash_glimmer
OTHER_LOCAL = "qwen4-35b-a3b"  # another local model
PAID = "gpt-5.4-mini"  # a paid cloud model

_TESTED = json.loads(
    (Path(__file__).parent / "fixtures" / "fre2036_glimmer_web_search.json").read_text()
)


def _web_search(tools: list[dict[str, Any]]) -> dict[str, Any]:
    return next(t["function"] for t in tools if t["function"]["name"] == "web_search")


def _tools_for(selection: str | None) -> list[dict[str, Any]]:
    token = set_current_selection({"primary": selection}) if selection else None
    try:
        return primary_tool_definitions(get_default_registry(), Mode.NORMAL, ())
    finally:
        if token is not None:
            reset_current_selection(token)


def test_glimmer_gets_the_definition_that_was_tested() -> None:
    """The text, the example, the order and the schema of the 2026-12-31 test, word for word."""
    function = _web_search(_tools_for(GLIMMER))

    assert function["description"] == _TESTED["description"]
    assert function["parameters"]["properties"] == _TESTED["parameters"]["properties"]
    assert list(function["parameters"]["properties"]) == list(_TESTED["parameters"]["properties"])
    assert function["parameters"]["required"] == _TESTED["parameters"]["required"]


@pytest.mark.parametrize("selection", [OTHER_LOCAL, PAID])
def test_another_primary_gets_no_reading_speed(selection: str) -> None:
    """A primary that is not Glimmer reads no number of Glimmer's reading speed."""
    description = _web_search(_tools_for(selection))["description"]

    assert SIZE_TEXT in description and SIZE_TEXT_GLIMMER not in description
    assert "375" not in description and "10,000" not in description and "seconds" not in description


def test_the_role_binding_decides_when_no_selection_is_set() -> None:
    """With no selection, the primary of the role binding decides the text."""
    from personal_agent.config.model_loader import resolve_role_target

    key, definition = resolve_role_target("primary")
    assert definition is not None
    expected = _tools_for(key)
    assert _tools_for(None) == expected


def test_the_two_texts_differ_only_in_the_size_paragraph() -> None:
    """The two variants share every byte outside the size paragraph."""
    glimmer = _web_search(_tools_for(GLIMMER))["description"]
    other = _web_search(_tools_for(OTHER_LOCAL))["description"]

    assert glimmer.replace(SIZE_TEXT_GLIMMER, SIZE_TEXT) == other


@pytest.mark.parametrize("selection", [GLIMMER, OTHER_LOCAL])
@pytest.mark.asyncio
async def test_the_warmup_builds_the_tools_of_the_turn(selection: str) -> None:
    """The warm-up of a session that selected a primary sends the bytes that a turn sends."""
    with patch("personal_agent.orchestrator.executor._populate_operator_identity", AsyncMock()):
        tools, _system, _stanza = await _build_start(
            session_id=str(uuid4()),
            user_id=uuid4(),
            email=None,
            display_name=None,
            trace_id="warmup",
            selection=selection,
        )

    assert json.dumps(tools) == json.dumps(_tools_for(selection))
    assert tools != _tools_for(OTHER_LOCAL if selection == GLIMMER else GLIMMER)
