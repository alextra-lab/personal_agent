"""FRE-1900 follow-up: the ``read_skill`` tool of a turn offers the skills of that turn only.

* The probe ``name`` enum and the examples of the description come from the same set as the
  probe catalogue (``skills_for_tools`` over ``catalog_tool_names``).
* ``read_skill`` refuses a name outside that set, with an error that lists no other skill.
* The owner NORMAL ``read_skill`` definition and its tool list are byte-identical to main before
  this change (``fixtures/fre1900_owner_read_skill_before.json``).
* Workers that use ``skills_for_tools`` get the same definition.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import personal_agent.orchestrator.executor as ex
import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.prompt_prefix import catalog_tool_names, primary_tool_definitions
from personal_agent.orchestrator.skills import skill_names, skills_for_tools
from personal_agent.orchestrator.sub_agent import _build_tool_defs
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.web import with_glimmer_size_text
from tests.personal_agent.orchestrator import test_fre1900_probe_delivery as delivery
from tests.personal_agent.orchestrator import test_memory_state_line as base

_FIXTURE = Path(__file__).parent / "fixtures" / "fre1900_owner_read_skill_before.json"


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry as production builds it (the flags of the FRE-1892 tests)."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(ex, "_tool_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _probe() -> list[str]:
    return list(load_governance_config().probe_tools)


def _read_skill(definitions: list[dict[str, Any]]) -> dict[str, Any]:
    return next(d for d in definitions if d["function"]["name"] == "read_skill")


def _enum(definition: dict[str, Any]) -> list[str] | None:
    enum: list[str] | None = definition["function"]["parameters"]["properties"]["name"].get("enum")
    return enum


def _named_skills(text: str) -> set[str]:
    return {name for name in skill_names() if name in text}


# -- the probe definition ------------------------------------------------------------------


@pytest.mark.parametrize("mode", [Mode.NORMAL, Mode.ALERT, Mode.DEGRADED])
def test_the_probe_enum_is_the_catalogue_set(registry: ToolRegistry, mode: Mode) -> None:
    reachable = catalog_tool_names(registry, mode, _probe())
    assert reachable is not None
    expected = sorted(skills_for_tools(reachable))
    assert expected == ["sequential-thinking"]

    definition = _read_skill(primary_tool_definitions(registry, mode, (), _probe()))

    assert _enum(definition) == expected


def test_the_probe_description_names_only_the_turn_skills(registry: ToolRegistry) -> None:
    definition = _read_skill(primary_tool_definitions(registry, Mode.NORMAL, (), _probe()))
    text = json.dumps(definition["function"], ensure_ascii=False)

    assert _named_skills(text) == {"sequential-thinking"}
    assert "log-search" not in text
    assert "model-latency" not in text
    # The path example stays, with a placeholder instead of a skill name.
    assert 'path="references/<file>.md"' in definition["function"]["description"]


def test_the_probe_read_skill_differs_from_the_owner_one_in_enum_and_examples_only(
    registry: ToolRegistry,
) -> None:
    owner = _read_skill(primary_tool_definitions(registry, Mode.NORMAL, ()))["function"]
    probe = _read_skill(primary_tool_definitions(registry, Mode.NORMAL, (), _probe()))["function"]

    cut = owner["description"].index(" Examples: ")
    # FRE-2007: a turn that does not hold ``read`` is not told to use it.
    owner_head = owner["description"][:cut].replace(" (use read)", "")
    assert probe["description"][: len(owner_head)] == owner_head
    assert probe["parameters"]["required"] == owner["parameters"]["required"]
    assert probe["parameters"]["properties"]["path"] == owner["parameters"]["properties"]["path"]


@pytest.mark.asyncio
async def test_the_probe_read_skill_is_the_same_in_two_sessions(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One tool array across probe sessions (FRE-1815): the hash moves once, then stays."""
    first = delivery._sent(
        await delivery._run_with(
            delivery._probe_ctx(session_id="probe-a", trace_id="trace-a"), registry, monkeypatch
        )
    )
    second = delivery._sent(
        await delivery._run_with(
            delivery._probe_ctx(session_id="probe-b", trace_id="trace-b"), registry, monkeypatch
        )
    )

    assert _enum(_read_skill(first[1])) == ["sequential-thinking"]
    assert json.dumps(first[1], sort_keys=True) == json.dumps(second[1], sort_keys=True)
    assert delivery._system_text(first[0]) == delivery._system_text(second[0])


def test_a_reveal_does_not_change_the_probe_read_skill(registry: ToolRegistry) -> None:
    base = primary_tool_definitions(registry, Mode.NORMAL, (), _probe())
    revealed = primary_tool_definitions(registry, Mode.NORMAL, {"search_logs"}, _probe())

    assert revealed[: len(base)] == base


# -- the owner NORMAL definition does not move ---------------------------------------------


def test_the_owner_tool_list_and_read_skill_are_byte_identical_to_main_before(
    registry: ToolRegistry,
) -> None:
    expected = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    tools = primary_tool_definitions(registry, Mode.NORMAL, ())

    assert [t["function"]["name"] for t in tools] == expected["tool_names"]
    owner = json.loads(json.dumps(_read_skill(tools)))
    assert owner["function"]["parameters"]["properties"]["name"].pop("enum") == list(skill_names())
    assert json.dumps(owner, sort_keys=True, ensure_ascii=False) == json.dumps(
        expected["read_skill"], sort_keys=True, ensure_ascii=False
    )
    # No other tool is touched: the list is the registry's own, with Glimmer's size paragraph
    # in web_search (FRE-2036, the bound primary is Glimmer).
    assert tools == with_glimmer_size_text(
        registry.get_tool_definitions_for_llm(mode=Mode.NORMAL, revealed=())
    )


@pytest.mark.asyncio
async def test_the_owner_turn_sends_that_definition(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tools = delivery._sent(
        await delivery._run_with(base._populated_ctx(), registry, monkeypatch)
    )
    expected = json.loads(_FIXTURE.read_text(encoding="utf-8"))

    assert [t["function"]["name"] for t in tools] == expected["tool_names"]
    assert _enum(_read_skill(tools)) == list(skill_names())
    assert "log-search" in _read_skill(tools)["function"]["description"]


# -- the refusal ---------------------------------------------------------------------------


def _ctx(*, probe: bool, skill: str) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="sess-fre1900-rs",
        trace_id="trace-fre1900-rs",
        user_message="load a skill",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )
    ctx.probe_turn = probe
    ctx.messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc-1",
                    "function": {
                        "name": "read_skill",
                        "arguments": json.dumps({"name": skill}),
                    },
                }
            ],
        }
    ]
    return ctx


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch, registry: ToolRegistry) -> list[str]:
    """Replace the tool layer; return the list of the names that reached ``dispatch_tool_call``."""
    dispatched: list[str] = []

    async def _dispatch(
        *,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        args_hash: str,
        gate_result: Any,
        loop_policy: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        dispatched.append(str(arguments.get("name")))
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": json.dumps({"status": "ok"}),
            "success": True,
            "latency_ms": 1.0,
            "output_hash": None,
            "gate_result": gate_result,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": {"body": "x", "skill_name": arguments.get("name")},
            "tool_layer_error": None,
        }

    async def _noop(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)
    monkeypatch.setattr(ex, "_report_turn_progress", _noop)
    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch)
    return dispatched


def _tool_message(ctx: ExecutionContext) -> str:
    return next(str(m["content"]) for m in ctx.messages if m.get("role") == "tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("skill", ["service-health", "log-search", "no-such-skill"])
async def test_a_probe_turn_refuses_a_skill_outside_its_set_without_naming_others(
    seams: list[str], skill: str
) -> None:
    ctx = _ctx(probe=True, skill=skill)

    state = await ex.step_tool_execution(ctx, MagicMock(), TraceContext.new_trace())

    assert state == TaskState.LLM_CALL
    assert seams == []  # refused before the loop gate and the tool layer
    content = _tool_message(ctx)
    assert "unknown_skill" in content
    assert skill in content
    others = _named_skills(content.replace(skill, ""))
    assert others == set()
    assert len(content) < 600


@pytest.mark.asyncio
async def test_a_probe_turn_serves_a_skill_inside_its_set(seams: list[str]) -> None:
    ctx = _ctx(probe=True, skill="sequential-thinking")

    await ex.step_tool_execution(ctx, MagicMock(), TraceContext.new_trace())

    assert seams == ["sequential-thinking"]


@pytest.mark.asyncio
async def test_an_owner_turn_still_serves_every_skill(seams: list[str]) -> None:
    ctx = _ctx(probe=False, skill="service-health")

    await ex.step_tool_execution(ctx, MagicMock(), TraceContext.new_trace())

    assert seams == ["service-health"]


# -- workers -------------------------------------------------------------------------------


def test_a_worker_read_skill_has_the_same_treatment(registry: ToolRegistry) -> None:
    held = ["web_search", "fetch_url", "read_skill"]
    visible = sorted(skills_for_tools(held))
    assert visible and set(visible) != set(skill_names())

    definition = _read_skill(_build_tool_defs(held) or [])
    text = json.dumps(definition["function"], ensure_ascii=False)

    assert _enum(definition) == visible
    assert _named_skills(text) <= set(visible)
    assert "log-search" not in text or "log-search" in visible


# -- the import order ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "import personal_agent.tools.read_skill; import personal_agent.orchestrator.executor",
        "import personal_agent.orchestrator.executor; import personal_agent.tools.read_skill",
        "import personal_agent.tools.read_skill",
        "from personal_agent.tools.read_skill import narrow_read_skill_definition",
        "import personal_agent.orchestrator.sub_agent; import personal_agent.tools.read_skill",
    ],
)
def test_the_read_skill_module_imports_in_either_order(code: str) -> None:
    """A fresh interpreter, so no earlier import hides a cycle (the stand-in of a tool test starts so)."""
    import subprocess
    import sys

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr[-800:]
