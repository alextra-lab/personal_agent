"""FRE-932: the system prompt says when an artifact is warranted.

Before this change nothing in the prompt told the model when to build an artifact. The two tool
descriptions say which tool to use and assume that the decision to build is taken. A prior
artifact in the history was then the only signal, and it acted as a standing instruction.

What these tests check is the part that is deterministic: the guidance is in the static prompt
start of a turn that holds an artifact tool, it is not there for a turn that holds none (FRE-1892),
and its words keep the two sides of the decision (build on a request, answer in the chat
otherwise). They do not check what the model does with it. Criteria 2, 3 and 4 of the ticket are
about the model, and master checks them with live turns after the deploy.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prepend_tool_prompts,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import (
    ARTIFACT_GUIDANCE_PROMPT,
    GROUNDING_CONTRACT_PROMPT,
    REASONING_DISCIPLINE_PROMPT,
    SKILLS_HEADER_PROMPT,
    TOOL_FAILURE_PROMPT,
    WHO_YOU_ARE_PROMPT,
    how_you_work_prompt,
)
from personal_agent.orchestrator.skills import assemble_skill_catalog
from personal_agent.request_gateway.intent import classify_intent
from personal_agent.tools.registry import ToolRegistry

_STANZA = "## Operator\nYou are assisting Test User."


def _registry(monkeypatch: pytest.MonkeyPatch, *, r2: bool) -> Iterator[ToolRegistry]:
    """A registry as production builds it; the artifact tools need the R2 settings."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "r2_endpoint_url", "https://r2.example.invalid" if r2 else None)
    monkeypatch.setattr(settings, "r2_access_key_id", "key-id" if r2 else None)
    monkeypatch.setattr(settings, "r2_secret_access_key", "key-secret" if r2 else None)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """The registry of the owner's deployment: R2 is set, so the artifact tools are registered."""
    yield from _registry(monkeypatch, r2=True)


@pytest.fixture
def registry_without_r2(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry with no R2 settings: the artifact tools are not registered (a laptop install)."""
    yield from _registry(monkeypatch, r2=False)


def _probe_tools() -> list[str]:
    return list(load_governance_config().probe_tools)


def _base(registry: ToolRegistry, mode: Mode, probe: bool = False) -> str:
    """The base prompt as a turn builds it."""
    names = prompt_tool_names(registry, mode, _probe_tools() if probe else None)
    return assemble_base_system_prompt(_STANZA, names).text


# -- the guidance reaches the turns that can build ---------------------------------------------


@pytest.mark.parametrize("environment", [Environment.TEST, Environment.PRODUCTION])
@pytest.mark.parametrize("mode", [Mode.NORMAL, Mode.ALERT, Mode.DEGRADED])
def test_an_owner_turn_that_holds_an_artifact_tool_carries_the_guidance(
    registry: ToolRegistry, mode: Mode, environment: Environment
) -> None:
    """The owner's turn holds the artifact tools in these modes, so the prompt has the guidance."""
    assert {"artifact_draft", "artifact_write"} <= set(prompt_tool_names(registry, mode))
    with patch.object(settings, "environment", environment):
        assert ARTIFACT_GUIDANCE_PROMPT in _base(registry, mode)


@pytest.mark.parametrize("mode", [Mode.LOCKDOWN, Mode.RECOVERY])
def test_a_turn_in_a_mode_without_the_artifact_tools_has_no_guidance(
    registry: ToolRegistry, mode: Mode
) -> None:
    """FRE-1892: a mode that filters the artifact tools out gets no text about artifacts."""
    names = set(prompt_tool_names(registry, mode))
    assert not {"artifact_draft", "artifact_write"} & names
    assert "## Artifacts" not in _base(registry, mode)


def test_a_deployment_without_the_artifact_tools_has_no_guidance(
    registry_without_r2: ToolRegistry,
) -> None:
    """No R2, no artifact tool in the registry, so the prompt does not name the concept."""
    names = set(prompt_tool_names(registry_without_r2, Mode.NORMAL))
    assert not {"artifact_draft", "artifact_write"} & names
    assert "## Artifacts" not in _base(registry_without_r2, Mode.NORMAL)


def test_a_probe_turn_has_no_guidance(registry: ToolRegistry) -> None:
    """A probe turn holds web_search, weather, get_location and read_skill: no artifact tool."""
    assert "## Artifacts" not in _base(registry, Mode.NORMAL, probe=True)


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        (["artifact_draft"], True),
        (["artifact_write"], True),
        (["artifact_list", "artifact_read"], False),
        (["web_search"], False),
        ([], False),
    ],
)
def test_the_guidance_follows_the_tools_that_can_create_an_artifact(
    held: list[str], expected: bool
) -> None:
    """Only a tool that creates an artifact brings the guidance. Listing or reading does not."""
    text = assemble_base_system_prompt(_STANZA, held).text
    assert (ARTIFACT_GUIDANCE_PROMPT in text) is expected


def test_the_owner_prompt_start_is_the_three_blocks_the_guidance_the_stanza_and_the_catalogue(
    registry: ToolRegistry,
) -> None:
    """The deliberate, one-time change of the owner's prefix (FRE-932): one block, in one place.

    FRE-1893 and FRE-1901 pin the start of the prompt that a turn without the artifact tools
    builds. This pins the one that the owner's deployment builds: those three blocks, then the
    guidance, then the stanza and the catalogue. The llama.cpp cache misses once after the
    deploy, and then it holds again.
    """
    held_dev_job = "start_dev_job" in prompt_tool_names(registry, Mode.NORMAL)
    head = (
        f"{WHO_YOU_ARE_PROMPT}\n"
        f"{how_you_work_prompt(holds_dev_job=held_dev_job, holds_trace_skill=True)}"
    )
    expected = (
        f"{head}\n{GROUNDING_CONTRACT_PROMPT}\n{REASONING_DISCIPLINE_PROMPT}\n{TOOL_FAILURE_PROMPT}"
        f"\n{ARTIFACT_GUIDANCE_PROMPT}\n\n{_STANZA}\n\n"
        f"{assemble_skill_catalog(header=SKILLS_HEADER_PROMPT)}"
    )
    assert _base(registry, Mode.NORMAL) == expected


def test_the_guidance_is_in_the_static_start_before_the_operator_stanza(
    registry: ToolRegistry,
) -> None:
    """It rides the cached prefix (ADR-0081): before the operator stanza and the skill catalogue."""
    full, _ = prepend_tool_prompts(
        assemble_base_system_prompt(_STANZA, prompt_tool_names(registry, Mode.NORMAL)),
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=prompt_tool_names(registry, Mode.NORMAL),
    )
    assert full.index("## Artifacts") < full.index(_STANZA)


def test_the_guidance_is_the_same_text_on_every_build(registry: ToolRegistry) -> None:
    """No date, name or session in it: two builds are equal, so the llama.cpp cache holds."""
    first = _base(registry, Mode.NORMAL)
    prompts_module._tool_awareness_cache = None
    assert _base(registry, Mode.NORMAL) == first


# -- the words of the guidance ------------------------------------------------------------------


def test_the_guidance_builds_on_a_request_and_on_a_clear_document() -> None:
    """Criterion 3 guard: the text keeps the build side of the decision."""
    text = ARTIFACT_GUIDANCE_PROMPT.lower()
    assert "when the user asks for it" in text
    assert "a yes to your offer counts" in text
    assert "the answer is clearly such a document" in text


def test_the_guidance_answers_in_the_chat_otherwise_also_about_an_uploaded_document() -> None:
    """Criterion 2: a question about a document is answered in the chat."""
    text = ARTIFACT_GUIDANCE_PROMPT.lower()
    assert "answer in the chat" in text
    assert "another model builds it" in text


def test_the_guidance_says_that_an_earlier_artifact_is_not_a_request() -> None:
    """The reproduction of the ticket: an artifact in the history is not a standing instruction."""
    text = ARTIFACT_GUIDANCE_PROMPT.lower()
    assert "an earlier artifact is not a request for another" in text


def test_the_guidance_guides_and_does_not_forbid() -> None:
    """Caution 1 of the ticket: no clamp. It holds no absolute ban, and it keeps the offer."""
    text = ARTIFACT_GUIDANCE_PROMPT.lower()
    for word in ("never", "must not", "do not build", "forbidden"):
        assert word not in text
    assert "offer one" in text


def test_the_guidance_names_no_tool_and_is_short(registry: ToolRegistry) -> None:
    """FRE-1892: it names no tool, so it cannot name one that the turn lacks. It stays short."""
    for name in registry.list_tool_names():
        assert f"`{name}`" not in ARTIFACT_GUIDANCE_PROMPT
        assert f" {name} " not in ARTIFACT_GUIDANCE_PROMPT
    assert "artifact_" not in ARTIFACT_GUIDANCE_PROMPT
    assert len(ARTIFACT_GUIDANCE_PROMPT) < 1000


# -- the intent side of the criteria (deterministic) -------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "Build me an interactive page that shows these numbers",
        "Create a dashboard of my spend by month",
        "Make an infographic from this report",
    ],
)
def test_an_explicit_build_request_carries_the_artifact_build_intent(message: str) -> None:
    """Criterion 3 (the gateway half): an explicit request is classified as an artifact build."""
    assert "artifact_build_intent" in classify_intent(message).signals


@pytest.mark.parametrize(
    "message",
    [
        "What does the calcium score in this report mean?",
        "Is the second result in the document normal?",
        "Summarise the PDF I just sent",
    ],
)
def test_a_question_about_a_document_carries_no_artifact_build_intent(message: str) -> None:
    """Criterion 2 (the gateway half): the classifier finds no artifact intent in a question."""
    assert "artifact_build_intent" not in classify_intent(message).signals
