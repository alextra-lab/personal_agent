"""FRE-1929: the primary prompt is the final text of the owner's prompt review (draft 6).

AC-1: the prompt of a turn with every tool equals ``tests/fixtures/primary_prompt_final.md``, a
copy of the reviewed text without the placeholder line of the owner stanza. The tool list, the
skill lines and the owner stanza come from their generators or from the real mechanism, not from
the fixture. Whitespace is the only difference that the comparison ignores.

AC-2: each line that names a tool or a skill is in the prompt only when the turn holds it
(FRE-1892). The skill catalog is skill content (the descriptions name other tools and skills),
so the check cuts it, as ``test_fre1892_prompt_names_usable_tools.py`` does.

AC-3: the ``perplexity_query`` description equals the reviewed text.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    catalog_tool_names,
    prepend_tool_prompts,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import (
    SKILLS_HEADER_PROMPT,
    get_tool_awareness_prompt,
)
from personal_agent.orchestrator.skills import assemble_skill_catalog
from personal_agent.tools.perplexity import perplexity_query_tool
from personal_agent.tools.registry import ToolRegistry

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
_FINAL = (_FIXTURES / "primary_prompt_final.md").read_text(encoding="utf-8")
_PERPLEXITY = (_FIXTURES / "perplexity_query_description.txt").read_text(encoding="utf-8")

# A line that no prompt text holds: it marks where the owner stanza lands.
_STANZA = "## Operator\nSTANZA-SENTINEL-FRE1929"
_PLAIN_STANZA = "STANZA-SENTINEL-FRE1929"

# Each name that the text names and that a turn can lack (FRE-1892).
_GATED_TOOLS = (
    "start_dev_job",
    "web_search",
    "fetch_url",
    "weather",
    "perplexity_query",
    "read_skill",
    "bash",
)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """The registry of the owner's deployment: every tool, so the turn holds all 27."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "dev_agent_supervisor_enabled", True)
    monkeypatch.setattr(settings, "tool_result_compression_enabled", False)
    monkeypatch.setattr(settings, "r2_endpoint_url", "https://r2.example.invalid")
    monkeypatch.setattr(settings, "r2_access_key_id", "key-id")
    monkeypatch.setattr(settings, "r2_secret_access_key", "key-secret")
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _render(
    names: Collection[str],
    *,
    catalog_tools: Collection[str] | None = None,
    stanza: str = _STANZA,
    environment: Environment = Environment.PRODUCTION,
    strategy: ToolCallingStrategy = ToolCallingStrategy.NATIVE,
) -> str:
    """Build the primary prompt as a turn does, for a turn that holds ``names``."""
    prompts_module._tool_awareness_cache = None
    with patch.object(settings, "environment", environment):
        base = assemble_base_system_prompt(stanza, names, catalog_tools)
    prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=strategy,
        prompt_injected_tool_text="TOOLS RENDERED HERE",
        tool_names=names,
    )
    return prompt


def _lines(text: str) -> list[str]:
    """The lines of ``text`` without surrounding whitespace and without blank lines."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _skill_lines(catalog: str) -> list[str]:
    return [line for line in _lines(catalog) if line.startswith("- ")]


def _all_names(registry: ToolRegistry) -> tuple[str, ...]:
    return prompt_tool_names(registry, Mode.NORMAL)


def _without_catalog(prompt: str) -> str:
    """The prompt without its skill lines. A skill description is skill content."""
    return "\n".join(
        line
        for line in prompt.splitlines()
        if not re.match(r"- [a-z]+(-[a-z]+)*: ", line) or "Available" in line
    )


def _expected(registry: ToolRegistry) -> list[str]:
    """The fixture, with the generated parts taken from their generators."""
    lines = _lines(_FINAL)
    tools_at = next(i for i, line in enumerate(lines) if line.startswith("Available tools ("))
    grounding_at = lines.index("## Grounding")
    generated_tools = _lines(get_tool_awareness_prompt(_all_names(registry)))
    skills_at = lines.index("## Skills")
    skill_lines = _skill_lines(assemble_skill_catalog())
    return [
        *lines[:tools_at],
        *generated_tools,
        *lines[grounding_at:skills_at],
        *lines[skills_at : skills_at + 2],
        *skill_lines,
    ]


# -- AC-1: the prompt is the final text --------------------------------------------------------


def test_the_prompt_of_a_turn_with_every_tool_is_the_final_text(registry: ToolRegistry) -> None:
    """AC-1. The owner stanza is cut, and its place is checked in the next test."""
    names = _all_names(registry)
    # The turn holds every tool that the final text names. The settings of the fixture
    # (dev jobs on, artifact storage set, tool-result compression off) are the ones that give
    # the 27 tools of the measured prompt; the list itself comes from the generator.
    assert {*_GATED_TOOLS, "get_library_docs", "artifact_write"} <= set(names)

    prompt = _render(names)
    without_stanza = [line for line in _lines(prompt) if line not in _lines(_STANZA)]
    assert without_stanza == _expected(registry)


def test_the_owner_stanza_sits_after_the_deployment_block_and_before_the_skills(
    registry: ToolRegistry,
) -> None:
    """The stanza mechanism is as before: after "Where you run", before "Skills"."""
    prompt = _render(_all_names(registry))
    assert prompt.index("redis:6379") < prompt.index(_PLAIN_STANZA) < prompt.index("## Skills")


def test_the_order_is_who_you_are_how_you_work_tools_then_the_rest(registry: ToolRegistry) -> None:
    """The tool section no longer comes first (``prepend_tool_prompts`` put it first)."""
    prompt = _render(_all_names(registry))
    order = [
        "## Who you are",
        "## How you work",
        "## Tools",
        "Available tools (",
        "## Grounding",
        "## Reasoning",
        "## Tool errors",
        "## Artifacts",
        "## Where you run",
        _PLAIN_STANZA,
        "## Skills",
    ]
    positions = [prompt.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert prompt.startswith("## Who you are")


def test_a_turn_without_tools_still_gets_who_you_are_and_how_you_work(
    registry: ToolRegistry,
) -> None:
    """The owner wants Seshat to know what it is on every turn. The tool section is the only gap."""
    base = assemble_base_system_prompt(_STANZA, ())
    assert base.text.startswith("## Who you are")
    assert "## How you work" in base.text
    assert "## Tools" not in base.text
    assert "## Grounding" in base.text


def test_the_old_hand_written_lines_are_gone(registry: ToolRegistry) -> None:
    """No version in the identity, and no hand-written "Key capabilities" line."""
    prompt = _render(_all_names(registry))
    assert not re.search(r"Seshat v\d", prompt)
    assert "Key capabilities" not in prompt
    assert "tool-using assistant" not in prompt
    assert "## Deployment Context" not in prompt


def test_a_prompt_injected_turn_keeps_its_call_format(registry: ToolRegistry) -> None:
    """The final text says "native function calls", which is false for this strategy."""
    prompt = _render(_all_names(registry), strategy=ToolCallingStrategy.PROMPT_INJECTED)
    assert "native function calls" not in prompt
    assert "[TOOL_REQUEST]" in prompt
    assert "TOOLS RENDERED HERE" in prompt
    assert prompt.index("TOOLS RENDERED HERE") < prompt.index("Available tools (")
    assert prompt.index("Available tools (") < prompt.index("## Grounding")


def test_the_skill_descriptions_are_the_reviewed_text(registry: ToolRegistry) -> None:
    """The ten edited SKILL.md files give the catalog lines of the final text."""
    final_skills = _skill_lines(_FINAL[_FINAL.index("## Skills") :])
    assert len(final_skills) == 12
    assert _skill_lines(assemble_skill_catalog(header=SKILLS_HEADER_PROMPT)) == final_skills


def test_the_configuration_sentence_is_the_one_of_fre1901() -> None:
    """The sentence that a test ties to the Dockerfile stays word for word."""
    assert (
        "Configuration (models, roles, governance rules, budget) is YAML files under "
        "`/app/config`, built into the image. Secrets and service endpoints are environment "
        "variables"
    ) in _render(("read",))


# -- AC-2: a line that names a tool or a skill needs that tool or skill ------------------------


@pytest.mark.parametrize("name", _GATED_TOOLS)
def test_a_turn_without_a_tool_does_not_name_it(registry: ToolRegistry, name: str) -> None:
    """AC-2. Seeded negative: the turn with every tool names it, so the check can fail."""
    names = _all_names(registry)
    assert name in _without_catalog(_render(names)), f"{name} is not named by the full prompt"

    held = [n for n in names if n != name]
    prompt = _without_catalog(_render(held))
    assert re.search(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", prompt) is None


def test_a_turn_without_start_dev_job_has_no_line_on_changes_to_its_own_code(
    registry: ToolRegistry,
) -> None:
    """The line also names write, edit and bash, so it goes whole."""
    names = _all_names(registry)
    assert "cannot change /app" in _render(names)
    prompt = _render([n for n in names if n != "start_dev_job"])
    assert "cannot change /app" not in prompt
    assert "approves every change to your own code" not in prompt


@pytest.mark.parametrize(
    ("held", "sentence"),
    [
        (("write", "edit", "bash"), " write, edit and bash cannot change /app."),
        (("write", "bash"), " write and bash cannot change /app."),
        (("bash",), " bash cannot change /app."),
        ((), ""),
    ],
)
def test_the_line_on_the_own_code_names_only_the_file_tools_that_the_turn_holds(
    registry: ToolRegistry, held: tuple[str, ...], sentence: str
) -> None:
    """The second sentence of the line names write, edit and bash: it names the held ones."""
    names = [n for n in _all_names(registry) if n not in {"write", "edit", "bash"}]
    prompt = _render([*names, *held])
    start = "such a change goes only through start_dev_job: there the user approves each job"
    line = next(line for line in prompt.splitlines() if start in line)
    assert line.endswith(f"each budget step.{sentence}")


def test_a_turn_without_fetch_url_has_no_bash_clause(registry: ToolRegistry) -> None:
    """The bash clause belongs to fetch_url: without it the clause is gone, with bash held."""
    names = _all_names(registry)
    assert "bash or curl" in _render(names)
    prompt = _render([n for n in names if n != "fetch_url"])
    assert "bash" in set(names)
    assert "bash or curl" not in prompt
    assert "Results of web_search are citable." in prompt


def test_a_turn_without_web_search_has_no_search_line(registry: ToolRegistry) -> None:
    """The search line and the web_search subject of the citable line go together."""
    prompt = _render([n for n in _all_names(registry) if n != "web_search"])
    assert "needs web_search before the answer" not in prompt
    assert "Pages read with fetch_url are citable." in prompt


def test_a_turn_without_the_turn_explanation_skill_does_not_name_it(
    registry: ToolRegistry,
) -> None:
    """A probe turn can hold read_skill and still not list the skill: the catalog decides."""
    names = _all_names(registry)
    full = _render(names)
    assert "the turn-explanation skill reads it" in full

    # turn-explanation provides search_logs, so a catalog without that tool does not list it.
    reachable = (set(names) | {"search_logs"}) - {"search_logs"}
    prompt = _render(names, catalog_tools=reachable)
    assert "read_skill" in prompt
    assert "turn-explanation" not in prompt
    assert "Every turn leaves a trace" in prompt
    assert "The cause of a failure is in its trace." in prompt


def test_the_catalog_helper_for_a_probe_matches_the_tools_that_it_can_reach(
    registry: ToolRegistry,
) -> None:
    """The reachable set that the test above uses is a real probe set, not an invented one."""
    reachable = catalog_tool_names(registry, Mode.NORMAL, ["read_skill", "bash"])
    assert reachable is not None
    assert "search_logs" not in reachable


# -- AC-3: the perplexity_query description ----------------------------------------------------


def test_the_perplexity_query_description_is_the_reviewed_text() -> None:
    """AC-3."""
    assert perplexity_query_tool.description == _PERPLEXITY.strip()
    assert "background" in perplexity_query_tool.description


def test_the_prompt_does_not_say_that_the_workers_share_the_model(registry: ToolRegistry) -> None:
    """FRE-2032: since FRE-2028 the role ``sub_agent`` can name another model than ``primary``."""
    text = _render(_all_names(registry))
    assert "same model as you" not in text
    assert (
        "Your workers can run on another model than you: the role `sub_agent` in "
        "`config/model_roles.yaml` names it." in text
    )
