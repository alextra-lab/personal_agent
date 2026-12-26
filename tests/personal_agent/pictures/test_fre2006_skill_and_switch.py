"""FRE-2006: the switch, the skill that reveals the tool, and the rules around the tool.

With ``AGENT_PICTURES_ENABLED`` off (the default) there is no tool, no skill line and no name in the list
of ``read_skill``: the first prompt is as it was. With it on, the tool stays out of the first call (it is
skill-provided). The price of the skill line is measured in ``test_fre1944_base_prompt_size``.
"""

# ruff: noqa: D103, D101, D102, D107

from __future__ import annotations

from pathlib import Path

import pytest

import personal_agent.tools as tools_module
from personal_agent.config import load_governance_config, settings
from personal_agent.orchestrator.skills import (
    assemble_skill_catalog,
    get_all_skills,
    name_violations,
    not_for_violations,
    provider_violations,
    providers_of,
    skill_names,
    skills_for_tools,
    tools_revealed_by,
    validate_skill,
)
from personal_agent.orchestrator.worker_types import OUTBOUND_TOOLS, WORKER_TYPES
from personal_agent.tools.registry import ToolRegistry

_SKILL = "show-pictures"
_TOOL = "show_pictures"
_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    def _set(value: bool) -> None:
        monkeypatch.setattr(settings, "pictures_enabled", value)

    return _set


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    tools_module.register_mvp_tools(registry)
    return registry


def _names(registry: ToolRegistry) -> set[str]:
    return {t.name for t in registry.list_tools(include_worker_only=True, revealed=None)}


def test_the_switch_is_off_by_default() -> None:
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["pictures_enabled"].default is False


def test_with_the_switch_off_there_is_no_tool_no_skill_and_no_name(switch) -> None:  # type: ignore[no-untyped-def]
    switch(False)
    assert _TOOL not in _names(_registry())
    assert _SKILL not in skill_names() and _SKILL not in get_all_skills()
    assert _SKILL not in assemble_skill_catalog(None)
    assert providers_of(_TOOL) == ()
    assert tools_revealed_by(_SKILL) == frozenset()


def test_with_the_switch_on_the_skill_reveals_exactly_the_tool(switch) -> None:  # type: ignore[no-untyped-def]
    switch(True)
    registry = _registry()
    assert _TOOL in _names(registry)
    assert _SKILL in skill_names()
    assert providers_of(_TOOL) == (_SKILL,)
    assert tools_revealed_by(_SKILL) == frozenset({_TOOL})
    registered = {
        t.name: t.skill_provided
        for t in registry.list_tools(include_worker_only=True, revealed=None)
    }
    assert registered[_TOOL] is True
    assert provider_violations(get_all_skills(), registered) == ()
    known = {*skill_names(), *registered, *load_governance_config().tools}
    assert name_violations(known) == ()
    descriptions = {
        name: doc.description for name, doc in get_all_skills().items() if name == _SKILL
    }
    descriptions[_TOOL] = next(
        t.description for t in registry.list_tools(revealed=None) if t.name == _TOOL
    )
    assert not_for_violations(descriptions, known) == ()


def test_the_skill_folder_follows_the_skill_rules() -> None:
    assert validate_skill(_ROOT / "skills" / _SKILL, "agent") == ()


def test_a_helper_never_sees_the_skill_and_the_tool_counts_as_outbound(switch) -> None:  # type: ignore[no-untyped-def]
    switch(True)
    assert _TOOL in OUTBOUND_TOOLS
    for spec in WORKER_TYPES.values():
        assert _SKILL not in skills_for_tools(spec.tools)
        assert _TOOL not in spec.tools


def test_the_governance_file_names_the_tool_everywhere_it_must() -> None:
    governance = load_governance_config()
    assert _TOOL in governance.tools
    assert governance.sub_agent_tools[_TOOL].granted is False
    assert _TOOL not in governance.probe_tools, "a probe turn must not bill picture searches"
    permissions = (_ROOT / "config" / "governance" / "permissions.yaml").read_text()
    assert f'rule: "{_TOOL}"' in permissions
