"""FRE-2007: a second signed-in user holds no tool that reaches the text of another user.

The tools that read logs, captures, telemetry files, the databases or the network inside the stack
are for the owner's turn only (``owner_only``). This file checks, on the production registry with
every gated tool on:

* the table of all tools: each tool is closed or open, and a new tool must be put in one set;
* the first call of a second user (system prompt, tool array, skill catalog) holds no closed tool;
* the first call of the owner is what it was: the same tool array, the same catalog (``None``);
* the execution layer refuses a closed tool from a second user, before any card;
* ``run_python`` keeps the sandbox with no network for a second user and refuses ``network=true``
  before the card;
* a helper of a second user holds no closed tool and sees no skill that needs one.
"""

# ruff: noqa: D103

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import load_governance_config, settings
from personal_agent.config.env_loader import Environment
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.orchestrator import sub_agent
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    catalog_tool_names,
    prepend_tool_prompts,
    primary_tool_definitions,
    prompt_tool_names,
)
from personal_agent.orchestrator.skills import skills_for_tools
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.owner_context import bind_owner_turn, reset_owner_turn
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.primitives.run_python import run_python_tool
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolResult
from personal_agent.tools.web import with_glimmer_size_text

#: The tools that only the owner's turn holds. Each one reaches text of another user, with the
#: reason: the table of FRE-2007 (the PR body has the same table).
CLOSED: dict[str, str] = {
    "bash": "reads every agent-* index through es-read, runs graph reads, reads /app/telemetry",
    "read": "reads /app/telemetry and every file of the container, also other sessions' folders",
    "write": "writes anywhere under /app and /tmp, which the other tools read",
    "edit": "the same paths as write",
    "search_logs": "queries logs, captures, traces: the question and the answer of every turn",
    "measure_model_latency": "reads the trace store by a trace id that the model passes",
    "probe_services": "probes the databases and the index inside the stack",
    "create_linear_issue": "files a ticket in the owner's tracker, quoting a conversation",
    "find_linear_issues": "returns the bodies of the owner's tickets",
    "list_linear_projects": "lists the projects of the owner's tracker",
    "create_linear_project": "creates a project in the owner's tracker",
    "start_dev_job": "starts an agent with the repository, its logs and its configuration",
    "expand_tool_result": "reads an object-store key that the model passes, with no user check",
}

#: The tools that every identity holds, with the reason that they reach no text of another user.
OPEN: dict[str, str] = {
    "search_memory": "scoped to the caller by user_id and visibility (FRE-674 closes group rows)",
    "recall_personal_history": "scoped to ctx.user_id",
    "web_search": "outside web",
    "perplexity_query": "outside web",
    "get_library_docs": "outside documentation",
    "fetch_url": "outside web; private and internal addresses are refused",
    "weather": "outside web",
    "ask_owner": "asks the user of the session on a card",
    "price_check": "reads the price catalog; no conversation text",
    "read_skill": "loads skill text; narrowed to the skills of the held tools",
    "notes_write": "scoped to ctx.user_id",
    "notes_search": "scoped to ctx.user_id",
    "artifact_write": "scoped to ctx.user_id",
    "artifact_list": "scoped to ctx.user_id",
    "artifact_read": "WHERE user_id = the caller",
    "artifact_draft": "scoped to ctx.user_id",
    "workspace_publish": "publishes from the workspace of the caller's own session",
    "get_location": "scoped to ctx.user_id",
    "outline": "WHERE session_id = the session of the call AND user_id = the caller (FRE-2015)",
    "show_pictures": "outside web (Brave Image Search); stores rows with WHERE user_id = the caller (FRE-2006)",
    "run_python": "the sandbox with no network; network=true is owner only (an argument rule)",
}

#: Already closed before FRE-2007 (FRE-1747).
CALENDAR = {"calendar_list", "calendar_create", "calendar_update", "calendar_delete"}


@pytest.fixture(autouse=True)
def _identities_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway checks identities, as in production: a second user is a restricted turn."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """The production registry with every gated tool on, as the owner's largest turn has it."""
    monkeypatch.setattr(settings, "environment", Environment.PRODUCTION)
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "pictures_enabled", True)
    monkeypatch.setattr(settings, "tool_result_compression_enabled", True)
    monkeypatch.setattr(settings, "dev_agent_supervisor_enabled", True)
    monkeypatch.setattr(settings, "r2_endpoint_url", "https://r2.example.invalid")
    monkeypatch.setattr(settings, "r2_access_key_id", "test-key")
    monkeypatch.setattr(settings, "r2_secret_access_key", "test-secret")
    monkeypatch.setattr(settings, "google_calendar_sa_key_b64", SecretStr("made-up-key"))
    monkeypatch.setattr(settings, "google_calendar_id", SecretStr("made-up-id"))
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_key", None)
    yield reg


def _as(owner: bool) -> Any:
    return bind_owner_turn(owner)


def _all_names(reg: ToolRegistry) -> set[str]:
    token = _as(True)
    try:
        return {d.name for d in reg.list_tools(revealed=None)}
    finally:
        reset_owner_turn(token)


# -- the table ------------------------------------------------------------------------------------


def test_every_tool_is_in_the_table_and_the_marker_agrees_with_it(registry: ToolRegistry) -> None:
    """A new tool must be put in CLOSED or OPEN: its author decides who may hold it."""
    names = _all_names(registry)
    unlisted = names - set(CLOSED) - set(OPEN) - CALENDAR
    assert not unlisted, f"decide for these tools whether a second user may hold them: {unlisted}"
    for name in names - CALENDAR:
        definition = registry.get_tool(name)
        assert definition is not None
        assert definition[0].closed_to_other_users is (name in CLOSED), name
        assert definition[0].owner_only is False, name
    for name in CALENDAR:
        assert registry.get_tool(name)[0].owner_only is True  # type: ignore[index]


def test_seeded_failure_a_tool_that_is_in_no_set_is_found(registry: ToolRegistry) -> None:
    async def _noop(**_: Any) -> ToolResult:
        return ToolResult(tool_name="t", success=True, output={}, error=None, latency_ms=0)

    registry.register(
        ToolDefinition(
            name="seeded_new_tool",
            description="x",
            category="read_only",
            parameters=[],
            risk_level="low",
            allowed_modes=["NORMAL"],
        ),
        _noop,
    )
    names = _all_names(registry)
    assert names - set(CLOSED) - set(OPEN) - CALENDAR == {"seeded_new_tool"}


# -- the first call of a second user --------------------------------------------------------------


def _first_call(reg: ToolRegistry) -> tuple[str, list[dict[str, Any]], frozenset[str] | None]:
    """The system prompt and the tool array of a first call, built as a turn builds them."""
    names = prompt_tool_names(reg, Mode.NORMAL)
    definitions = primary_tool_definitions(reg, Mode.NORMAL, ())
    catalog = catalog_tool_names(reg, Mode.NORMAL, None)
    base = assemble_base_system_prompt("A fixed operator stanza.", names, catalog)
    system_prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    return system_prompt, definitions, catalog


# The ordinary words read, write and edit are in any text; these forms name the tool.
_CLOSED_FORMS = (
    [rf"\b{re.escape(n)}\b" for n in CLOSED if n not in {"read", "write", "edit"}]
    + [
        r"\buse (read|write|edit)\b",
        r"\bwith write\b",
        r"\bwrite, edit\b",
        r"\bwrite, edit and read",
    ]
    + [r"/app/telemetry", r"\bnetwork=true\b", r"\bshares the gateway account\b"]
)


def test_the_first_call_of_a_second_user_holds_none_of_the_closed_tools(
    registry: ToolRegistry,
) -> None:
    token = _as(False)
    try:
        system_prompt, definitions, catalog = _first_call(registry)
    finally:
        reset_owner_turn(token)
    held = {d["function"]["name"] for d in definitions}
    assert not held & set(CLOSED)
    assert not held & CALENDAR
    # Every open tool is offered, except the skill-provided ones (seen after the skill is loaded).
    unoffered = set(OPEN) - held
    assert unoffered <= {"price_check", "outline", "show_pictures"}, unoffered
    text = system_prompt + "\n" + json.dumps(definitions)
    for form in _CLOSED_FORMS:
        assert not re.search(form, text), f"{form!r} is in the first call of a second user"
    assert catalog is not None and not catalog & set(CLOSED)
    run_python = next(d for d in definitions if d["function"]["name"] == "run_python")
    assert "network" not in run_python["function"]["parameters"]["properties"]


def test_the_skills_of_a_second_user_need_no_closed_tool(registry: ToolRegistry) -> None:
    token = _as(False)
    try:
        _, definitions, catalog = _first_call(registry)
    finally:
        reset_owner_turn(token)
    assert catalog is not None
    visible = skills_for_tools(catalog)
    read_skill = next(d for d in definitions if d["function"]["name"] == "read_skill")
    offered = set(read_skill["function"]["parameters"]["properties"]["name"]["enum"])
    assert offered == set(visible)
    token = _as(True)
    try:
        everything = skills_for_tools(_all_names(registry))
    finally:
        reset_owner_turn(token)
    assert set(everything) - set(visible), "the owner has skills that a second user must not have"
    for skill in set(everything) - set(visible):
        assert skill not in offered


def test_the_first_call_of_the_owner_is_unchanged(registry: ToolRegistry) -> None:
    """The owner's array is the registry's own listing, and the catalog is not narrowed."""
    token = _as(True)
    try:
        system_prompt, definitions, catalog = _first_call(registry)
        listing = registry.get_tool_definitions_for_llm(mode=Mode.NORMAL, revealed=())
    finally:
        reset_owner_turn(token)
    assert catalog is None
    # FRE-2036: web_search has Glimmer's size paragraph, because the bound primary is Glimmer.
    assert definitions == with_glimmer_size_text(listing)
    held = {d["function"]["name"] for d in definitions}
    skill_provided = {"search_logs", "measure_model_latency", "probe_services"}
    assert set(CLOSED) - skill_provided <= held
    assert (
        "network"
        in next(d for d in definitions if d["function"]["name"] == "run_python")["function"][
            "parameters"
        ]["properties"]
    )
    assert re.search(r"\buse bash\b", system_prompt + json.dumps(definitions))


def test_seeded_failure_a_cached_owner_list_is_not_served_to_a_second_user(
    registry: ToolRegistry,
) -> None:
    """The tool-awareness text is cached. The identity is part of its key."""
    token = _as(True)
    try:
        owner_text = prompts_module.get_tool_awareness_prompt(None)
    finally:
        reset_owner_turn(token)
    assert "bash" in owner_text
    token = _as(False)
    try:
        second_text = prompts_module.get_tool_awareness_prompt(None)
    finally:
        reset_owner_turn(token)
    assert "bash" not in second_text and "search_logs" not in second_text
    token = _as(True)
    try:
        assert prompts_module.get_tool_awareness_prompt(None) == owner_text
    finally:
        reset_owner_turn(token)


# -- the execution layer -----------------------------------------------------------------------------


def _layer(reg: ToolRegistry, transport: MagicMock) -> ToolExecutionLayer:
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=reg,
        governance_config=load_governance_config(),
        mode_manager=mode_manager,
        transport=transport,
    )


def _transport() -> MagicMock:
    transport = MagicMock()
    transport.request_tool_approval = AsyncMock(return_value=SimpleNamespace(decision="deny"))
    transport.record_approval_decision = AsyncMock(return_value=None)
    return transport


async def _dispatch(
    layer: ToolExecutionLayer, name: str, arguments: dict[str, Any], principal: str = "primary"
) -> dict[str, Any]:
    return await dispatch_tool_call(
        tool_call_id="call-1",
        tool_name=name,
        arguments=arguments,
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id="11111111-1111-1111-1111-111111111111",
        loaded_skills=set(),
        principal=principal,  # type: ignore[arg-type]
        # A skill-provided tool is refused before the layer unless its skill was loaded. The
        # guard of the layer must hold when it was, so the test marks the tool as revealed.
        revealed_tools=(name,),
    )


_ARGUMENTS: dict[str, dict[str, Any]] = {
    "bash": {"command": "pwd"},
    "read": {"path": "/app/telemetry/logs/current.jsonl"},
    "write": {"path": "/tmp/x", "content": "x"},
    "edit": {"path": "/tmp/x", "old_string": "a", "new_string": "b"},
    "search_logs": {"action": "search", "index": "agent-logs-*", "query": "x"},
    "measure_model_latency": {"since": "1h"},
    "probe_services": {},
    "create_linear_issue": {"title": "t", "description": "d"},
    "find_linear_issues": {},
    "list_linear_projects": {},
    "create_linear_project": {"name": "n"},
    "start_dev_job": {"task": "t", "mode": "build", "kind": "page"},
    "expand_tool_result": {"key": "k", "content_hash": "h"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(CLOSED))
@pytest.mark.parametrize("principal", ["primary", "sub_agent"])
async def test_a_call_of_a_second_user_to_a_closed_tool_is_refused_before_any_card(
    registry: ToolRegistry, tool: str, principal: str
) -> None:
    """The model may name a tool that it was never offered. The layer refuses it, helpers too."""
    transport = _transport()
    token = _as(False)
    try:
        result = await _dispatch(_layer(registry, transport), tool, _ARGUMENTS[tool], principal)
    finally:
        reset_owner_turn(token)
    assert result["success"] is False
    # A helper with no file grant is refused for ``read`` by its grant rule first. Both refuse.
    refusals = ("not_available_to_identity", "not_available_to_worker")
    assert any(code in json.dumps(result) for code in refusals)
    if not (principal == "sub_agent" and tool == "read"):
        assert "not_available_to_identity" in json.dumps(result)
    transport.request_tool_approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_seeded_failure_the_owner_is_not_refused_by_the_same_guard(
    registry: ToolRegistry,
) -> None:
    """Without the marker the guard would not tell the owner from a second user: it does."""
    token = _as(True)
    try:
        result = await _dispatch(_layer(registry, _transport()), "bash", _ARGUMENTS["bash"])
    finally:
        reset_owner_turn(token)
    assert "not_available_to_identity" not in json.dumps(result)


@pytest.fixture(autouse=True)
def _card_ui_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A card UI is on, so an approval would be asked and the test sees whether it is."""
    from personal_agent.governance.session_rules import clear_session_rules

    clear_session_rules()
    settings_mock = MagicMock()
    settings_mock.approval_ui_enabled = True
    settings_mock.approval_timeout_seconds = 60.0
    monkeypatch.setattr("personal_agent.tools.executor.settings", settings_mock)
    yield
    clear_session_rules()


def _run_python_layer(transport: MagicMock) -> tuple[ToolExecutionLayer, AsyncMock]:
    reg = ToolRegistry()
    executor = AsyncMock(return_value={"stdout": "4\n", "stderr": "", "exit_code": 0})
    reg.register(run_python_tool, executor)
    return _layer(reg, transport), executor


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, "true", "True", 1])
async def test_run_python_with_network_is_refused_for_a_second_user_before_the_card(
    flag: object,
) -> None:
    transport = _transport()
    layer, executor = _run_python_layer(transport)
    token = _as(False)
    try:
        result = await _dispatch(layer, "run_python", {"script": "print(2+2)", "network": flag})
    finally:
        reset_owner_turn(token)
    assert result["success"] is False
    assert "not_available_to_identity" in json.dumps(result)
    transport.request_tool_approval.assert_not_awaited()
    executor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"network": False}])
async def test_run_python_without_network_still_runs_for_a_second_user(
    arguments: dict[str, Any],
) -> None:
    layer, executor = _run_python_layer(_transport())
    token = _as(False)
    try:
        result = await _dispatch(layer, "run_python", {"script": "print(2+2)", **arguments})
    finally:
        reset_owner_turn(token)
    assert "not_available_to_identity" not in json.dumps(result)
    executor.assert_awaited_once()


@pytest.mark.asyncio
async def test_seeded_failure_the_owner_reaches_the_card_for_network_true() -> None:
    """The argument rule is not a rule for everyone: the owner is asked, as before."""
    transport = _transport()
    layer, executor = _run_python_layer(transport)
    token = _as(True)
    try:
        result = await _dispatch(layer, "run_python", {"script": "print(2+2)", "network": True})
    finally:
        reset_owner_turn(token)
    assert "not_available_to_identity" not in json.dumps(result)
    transport.request_tool_approval.assert_awaited_once()
    executor.assert_not_awaited()  # the stub card says deny


# -- helpers --------------------------------------------------------------------------------------


def test_a_helper_of_a_second_user_holds_no_closed_tool_and_no_skill_that_needs_one(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = SimpleNamespace(registry=registry, governance_config=load_governance_config())
    monkeypatch.setattr(sub_agent, "get_shared_tool_execution_layer", lambda: layer)
    grant = ["bash", "read", "web_search", "read_skill", "run_python", "search_logs"]
    token = _as(False)
    try:
        second = sub_agent._build_tool_defs(grant) or []
    finally:
        reset_owner_turn(token)
    token = _as(True)
    try:
        owner = sub_agent._build_tool_defs(grant) or []
    finally:
        reset_owner_turn(token)
    second_names = {d["function"]["name"] for d in second}
    assert second_names == {"web_search", "read_skill", "run_python"}
    assert {"bash", "read", "search_logs"} <= {d["function"]["name"] for d in owner}
    enum = next(d for d in second if d["function"]["name"] == "read_skill")["function"][
        "parameters"
    ]["properties"]["name"]["enum"]
    owner_enum = next(d for d in owner if d["function"]["name"] == "read_skill")["function"][
        "parameters"
    ]["properties"]["name"]["enum"]
    assert set(enum) < set(owner_enum)


# -- identities are not checked (dev, the eval stack) -----------------------------------------------


def _array(reg: ToolRegistry, owner: bool) -> list[dict[str, Any]]:
    token = _as(owner)
    try:
        return primary_tool_definitions(reg, Mode.NORMAL, ())
    finally:
        reset_owner_turn(token)


def test_with_auth_off_the_eval_gateway_holds_the_owner_tool_array_without_the_calendar(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The eval stack measures the production tool set: no closed tool is lost there."""
    owner = _array(registry, True)  # auth on, the owner's turn: the production array
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    eval_array = _array(registry, False)  # auth off, nobody is the owner
    without_calendar = [d for d in owner if d["function"]["name"] not in CALENDAR]
    assert eval_array == without_calendar
    assert set(CLOSED) - {"search_logs", "measure_model_latency", "probe_services"} <= {
        d["function"]["name"] for d in eval_array
    }
    system_prompt, _, catalog = _first_call(registry)
    assert catalog is None  # the skill catalog is not narrowed either


def test_with_auth_off_the_calendar_tools_stay_owner_only(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FRE-1747: the calendar needs a verified owner, which auth off never gives."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    names = {d["function"]["name"] for d in _array(registry, False)}
    assert not names & CALENDAR
    token = _as(True)
    try:
        assert CALENDAR <= {d.name for d in registry.list_tools(revealed=None)}
    finally:
        reset_owner_turn(token)


@pytest.mark.asyncio
async def test_with_auth_off_a_closed_tool_runs_and_network_reaches_the_card(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    token = _as(False)
    try:
        ran = await _dispatch(_layer(registry, _transport()), "bash", _ARGUMENTS["bash"])
        transport = _transport()
        layer, executor = _run_python_layer(transport)
        asked = await _dispatch(layer, "run_python", {"script": "print(1)", "network": True})
    finally:
        reset_owner_turn(token)
    assert "not_available_to_identity" not in json.dumps(ran)
    assert "not_available_to_identity" not in json.dumps(asked)
    transport.request_tool_approval.assert_awaited_once()


def test_with_auth_on_a_context_with_no_identity_is_closed(registry: ToolRegistry) -> None:
    """Fail closed: nothing bound the owner mark, so the turn holds no closed tool."""
    import contextvars

    from personal_agent.owner_context import is_owner_turn, is_restricted_turn

    def _in_an_empty_context() -> tuple[bool, bool, set[str]]:
        names = {d.name for d in registry.list_tools(revealed=None)}
        return is_owner_turn(), is_restricted_turn(), names

    owner_mark, restricted, names = contextvars.Context().run(_in_an_empty_context)
    assert owner_mark is False and restricted is True
    assert not names & set(CLOSED)


def test_a_helper_run_python_of_a_second_user_has_no_network_and_names_no_closed_tool(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = SimpleNamespace(registry=registry, governance_config=load_governance_config())
    monkeypatch.setattr(sub_agent, "get_shared_tool_execution_layer", lambda: layer)
    token = _as(False)
    try:
        second = sub_agent._build_tool_defs(["run_python", "web_search"]) or []
    finally:
        reset_owner_turn(token)
    token = _as(True)
    try:
        owner = sub_agent._build_tool_defs(["run_python", "web_search"]) or []
    finally:
        reset_owner_turn(token)
    cut = next(d for d in second if d["function"]["name"] == "run_python")["function"]
    full = next(d for d in owner if d["function"]["name"] == "run_python")["function"]
    assert "network" not in cut["parameters"]["properties"]
    assert "network" in full["parameters"]["properties"]
    text = json.dumps(second)
    for form in _CLOSED_FORMS:
        assert not re.search(form, text), f"{form!r} is in the helper definitions of a second user"
