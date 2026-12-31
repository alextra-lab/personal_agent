"""FRE-1900: a probe turn implies no ability that it lacks.

* Criterion 1: a probe turn holds no ``memory_recall`` tool result, and its memory line once.
* Criterion 2: an owner NORMAL turn keeps its messages and its prompt start, byte for byte.
* Criterion 3: the probe skill catalogue lists no skill whose tools the probe cannot get.
* The probe tool definitions name no tool that the probe does not hold.

The owner messages in ``fixtures/fre1900_owner_messages_before.json`` were captured on main before
this change (``e362466a`` plus FRE-1896), with a fixed trace id and a fixed turn start. A test that
compared the new output only with the new code could not show that the bytes did not move.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    catalog_tool_names,
    primary_tool_definitions,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import SKILLS_HEADER_PROMPT
from personal_agent.orchestrator.skills import assemble_skill_catalog, skills_for_tools
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.web import with_glimmer_size_text
from tests.personal_agent.orchestrator import test_memory_state_line as base

_FIXTURE = Path(__file__).parent / "fixtures" / "fre1900_owner_messages_before.json"
_FIXED_START = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
_FIXED_TRACE = "trace-fixed"
_PROBE_LINE = "Memory: not read on this turn by design (test identity)."
_STANZA = "## Operator\nYou are assisting Test User."
_GENERIC_NAMES = frozenset({"read", "write", "edit", "bash"})


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Iterator[None]:
    """``step_llm_call`` caches the registry and the execution layer in module globals."""
    import personal_agent.orchestrator.executor as executor

    saved = (executor._tool_registry, executor._tool_execution_layer)
    yield
    executor._tool_registry, executor._tool_execution_layer = saved


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry as production builds it (the flags of the FRE-1892 tests)."""
    import personal_agent.orchestrator.executor as executor

    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(executor, "_tool_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _probe_tools() -> list[str]:
    return list(load_governance_config().probe_tools)


async def _run_with(ctx: Any, registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Drive the real ``step_llm_call`` with the real registry, so the tool list is real."""
    from personal_agent.orchestrator.executor import step_llm_call
    from personal_agent.telemetry.trace import TraceContext

    client = base._mock_llm()
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch("personal_agent.orchestrator.executor.get_default_registry", return_value=registry),
    ):
        await step_llm_call(ctx, session, TraceContext.new_trace())
    return client


def _sent(client: MagicMock) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The messages of the request, with its system prompt as a leading system message, and its tools."""
    kwargs = client.respond.call_args.kwargs
    system = {"role": "system", "content": kwargs["system_prompt"]}
    return [system, *kwargs["messages"]], kwargs.get("tools") or []


def _probe_ctx(**overrides: object) -> Any:
    ctx = base._probe_ctx()
    ctx.turn_started_at = _FIXED_START
    for key, value in overrides.items():
        setattr(ctx, key, value)
    return ctx


def _system_text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content")) for m in messages if m.get("role") == "system")


def _catalog_names(system_text: str) -> set[str]:
    """The skill names of the catalogue block in a system prompt."""
    block = system_text.split("## Skills", 1)[-1] if "## Skills" in system_text else system_text
    return set(re.findall(r"^- ([a-z0-9-]+): ", block, flags=re.MULTILINE))


# -- criterion 1: a probe turn has no memory_recall result, and its line once ---------------


@pytest.mark.asyncio
async def test_a_probe_turn_holds_no_memory_recall_exchange_and_its_line_once(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages, _ = _sent(await _run_with(_probe_ctx(), registry, monkeypatch))

    assert not [m for m in messages if m.get("name") == "memory_recall"]
    for message in messages:
        for call in message.get("tool_calls") or []:
            assert call["function"]["name"] != "memory_recall"
    assert json.dumps(messages, ensure_ascii=False).count(_PROBE_LINE) == 1
    assert _PROBE_LINE not in _system_text(messages)
    # The line rides the user turn, in the fence, before the question.
    user = [m for m in messages if m["role"] == "user"][-1]["content"]
    assert user.index(_PROBE_LINE) < user.index("</turn_context>")
    assert user.endswith("what do you know about the Kubernetes migration?")


@pytest.mark.asyncio
async def test_a_probe_turn_ctx_without_the_flag_in_its_context_is_not_a_probe_turn(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a probe turn changes delivery: the same report on an owner context keeps the tool result."""
    ctx = base._make_ctx(
        memory_context=None,
        memory_status=base.MemoryStatusReport(recall=base.RecallStageReport(cause="probe_turn")),
    )
    messages, _ = _sent(await _run_with(ctx, registry, monkeypatch))

    assert len([m for m in messages if m.get("name") == "memory_recall"]) == 1
    assert json.dumps(messages, ensure_ascii=False).count(_PROBE_LINE) == 1


@pytest.mark.asyncio
async def test_a_probe_profile_stays_a_tool_result_and_the_line_stays_single(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator profile is graph content (ADR-0140 T2): never in the user turn, the line still once."""
    ctx = _probe_ctx(operator_profile="PROFILE-MARKER-Z9")
    messages, _ = _sent(await _run_with(ctx, registry, monkeypatch))

    results = [m for m in messages if m.get("name") == "memory_recall"]
    assert len(results) == 1
    assert "PROFILE-MARKER-Z9" in results[0]["content"]
    assert json.dumps(messages, ensure_ascii=False).count(_PROBE_LINE) == 1
    for message in messages:
        if message["role"] in ("user", "system"):
            assert "PROFILE-MARKER-Z9" not in str(message.get("content"))


@pytest.mark.asyncio
async def test_a_probe_turn_prompt_start_is_the_same_for_two_sessions(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One hash across probe sessions: the system turn does not depend on the session or the trace."""
    first = _sent(
        await _run_with(
            _probe_ctx(session_id="probe-session-a", trace_id="trace-a"), registry, monkeypatch
        )
    )
    second = _sent(
        await _run_with(
            _probe_ctx(session_id="probe-session-b", trace_id="trace-b"), registry, monkeypatch
        )
    )

    assert _system_text(first[0]) == _system_text(second[0])
    assert first[1] == second[1]


# -- criterion 2: the owner NORMAL turn does not change -------------------------------------

_OWNER_CTX = {
    "populated": base._populated_ctx,
    "nothing": base._nothing_relevant_ctx,
    "unavail": base._unavailable_ctx,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(_OWNER_CTX))
async def test_owner_normal_messages_are_byte_identical_to_main_before_the_change(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _OWNER_CTX[state]()
    ctx.turn_started_at = _FIXED_START
    ctx.trace_id = _FIXED_TRACE
    client = await base._run(ctx, monkeypatch)

    sent = [m for m in client.respond.call_args.kwargs["messages"] if m.get("role") != "system"]
    assert sent  # the request is the message list; the system prompt travels apart
    expected = json.loads(_FIXTURE.read_text(encoding="utf-8"))[state]
    assert json.dumps(sent, ensure_ascii=False, sort_keys=True) == json.dumps(
        expected, ensure_ascii=False, sort_keys=True
    )


@pytest.mark.asyncio
async def test_owner_normal_prompt_start_and_tools_are_the_unfiltered_ones(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full catalogue, and the web_search description as registered, reach an owner NORMAL turn."""
    ctx = base._populated_ctx()
    messages, tools = _sent(await _run_with(ctx, registry, monkeypatch))

    system = _system_text(messages)
    assert assemble_skill_catalog(header=SKILLS_HEADER_PROMPT) in system
    assert tools == primary_tool_definitions(registry, Mode.NORMAL, ())
    web_search = next(t for t in tools if t["function"]["name"] == "web_search")
    assert "use fetch_url" in web_search["function"]["description"]
    assert "search_memory" in web_search["function"]["description"]


def test_an_owner_turn_gets_no_catalogue_filter(registry: ToolRegistry) -> None:
    names = prompt_tool_names(registry, Mode.NORMAL)
    assert catalog_tool_names(registry, Mode.NORMAL, None) is None
    unfiltered = assemble_base_system_prompt(_STANZA, names)
    assert unfiltered.skill_catalog == assemble_skill_catalog(header=SKILLS_HEADER_PROMPT)
    assert unfiltered == assemble_base_system_prompt(_STANZA, names, None)


# -- criterion 3: the probe catalogue ------------------------------------------------------


def test_the_probe_catalogue_holds_no_skill_whose_tools_the_probe_cannot_get(
    registry: ToolRegistry,
) -> None:
    probe = _probe_tools()
    names = prompt_tool_names(registry, Mode.NORMAL, probe)
    reachable = catalog_tool_names(registry, Mode.NORMAL, probe)
    assert reachable is not None
    catalog = assemble_base_system_prompt(_STANZA, names, reachable).skill_catalog

    listed = _catalog_names(catalog)
    docs = skills_for_tools(set(registry.list_tool_names()))
    assert listed
    for name in listed:
        assert {*docs[name].provides_tools, *docs[name].requires_tools} <= set(probe), name
    # The skills that the FRE-1891 rerun named are gone. A skill with no tool stays. The skills
    # that only require ``bash`` go too: the probe cannot call it.
    for gone in ("service-health", "system-diagnostics", "turn-explanation", "graph-inspection"):
        assert gone not in listed
    assert listed == {"sequential-thinking"}
    assert len(listed) < len(_catalog_names(assemble_skill_catalog()))


@pytest.mark.asyncio
async def test_the_probe_turn_sends_that_catalogue(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages, tools = _sent(await _run_with(_probe_ctx(), registry, monkeypatch))
    system = _system_text(messages)

    assert "read_skill" in [t["function"]["name"] for t in tools]
    assert _catalog_names(system) == {"sequential-thinking"}
    assert "service-health" not in _catalog_names(system)
    assert "turn-explanation" not in _catalog_names(system)


# -- tool descriptions ---------------------------------------------------------------------


def _named(text: str, registered: list[str]) -> set[str]:
    found = set()
    for name in registered:
        word = re.escape(name)
        pattern = (
            rf"`{word}`" if name in _GENERIC_NAMES else rf"(?<![A-Za-z0-9_]){word}(?![A-Za-z0-9_])"
        )
        if re.search(pattern, text):
            found.add(name)
    return found


@pytest.mark.parametrize("mode", [Mode.NORMAL, Mode.ALERT, Mode.DEGRADED])
def test_a_probe_tool_definition_names_no_tool_that_the_probe_does_not_hold(
    registry: ToolRegistry, mode: Mode
) -> None:
    definitions = primary_tool_definitions(registry, mode, (), _probe_tools())
    held = {d["function"]["name"] for d in definitions}
    assert "web_search" in held
    for definition in definitions:
        text = json.dumps(definition["function"], ensure_ascii=False)
        assert _named(text, registry.list_tool_names()) <= held, definition["function"]["name"]


def test_the_owner_web_search_description_is_the_registered_one(registry: ToolRegistry) -> None:
    """Pins the sentences that the probe cut, so a rewording of the tool fails here."""
    registered = next(
        t
        for t in registry.get_tool_definitions_for_llm(mode=Mode.NORMAL)
        if t["function"]["name"] == "web_search"
    )["function"]["description"]
    for sentence in (
        "To read a page whose URL you have, use fetch_url. ",
        "recall_personal_history",
    ):
        assert sentence in registered
    owner = next(
        t
        for t in primary_tool_definitions(registry, Mode.NORMAL, ())
        if t["function"]["name"] == "web_search"
    )
    # FRE-2036: the bound primary is Glimmer, so the size paragraph is its own. Nothing else differs.
    [glimmer] = with_glimmer_size_text(
        [{"function": {"name": "web_search", "description": registered}}]
    )
    assert owner["function"]["description"] == glimmer["function"]["description"]
    probe = next(
        t
        for t in primary_tool_definitions(registry, Mode.NORMAL, (), _probe_tools())
        if t["function"]["name"] == "web_search"
    )
    assert probe["function"]["description"] != registered
    assert "use fetch_url" not in probe["function"]["description"]
    # Nothing else in the description moved.
    assert probe["function"]["parameters"] == owner["function"]["parameters"]
    assert "Naming a brand, product or shop without a result" in probe["function"]["description"]
