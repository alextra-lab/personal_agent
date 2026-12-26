"""FRE-2004: the switch, the skill that reveals the two tools, and the size of the first prompt.

With ``AGENT_OUTLINE_ENABLED`` off (the default) there is no tool, no skill line, no name in the list of
``read_skill`` and no route: the first prompt is as it was. With it on, the two tools stay out of the first
call (they are skill-provided) and the only growth is the catalog line of the skill and its name in the
``read_skill`` list. The test measures that price.
"""

from __future__ import annotations

import json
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
    tools_revealed_by,
    validate_skill,
)
from personal_agent.tools.registry import ToolRegistry
from tests.personal_agent.orchestrator.test_fre1944_base_prompt_size import (  # noqa: F401
    LIMIT_CHARS,
    measure_first_prompt,
    owner_registry,
)

_SKILL = "living-outline"
_TOOLS = ("outline_read", "outline_change")
_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Set the switch for one test."""

    def _set(value: bool) -> None:
        monkeypatch.setattr(settings, "outline_enabled", value)

    return _set


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    tools_module.register_mvp_tools(registry)
    return registry


def _tool_names(registry: ToolRegistry) -> set[str]:
    return {t.name for t in registry.list_tools(include_worker_only=True, revealed=None)}


def test_the_switch_is_off_by_default() -> None:
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["outline_enabled"].default is False


def test_with_the_switch_off_there_is_no_tool_no_skill_and_no_name(switch) -> None:  # type: ignore[no-untyped-def]
    switch(False)
    assert not set(_TOOLS) & _tool_names(_registry())
    assert _SKILL not in skill_names()
    assert _SKILL not in get_all_skills()
    assert _SKILL not in assemble_skill_catalog(None)
    assert providers_of("outline_read") == ()
    assert tools_revealed_by(_SKILL) == frozenset()


def test_with_the_switch_on_the_skill_reveals_exactly_the_two_tools(switch) -> None:  # type: ignore[no-untyped-def]
    switch(True)
    registry = _registry()
    assert set(_TOOLS) <= _tool_names(registry)
    assert _SKILL in skill_names()
    assert providers_of("outline_read") == providers_of("outline_change") == (_SKILL,)
    assert tools_revealed_by(_SKILL) == frozenset(_TOOLS)
    registered = {
        t.name: t.skill_provided
        for t in registry.list_tools(include_worker_only=True, revealed=None)
    }
    assert provider_violations(get_all_skills(), registered) == ()
    known = {*skill_names(), *registered, *load_governance_config().tools}
    assert name_violations({*skill_names(), *registered, *load_governance_config().tools}) == ()
    descriptions = {name: doc.description for name, doc in get_all_skills().items()}
    descriptions.update(
        {t.name: t.description for t in registry.list_tools(revealed=None) if t.name in _TOOLS}
    )
    assert (
        not_for_violations({k: v for k, v in descriptions.items() if k in {_SKILL, *_TOOLS}}, known)
        == ()
    )


def test_the_skill_folder_follows_the_skill_rules() -> None:
    assert validate_skill(_ROOT / "skills" / _SKILL, "agent") == ()


def test_a_helper_never_sees_the_skill_because_it_cannot_hold_the_tools(switch) -> None:  # type: ignore[no-untyped-def]
    from personal_agent.orchestrator.skills import skills_for_tools
    from personal_agent.orchestrator.worker_types import WORKER_TYPES

    switch(True)
    for spec in WORKER_TYPES.values():
        assert _SKILL not in skills_for_tools(spec.tools)
        assert not set(_TOOLS) & set(spec.tools)


def _off_registry(monkeypatch: pytest.MonkeyPatch, *, pictures: bool = True) -> ToolRegistry:
    """The registry of the same owner turn with the switch off (the fixture sets it on).

    ``pictures`` keeps the FRE-2006 switch on, as the fixture has it, so that the price of the outline
    stays its own. The test that says "no trace of FRE-2004" turns it off too (62,399 + 40 is the start
    before both).
    """
    import personal_agent.orchestrator.prompts as prompts_module
    import personal_agent.tools.read_skill as read_skill_module

    monkeypatch.setattr(settings, "outline_enabled", False)
    monkeypatch.setattr(settings, "pictures_enabled", pictures)
    monkeypatch.setattr(
        read_skill_module, "read_skill_tool", read_skill_module.build_read_skill_tool()
    )
    registry = _registry()
    monkeypatch.setattr(tools_module, "_default_registry", registry)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    return registry


@pytest.mark.asyncio
async def test_with_the_switch_off_the_first_prompt_holds_no_trace_of_the_outline(
    owner_registry: ToolRegistry,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off = await measure_first_prompt(_off_registry(monkeypatch, pictures=False))
    names = {p.name for p in off.parts}
    assert _SKILL not in names
    assert not set(_TOOLS) & names
    # 62,399 before FRE-2004, plus the 40 of the web_search rule (FRE-2005).
    assert off.total == 62_399 + 40, "the start with the switch off holds nothing of FRE-2004"


@pytest.mark.asyncio
async def test_with_the_switch_on_the_two_tools_stay_out_of_the_first_call_and_the_price_is_one_catalog_line(
    owner_registry: ToolRegistry,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fixture holds the switch on: the price is the catalog line and the name in the `read_skill` list."""
    on = await measure_first_prompt(owner_registry)
    on_tools = {p.name for p in on.parts if p.kind == "tool"}
    assert not set(_TOOLS) & on_tools, "a skill-provided tool is not in the first call"
    line = next(p for p in on.parts if p.kind == "skill line" and p.name == _SKILL)
    off = await measure_first_prompt(_off_registry(monkeypatch))
    price = on.total - off.total
    assert price >= line.chars
    assert price <= line.chars + 40, f"the price is {price} characters, the line is {line.chars}"
    assert price == 218, "the price that the PR and LIMIT_CHARS name"
    assert on.total <= LIMIT_CHARS
