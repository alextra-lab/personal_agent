"""Sub-agent runner — executes focused inference calls.

Each sub-agent is a focused task with a constrained context slice: one LLM
call when its spec grants no tools, or a bounded tool loop (FRE-1389) when it
does — never an open-ended agent. The runner acquires a concurrency slot, runs
the inference (and any granted tool calls), and returns a SubAgentResult with
a compressed summary.

Full output goes to ES via structlog; only the summary enters
the primary agent's synthesis context.

Identity (FRE-1467)
-------------------
One ``TraceContext`` is built per sub-agent, in :func:`run_sub_agent`, and is
used both for the sub-agent's own inference call and for every tool it
dispatches. It carries the turn's ``user_id``, ``authenticated`` and
``eval_mode`` — the same five fields the primary's own context carries
(``executor.run_task``). It was formerly two separate constructions carrying
neither identity field, which put every identity-scoped tool out of a
sub-agent's reach.

A sub-agent's read is therefore now close to the primary's, though no longer equal on every
tool: FRE-1473 gave ``recall_personal_history`` a sub-agent-only parameter ceiling (see
``dispatch_tool_call``'s ``principal="sub_agent"`` argument and
``governance.sub_agent_tools.clamp_sub_agent_tool_params``), so a sub-agent's window and
turn count are capped tighter than the primary's while the read itself uses the same
identity. What identity changed, per granted tool:

- ``search_memory`` — ``MemoryService.query_claims`` and
  ``query_claims_history`` stop returning ``[]`` on their missing-identity
  guard, so the user's own ``:Claim`` rows are returned. ``query_stance_history``
  stops fail-closing on ``authenticated``; note it is scoped to the harness
  owner's ``Person {is_owner: true}`` sentinel, not to the connecting
  ``user_id`` (ADR-0098 D2/D3), so what identity unlocks there is the
  ``authenticated`` gate alone. The FRE-229 visibility filter admits ``group``
  rows and this user's ``private:`` rows to entity-match and broad-recall
  results.
- ``recall_personal_history`` — stops raising ``missing_user_id`` on every call.
  Returns the user's own past turns in the window: ``turn_id``, timestamp,
  session id, ``user_message`` and ``assistant_response`` (each capped at 400
  characters, the same bound ``search_memory`` applies to a matched turn),
  ``summary``, discussed entities, and an optional topic-match flag. The window
  and turn count are the sub-agent-only ceiling above, not the tool's own
  365-day/50-turn range — that range still applies to the primary unchanged.
- ``web_search`` — unchanged. It reads ``ctx.trace_id`` and no identity field.
- ``run_python`` — unchanged. Same: ``ctx.trace_id`` only.

See: docs/specs/COGNITIVE_ARCHITECTURE_REDESIGN_v2.md Section 4.6
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, cast
from uuid import UUID

import structlog
from pydantic import ValidationError as PydanticValidationError

from personal_agent.captains_log.capture import SubAgentCapture, write_sub_agent_capture
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.config.seshat_effort import rounds_for_turn
from personal_agent.governance.worker_read_grant import ReadGrant
from personal_agent.grounding.source_registry import RetrievedToolResult
from personal_agent.llm_client.models import (
    Dialect,
    landing_accepts_json_schema,
    landing_schema_breaks_prefix_cache,
    synthesis_retains_tools,
)
from personal_agent.llm_client.tool_call_parser import (
    BROKEN_TOOL_CALL_NOTE,
    is_only_tool_call_markup,
)
from personal_agent.llm_client.types import (
    GenerationProgress,
    LLMServerError,
    LLMTimeout,
    is_context_window_error,
)
from personal_agent.orchestrator.context_window import (
    estimate_message_tokens,
    estimate_messages_tokens,
)
from personal_agent.orchestrator.prompt_prefix import without_closed_text
from personal_agent.orchestrator.prompts import render_current_datetime_block
from personal_agent.orchestrator.run_python_audit import (
    RUN_PYTHON,
    RunPythonAudit,
    build_run_python_audit,
    in_flight_run_python_audit,
)
from personal_agent.orchestrator.skills import assemble_skill_catalog, skills_for_tools
from personal_agent.orchestrator.sub_agent_types import (
    SubAgentReportKind,
    SubAgentResult,
    SubAgentSpec,
    SubAgentStopReason,
)
from personal_agent.orchestrator.tool_dispatch import (
    announce_failed_call,
    dispatch_tool_call,
    get_shared_tool_execution_layer,
    undispatched_failure,
)
from personal_agent.orchestrator.worker_types import (
    WORKER_REPORT_RESPONSE_FORMAT,
    WORKER_REPORT_SCHEMA_NAME,
    WORKER_TYPES,
    WorkerReport,
    render_prompt_block,
    render_report_instruction,
    render_worker_report_summary,
)
from personal_agent.owner_context import is_restricted_turn
from personal_agent.probe_context import is_probe_turn
from personal_agent.telemetry import BROKEN_TOOL_CALL_REPLY
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.argument_aliases import canonical_arguments
from personal_agent.tools.contract import dispatch_error, result_tokens
from personal_agent.tools.read_skill import ReadSkillError, narrow_read_skill_definition
from personal_agent.tools.web import without_size_option

logger = structlog.get_logger(__name__)

# FRE-1389 AC-5: a sub-agent may state, in its final line, that it lacked a tool
# it needed — it never acquires the tool itself, only reports the gap. The
# expansion controller (not the sub-agent) decides whether to dispatch a
# replacement with an expanded grant. Parsed strictly (exact line prefix) so
# this stays a deterministic signal, not free-text parsing.
_TOOL_GAP_PREFIX = "TOOL_GAP:"
# Bound on how many distinct out-of-grant attempts one call records — a model
# is untrusted input here; this is a defensive cap, not an expected count.
_MAX_REFUSED_TOOL_ATTEMPTS = 10


# Marker the primary injects when proactive-memory/KG entities are in context
# (executor._render_memory_section_with_ids). Scanned in sub-agent context to answer the
# question FRE-505 exists for: "was memory/KG in the sub-agent's input?"
_MEMORY_CONTEXT_MARKER = "## Your Memory Graph"
# Per-message content preview length (mirrors executor.llm_call_messages_debug).
_CONTEXT_PREVIEW_CHARS = 200
# Cap on the digest injected into the parent's synthesis context (FRE-1379:
# shared by the success path and the killed-result path below). FRE-1387: raised
# from 2000 to a circuit breaker sized ~2x the highest full_output_chars ever
# observed (12,987) — high enough that neither the catalog-declared generation
# ceiling (~2048 tokens / ~8,000 chars) nor the now-deleted (FRE-1381)
# settings.sub_agent_max_tokens (4096 / ~16,000 chars) could ever exceed it,
# so a real sub-agent response now fits whole. It still exists as a backstop
# against a shape that has never occurred here — a tool-using sub-agent
# dumping a long tool-call transcript into its response — not to shape
# ordinary output.
_SUMMARY_CAP_CHARS = 25_000

# The base system prompt every worker type shares, byte-identical (ADR-0150 D5).
# Kept from before: the role line, "do not ask follow-up questions", and the
# TOOL_GAP sentence verbatim — `_extract_stated_tool_gap` reads the whole rest of
# the sentinel line as the name. Lines 2-4 are D5's three, verbatim. Line 5 is the
# owner's 2026-09-11 absence requirement on FRE-1493: stated neutrally, tied to
# what was tried, never encouraged. The old "respond with the requested output
# format only" and "no preamble" sentences are gone with the output format.
# Line 6 is FRE-1774 (owner decision 2026-12-03): the claim-evidence rule, not from
# ADR-0150. Its source is the false "confirmed" and "does not exist" claims of two
# owner turns that began in helper reports. It is static, so the shared prefix holds.
_CLAIM_EVIDENCE_RULE = (
    "Say that something is verified, confirmed or healthy only if a tool result in this "
    "task shows it for that exact thing. An earlier answer, also your own, is a claim to "
    "check, not evidence. Say that something does not exist, stopped or did not happen only "
    "if your query could have found it. An empty result is not proof: first check that the "
    "same query finds a known case, or read the field that holds the value. Otherwise write "
    '"not checked" or "my queries did not find it".'
)
_SUB_AGENT_SYSTEM_PROMPT = (
    "You are a focused sub-agent executing a specific sub-task. Do not ask follow-up "
    "questions.\n"
    "Do not invent missing facts, inputs, tool results, or assumptions. When the "
    "evidence is not there, say what you could not determine.\n"
    "Complete only the assigned task. Do not broaden its scope or solve the parent task.\n"
    "Only what you write in your report reaches the parent. Nothing else you read or "
    "did survives.\n"
    "When you tried and could not determine something, saying so and naming what you "
    "tried and where is a complete answer for that part. It needs no apology and no "
    "guess in its place.\n"
    f"{_CLAIM_EVIDENCE_RULE}\n"
    "You cannot request additional tools mid-task. If you cannot complete this "
    "task because you lack a specific tool, do the best you can with what you "
    "have, then end your response with a final line reading exactly "
    f'"{_TOOL_GAP_PREFIX} <tool_name>" (one tool name, no other text on that line).'
)

# ADR-0150 D3 (revising ADR-0149 move 1): the system prompt states how the budget
# works, and the task message states the number. The number varies per task by
# thoroughness level, and a per-task number here would split each type's shared
# prefix by level. FRE-1619 (owner, 2026-10-19): the last sentence tells the worker
# to spend as few rounds as the task needs. It is static, so the prefix stays shared.
_BUDGET_MECHANISM = (
    "Your task states your budget of tool rounds. A round is one reply that calls "
    "tools; it may call several tools in parallel. After each round you will be told "
    "how much budget remains. When the budget is spent, your next reply will have no "
    "tools available, and you must write your report from the results you already hold. "
    "The budget is a limit, not a target: use as few rounds as the task needs, and write "
    "your report as soon as you hold enough to complete the task."
)

# ADR-0150 D5: the task message's budget line, rendered from the task's level via
# `rounds_for_turn` (the turn's Seshat effort level, ADR-0157 D3) — never a literal, for the drift FRE-1389 AC-1
# ruled out.
_BUDGET_BLOCK_TEMPLATE = "Thoroughness: {level}. You have a budget of {n} tool round(s)."

# ADR-0150 D5: the isolation-by-partition line (Qwen Code builtin-agents.ts:376).
_SIBLING_LINE_TEMPLATE = "Other workers in this turn own: {siblings}. Stay inside your task."

# ADR-0149 D3 move 3: appended after every round's tool results, at the tail only.
# Characters are reported alongside rounds because context growth is what actually
# binds (D1), even though the enforced cap stays round-denominated.
_COUNTDOWN_TEMPLATE = (
    "Tool budget: {remaining} of {n} round(s) remaining. Absorbed so far: "
    "{chars:,} characters of tool output. Time remaining: about {seconds} s."
)

# ADR-0149 D3 move 5: the forced-synthesis instruction. The text is advice; the
# absence of callable tools is the enforcement. `{report_line}` is
# `render_report_instruction(spec.worker_type)` (ADR-0150 D5) — for a
# schema-backed worker the constrained landing call enforces shape regardless
# of this prose, but the field limits are stated here too so the model plans
# for them rather than discovering them by truncation.
_SYNTHESIS_INSTRUCTION = (
    "{opening} Do NOT call any more tools. Using only the tool results already in "
    "this conversation, write your report now. State every fact you found that "
    "answers the task, each with the source it came from. Then list what you "
    "searched for and did not find. Keep the report under 400 words. {report_line}"
)
_SYNTHESIS_OPENING_CAP = "Your tool budget is spent."
_SYNTHESIS_OPENING_RESERVE = "Your time budget is nearly spent."
_SYNTHESIS_OPENING_CONTEXT_RESERVE = "Your context window is nearly full."
_SYNTHESIS_OPENING_TRUNCATED = "Your last tool call was cut off at the token limit and was not run."
_SYNTHESIS_OPENINGS: dict[str, str] = {
    "time_reserve": _SYNTHESIS_OPENING_RESERVE,
    "context_reserve": _SYNTHESIS_OPENING_CONTEXT_RESERVE,
    "tool_call_truncated": _SYNTHESIS_OPENING_TRUNCATED,
}

# Bound on the tool arguments the ledger reproduces, per call. The ledger exists so
# the primary can re-run a query, so the arguments must survive; but they are
# model-authored and a `run_python` body has no natural size. 1,000 characters is far
# above any real search query, and a clipped value says so rather than looking whole.
_LEDGER_ARGS_CAP_CHARS = 1_000


def _extract_call_cost(response: Any) -> float:
    """Pull the per-call ``cost_usd`` from an LLM response.

    ``llm_client.respond`` returns an ``LLMResponse`` mapping carrying
    ``cost_usd`` on paid/cloud calls (``NotRequired``); the PARALLEL_INFERENCE
    path and some tests return a bare string. Both are handled (FRE-501).

    Args:
        response: The value returned by ``llm_client.respond``.

    Returns:
        The call cost in USD, or 0.0 when absent or the response is a bare string.
    """
    if isinstance(response, Mapping):
        return float(response.get("cost_usd") or 0.0)
    return 0.0


def _extract_finish_reason(response: Any) -> str | None:
    """Pull ``finish_reason`` from an LLM response (ADR-0150 D6).

    Args:
        response: The value returned by ``llm_client.respond``.

    Returns:
        The provider's finish reason, or ``None`` when absent or the response
        is a bare string.
    """
    if isinstance(response, Mapping):
        return response.get("finish_reason")
    return None


def _extract_tool_calls(response: Any) -> list[dict[str, Any]]:
    """Pull the raw ``tool_calls`` list from an LLM response.

    Args:
        response: The value returned by ``llm_client.respond``.

    Returns:
        The response's ``ToolCall`` list (each ``{id, name, arguments}``), or
        an empty list when absent or the response is a bare string.
    """
    if isinstance(response, Mapping):
        return list(response.get("tool_calls") or [])
    return []


def _build_tool_defs(tool_names: list[str]) -> list[dict[str, Any]] | None:
    """Build OpenAI-format tool definitions restricted to a granted subset.

    Args:
        tool_names: Tool names this sub-agent is granted (``SubAgentSpec.tools``).

    Returns:
        Tool definitions for exactly ``tool_names``, or ``None`` when the list
        is empty — ``None`` (not ``[]``) so ``respond()`` never receives a
        ``tools`` argument for a grant-less sub-agent, preserving today's exact
        no-tools behavior. ``read_skill``'s ``name`` enum lists only the skills
        whose tools the worker holds (ADR-0156 D9.1: a filtered skill is hidden).
    """
    if not tool_names:
        return None
    granted = set(tool_names)
    if is_probe_turn():
        # FRE-1886: a sub-agent of a probe turn holds its grants intersected with the probe list.
        granted &= set(get_shared_tool_execution_layer().governance_config.probe_tools)
    all_defs = get_shared_tool_execution_layer().registry.get_tool_definitions_for_llm(
        mode=None, include_worker_only=True, revealed=None
    )
    defs = [d for d in all_defs if d.get("function", {}).get("name") in granted]
    # FRE-2036: only the main model may ask web_search for full results. A helper sees no `size`.
    defs = without_size_option(defs)
    held = tool_names
    if is_restricted_turn():
        # FRE-2007: the registry left out the tools that are closed to this identity. The skills
        # that the helper may read are those of the tools that it holds, not of its grant. Its
        # definitions lose the owner-only arguments and the sentences that name a closed tool,
        # as the primary's do.
        held = [d["function"]["name"] for d in defs]
        defs = without_closed_text(defs, held)
    return [_with_visible_skills(d, held) for d in defs] or None


def _visible_skill_names(tool_names: list[str]) -> list[str]:
    """The skills a worker holding ``tool_names`` sees and may load (ADR-0156 D9.1)."""
    return sorted(skills_for_tools(tool_names))


def _with_visible_skills(definition: dict[str, Any], tool_names: list[str]) -> dict[str, Any]:
    """Return ``definition`` with ``read_skill`` narrowed to the visible skills (FRE-1900).

    Its ``name`` enum and the examples of its description name only those skills. Every other
    definition is returned unchanged. The registry's definition is copied, never mutated.
    """
    return narrow_read_skill_definition(definition, _visible_skill_names(tool_names))


def _normalize_tool_calls(
    raw_tool_calls: list[dict[str, Any]], round_num: int
) -> list[dict[str, Any]]:
    """Convert response-shaped tool calls into OpenAI assistant-message shape.

    Prefixes each id with the round number so ids stay unique across rounds —
    mirrors ``executor._build_assistant_tool_calls``: server-side parsers
    (e.g. ``tool_call_parser="qwen3"``) commonly regenerate ids from ``call_0``
    every round, and colliding ids across rounds would make history look
    corrupted.

    Arguments that do not parse as JSON are written as ``"{}"`` (FRE-1501).
    llama.cpp parses every history tool-call argument and answers 500 for the
    whole request when one fails, so a malformed call must not reach the next
    round. The model still learns of its mistake from the "retry" tool result,
    and the ledger keeps the raw string.

    Args:
        raw_tool_calls: ``ToolCall``-shaped dicts (``id``, ``name``, ``arguments``).
        round_num: This loop round's 1-based iteration number.

    Returns:
        OpenAI-format tool_call dicts (``id``, ``type``, ``function``, ``index``).
    """
    return [
        {
            "id": f"call_r{round_num}_{idx}_{tc['id']}"
            if tc.get("id")
            else f"call_r{round_num}_{idx}",
            "type": "function",
            "function": {
                "name": tc.get("name", ""),
                "arguments": _history_safe_arguments(str(tc.get("arguments") or "{}")),
            },
            "index": idx,
        }
        for idx, tc in enumerate(raw_tool_calls)
    ]


def _history_safe_arguments(arguments: str) -> str:
    """Return tool-call arguments that a history parser can read (FRE-1501).

    Args:
        arguments: The model's raw argument string.

    Returns:
        ``arguments`` unchanged when it parses as JSON, else ``"{}"``.
    """
    try:
        json.loads(arguments)
    except json.JSONDecodeError:
        return "{}"
    return arguments


def _resolve_effective_timeout(spec: SubAgentSpec, llm_client: Any) -> float:
    """Resolve the ONE generation budget this sub-agent call uses (ADR-0145 D1).

    The budget belongs to the role, and the client already holds the role's effective
    definition, so the client is asked for it rather than a setting being read here.
    The number is resolved once and used twice: the outer deadline is sized from it
    (:func:`_effective_hard_deadline`), and it is handed back down to the client as
    ``timeout_s`` for the inner call. Resolving it separately at each use is the
    two-sources-of-truth condition FRE-1444 exists to remove. D1 sketched the second use
    as omitting ``timeout_s`` and letting the client re-derive the value; only the local
    dispatch branch does that, so it is passed explicitly instead — see
    :func:`_run_tool_loop`'s ``effective_timeout`` argument for the full reasoning.

    Args:
        spec: The sub-agent specification.
        llm_client: The client this sub-agent dispatches through.

    Returns:
        The generation budget in seconds.

    Raises:
        ValueError: When neither the spec nor the client names a budget. Every
            factory-built client carries a definition and therefore names one, so this
            is an unconfigurable sub-agent rather than a routine fallback — inventing a
            number here would restore the defect.
    """
    if spec.timeout_seconds is not None:
        return float(spec.timeout_seconds)
    declared = getattr(llm_client, "default_timeout_seconds", None)
    if declared is None:
        raise ValueError(
            "sub-agent has no generation budget: the spec names none and "
            f"{type(llm_client).__name__} declares no default_timeout_seconds "
            "(ADR-0145 D1)."
        )
    return float(declared)


def _effective_hard_deadline(spec: SubAgentSpec, effective_timeout: float) -> float:
    """Compute the tool loop's overall ``wait_for`` deadline (FRE-1389).

    The single-call sizing is the generation budget plus
    ``settings.worker_queue_absorption_seconds``. Deriving it, rather than reading a
    fixed number, is what keeps the declared queue-wait allowance intact for any
    binding value (ADR-0145 D1): a fixed 85 against a 90s role budget gives
    ``max(85, 90) = 90``, which collapses the net onto the generation timeout and makes
    it inert.

    That single-call budget is sized for ONE inference call. A genuinely multi-round
    tool-using sub-agent would otherwise be killed by it well before ever reaching its
    own ``sub_agent_max_tool_iterations`` cap (AC-2's "explicit, distinct terminal
    state" would then rarely fire in practice). When the spec grants no tools, no
    multi-round loop can occur, so the single-call sizing applies unscaled.

    Args:
        spec: The sub-agent specification.
        effective_timeout: The generation budget resolved by
            :func:`_resolve_effective_timeout`.

    Returns:
        The deadline in seconds to pass to the outer ``asyncio.wait_for``.
    """
    # `is not None`, not `or`: an explicit 0.0 means "no absorption margin, just the
    # generation budget" — which the max() below then floors correctly. Falling through
    # on 0.0 would silently grant the caller 25s MORE than it asked for.
    single_call_deadline = max(
        spec.hard_deadline_seconds
        if spec.hard_deadline_seconds is not None
        else effective_timeout + settings.worker_queue_absorption_seconds,
        effective_timeout,
    )
    if not spec.tools:
        return single_call_deadline
    # `+ 1` for the forced-synthesis call (ADR-0149 D3 move 5). Before it, a capped
    # worker's last inference WAS one of the N rounds, so N budgets sized the loop
    # exactly. Now the loop makes at most N rounds AND one call that writes the
    # report, so a net sized at N would be guaranteed to cut the very call this
    # ADR adds — and the landing reserve, which asks for `mean_round + one budget`
    # of headroom, would fire before the first round rather than near the end.
    # This is the derived safety net, not one of the three values AC-8 protects:
    # the round cap, the role's generation budget and the turn budget are
    # unchanged, and `max_deadline_seconds` still shrinks this via min() so a
    # fan-out can never outlive its turn.
    return max(
        single_call_deadline,
        effective_timeout * (settings.sub_agent_max_tool_iterations + 1),
    )


def _resolve_deployment_context_length(llm_client: Any) -> int | None:
    """This deployment's catalog context window, or ``None`` when undeclared (FRE-1522).

    ``llm_client`` is typed ``Any`` throughout this module (see
    :func:`_resolve_synthesis_dialect`): it is not always a real client — the
    PARALLEL_INFERENCE path and every test double pass something else, and a bare
    ``AsyncMock()`` answers ``model_def`` with an auto-generated child mock rather
    than raising or returning ``None``. The ``isinstance`` check is what actually
    guards against that: a client built without a catalog definition (a direct
    construction outside the factory) or a mock with no ``model_def`` set both
    resolve here to ``None``, which both the context reserve and the landing trim
    read as "inactive" rather than inventing a number.

    Args:
        llm_client: The client this sub-agent dispatches through.

    Returns:
        The resolved deployment's ``context_length``, or ``None``.
    """
    model_def = getattr(llm_client, "model_def", None)
    context_length = getattr(model_def, "context_length", None)
    return context_length if isinstance(context_length, int) else None


def _client_text_attribute(llm_client: object, name: str) -> str | None:
    """Read a text attribute that a client declares, or ``None`` (FRE-1801).

    A test double answers any name with a mock, so only a real string counts.

    Args:
        llm_client: The client this sub-agent dispatches through.
        name: The attribute name, for example ``provider``.

    Returns:
        The attribute when it is a string, else ``None``.
    """
    value = getattr(llm_client, name, None)
    return value if isinstance(value, str) else None


def _log_broken_tool_call_reply(
    llm_client: object,
    spec: SubAgentSpec,
    state: _ToolLoopState,
    trace_id: str,
    session_id: str | None,
    *,
    content_length: int,
) -> None:
    """Count one helper reply that held only unreadable tool-call text, and log it (FRE-1801).

    The content never reaches the log.

    Args:
        llm_client: The client this sub-agent dispatches through.
        spec: The sub-agent specification.
        state: The loop accumulator. ``broken_tool_call_replies`` goes up by one.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
        content_length: Length of the broken reply, in characters.
    """
    state.broken_tool_call_replies += 1
    logger.warning(
        BROKEN_TOOL_CALL_REPLY,
        deployment=_client_text_attribute(llm_client, "model_key"),
        provider=_client_text_attribute(llm_client, "provider"),
        model_role=spec.model_role.value,
        attempt=state.broken_tool_call_replies,
        content_length=content_length,
        worker="sub_agent",
        tool_iterations=state.tool_iterations,
        trace_id=trace_id,
        session_id=session_id,
    )


def _landing_max_tokens(llm_client: Any) -> int:
    """The token ceiling for a landing call (FRE-1522, ADR-0149/0150's own incident).

    ``min(role_max_tokens, settings.sub_agent_landing_max_tokens)`` — the role's own
    declared ceiling (the ``sub_agent`` binding's ``max_tokens: 8192``,
    ``config/model_roles.yaml``, merged onto ``llm_client.model_def`` by
    ``resolve_role_target``) capped further by the landing-specific setting. Deliberately
    reads the ROLE's ceiling, not ``spec.max_tokens`` — the round calls keep using
    ``spec.max_tokens`` unchanged; only the landing, which ADR-0150 D1 treats as
    schema-bounded regardless of what the rounds were sized for, is tightened here.

    Args:
        llm_client: The client this sub-agent dispatches through.

    Returns:
        The landing call's ``max_tokens``. ``settings.sub_agent_landing_max_tokens``
        alone when the client declares no role ceiling (direct construction, or a
        test double with no ``model_def`` set).
    """
    model_def = getattr(llm_client, "model_def", None)
    role_max_tokens = getattr(model_def, "max_tokens", None)
    if isinstance(role_max_tokens, int):
        return min(role_max_tokens, settings.sub_agent_landing_max_tokens)
    return settings.sub_agent_landing_max_tokens


def _extract_prompt_tokens(response: Any) -> int | None:
    """Pull the real, provider-reported ``usage.prompt_tokens`` from an LLM response.

    Mirrors ``executor.py``'s identical ``last_prompt_tokens`` reading
    (``response.get("usage", {}).get("prompt_tokens", 0)``, guarded truthy so a
    response that omits usage never clobbers a good prior reading with 0) — this is
    the sub-agent tool loop's own copy of that pattern, feeding the context reserve's
    estimate (:func:`_estimate_next_prompt_tokens`) instead of a status-bar meter.

    Args:
        response: The value returned by ``llm_client.respond``.

    Returns:
        The reported prompt token count, or ``None`` when the response is not a
        mapping, carries no usage, or the value is not a positive int.
    """
    if not isinstance(response, Mapping):
        return None
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        return None
    prompt_tokens = usage.get("prompt_tokens")
    if isinstance(prompt_tokens, int) and prompt_tokens > 0:
        return prompt_tokens
    return None


def _estimate_added_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate the prompt tokens that ``messages`` add on top of a measured prompt (FRE-1921).

    The same estimate as :func:`~personal_agent.orchestrator.context_window.estimate_messages_tokens`,
    except that a tool-result message counts at least one token per 3 characters. The tiktoken
    estimate reads web-search text at about 4 characters per token where the model tokenizes
    it at about 3, and a round's tool results are the largest part of what a round adds. Both
    the context reserve and the landing trim use this, so they cannot disagree about it.

    Args:
        messages: The messages added since the last measured round.

    Returns:
        The estimated token count, never below the tiktoken estimate.
    """
    total = 0
    for message in messages:
        tokens = estimate_message_tokens(message)
        content = message.get("content")
        if message.get("role") == "tool" and isinstance(content, str):
            tokens = max(tokens, -(-len(content) // 3))
        total += tokens
    return total


def _estimate_next_prompt_tokens(state: "_ToolLoopState") -> int:
    """Estimate the prompt size the NEXT round call would send (FRE-1522).

    The last round's real, provider-reported ``usage.prompt_tokens`` plus a token
    estimate of the messages appended since (the countdown, the prior round's
    assistant/tool messages) — real measurement for the bulk of the prompt, estimate
    only for the delta. Falls back to estimating the whole message list when no
    round has completed yet (or the client's response never carried usage).

    Args:
        state: The loop accumulator.

    Returns:
        The estimated prompt token count for the next round.
    """
    if state.last_round_prompt_tokens is not None:
        return state.last_round_prompt_tokens + _estimate_added_tokens(
            state.messages[state.last_round_message_count :]
        )
    return _estimate_added_tokens(state.messages)


def _trim_for_landing(
    messages: list[dict[str, Any]],
    max_tokens: int,
    context_length: int | None,
    *,
    measured_prompt_tokens: int | None = None,
    measured_message_count: int = 0,
    tools_tokens: int = 0,
) -> tuple[list[dict[str, Any]], int, int]:
    """Stub oldest tool-result contents until the landing prompt fits (FRE-1522, FRE-1921).

    Best-effort, not a guarantee: it stops once every droppable tool result is
    stubbed, even if the estimate still exceeds ``context_length`` (the protected
    messages alone are too large, or there are no tool results to drop at all). A
    landing call that still overflows after this is caught by the round-call/landing
    exception handling instead
    (:func:`~personal_agent.llm_client.types.is_context_window_error`,
    ``_write_landing_report``'s own ``except Exception``) — this function's job is
    only to make the common case (absorbed tool output dominates the prompt) fit.

    Never touches the system prompt or the task message — both are structurally safe
    without an index: only ``role == "tool"`` messages are ever stubbed, and the
    system/task messages are never that role (``run_sub_agent`` builds them as
    ``system``/``user``). Never touches the newest tool result either, so the model
    always sees at least the most recent thing it just did. Never touches a
    ``read_skill`` result: a loaded skill stays loaded for the task (ADR-0156 D2.4).

    The estimate has the same baseline as the context reserve
    (:func:`_estimate_next_prompt_tokens`, FRE-1921): the server-reported prompt size of
    the last round (it covers the system prompt, the history and the ``tools`` array that
    round sent), plus an estimate of the messages added since, minus the
    estimate of each result this function stubs. An estimate of the whole list reads
    web-search text at about 4 characters per token where the model tokenizes it at about
    3, and leaves out the ``tools`` array, so it called a prompt that the server measured
    over the window a fit (trace dd68bc0c). The added messages are counted by
    :func:`_estimate_added_tokens`, which floors a tool result at 1 token per 3 characters.
    A stub is credited only with the tiktoken estimate of what it removes, never with the
    floor, so a stub never takes off more than the estimate of its tokens. When there
    is no measurement, the whole list is estimated and ``tools_tokens`` is added.

    Args:
        messages: The full message list a landing call would otherwise send.
        max_tokens: The landing call's own ``max_tokens`` (reserved as output room).
        context_length: The deployment's catalog context window, or ``None`` when
            undeclared — the trim is a no-op in that case, the same "inactive"
            reading :func:`_resolve_deployment_context_length` documents.
        measured_prompt_tokens: The last round's server-reported ``prompt_tokens``, or
            ``None`` when no round reported one.
        measured_message_count: How many of ``messages`` that measurement covers. A count
            past the end of the list voids the measurement.
        tools_tokens: The token estimate of the ``tools`` array the landing call keeps.
            Used only without a measurement: a measured round already sent that array.

    Returns:
        A tuple of (message list, tool results dropped, characters dropped). The
        SAME input list object is returned only for the two no-op cases
        (``context_length`` is ``None``, or there are no tool messages at all);
        every other case — including "already fits, nothing was actually stubbed"
        — returns a shallow copy, since a copy is made before the fit is checked.
    """
    if context_length is None:
        return messages, 0, 0
    tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if not tool_indices:
        return messages, 0, 0
    # Every tool result except the newest, and never a skill body or file: a worker's
    # messages are one task, so every read_skill result is this turn's (ADR-0156 D2.4).
    droppable = [i for i in tool_indices[:-1] if messages[i].get("name") != "read_skill"]
    trimmed = list(messages)
    if measured_prompt_tokens is not None and 0 <= measured_message_count <= len(messages):
        prompt_tokens = measured_prompt_tokens + _estimate_added_tokens(
            messages[measured_message_count:]
        )
    else:
        prompt_tokens = _estimate_added_tokens(messages) + tools_tokens
    dropped_results = 0
    dropped_chars = 0
    for i in droppable:
        if prompt_tokens + max_tokens <= context_length:
            break
        original = trimmed[i]
        content = str(original.get("content") or "")
        tool_name = str(original.get("name") or "tool")
        stub = {
            **original,
            "content": (
                f"[stubbed: {tool_name} result, {len(content):,} chars, dropped to fit the landing]"
            ),
        }
        prompt_tokens -= estimate_messages_tokens([original]) - estimate_messages_tokens([stub])
        trimmed[i] = stub
        dropped_results += 1
        dropped_chars += len(content)
    return trimmed, dropped_results, dropped_chars


def _extract_stated_tool_gap(content: str) -> tuple[str, str | None]:
    """Strip a trailing ``TOOL_GAP: <name>`` sentinel line from a response.

    Args:
        content: The sub-agent's final text response.

    Returns:
        A tuple of (content with the sentinel line removed, the stated tool
        name or ``None`` if no sentinel line was present). Only the LAST line
        is checked — a strict, deterministic parse (FRE-1389 AC-5), not a
        free-text scan.
    """
    lines = content.rstrip().splitlines()
    if not lines:
        return content, None
    last = lines[-1].strip()
    if not last.startswith(_TOOL_GAP_PREFIX):
        return content, None
    name = last[len(_TOOL_GAP_PREFIX) :].strip()
    if not name:
        return content, None
    remainder = "\n".join(lines[:-1]).rstrip()
    return remainder, name


def _summarize_input_context(system_content: str, spec: SubAgentSpec) -> dict[str, Any]:
    """Build the structured input-context breakdown for an audit record (FRE-505).

    Answers "what was this sub-agent fed?" from ``spec`` alone (always available,
    even on the timeout/cancel/exception paths). Detects whether proactive-memory/
    KG content reached the sub-agent context — by current design memory is injected
    only into the *primary* system prompt, so this is typically ``False``, which is
    itself the answer the ticket asks for.

    Args:
        system_content: The fully-built sub-agent system prompt (base + skill catalog).
        spec: The sub-agent specification.

    Returns:
        A mapping with system/skill/context sizes, a per-message breakdown
        (``role``/``chars``/``content_preview``), and ``memory_in_context``.
    """
    context_messages: list[dict[str, Any]] = []
    context_chars = 0
    memory_in_context = False
    for msg in spec.context:
        content = str(msg.get("content") or "")
        context_chars += len(content)
        if _MEMORY_CONTEXT_MARKER in content:
            memory_in_context = True
        context_messages.append(
            {
                "role": str(msg.get("role") or ""),
                "chars": len(content),
                "content_preview": content[:_CONTEXT_PREVIEW_CHARS],
            }
        )
    return {
        "system_prompt_chars": len(system_content),
        # The field keeps its name (an ES template field); it records the skill catalog.
        "skill_index_block_chars": len(_worker_skill_catalog(spec)),
        "context_message_count": len(spec.context),
        "context_chars": context_chars,
        "context_messages": context_messages,
        "memory_in_context": memory_in_context,
    }


def _emit_sub_agent_capture(
    result: SubAgentResult,
    spec: SubAgentSpec,
    context_breakdown: dict[str, Any],
    trace_id: str,
    session_id: str | None,
    eval_mode: bool = False,
    rounds: list[dict[str, Any]] | None = None,
) -> None:
    """Build and write the per-sub-agent audit record (FRE-505), best-effort.

    The record is written unconditionally — including eval runs (FRE-523), which
    accidentally aligned with the new uniform contract — and carries ``eval_mode``
    so eval-derived sub-agent activity stays identifiable.

    Args:
        result: The terminal sub-agent result (success, timeout, error, or cancel).
        spec: The sub-agent specification.
        context_breakdown: Output of :func:`_summarize_input_context`.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
        eval_mode: True when the parent turn originated from an eval run (FRE-523).
        rounds: Per-tool-call record — round, tool, argument size, result size and
            the round's wall-clock (ADR-0149 D5). This is the evidence a proposal
            to raise any of the three limits must cite; a proposal without it
            fails that ADR's own bar. ``None`` normalizes to an empty list.
    """
    full_output_chars = len(result.full_output)
    digest_chars = len(result.summary)
    truncation_ratio = digest_chars / full_output_chars if full_output_chars else 0.0
    capture = SubAgentCapture(
        trace_id=trace_id,
        session_id=session_id,
        task_id=str(result.task_id),
        timestamp=datetime.now(timezone.utc),
        spec_task=spec.task,
        mode=spec.mode.value,
        model_role=spec.model_role.value,
        max_tokens=spec.max_tokens,
        thoroughness=spec.thoroughness,
        tools_granted=list(spec.tools),
        tools_denied=list(result.denied_tools),
        tools_used=result.tools_used,
        skills_loaded=list(result.skills_loaded),
        tool_iterations=result.tool_iterations,
        tool_result_chars_absorbed=result.tool_result_chars_absorbed,
        refused_tool_attempts=list(result.refused_tool_attempts),
        stated_tool_gap=result.stated_tool_gap,
        narrative_synthesized=result.narrative_synthesized,
        stop_reason=result.stop_reason,
        report_kind=result.report_kind,
        finish_reason=result.finish_reason,
        report_schema=result.report_schema,
        findings_dropped_invalid_source=result.findings_dropped_invalid_source,
        rounds=rounds if rounds is not None else [],
        full_output=result.full_output,
        full_output_chars=full_output_chars,
        injected_digest=result.summary,
        digest_chars=digest_chars,
        truncation_ratio=truncation_ratio,
        success=result.success,
        error=result.error,
        duration_ms=result.duration_ms,
        cost_usd=result.cost_usd,
        tokens_generated=result.tokens_generated,
        elapsed_generation_ms=result.elapsed_generation_ms,
        eval_mode=eval_mode,
        **context_breakdown,
    )
    write_sub_agent_capture(capture)


def _warn_if_clipped(result: SubAgentResult, trace_id: str, session_id: str | None) -> None:
    """Log a WARNING when the digest cap actually clipped this result (FRE-1387).

    ``full_output_chars``/``digest_chars``/``truncation_ratio`` were already
    computed and logged at INFO on every terminal path (FRE-505) — and nothing
    consumed them, which is how 60% of sub-agent output went silently
    discarded for three months. This gives a clip its own WARNING-level event
    name, so it is picked up by :data:`personal_agent.telemetry.error_monitor.
    WARNING_EVENT_ALLOWLIST` and surfaced through the ADR-0056 error-pattern
    scan instead of requiring someone to read raw INFO logs to notice it.

    Args:
        result: The terminal sub-agent result to check.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
    """
    if result.report is not None:
        # ADR-0150 D1: `summary` is a deliberate rendering of `report`, not a
        # truncation of `full_output` (the validated JSON) — the two differ by
        # design on a synthesized schema-backed landing, and comparing their
        # lengths here would misfire on every one.
        return
    full_output_chars = len(result.full_output)
    digest_chars = len(result.summary)
    if digest_chars >= full_output_chars:
        return
    logger.warning(
        "sub_agent_output_clipped",
        task_id=str(result.task_id),
        trace_id=trace_id,
        session_id=session_id,
        full_output_chars=full_output_chars,
        digest_chars=digest_chars,
        discarded_chars=full_output_chars - digest_chars,
        truncation_ratio=digest_chars / full_output_chars if full_output_chars else 0.0,
        cap_chars=_SUMMARY_CAP_CHARS,
    )


def _warn_if_narrative_synthesized(
    result: SubAgentResult, trace_id: str, session_id: str | None
) -> None:
    """Log a WARNING when a capped worker's report is a synthesized fallback (FRE-1399).

    Mirrors :func:`_warn_if_clipped`'s shape for the digest-cap case: the flag
    alone distinguishes "this worker found nothing" from "this worker did
    work and could not report it" (AC-4), and this gives that distinction its
    own WARNING-level event so it is visible without comparing
    ``tool_result_chars_absorbed`` against ``summary`` by hand (AC-3).

    Args:
        result: The terminal sub-agent result to check.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
    """
    if not result.narrative_synthesized:
        return
    logger.warning(
        "sub_agent_iteration_cap_narrative_synthesized",
        task_id=str(result.task_id),
        trace_id=trace_id,
        session_id=session_id,
        tool_iterations=result.tool_iterations,
        tool_result_chars_absorbed=result.tool_result_chars_absorbed,
    )


def _resolve_synthesis_dialect(llm_client: Any, role: Any) -> "Dialect | None":
    """Resolve the client's dialect for the forced-synthesis call, or ``None``.

    Defensive on purpose. ``llm_client`` is typed ``Any`` throughout this module
    and is not always a ``LiteLLMClient``: the PARALLEL_INFERENCE path and every
    test double pass something else, and an ``AsyncMock`` answers *any* attribute
    with a coroutine factory. Handing that straight to
    :func:`~personal_agent.llm_client.models.synthesis_retains_tools` raises a
    ``KeyError`` out of the worker, turning a capped worker into a crashed one —
    the exact opposite of what ADR-0149 is for.

    Anything that is not a real :class:`Dialect` resolves to ``None``, which
    :func:`synthesis_retains_tools` turns into the cache-preserving form with a
    WARNING. That is the safe direction: keeping the tools costs nothing on a
    provider that would have tolerated either form.

    Args:
        llm_client: The client this sub-agent dispatches through.
        role: The model role this worker runs as.

    Returns:
        The resolved dialect, or ``None`` when the client does not implement the
        seam, raises, or answers with something that is not a dialect.
    """
    resolver = getattr(llm_client, "dialect_for_role", None)
    if resolver is None:
        return None
    try:
        resolved = resolver(role)
    except Exception as exc:
        logger.warning("synthesis_dialect_lookup_failed", error=str(exc))
        return None
    if isinstance(resolved, Dialect):
        return resolved
    if inspect.iscoroutine(resolved):
        # Close it rather than leave an un-awaited coroutine behind.
        resolved.close()
    return None


def _terminal_error(outcome: "_ToolLoopOutcome", state: "_ToolLoopState") -> str:
    """Describe a non-successful loop outcome for ``SubAgentResult.error``.

    Args:
        outcome: The loop's terminal outcome.
        state: The loop accumulator, for the round count.

    Returns:
        A short human-readable reason naming the path and what was reported.
    """
    if outcome.stop_reason == "cap":
        return (
            f"tool iteration limit reached after {state.tool_iterations} rounds "
            f"(report: {outcome.report_kind})"
        )
    return f"stopped: {outcome.stop_reason} (report: {outcome.report_kind})"


def _worker_skill_catalog(spec: SubAgentSpec) -> str:
    """The worker's skill catalog: the skills whose tools it holds (ADR-0156 D9.1).

    Empty when the worker does not hold ``read_skill`` (for example in ALERT or DEGRADED,
    where a worker holds no tool): a catalog it cannot load from is noise.

    Args:
        spec: The sub-agent specification. ``spec.tools`` is the granted list.

    Returns:
        The catalog block, or an empty string.
    """
    if "read_skill" not in spec.tools:
        return ""
    return assemble_skill_catalog(spec.tools)


def _build_sub_agent_system_prompt(spec: SubAgentSpec) -> str:
    """Build the worker's system prompt: base, budget mechanism, type block, skills (ADR-0150 D5).

    A function of the worker's type, ``settings.sub_agent_researcher_min_search_rounds``
    (a process constant, 0 by default: FRE-1561) and the skill catalog of the tools the
    worker holds (ADR-0156 D9.1). The granted tools depend only on the type and the mode,
    and the catalog only on them and the skill files. Nothing per-task is rendered here —
    not the date (ADR-0149 move 2), not the round budget (ADR-0150 D3), not the files a task
    names (ADR-0156 D9.4) — so every worker of one type has the same system bytes across a
    fan-out, across turns and across thoroughness levels (ADR-0150's revision of ADR-0149
    AC-4a).

    Args:
        spec: The sub-agent specification. Its ``worker_type`` selects the type
            block; its skill catalog, when it holds ``read_skill``, is appended last.

    Returns:
        The complete system prompt.
    """
    parts = [_SUB_AGENT_SYSTEM_PROMPT, _BUDGET_MECHANISM]
    type_block = render_prompt_block(
        spec.worker_type, settings.sub_agent_researcher_min_search_rounds
    )
    if type_block:
        parts.append(type_block)
    catalog = _worker_skill_catalog(spec)
    if catalog:
        parts.append(catalog.rstrip("\n"))
    return "\n\n".join(parts)


# ADR-0156 D9.4: the task message names the files the worker may read. Only the
# structured read_paths grant a file; this line tells the worker which ones it got.
_READ_GRANT_LINE_TEMPLATE = "Files you may read with the read tool: {files}."

# FRE-1779: a helper does not hear the primary's deployment context, so it is told where
# Seshat's code is (any file under /app/src is readable, FRE-1778). Production only, as the
# executor gates its deployment-context block: only the gateway image has /app/src.
_DEPLOYED_CODE_LINE = "Seshat's deployed code is at /app/src and is readable with `read`."


def _build_task_message(
    spec: SubAgentSpec,
    trace_id: str,
    session_id: str | None,
    read_grant: ReadGrant | None = None,
) -> str:
    """Build the worker's task user message (ADR-0149 move 2, ADR-0150 D5).

    Everything per-task lives here rather than in the system prompt, which is
    shared per type: the turn's date (on 2026-09-10 a worker with no date spent
    all five of its rounds searching 2025 events), the sibling line, the
    task's round budget, the files the task names (ADR-0156 D9.4), and, in production
    for a worker that holds ``read``, where Seshat's deployed code is (FRE-1779).

    Args:
        spec: The sub-agent specification.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
        read_grant: The task's file grant. A grant that holds a file adds a line naming the
            granted real paths. ``None`` or an empty grant adds nothing.

    Returns:
        The task message content.
    """
    lines = [
        f"Task: {spec.task}",
        _SIBLING_LINE_TEMPLATE.format(siblings=", ".join(spec.sibling_tasks) or "none"),
        _BUDGET_BLOCK_TEMPLATE.format(
            level=spec.thoroughness, n=rounds_for_turn(spec.thoroughness)
        ),
        render_report_instruction(spec.worker_type),
    ]
    if read_grant is not None and read_grant.files:
        files = ", ".join(f.real_path for f in read_grant.files)
        lines.insert(1, _READ_GRANT_LINE_TEMPLATE.format(files=files))
    if "read" in spec.tools and settings.environment == Environment.PRODUCTION:
        lines.insert(1, _DEPLOYED_CODE_LINE)
    body = "\n".join(lines)
    if spec.turn_started_at is None:
        # A caller outside a turn. The block is omitted rather than a date being
        # invented from `now`, which would silently differ from the turn's own
        # instant on every other model call this turn makes.
        logger.warning(
            "sub_agent_no_turn_timestamp",
            task=spec.task,
            trace_id=trace_id,
            session_id=session_id,
        )
        return body
    datetime_block = render_current_datetime_block(
        spec.turn_started_at,
        spec.turn_place,
        get_location_available=settings.location_enabled and "get_location" in spec.tools,
    )
    return f"{datetime_block}\n\n{body}"


def _killed_result(
    task_id: uuid.UUID,
    spec: SubAgentSpec,
    duration_ms: float,
    state: "_ToolLoopState",
    error: str,
    stop_reason: SubAgentStopReason,
    why: str,
) -> SubAgentResult:
    """Build a SubAgentResult for a sub-agent that never returned (FRE-1379).

    FRE-1379 recovered the streaming client's in-flight fragment here, so a
    killed worker stopped reporting the empty ``digest_chars=0,
    full_output_chars=0`` record. ADR-0149 finds that insufficient and replaces
    the fragment with the ledger: on 2026-09-10 two OVH workers died on the
    90 s per-call timeout after 6 and 15 successful searches and reported zero
    characters each, because the fragment was empty — the call that died was a
    *tool* call, not a writing call, so there was nothing to recover.

    The fragment is not discarded. It is quoted inside the ledger, under
    "Partial text from the interrupted call", alongside the queries the worker
    made and the sizes of what they returned.

    Shared by the outer hard-deadline timeout, a global dispatch cancellation,
    and any unexpected exception — all the same "killed with whatever state was
    accumulated" shape, just different triggers.

    Args:
        task_id: This sub-agent invocation's identifier.
        spec: The sub-agent specification.
        duration_ms: Wall-clock time since spawn.
        state: The loop accumulator, holding every completed round's activity.
        error: Human-readable reason, distinguishing which budget fired.
        stop_reason: The declared terminal path.
        why: A short clause completing "no model-written report was possible
            because …".

    Returns:
        A failed SubAgentResult whose content is the ledger.
    """
    partial = state.progress.content
    ledger = _build_ledger(state, stop_reason, why, partial)
    elapsed_generation_ms = (
        (time.monotonic() - state.progress.generation_started_monotonic) * 1000
        if state.progress.generation_started_monotonic is not None
        else None
    )
    return SubAgentResult(
        task_id=task_id,
        spec_task=spec.task,
        summary=ledger[:_SUMMARY_CAP_CHARS],
        full_output=ledger,
        tools_used=state.tools_used,
        token_count=0,
        # From what the MODEL generated, never from the ledger: the ledger is
        # deterministic text this function wrote, and counting it as generation
        # would inflate every killed worker's figure.
        tokens_generated=len(partial.split()) if partial else 0,
        elapsed_generation_ms=elapsed_generation_ms,
        duration_ms=duration_ms,
        success=False,
        error=error,
        cost_usd=state.cost_usd,
        denied_tools=spec.denied_tools,
        tool_iterations=state.tool_iterations,
        tool_result_chars_absorbed=state.tool_result_chars_absorbed,
        refused_tool_attempts=tuple(dict.fromkeys(state.refused_tool_attempts)),
        stop_reason=stop_reason,
        report_kind="ledger",
        narrative_synthesized=True,
        skills_loaded=tuple(state.skills_loaded),
    )


@dataclass(frozen=True)
class _ToolCallRecord:
    """One dispatched, refused or malformed tool call, for the ledger (ADR-0149 D3).

    Holds the call's arguments and the SIZE of its result, never the result body.
    That asymmetry is the point: the queries are what make a ledger actionable —
    the primary can re-run one — while the raw results are exactly what context
    isolation exists to keep out of the parent's synthesis context (FRE-1389 AC-4).
    The one exception is ``audit``, a ``run_python`` call's code and output (FRE-1419).
    It goes into the audit record only, through :meth:`_ToolLoopState.capture_rounds`.
    The ledger and every log line read the fields above and never ``audit``.

    Attributes:
        round_num: The 1-based round this call belonged to.
        tool: The tool name the model asked for, whether or not it was dispatched.
        arguments: The raw argument string, clipped at
            :data:`_LEDGER_ARGS_CAP_CHARS` with an explicit marker.
        result_chars: Length of the tool-role content fed back to the model.
        wall_s: Wall-clock of the whole round this call belonged to, back-filled
            when the round closes. ``None`` while the round is still open, which
            is how a kill mid-round is distinguishable from a completed one.
        finish_reason: The generating round's own ``finish_reason`` (ADR-0150 D6),
            stamped onto every tool call dispatched, refused or malformed in that
            round — one inference call may carry several tool calls, and all of
            them share its provider-declared stop.
        audit: For a ``run_python`` call, its code and output (FRE-1419). ``None`` for
            every other tool.
    """

    round_num: int
    tool: str
    arguments: str
    result_chars: int
    wall_s: float | None = None
    finish_reason: str | None = None
    audit: RunPythonAudit | None = None


@dataclass
class _ToolLoopState:
    """Mutable tool-loop accumulator, external to the loop coroutine's own frame.

    A cancellation mid-loop (the outer hard-deadline ``wait_for``, FRE-1379)
    destroys the cancelled coroutine's local frame — exactly why
    ``GenerationProgress`` exists for the single-call case. This extends the
    same pattern across a multi-round loop (FRE-1389): every completed
    round's activity lands here as it happens, so a kill mid-round still
    reports every prior round's cost/tools/chars, not just the in-flight one.
    ADR-0149 extends it once more, to the per-round record the ledger is built
    from and the per-round wall-clock the landing reserve is sized against.
    """

    messages: list[dict[str, Any]]
    tools_used: list[str] = field(default_factory=list)
    tool_iterations: int = 0
    tool_result_chars_absorbed: int = 0
    refused_tool_attempts: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    progress: GenerationProgress = field(default_factory=GenerationProgress)
    # FRE-1399: every round's own assistant text (including the round that trips the
    # iteration cap), so a capped worker's report is never limited to just that one
    # round's completion — which is frequently empty when a tool-call round carries
    # no accompanying text. Only non-whitespace text is kept (see _run_tool_loop).
    round_texts: list[str] = field(default_factory=list)
    # ADR-0149 D3: the ledger's raw material, and the reserve's clock.
    tool_calls: list[_ToolCallRecord] = field(default_factory=list)
    round_wall_s: list[float] = field(default_factory=list)
    # FRE-442: every successful dispatch, so the parent turn can admit a finding's
    # source_url only when one of these returned it (ADR-0138 D2).
    retrieved: list[RetrievedToolResult] = field(default_factory=list)
    # FRE-1522: the context reserve's own clock, mirroring round_wall_s's role for
    # the time reserve. `last_round_prompt_tokens` is the real, provider-reported
    # usage.prompt_tokens of the most recently completed round; `last_round_message_count`
    # is len(state.messages) at that same moment (before that round's own assistant/tool/
    # countdown messages were appended), so `_estimate_next_prompt_tokens` can add a token
    # estimate of just the messages appended since, rather than re-estimating the whole
    # history on every round.
    last_round_prompt_tokens: int | None = None
    last_round_message_count: int = 0
    # FRE-1921: the most tokens one round has added to the prompt, measured by the server as
    # the difference between two consecutive rounds' `usage.prompt_tokens`. The context
    # reserve adds it to the current estimate, so it fires one round before the window.
    largest_round_tokens: int = 0
    # FRE-1607 B3: the skills whose body read_skill returned to this worker, in load order.
    skills_loaded: list[str] = field(default_factory=list)
    # FRE-1419: the run_python call that is in flight (dispatched, not yet absorbed). It
    # stays out of `tool_calls` so the ledger does not list a call that has no result;
    # `capture_rounds` writes it, so a worker killed mid-call still records its code.
    in_flight: _ToolCallRecord | None = None
    # FRE-1801: replies that held only a tool call as unreadable text. The first one returns to
    # the worker once, with a note. A second one ends the worker as a failed landing.
    broken_tool_call_replies: int = 0

    def mean_round_s(self, fallback: float) -> float:
        """Mean wall-clock of the rounds completed so far in this worker.

        Args:
            fallback: The conservative estimate to use before any round has
                completed — the generation budget, which is the most a single
                round's inference can cost.

        Returns:
            The measured mean, or ``fallback`` when nothing is measured yet.
        """
        if not self.round_wall_s:
            return fallback
        return sum(self.round_wall_s) / len(self.round_wall_s)

    def close_round(self, wall_s: float) -> None:
        """Record a completed round's wall-clock and stamp it onto that round's calls.

        Args:
            wall_s: Wall-clock of the round, from the start of its inference call
                to the end of its tool execution.
        """
        self.round_wall_s.append(wall_s)
        self.tool_calls[:] = [
            replace(record, wall_s=wall_s)
            if record.round_num == self.tool_iterations and record.wall_s is None
            else record
            for record in self.tool_calls
        ]

    def capture_rounds(self) -> list[dict[str, Any]]:
        """The per-call record in the shape the audit record stores (ADR-0149 D5).

        Returns:
            One mapping per tool call: round number, tool name, argument size,
            result size and the round's wall-clock. Argument *sizes*, not the
            arguments themselves — a raise proposal reads it in aggregate. A
            ``run_python`` call also carries its code and output (FRE-1419), so the
            record shows what the helper ran. A call that was in flight when the
            worker was killed comes last, with ``outcome`` ``interrupted``.
        """
        records = [*self.tool_calls, *([self.in_flight] if self.in_flight else [])]
        rounds: list[dict[str, Any]] = []
        for record in records:
            entry: dict[str, Any] = {
                "round": record.round_num,
                "tool": record.tool,
                "args_chars": len(record.arguments),
                "result_chars": record.result_chars,
                "wall_s": record.wall_s,
                "finish_reason": record.finish_reason,
            }
            if record.audit is not None:
                entry.update(record.audit.as_round_fields())
            rounds.append(entry)
        return rounds


@dataclass(frozen=True)
class _ToolLoopOutcome:
    """What the tool loop returns on every terminal path (ADR-0149 D3).

    Replaces the former ``_ToolIterationLimitReached`` exception. FRE-1389 made the
    cap a raise because the worker was "a pure bounded function: no injected 'please
    wrap up' round, just a stop". ADR-0149 reverses that with the reason stated: a
    pure function that returns 57 characters against 156,749 absorbed is not
    measurable either, and the one thing FRE-1389 left out is that the function must
    return its result. The cap is now an ordinary return carrying a report.

    Attributes:
        content: The terminal content — a model-written report, a cut partial
            followed by the ledger, or the ledger alone.
        stated_tool_gap: A ``TOOL_GAP:`` name stripped from a completed reply.
        stop_reason: Why the loop ended.
        report_kind: What ``content`` is.
        finish_reason: The report-writing call's own ``finish_reason`` (ADR-0150
            D6). ``None`` on a path that made no such call.
        report: The parsed, validated ``worker_report_v1`` model (ADR-0150 D1),
            set only on a ``synthesized`` schema-backed landing.
        report_schema: The report schema's name when ``report`` is set, else
            ``None``.
        findings_dropped_invalid_source: Count of findings dropped for an
            unusable ``source_url`` (ADR-0150 D1). ``0`` when ``report`` is
            ``None`` or nothing was dropped.
        summary: The deterministic markdown rendering to use as
            ``SubAgentResult.summary`` (ADR-0150 D1), when it differs from
            ``content`` — set only on a ``synthesized`` schema-backed landing,
            where ``content`` is the validated JSON (``full_output``) and this
            is the rendering. ``None`` everywhere else, meaning "use
            ``content`` for both".
    """

    content: str
    stated_tool_gap: str | None
    stop_reason: SubAgentStopReason
    report_kind: SubAgentReportKind
    finish_reason: str | None = None
    report: WorkerReport | None = None
    report_schema: str | None = None
    findings_dropped_invalid_source: int = 0
    summary: str | None = None


def _audit_or_none(
    build: Callable[..., RunPythonAudit],
    *args: object,
    trace_id: str,
    session_id: str | None,
) -> RunPythonAudit | None:
    """Run an audit builder so that its failure never reaches the tool loop (FRE-1419).

    The audit is evidence for the record. A fault in building it must not end the worker.

    Args:
        build: The function that builds the audit of one ``run_python`` call.
        *args: Its arguments.
        trace_id: Request trace identifier, for the warning.
        session_id: Originating session id, for the warning.

    Returns:
        The audit, or ``None`` when the builder raised. The round is then written without
        the audit fields. The warning names the error type only: the message of an error
        can hold the payload.
    """
    try:
        return build(*args)
    except Exception as exc:  # noqa: BLE001 — a fault in the evidence must not kill the worker
        logger.warning(
            "sub_agent_run_python_audit_failed",
            error_type=type(exc).__name__,
            trace_id=trace_id,
            session_id=session_id,
        )
        return None


def _clip(text: str, cap: int) -> str:
    """Clip text to a cap, marking the clip so it never reads as complete.

    Args:
        text: The text to bound.
        cap: Maximum characters to keep.

    Returns:
        The text unchanged when it fits, else the first ``cap`` characters with a
        marker naming how many were dropped.
    """
    if len(text) <= cap:
        return text
    return f"{text[:cap]}…[truncated {len(text) - cap} chars]"


def _build_ledger(
    state: _ToolLoopState,
    stop_reason: SubAgentStopReason,
    why: str,
    partial_text: str = "",
) -> str:
    """Build the deterministic account of a worker that could not write a report.

    No inference, no free-text parsing — assembled from :class:`_ToolLoopState`
    alone, so it is available on every path including one that was cancelled out
    from under the loop. It replaces the bare in-flight fragment that every
    killed worker used to return, and which on 2026-09-10 was zero characters on
    both OVH failures after real, billed research.

    What it carries and what it deliberately does not: the tool calls with their
    arguments and result SIZES, so the primary can re-run a query; never the
    results themselves, which is what context isolation exists to prevent
    (FRE-1389 AC-4).

    Args:
        state: The loop accumulator at the moment the path terminated.
        stop_reason: The declared terminal path.
        why: A short clause completing "no model-written report was possible
            because …".
        partial_text: Streamed text from the interrupted call, if any.

    Returns:
        The ledger text.
    """
    lines = [
        f"[Worker stopped: {stop_reason} after {state.tool_iterations} tool round(s); "
        f"absorbed {state.tool_result_chars_absorbed:,} characters of tool output; "
        f"no model-written report was possible because {why}.]"
    ]

    if state.tool_calls:
        lines.append("Tool calls made:")
        lines.extend(
            f"  {idx}. {record.tool}({record.arguments}) → {record.result_chars:,} chars"
            for idx, record in enumerate(state.tool_calls, start=1)
        )

    if state.round_texts:
        lines.append("Model notes per round:")
        lines.extend(f"  - round {idx}: {text!r}" for idx, text in enumerate(state.round_texts, 1))

    if partial_text.strip():
        # Never clipped here. ADR-0149's own instructive case is worker 4 of
        # session 606ae6a4: cut mid-generation, it still returned 7,203 useful
        # characters, because the call that died was a WRITING call. A local cap
        # would discard most of that. `_SUMMARY_CAP_CHARS` is the circuit breaker
        # for a runaway, and it is sized for exactly this job.
        lines.append("Partial text from the interrupted call:")
        lines.append(f"  {partial_text!r}")

    return "\n".join(lines)


def _to_plain_containers(value: Any) -> Any:
    """Recursively replace ``Mapping`` and list/tuple containers with plain types.

    ``dict(a_mapping_proxy)`` copies only the top level, so a ``MappingProxyType``
    nested inside another one (:data:`~personal_agent.orchestrator.worker_types.WORKER_REPORT_JSON_SCHEMA`
    under ``WORKER_REPORT_RESPONSE_FORMAT["json_schema"]["schema"]``) survives
    unchanged and is not JSON-serializable (FRE-1500).

    Args:
        value: A value that may contain nested ``Mapping``, ``list``, or
            ``tuple`` containers.

    Returns:
        An equivalent value built only from ``dict``, ``list``, and JSON scalars.
    """
    if isinstance(value, Mapping):
        return {k: _to_plain_containers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain_containers(v) for v in value]
    return value


def _landing_response_format() -> dict[str, Any]:
    """The ``response_format`` payload for a schema-backed landing call.

    Its own function (rather than inlining ``dict(WORKER_REPORT_RESPONSE_FORMAT)``
    at the call site) so a test can seed the negative for "response_format
    reaches the wire" independently of dialect acceptance
    (:func:`~personal_agent.llm_client.models.landing_accepts_json_schema`,
    which governs the *declared-False* row of the validity table instead).

    Returns:
        The ``worker_report_v1`` ``response_format`` dict.
    """
    return cast(dict[str, Any], _to_plain_containers(WORKER_REPORT_RESPONSE_FORMAT))


def _landing_schema_message() -> dict[str, Any]:
    """The user message that states the report schema as text (FRE-1639).

    For a dialect whose provider renders ``response_format`` into the prompt ahead of
    the history (:func:`~personal_agent.llm_client.models.landing_schema_breaks_prefix_cache`),
    the landing carries the schema here instead, after the history, so the rounds'
    prompt cache survives. The reply is scored by the same parse and validate backstop.

    Returns:
        A ``user`` message naming ``worker_report_v1`` and carrying its JSON Schema.
    """
    schema = _landing_response_format()["json_schema"]["schema"]
    return {
        "role": "user",
        "content": (
            f"Reply with one JSON object and nothing else: no code fence, no text before "
            f"or after it. It must match this JSON Schema ({WORKER_REPORT_SCHEMA_NAME}) "
            f"exactly:\n{json.dumps(schema, separators=(',', ':'))}"
        ),
    }


def _parse_and_validate_worker_report(content: str) -> WorkerReport | None:
    """Parse landing content as JSON and validate it against ``worker_report_v1``.

    The grammar (when the landing is actually constrained) makes a structural
    failure unreachable on llama.cpp; this is the deterministic backstop for a
    cloud dialect that ignores ``strict`` (ADR-0150 D1).

    Args:
        content: The report-writing call's raw text content.

    Returns:
        The validated report, or ``None`` when the content does not parse as
        JSON or does not satisfy the schema (required fields, lengths, item
        counts, ``additionalProperties: false``).
    """
    try:
        data = json.loads(content)
    except json.JSONDecodeError, TypeError:
        return None
    try:
        return WorkerReport.model_validate(data)
    except PydanticValidationError:
        return None


def _worker_report_fields_nonblank(report: WorkerReport) -> bool:
    """Whether every ``minLength: 1`` field holds real content, not just whitespace.

    The schema's ``minLength: 1`` forbids an empty string but not ``" "``
    (ADR-0150 D1's own example) — this is the deterministic check the ADR
    describes as running "after validation".

    Args:
        report: A schema-validated report.

    Returns:
        ``False`` if any finding's ``claim``/``source_url``/``why_it_matters``,
        or any gap's ``looked_for``/``where``, is whitespace-only.
    """
    for f in report.findings:
        if not f.claim.strip() or not f.source_url.strip() or not f.why_it_matters.strip():
            return False
    for g in report.gaps:
        if not g.looked_for.strip() or not g.where.strip():
            return False
    return True


def _drop_invalid_source_findings(report: WorkerReport) -> tuple[WorkerReport, int]:
    """Drop every finding whose ``source_url`` is not an http(s) URL (ADR-0150 D1).

    An unusable source is not a finding, and the citation handle (FRE-1486)
    must be a URL.

    Args:
        report: A schema-validated, non-blank report.

    Returns:
        A tuple of (the report with invalid-source findings removed, the
        number dropped).
    """
    valid = [f for f in report.findings if f.source_url.startswith(("http://", "https://"))]
    dropped = len(report.findings) - len(valid)
    if dropped:
        report = report.model_copy(update={"findings": valid})
    return report, dropped


def _worker_report_nonempty(report: WorkerReport) -> bool:
    """Whether a validated report holds at least one finding or gap (ADR-0150 D1).

    Args:
        report: A schema-validated report, after the invalid-source drop.

    Returns:
        ``False`` when both ``findings`` and ``gaps`` are empty — a valid but
        empty report, which the validity table maps to ``ledger``.
    """
    return bool(report.findings or report.gaps)


async def _write_landing_report(
    state: _ToolLoopState,
    spec: SubAgentSpec,
    llm_client: Any,
    tool_defs: list[dict[str, Any]] | None,
    trace_ctx: TraceContext,
    trace_id: str,
    session_id: str | None,
    effective_timeout: float,
    deadline_monotonic: float,
    stop_reason: SubAgentStopReason,
    carried_tool_gap: str | None,
) -> _ToolLoopOutcome:
    """Make the one report-writing call and interpret it (ADR-0150 D1, D6).

    Shared by :func:`_forced_synthesis` (the cap / time-reserve / per-call
    timeout paths, which append their own "budget is spent" instruction before
    calling this) and the voluntary stop's landing call for a schema-backed
    worker (``_run_tool_loop``, which appends the stripped ``DONE`` reply as an
    assistant message instead).

    For a schema-backed worker (``WORKER_TYPES[spec.worker_type].report_schema``
    is not ``None``) whose resolved dialect accepts it
    (:func:`~personal_agent.llm_client.models.landing_accepts_json_schema`),
    the call carries ``response_format`` and the response is scored against
    D1's validity table: parse, schema validation, the whitespace check, the
    ``source_url`` drop, then non-emptiness. When the dialect renders that
    schema ahead of the history
    (:func:`~personal_agent.llm_client.models.landing_schema_breaks_prefix_cache`,
    FRE-1639), the call sends no ``response_format``: it appends the schema as
    text in a last user message, so the rounds' prompt cache survives, and the
    same table scores the reply. Every other case — a
    text-reporting worker, or a schema-backed worker whose dialect declares
    ``False`` — takes today's prose landing, unchanged, with a WARNING logged
    on the declared-``False`` case (``structured_landing_unsupported_declared``).

    Args:
        state: The loop accumulator; its message list is appended to.
        spec: The sub-agent specification.
        llm_client: LLM client instance.
        tool_defs: The worker's granted tool definitions, retained on the call
            when the dialect declares the cache-preserving form.
        trace_ctx: The sub-agent's identity context.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
        effective_timeout: The generation budget.
        deadline_monotonic: This worker's absolute deadline.
        stop_reason: The path that triggered this call, carried onto the outcome.
        carried_tool_gap: A ``TOOL_GAP:`` name already extracted from a
            voluntary-stop reply (ADR-0150 D1) — used when the landing itself
            states none. ``None`` on the forced-synthesis paths, which have no
            stop reply to carry one from.

    Returns:
        The terminal outcome: a ``synthesized`` report, a ``narration`` partial
        followed by the ledger, or the ledger alone.
    """
    remaining_s = deadline_monotonic - time.monotonic()
    if remaining_s <= 0:
        return _ToolLoopOutcome(
            content=_build_ledger(
                state, stop_reason, "no time remained to write one", state.progress.content
            ),
            stated_tool_gap=carried_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
        )

    dialect = _resolve_synthesis_dialect(llm_client, spec.model_role)
    retains_tools = synthesis_retains_tools(dialect)
    if not retains_tools:
        logger.warning(
            "forced_synthesis_cache_miss_declared",
            dialect=getattr(dialect, "value", None),
            provider=getattr(llm_client, "provider", None),
            task=spec.task,
            trace_id=trace_id,
            session_id=session_id,
        )

    report_schema_name = WORKER_TYPES[spec.worker_type].report_schema
    response_format: dict[str, Any] | None = None
    schema_active = False
    schema_in_suffix = False
    if report_schema_name is not None:
        if landing_accepts_json_schema(dialect):
            schema_active = True
            # FRE-1639: on a provider that renders the schema ahead of the history,
            # `response_format` would turn the whole cached prefix into a miss. The
            # schema goes after the history as text instead.
            schema_in_suffix = landing_schema_breaks_prefix_cache(dialect)
            if not schema_in_suffix:
                response_format = _landing_response_format()
        else:
            # ADR-0150 D1: reports as text this turn. `report`/`report_schema`
            # stay None below — the prose branch never sets them.
            logger.warning(
                "structured_landing_unsupported_declared",
                dialect=getattr(dialect, "value", None),
                provider=getattr(llm_client, "provider", None),
                report_schema=report_schema_name,
                task=spec.task,
                trace_id=trace_id,
                session_id=session_id,
            )

    # FRE-1522: bounded, and fitted to the deployment's window. The round calls keep
    # using spec.max_tokens unchanged — only the landing is tightened, per ADR-0150
    # D1's framing of it as schema-bounded regardless of what the rounds were sized
    # for. `state.messages` itself is never mutated: `landing_messages` is a local
    # trimmed copy used for this one call only, so `_build_ledger` (which reads
    # state.tool_calls, not state.messages) and the capture's `rounds` stay unaffected.
    # FRE-1639: the schema suffix joins the list BEFORE the trim, so it counts toward the
    # fit and the trim's no-op return is never `state.messages` itself. A trim that does
    # stub older tool results changes the prefix from the first stub on; that happens
    # only near a full window, and fitting the window outranks the cache there.
    landing_max_tokens = _landing_max_tokens(llm_client)
    landing_context_length = _resolve_deployment_context_length(llm_client)
    landing_input = (
        [*state.messages, _landing_schema_message()] if schema_in_suffix else state.messages
    )
    # FRE-1921: the trim measures with the reserve's baseline. The `tools` array is counted
    # only when no round measured one (a measured round sent the same array).
    landing_messages, dropped_results, dropped_chars = _trim_for_landing(
        landing_input,
        landing_max_tokens,
        landing_context_length,
        measured_prompt_tokens=state.last_round_prompt_tokens,
        measured_message_count=state.last_round_message_count,
        tools_tokens=(
            result_tokens(json.dumps(tool_defs, default=str)) if retains_tools and tool_defs else 0
        ),
    )
    if dropped_results:
        logger.info(
            "sub_agent_landing_trimmed",
            dropped_results=dropped_results,
            dropped_chars=dropped_chars,
            landing_max_tokens=landing_max_tokens,
            context_length=landing_context_length,
            stop_reason=stop_reason,
            trace_id=trace_id,
            session_id=session_id,
        )

    # Its own sink: a cut landing call's streamed partial IS the report
    # (ADR-0149 D3 move 5), and the round sink holds the previous round's text.
    synthesis_progress = GenerationProgress()
    state.progress = synthesis_progress
    logger.info(
        "sub_agent_forced_synthesis",
        stop_reason=stop_reason,
        retains_tools=retains_tools,
        dialect=getattr(dialect, "value", None),
        schema_active=schema_active,
        schema_in_suffix=schema_in_suffix,
        tool_iterations=state.tool_iterations,
        tool_result_chars_absorbed=state.tool_result_chars_absorbed,
        trace_id=trace_id,
        session_id=session_id,
    )
    try:
        raw_response = await llm_client.respond(
            role=spec.model_role,
            messages=landing_messages,
            max_tokens=landing_max_tokens,
            trace_ctx=trace_ctx,
            timeout_s=min(effective_timeout, remaining_s),
            progress_sink=synthesis_progress,
            tools=tool_defs if retains_tools else None,
            tool_choice="none" if retains_tools and tool_defs else None,
            response_format=response_format,
        )
    # `Exception`, never `BaseException`: a CancelledError raised inside this call
    # must reach run_sub_agent's cancel handler, which writes the audit record and
    # re-raises. Swallowing it here would turn a cancelled turn into a result.
    except Exception as exc:
        partial = synthesis_progress.content
        why = (
            f"the synthesis call failed on provider "
            f"{getattr(llm_client, 'provider', None)!r} "
            f"(dialect {getattr(dialect, 'value', None)!r}): {exc}"
        )
        # FRE-1501: a landing call felled by the model server reports it, like a
        # round call does, so the dispatcher stops sending siblings into it. The
        # ledger keeps the path that triggered the landing.
        outcome_stop_reason: SubAgentStopReason = (
            "origin_error" if isinstance(exc, LLMServerError) else stop_reason
        )
        if partial.strip():
            return _ToolLoopOutcome(
                content=f"{partial}\n\n{_build_ledger(state, stop_reason, why)}",
                stated_tool_gap=carried_tool_gap,
                stop_reason=outcome_stop_reason,
                report_kind="narration",
            )
        return _ToolLoopOutcome(
            content=_build_ledger(state, stop_reason, why),
            stated_tool_gap=carried_tool_gap,
            stop_reason=outcome_stop_reason,
            report_kind="ledger",
        )

    state.cost_usd += _extract_call_cost(raw_response)
    finish_reason = _extract_finish_reason(raw_response)
    if finish_reason == "length":
        # ADR-0150 D6: checked before the content is read as a report. A cut
        # landing is never `synthesized`, regardless of stop_reason or schema.
        partial = _parse_llm_response(raw_response)
        if partial.strip():
            return _ToolLoopOutcome(
                content=(
                    f"{partial}\n\n"
                    f"{_build_ledger(state, stop_reason, 'the report was cut off at the token ceiling')}"
                ),
                stated_tool_gap=carried_tool_gap,
                stop_reason=stop_reason,
                report_kind="narration",
                finish_reason=finish_reason,
            )
        return _ToolLoopOutcome(
            content=_build_ledger(
                state,
                stop_reason,
                "the report was cut off at the token ceiling before any text was written",
            ),
            stated_tool_gap=carried_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
            finish_reason=finish_reason,
        )

    if schema_active:
        return _score_schema_landing(
            raw_response,
            state,
            llm_client,
            dialect,
            stop_reason,
            finish_reason,
            carried_tool_gap,
            task=spec.task,
            trace_id=trace_id,
            session_id=session_id,
        )

    landing_text = _parse_llm_response(raw_response)
    if not _extract_tool_calls(raw_response) and is_only_tool_call_markup(landing_text):
        # FRE-1801: the one tools-off call wrote a tool call as text. That is not a report. There
        # is no second attempt here (see the Returns above), so no call can give the tools back.
        _log_broken_tool_call_reply(
            llm_client, spec, state, trace_id, session_id, content_length=len(landing_text)
        )
        return _ToolLoopOutcome(
            content=_build_ledger(
                state, stop_reason, "the synthesis call wrote only a broken tool call"
            ),
            stated_tool_gap=carried_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
            finish_reason=finish_reason,
        )

    content, stated_tool_gap = _extract_stated_tool_gap(landing_text)
    stated_tool_gap = stated_tool_gap or carried_tool_gap
    if content.strip():
        return _ToolLoopOutcome(
            content=content,
            stated_tool_gap=stated_tool_gap,
            stop_reason=stop_reason,
            report_kind="synthesized",
            finish_reason=finish_reason,
        )
    return _ToolLoopOutcome(
        content=_build_ledger(state, stop_reason, "the synthesis call returned no text"),
        stated_tool_gap=stated_tool_gap,
        stop_reason=stop_reason,
        report_kind="ledger",
        finish_reason=finish_reason,
    )


def _score_schema_landing(
    raw_response: Any,
    state: _ToolLoopState,
    llm_client: Any,
    dialect: "Dialect | None",
    stop_reason: SubAgentStopReason,
    finish_reason: str | None,
    carried_tool_gap: str | None,
    *,
    task: str,
    trace_id: str,
    session_id: str | None,
) -> _ToolLoopOutcome:
    """Apply ADR-0150 D1's validity table to a schema-backed landing response.

    Called only when the landing asked for the report schema, as ``response_format``
    or (FRE-1639) as text in a trailing user message, and ``finish_reason`` is not
    ``"length"`` (the caller checks both first).

    Args:
        raw_response: The value returned by ``llm_client.respond``.
        state: The loop accumulator, for the ledger on a failed row.
        llm_client: LLM client instance, for the provider name on a WARNING.
        dialect: The resolved dialect, for the provider/dialect naming on a
            failed row.
        stop_reason: The path that triggered this call, carried onto the outcome.
        finish_reason: This call's own ``finish_reason``.
        carried_tool_gap: A ``TOOL_GAP:`` name from a voluntary-stop reply,
            used when ``report.tool_gap`` is empty.
        task: The worker's task string, for the WARNING on an invalid landing.
        trace_id: Parent request trace identifier, for the WARNING.
        session_id: Originating session id, for the WARNING.

    Returns:
        A ``synthesized`` outcome carrying the validated report, or a
        ``ledger`` outcome per the table's row for the failure.
    """
    if finish_reason != "stop":
        return _ToolLoopOutcome(
            content=_build_ledger(
                state,
                stop_reason,
                f"the report-writing call ended with finish_reason {finish_reason!r}",
            ),
            stated_tool_gap=carried_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
            finish_reason=finish_reason,
        )

    content = _parse_llm_response(raw_response)
    report = _parse_and_validate_worker_report(content)
    if report is not None and not _worker_report_fields_nonblank(report):
        report = None
    if report is None:
        refusal = raw_response.get("refusal") if isinstance(raw_response, Mapping) else None
        provider = getattr(llm_client, "provider", None)
        logger.warning(
            "structured_landing_invalid",
            provider=provider,
            dialect=getattr(dialect, "value", None),
            refused_flag=bool(refusal),
            task=task,
            trace_id=trace_id,
            session_id=session_id,
        )
        why = (
            f"the provider refused: {_clip(str(refusal), 200)}"
            if refusal
            else f"the report did not parse or validate: {_clip(content, 200)!r}"
        )
        return _ToolLoopOutcome(
            content=_build_ledger(state, stop_reason, why),
            stated_tool_gap=carried_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
            finish_reason=finish_reason,
        )

    report, dropped = _drop_invalid_source_findings(report)
    report_tool_gap = report.tool_gap.strip() or None
    stated_tool_gap = report_tool_gap or carried_tool_gap

    if not _worker_report_nonempty(report):
        return _ToolLoopOutcome(
            content=_build_ledger(state, stop_reason, "the model reported no findings and no gaps"),
            stated_tool_gap=stated_tool_gap,
            stop_reason=stop_reason,
            report_kind="ledger",
            finish_reason=finish_reason,
            findings_dropped_invalid_source=dropped,
        )

    return _ToolLoopOutcome(
        content=json.dumps(report.model_dump(mode="json")),
        summary=render_worker_report_summary(report),
        report=report,
        report_schema=WORKER_REPORT_SCHEMA_NAME,
        findings_dropped_invalid_source=dropped,
        stated_tool_gap=stated_tool_gap,
        stop_reason=stop_reason,
        report_kind="synthesized",
        finish_reason=finish_reason,
    )


async def _forced_synthesis(
    state: _ToolLoopState,
    spec: SubAgentSpec,
    llm_client: Any,
    tool_defs: list[dict[str, Any]] | None,
    trace_ctx: TraceContext,
    trace_id: str,
    session_id: str | None,
    effective_timeout: float,
    deadline_monotonic: float,
    stop_reason: SubAgentStopReason,
) -> _ToolLoopOutcome:
    """Make the one tools-off call that turns absorbed results into a report.

    ADR-0149 D3 move 5. Today the call after the last executed round emits tool
    calls that are discarded; after this it writes the report instead, so the
    number of inference calls a capped worker makes is unchanged and the last one
    is useful. On 2026-09-10 a worker reached its cap holding 154,755 characters
    that contained the answer and reported five stage directions.

    The call keeps its ``tools`` array and pins ``tool_choice="none"`` wherever the
    resolved dialect declares that form (D6). Dropping the array would re-render
    the whole prefix and lose the cache on the largest prefix the worker will ever
    hold — which on the OVH path, already dying at a 90 s per-call timeout, would
    have made this ticket's own failure mode more frequent, not less.

    Exactly one attempt is made. A provider that rejects ``tool_choice="none"``
    despite declaring it is a configuration defect, and the worker reports a
    ledger naming the provider and dialect rather than retrying without tools:
    the worker recovers from its own limits, it does not retry the world.

    Args:
        state: The loop accumulator; its message list is appended to.
        spec: The sub-agent specification.
        llm_client: LLM client instance.
        tool_defs: The worker's granted tool definitions, retained on the call
            when the dialect declares the cache-preserving form.
        trace_ctx: The sub-agent's identity context.
        trace_id: Parent request trace identifier.
        session_id: Originating session id.
        effective_timeout: The generation budget.
        deadline_monotonic: This worker's absolute deadline.
        stop_reason: The path that triggered this call, carried onto the outcome.

    Returns:
        The terminal outcome: a ``synthesized`` report, a ``narration`` partial
        followed by the ledger, or the ledger alone.
    """
    # Recomputed here, never inherited: on the timeout path the caller's own
    # figure is stale by a whole generation budget. Checked before the
    # instruction below is appended, so a state about to be ledgered is never
    # given an instruction it will not act on.
    remaining_s = deadline_monotonic - time.monotonic()
    if remaining_s <= 0:
        # The triggering path keeps its own name. A per-call timeout with nothing
        # left is still `timeout`; `deadline` belongs to the outer wait_for alone.
        return _ToolLoopOutcome(
            content=_build_ledger(
                state, stop_reason, "no time remained to write one", state.progress.content
            ),
            stated_tool_gap=None,
            stop_reason=stop_reason,
            report_kind="ledger",
        )

    opening = _SYNTHESIS_OPENINGS.get(stop_reason, _SYNTHESIS_OPENING_CAP)
    state.messages.append(
        {
            "role": "user",
            "content": _SYNTHESIS_INSTRUCTION.format(
                opening=opening, report_line=render_report_instruction(spec.worker_type)
            ),
        }
    )

    return await _write_landing_report(
        state,
        spec,
        llm_client,
        tool_defs,
        trace_ctx,
        trace_id,
        session_id,
        effective_timeout,
        deadline_monotonic,
        stop_reason,
        carried_tool_gap=None,
    )


async def _run_tool_loop(
    state: _ToolLoopState,
    spec: SubAgentSpec,
    llm_client: Any,
    tool_defs: list[dict[str, Any]] | None,
    tool_layer: Any,
    loaded_skills: set[str],
    trace_ctx: TraceContext,
    trace_id: str,
    session_id: str | None,
    effective_timeout: float,
    deadline_monotonic: float,
    read_grant: ReadGrant,
) -> _ToolLoopOutcome:
    """Run inference/tool-execution rounds until the model stops or a limit fires.

    Mutates ``state`` in place after every completed round so a caller that
    cancels this coroutine mid-round still sees every prior round's activity.
    A tool call for a name outside ``spec.tools`` is refused without dispatch
    (AC-3); refused names are deduplicated and bounded via
    ``_MAX_REFUSED_TOOL_ATTEMPTS`` since they are untrusted model output. A
    ``read_skill`` call for a skill outside the worker's catalog is refused without
    dispatch too (ADR-0156 D9.1).

    Args:
        state: Mutable accumulator, updated as each round completes.
        spec: The sub-agent specification (task, tools, model_role).
        llm_client: LLM client instance.
        tool_defs: OpenAI-format tool definitions restricted to ``spec.tools``,
            or ``None`` for a grant-less sub-agent.
        tool_layer: Shared ``ToolExecutionLayer`` for real dispatch.
        loaded_skills: Mutable ``read_skill`` dedup set for ``dispatch_tool_call``.
        trace_ctx: The sub-agent's identity context, built once by
            :func:`run_sub_agent` (FRE-1467) and used for both the inference call
            and every tool dispatch. Passed in rather than constructed here, and
            constructed once rather than per use: two independent constructions
            can be threaded apart, which produces a tool that works in some
            rounds and not others. The object is a frozen dataclass whose
            ``span_id`` resolves live on access, so sharing one instance across
            every round is safe.
        trace_id: Parent request trace identifier. Kept alongside ``trace_ctx``
            because this function's log calls read it directly.
        session_id: Originating session id. Same reason as ``trace_id``.
        effective_timeout: The generation budget from
            :func:`_resolve_effective_timeout` — the same number the outer deadline is
            sized from. Passed explicitly rather than left for the client to re-derive
            (ADR-0145 D1 sketches the omit-and-re-derive form) because only the local
            branch re-derives it: the cloud branch applies no timeout at all when the
            call names none, so a cloud-placed ``sub_agent`` deployment would dispatch
            with no role budget. Handing back the number the client itself declared is
            not the "explicit override beats the declaration" trap this ticket removes
            — it IS the declaration — and it keeps every other cloud producer's
            timeout untouched.
        deadline_monotonic: This call's absolute ``time.monotonic()`` deadline — the
            same bound the outer ``wait_for`` enforces.
        read_grant: The task's file grant (ADR-0156 D9.4), passed with every dispatch so
            that a ``read`` reads only the files the task names.

    Returns:
        The terminal :class:`_ToolLoopOutcome`, declaring both why the loop ended
        and what kind of report its content is. Every exit is a return: the cap
        used to raise (FRE-1389's "just a stop"), and ADR-0149 reverses that so
        the bounded function returns its result.
    """
    tool_choice = "auto" if tool_defs else None
    # ADR-0150 D3: the task's own budget, not the global cap. The countdown below
    # and the forced synthesis on the cap both read this one number. ADR-0157 D3: the
    # number is the turn's Seshat effort level (the global value outside a chat turn).
    max_iterations = rounds_for_turn(spec.thoroughness)
    while True:
        # ADR-0149 D3 move 5, FIRST — before any inference call. The primary's
        # loop checks its cap AFTER the call, so the model spends one whole
        # generation emitting tool calls that are then dropped, and only then
        # does the tools-off call follow (ADR-0149 D1 defect 2). On a five-round
        # budget that is a sixth of the loop, and on OVH it is the call that dies
        # at 90 s. Checking here makes the sixth call the report instead.
        # Ungated by `tool_defs` deliberately. A grant-less worker should never
        # reach a second round, but the cap is also the only thing bounding a
        # model that emits tool calls it was never offered — every one is refused
        # below, and without this check the loop would refuse them forever.
        if state.tool_iterations >= max_iterations:
            return await _forced_synthesis(
                state,
                spec,
                llm_client,
                tool_defs,
                trace_ctx,
                trace_id,
                session_id,
                effective_timeout,
                deadline_monotonic,
                stop_reason="cap",
            )

        # ADR-0149 D3 move 4 / FRE-1522: reserve the landing, time AND context. Both
        # gated on `tool_defs` — a grant-less worker makes exactly one call, and its
        # hard deadline is sized for one call (`_effective_hard_deadline`), so either
        # reserve would fire on every such worker and replace its only real call with
        # a synthesis call holding nothing to synthesise from (the context reserve in
        # particular is a "land what's already absorbed" mechanism — a worker with
        # zero rounds behind it has nothing to land). A grant-less worker whose
        # `spec.context` alone is already too large for its one call is a different,
        # narrower gap this ticket does not close: that call still reaches the
        # reactive `is_context_window_error` catch below if the provider actually
        # rejects it, just not this proactive estimate.
        context_length: int | None = None
        estimated_prompt_tokens: int | None = None
        if tool_defs:
            context_length = _resolve_deployment_context_length(llm_client)
            if context_length is None:
                logger.debug(
                    "sub_agent_context_reserve_inactive",
                    tool_iterations=state.tool_iterations,
                    trace_id=trace_id,
                    session_id=session_id,
                )
            else:
                estimated_prompt_tokens = _estimate_next_prompt_tokens(state)
                # FRE-1921: one round ahead. A round can add more than the reserve (two web
                # searches added about 28,000 tokens against 16,000), so the check on the
                # current estimate alone can first fire with the prompt already over the window.
                if (
                    estimated_prompt_tokens + state.largest_round_tokens
                    > context_length - settings.sub_agent_context_reserve_tokens
                ):
                    logger.info(
                        "sub_agent_landing_reserved",
                        reason="context",
                        estimated_prompt_tokens=estimated_prompt_tokens,
                        largest_round_tokens=state.largest_round_tokens,
                        context_length=context_length,
                        tool_iterations=state.tool_iterations,
                        trace_id=trace_id,
                        session_id=session_id,
                    )
                    return await _forced_synthesis(
                        state,
                        spec,
                        llm_client,
                        tool_defs,
                        trace_ctx,
                        trace_id,
                        session_id,
                        effective_timeout,
                        deadline_monotonic,
                        stop_reason="context_reserve",
                    )

            remaining_s = deadline_monotonic - time.monotonic()
            mean_round_s = state.mean_round_s(effective_timeout)
            if remaining_s < mean_round_s + effective_timeout:
                logger.info(
                    "sub_agent_landing_reserved",
                    reason="time",
                    remaining_s=round(remaining_s, 2),
                    mean_round_s=round(mean_round_s, 2),
                    effective_timeout=effective_timeout,
                    estimated_prompt_tokens=estimated_prompt_tokens,
                    context_length=context_length,
                    tool_iterations=state.tool_iterations,
                    trace_id=trace_id,
                    session_id=session_id,
                )
                return await _forced_synthesis(
                    state,
                    spec,
                    llm_client,
                    tool_defs,
                    trace_ctx,
                    trace_id,
                    session_id,
                    effective_timeout,
                    deadline_monotonic,
                    stop_reason="time_reserve",
                )

        round_started = time.monotonic()
        round_progress = GenerationProgress()
        state.progress = round_progress
        try:
            raw_response = await llm_client.respond(
                role=spec.model_role,
                messages=state.messages,
                max_tokens=spec.max_tokens,
                trace_ctx=trace_ctx,
                timeout_s=effective_timeout,
                progress_sink=round_progress,
                tools=tool_defs,
                tool_choice=tool_choice,
            )
        except LLMTimeout as exc:
            # The generation budget fired on a tool round. One synthesis attempt
            # if any time remains — _forced_synthesis recomputes that itself and
            # returns a ledger when it does not. Before ADR-0149 this path went
            # straight to _killed_result and returned zero characters, which is
            # what both OVH workers did on 2026-09-10 after billed research.
            if state.round_texts or state.tool_calls:
                logger.warning(
                    "sub_agent_round_timeout_attempting_synthesis",
                    error=str(exc),
                    tool_iterations=state.tool_iterations,
                    trace_id=trace_id,
                    session_id=session_id,
                )
            return await _forced_synthesis(
                state,
                spec,
                llm_client,
                tool_defs,
                trace_ctx,
                trace_id,
                session_id,
                effective_timeout,
                deadline_monotonic,
                stop_reason="timeout",
            )
        except Exception as exc:
            # FRE-1522 AC-4: a context rejection is not a crash. Caught once, landed
            # on the trimmed history via the same forced-synthesis path the proactive
            # reserve above uses — never resent identically. Anything that is not a
            # context-window rejection re-raises unchanged, reaching run_sub_agent's
            # outer `except Exception` exactly as it does today. This is ONE attempt:
            # if the landing call this triggers ALSO fails (including with a second
            # context rejection), `_write_landing_report`'s own `except Exception`
            # already turns that into a ledger with no further retry — nothing new
            # is needed there. (This is sub_agent.py's own no-retry behaviour; it does
            # not reach into litellm's separate, pre-existing transport-level
            # `num_retries`, which is out of this ticket's scope.)
            if not is_context_window_error(exc):
                raise
            logger.warning(
                "sub_agent_round_context_window_exceeded",
                error=str(exc),
                tool_iterations=state.tool_iterations,
                trace_id=trace_id,
                session_id=session_id,
            )
            return await _forced_synthesis(
                state,
                spec,
                llm_client,
                tool_defs,
                trace_ctx,
                trace_id,
                session_id,
                effective_timeout,
                deadline_monotonic,
                stop_reason="context_reserve",
            )
        state.cost_usd += _extract_call_cost(raw_response)
        raw_tool_calls = _extract_tool_calls(raw_response)
        round_finish_reason = _extract_finish_reason(raw_response)
        prompt_tokens = _extract_prompt_tokens(raw_response)
        if prompt_tokens is not None:
            if state.last_round_prompt_tokens is not None:
                state.largest_round_tokens = max(
                    state.largest_round_tokens, prompt_tokens - state.last_round_prompt_tokens
                )
            state.last_round_prompt_tokens = prompt_tokens
            state.last_round_message_count = len(state.messages)

        if not raw_tool_calls and round_finish_reason == "length":
            # ADR-0150 D6: decided before the content is read anywhere else —
            # before FRE-1399's round_texts bookkeeping below, so a cut reply
            # is never repeated inside its own ledger's "Model notes per round".
            partial = _parse_llm_response(raw_response)
            if partial.strip():
                return _ToolLoopOutcome(
                    content=(
                        f"{partial}\n\n"
                        f"{_build_ledger(state, 'completed', 'the completed reply was cut off at the token ceiling')}"
                    ),
                    stated_tool_gap=None,
                    stop_reason="completed",
                    report_kind="narration",
                    finish_reason=round_finish_reason,
                )
            return _ToolLoopOutcome(
                content=_build_ledger(
                    state,
                    "completed",
                    "the completed reply was cut off at the token ceiling before any text was written",
                ),
                stated_tool_gap=None,
                stop_reason="completed",
                report_kind="ledger",
                finish_reason=round_finish_reason,
            )

        if raw_tool_calls and round_finish_reason == "length":
            # FRE-1501: the model generated to its ceiling inside a tool call, so
            # the arguments are cut. The call is not run, and it never enters
            # `state.messages`: llama.cpp parses every history tool-call argument
            # as JSON and answers 500 when one does not parse, litellm retries
            # that same request, and on 2026-09-12 the origin then answered 503
            # to every caller for a minute. The landing call below sends only the
            # clean history of the rounds before this one.
            logger.warning(
                "sub_agent_tool_call_truncated",
                tool_names=[str(call.get("name", "")) for call in raw_tool_calls],
                argument_chars=[len(str(call.get("arguments") or "")) for call in raw_tool_calls],
                tool_iterations=state.tool_iterations,
                trace_id=trace_id,
                session_id=session_id,
            )
            return await _forced_synthesis(
                state,
                spec,
                llm_client,
                tool_defs,
                trace_ctx,
                trace_id,
                session_id,
                effective_timeout,
                deadline_monotonic,
                stop_reason="tool_call_truncated",
            )

        response_content = _parse_llm_response(raw_response)

        if not raw_tool_calls and is_only_tool_call_markup(response_content):
            # FRE-1801: the worker wrote a tool call as text, so no tool ran and the reply is
            # not a report. It never enters the history or the round notes. The first one costs
            # one granted round and returns the worker to the model with a note. The note is
            # true with tools and without, because the next call can also be a landing call.
            # A second one, or one from a worker that has no tools, ends the worker as a failed
            # landing.
            _log_broken_tool_call_reply(
                llm_client, spec, state, trace_id, session_id, content_length=len(response_content)
            )
            if state.broken_tool_call_replies == 1 and tool_defs:
                state.tool_iterations += 1
                state.messages.append({"role": "user", "content": BROKEN_TOOL_CALL_NOTE})
                continue
            return _ToolLoopOutcome(
                content=_build_ledger(
                    state,
                    "completed",
                    "the model wrote a broken tool call two times"
                    if tool_defs
                    else "the model wrote a tool call, and this worker has no tools",
                ),
                stated_tool_gap=None,
                stop_reason="completed",
                report_kind="ledger",
                finish_reason=round_finish_reason,
            )

        # FRE-1399: keep every round's own text, not just the round that ends up
        # tripping the cap below — whitespace-only content (" \n") counts as no
        # narrative, same as "".
        if response_content.strip():
            state.round_texts.append(response_content)

        if not raw_tool_calls:
            if WORKER_TYPES[spec.worker_type].report_schema is not None:
                # ADR-0150 D1: for a schema-backed worker the voluntary-stop
                # reply is never the report itself. Its content (minus the
                # sentinel) becomes transcript notes, and the report is
                # written by a dedicated landing call with
                # stop_reason="completed" — the only way to know a call will
                # emit JSON and not tool calls is to make it after the model
                # has already committed to stopping.
                remainder, stated_tool_gap = _extract_stated_tool_gap(response_content)
                if remainder.strip():
                    state.messages.append({"role": "assistant", "content": remainder})
                return await _write_landing_report(
                    state,
                    spec,
                    llm_client,
                    tool_defs,
                    trace_ctx,
                    trace_id,
                    session_id,
                    effective_timeout,
                    deadline_monotonic,
                    stop_reason="completed",
                    carried_tool_gap=stated_tool_gap,
                )

            content, stated_tool_gap = _extract_stated_tool_gap(response_content)
            if content.strip():
                return _ToolLoopOutcome(
                    content=content,
                    stated_tool_gap=stated_tool_gap,
                    stop_reason="completed",
                    report_kind="synthesized",
                    finish_reason=round_finish_reason,
                )
            # ADR-0149 D3: empty content is not a report. The worker stopped of
            # its own accord and said nothing, which reaches the caller as a
            # failed landing rather than a success carrying an empty digest.
            return _ToolLoopOutcome(
                content=_build_ledger(state, "completed", "the model returned no text"),
                stated_tool_gap=stated_tool_gap,
                stop_reason="completed",
                report_kind="ledger",
                finish_reason=round_finish_reason,
            )

        state.tool_iterations += 1
        normalized_calls = _normalize_tool_calls(raw_tool_calls, state.tool_iterations)
        state.messages.append(
            {"role": "assistant", "content": response_content, "tool_calls": normalized_calls}
        )

        async def _absorb(
            tool_call_id: str,
            tool_name: str,
            raw_arguments: str,
            content: str,
            *,
            tool_output: object = None,
            tool_error: str | None = None,
            _round_finish_reason: str | None = round_finish_reason,
        ) -> None:
            """Feed one tool result back to the model and record it for the ledger.

            Every tool-role message the loop appends goes through here — a real
            dispatch, an out-of-grant refusal, a malformed-argument error and an
            approval denial alike. All four are context the worker absorbed, and
            all four are things the primary may want to see it tried. A failed one is
            also shown to the user (FRE-1930), once, with its tool, code and message.

            Args:
                tool_call_id: The normalized call id this result answers.
                tool_name: The tool the model asked for.
                raw_arguments: The model's raw argument string.
                content: The tool-role content fed back.
                tool_output: The tool's own result payload before the result bound cut
                    it, for a call that reached the tool (FRE-1419).
                tool_error: The tool's own error text, for a call that reached the tool
                    and failed (FRE-1419).
                _round_finish_reason: This round's ``finish_reason``, bound as a
                    default at definition time (not read from the enclosing
                    scope) so it stays this round's value rather than late-binding
                    to whatever the loop variable holds when a caller finally
                    invokes it (ruff B023).
            """
            state.tool_result_chars_absorbed += len(content)
            state.in_flight = None
            state.tool_calls.append(
                _ToolCallRecord(
                    round_num=state.tool_iterations,
                    tool=tool_name,
                    arguments=_clip(raw_arguments, _LEDGER_ARGS_CAP_CHARS),
                    result_chars=len(content),
                    finish_reason=_round_finish_reason,
                    # The code comes from the raw arguments, not from the clipped copy.
                    audit=(
                        _audit_or_none(
                            build_run_python_audit,
                            raw_arguments,
                            content,
                            tool_output,
                            tool_error,
                            trace_id=trace_id,
                            session_id=session_id,
                        )
                        if tool_name == RUN_PYTHON
                        else None
                    ),
                )
            )
            state.messages.append(
                {
                    "tool_call_id": tool_call_id,
                    "role": "tool",
                    "name": tool_name,
                    "content": content,
                }
            )
            await announce_failed_call(
                tool_name=tool_name,
                # Workers number their calls from the same start, so two workers of one turn
                # can hold the same id. A suffix keeps each announced pair apart.
                tool_call_id=f"{tool_call_id}:{uuid.uuid4().hex[:8]}",
                content=content,
                session_id=session_id,
                trace_id=trace_id,
            )

        for call, raw_call in zip(normalized_calls, raw_tool_calls, strict=True):
            tool_call_id = call["id"]
            tool_name = call["function"]["name"]
            raw_arguments = str(raw_call.get("arguments") or "{}")

            if tool_name not in spec.tools:
                if len(state.refused_tool_attempts) < _MAX_REFUSED_TOOL_ATTEMPTS:
                    state.refused_tool_attempts.append(tool_name)
                await _absorb(
                    tool_call_id,
                    tool_name,
                    raw_arguments,
                    undispatched_failure(
                        tool_name,
                        dispatch_error(
                            "not_available_to_worker",
                            f"{tool_name} is not available to this sub-agent.",
                            retryable=False,
                            next_action=(
                                f"Use one of the tools this sub-agent holds: "
                                f"{', '.join(sorted(spec.tools))}."
                            ),
                        ),
                        trace_id=trace_id,
                    ),
                )
                continue

            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                await _absorb(
                    tool_call_id,
                    tool_name,
                    raw_arguments,
                    undispatched_failure(
                        tool_name,
                        dispatch_error(
                            "invalid_json_arguments",
                            f"Arguments for {tool_name} were not valid JSON.",
                            retryable=True,
                            next_action=f"Call {tool_name} again with valid JSON arguments.",
                        ),
                        trace_id=trace_id,
                    ),
                )
                continue

            # FRE-1969: an old parameter name becomes the current one before the dispatch.
            arguments = canonical_arguments(tool_name, arguments)

            # ADR-0156 D9.1: a filtered skill is hidden entirely, so it cannot be loaded
            # by name either. The refusal reads as an unknown name.
            if tool_name == "read_skill" and isinstance(arguments, dict):
                visible = _visible_skill_names(spec.tools)
                requested = arguments.get("name")
                if requested not in visible:
                    await _absorb(
                        tool_call_id,
                        tool_name,
                        raw_arguments,
                        undispatched_failure(
                            tool_name,
                            ReadSkillError(
                                "unknown_skill",
                                f"Unknown skill '{requested}'. Available skills: "
                                f"{', '.join(visible) or 'none'}",
                                retryable=False,
                                next_action=(
                                    "Call read_skill with one of the listed names, or go on "
                                    "without it."
                                ),
                            ).detail,
                            trace_id=trace_id,
                        ),
                    )
                    continue

            loaded_before = frozenset(loaded_skills)
            if tool_name == RUN_PYTHON:
                state.in_flight = _ToolCallRecord(
                    round_num=state.tool_iterations,
                    tool=tool_name,
                    arguments=_clip(raw_arguments, _LEDGER_ARGS_CAP_CHARS),
                    result_chars=0,
                    finish_reason=round_finish_reason,
                    audit=_audit_or_none(
                        in_flight_run_python_audit,
                        raw_arguments,
                        trace_id=trace_id,
                        session_id=session_id,
                    ),
                )
            dispatch_result = await dispatch_tool_call(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments=arguments,
                tool_layer=tool_layer,
                trace_ctx=trace_ctx,
                trace_id=trace_id,
                session_id=session_id,
                loaded_skills=loaded_skills,
                principal="sub_agent",
                # ADR-0156 D8.3, D9.3: a worker's call passes through the same
                # permission rules, and an ask shows the same card per call, with the
                # worker named. FRE-1461's once-per-tool-per-turn answer is gone.
                worker=spec.worker_type.value,
                # ADR-0156 D9.4: a read reads only the files this task names.
                read_grant=read_grant,
            )
            state.tools_used.append(tool_name)
            # B3: dispatch_tool_call adds a name to `loaded_skills` only when a body was
            # returned, and one call adds at most one name.
            state.skills_loaded.extend(sorted(loaded_skills - loaded_before))
            await _absorb(
                tool_call_id,
                tool_name,
                raw_arguments,
                str(dispatch_result["content"]),
                tool_output=dispatch_result.get("tool_layer_output"),
                tool_error=dispatch_result.get("tool_layer_error"),
            )
            if dispatch_result.get("success") and isinstance(arguments, dict):
                state.retrieved.append(
                    RetrievedToolResult(
                        tool_name=tool_name,
                        arguments=arguments,
                        content=str(dispatch_result["content"]),
                    )
                )

        # The round is closed only here, after its tool execution — so the mean the
        # landing reserve reads is the real cost of a round, inference plus tools,
        # and a kill mid-round leaves this round's calls with wall_s None rather
        # than a figure that was never measured.
        state.close_round(time.monotonic() - round_started)

        # ADR-0149 D3 move 3: the countdown, appended after the round's tool
        # results and nowhere else. Every injection is a tail append, so nothing
        # above it changes and the prefix stays cacheable (ADR-0081 D2).
        state.messages.append(
            {
                "role": "user",
                "content": _COUNTDOWN_TEMPLATE.format(
                    remaining=max(max_iterations - state.tool_iterations, 0),
                    n=max_iterations,
                    chars=state.tool_result_chars_absorbed,
                    seconds=max(int(deadline_monotonic - time.monotonic()), 0),
                ),
            }
        )


async def run_sub_agent(
    spec: SubAgentSpec,
    llm_client: Any,
    trace_id: str,
    concurrency_controller: Any | None = None,
    session_id: str | None = None,
    eval_mode: bool = False,
    max_deadline_seconds: float | None = None,
    user_id: UUID | None = None,
    authenticated: bool = False,
) -> SubAgentResult:
    """Execute a single sub-agent inference call.

    Args:
        spec: Sub-agent specification from the primary agent.
        llm_client: LLM client instance (LiteLLMClient).
        trace_id: Parent request trace identifier.
        concurrency_controller: Optional concurrency controller for slot management.
        session_id: Originating session id for cost attribution (ADR-0074).
        eval_mode: True when the parent turn originated from an eval run; stamped
            onto the per-sub-agent audit record for EVAL provenance (FRE-523).
        max_deadline_seconds: Caller-supplied ceiling on the outer ``wait_for``
            deadline (FRE-1397) — a dispatcher with a shrinking turn budget
            passes what is actually left so the fan-out cannot
            outlive the turn. Only ever shrinks ``_effective_hard_deadline``'s
            own result via ``min()``, never extends it. ``None`` (the
            default) leaves that deadline exactly as computed today.
        user_id: The turn's owning user UUID (FRE-1467, ADR-0064). Reaches every
            granted tool through this call's one ``TraceContext``; see the module
            docstring for what each tool then returns that it did not before.
        authenticated: Whether the turn carries a verified identity (FRE-229 /
            FRE-673). Threads into the memory visibility filter.

    Returns:
        SubAgentResult with summary, metrics, and success status.

    Note:
        ``user_id`` and ``authenticated`` default to the unauthenticated pair, so
        a caller that does not supply them — a headless or background path —
        keeps producing a fail-closed context. The defaults must never be
        widened: they are what stops an unauthenticated turn reading
        ``group``-visibility memory.
    """
    # FRE-517: real UUID so it can key the (trace_id, task_id) route-trace segment row.
    # Stringified once for every wire/log/ES boundary; only SubAgentResult keeps the UUID.
    task_id = uuid.uuid4()
    task_id_str = str(task_id)
    start_ms = int(time.monotonic() * 1000)

    # FRE-1467: ONE context for this whole sub-agent — its inference call and
    # every tool it dispatches. Built here because this is the only place that
    # holds all five fields at once. Mirrors executor.run_task's own
    # construction field for field, which is what "the same identity the primary
    # carries" has to mean.
    trace_ctx = TraceContext(
        trace_id=trace_id,
        user_id=user_id,
        session_id=session_id,
        eval_mode=eval_mode,
        authenticated=authenticated,
    )

    # Build system prompt: base, type block and the worker's skill catalog (ADR-0156 D9.1).
    # Built before the try so the FRE-505 input-context breakdown is available on every
    # terminal path (success/timeout/exception/cancel), and so cancellation — which
    # raises BaseException, not Exception — can still emit an audit record.
    _system_content = _build_sub_agent_system_prompt(spec)
    _context_breakdown = _summarize_input_context(_system_content, spec)

    # FRE-1389: tool defs restricted to exactly this spec's granted subset —
    # None (not []) when spec.tools is empty, so respond() never receives a
    # tools argument for a grant-less sub-agent, preserving pre-loop behavior.
    tool_layer = get_shared_tool_execution_layer()
    tool_defs = _build_tool_defs(spec.tools)
    loaded_skills: set[str] = set(spec.loaded_skills)

    # ADR-0156 D9.4: grant time is the task start. The grant is closed in the `finally`
    # below, so it ends with the task on every terminal path.
    read_grant = ReadGrant.for_task(spec.read_paths, trace_id=trace_id, session_id=session_id)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _system_content},
    ]
    messages.extend(spec.context)
    messages.append(
        {
            "role": "user",
            "content": _build_task_message(spec, trace_id, session_id, read_grant),
        }
    )
    # External to the loop coroutine's own frame (see _ToolLoopState) so a
    # cancellation mid-round still leaves every completed round's activity
    # readable from here in the except blocks below.
    state = _ToolLoopState(messages=messages)

    try:
        # ADR-0145 D1: resolved once, inside the audited region, and used twice — by the
        # outer net below and by the dispatched call itself. Inside the try because an
        # unconfigurable sub-agent must still produce an audit record and a reported
        # failure, not an escaping exception.
        effective_timeout = _resolve_effective_timeout(spec, llm_client)

        # Logged here rather than from the spec: `spec.timeout_seconds` is None on every
        # production spec now, so the spec reports the override, not the budget in force.
        logger.info(
            "sub_agent_start",
            task_id=task_id_str,
            task=spec.task,
            worker_type=spec.worker_type.value,
            thoroughness=spec.thoroughness,
            round_budget=rounds_for_turn(spec.thoroughness),
            sibling_tasks=list(spec.sibling_tasks),
            max_tokens=spec.max_tokens,
            timeout=effective_timeout,
            trace_id=trace_id,
            session_id=session_id,
            **_context_breakdown,
        )

        # FRE-1374: timeout_s reaches the client as the GENERATION-only budget — for
        # LiteLLMClient it becomes the read timeout applied inside its concurrency-slot
        # context, so it starts counting at slot acquisition, not at spawn. The outer
        # wait_for below bounds the ENTIRE tool loop (every round's inference and tool
        # execution, FRE-1389) — a separate, larger, explicitly-named safety net (not
        # the primary timeout mechanism) for a client that ignores timeout_s. Scaled by
        # the iteration cap for a tool-granted spec (_effective_hard_deadline) — the
        # single-call sizing alone would kill a genuine multi-round loop before it ever
        # reached its own cap.
        hard_deadline = _effective_hard_deadline(spec, effective_timeout)
        if max_deadline_seconds is not None:
            hard_deadline = min(hard_deadline, max_deadline_seconds)

        # The same instant the wait_for below is measured from, expressed absolutely.
        deadline_monotonic = time.monotonic() + hard_deadline

        outcome = await asyncio.wait_for(
            _run_tool_loop(
                state,
                spec,
                llm_client,
                tool_defs,
                tool_layer,
                loaded_skills,
                trace_ctx,
                trace_id,
                session_id,
                effective_timeout,
                deadline_monotonic,
                read_grant,
            ),
            timeout=hard_deadline,
        )

        duration_ms = int(time.monotonic() * 1000) - start_ms
        elapsed_generation_ms = (
            (time.monotonic() - state.progress.generation_started_monotonic) * 1000
            if state.progress.generation_started_monotonic is not None
            else None
        )

        # ADR-0149 D3: `success` reads `report_kind`, not "the content is
        # non-empty". The ledger is always non-empty, so a content test alone
        # would report a failed landing as a success. A worker that stopped at
        # its cap and wrote a good partial report is still not a success: it did
        # not finish its task, and FRE-1389 AC-2's distinct terminal state holds
        # for the new paths as it did for the cap.
        succeeded = outcome.stop_reason == "completed" and outcome.report_kind == "synthesized"
        # ADR-0150 D1: a schema-backed `synthesized` landing carries a
        # rendering distinct from `full_output` (the validated JSON) — every
        # other row leaves `outcome.summary` unset, meaning "use content for
        # both", unchanged from before this ADR.
        summary_text = outcome.summary if outcome.summary is not None else outcome.content
        result = SubAgentResult(
            task_id=task_id,
            spec_task=spec.task,
            summary=summary_text[:_SUMMARY_CAP_CHARS],
            full_output=outcome.content,
            tools_used=state.tools_used,
            token_count=len(outcome.content.split()),
            tokens_generated=len(outcome.content.split()),
            elapsed_generation_ms=elapsed_generation_ms,
            duration_ms=duration_ms,
            success=succeeded,
            error=None if succeeded else _terminal_error(outcome, state),
            cost_usd=state.cost_usd,
            denied_tools=spec.denied_tools,
            tool_iterations=state.tool_iterations,
            tool_result_chars_absorbed=state.tool_result_chars_absorbed,
            refused_tool_attempts=tuple(dict.fromkeys(state.refused_tool_attempts)),
            stated_tool_gap=outcome.stated_tool_gap,
            stop_reason=outcome.stop_reason,
            report_kind=outcome.report_kind,
            # FRE-1399's flag, on the condition ADR-0149 D3 restates for it: the
            # worker did work and no model text survived to describe it.
            narrative_synthesized=outcome.report_kind == "ledger",
            finish_reason=outcome.finish_reason,
            report=outcome.report,
            report_schema=outcome.report_schema,
            findings_dropped_invalid_source=outcome.findings_dropped_invalid_source,
            retrieved=tuple(state.retrieved),
            skills_loaded=tuple(state.skills_loaded),
        )

    except asyncio.TimeoutError:
        # The outer wait_for. By definition no time remains, so there is no
        # synthesis attempt here — the ledger is the whole obligation.
        duration_ms = int(time.monotonic() * 1000) - start_ms
        result = _killed_result(
            task_id,
            spec,
            duration_ms,
            state,
            # FRE-1374 (AC-2): report the measured elapsed time, not the nominal
            # budget — the hard deadline that actually fired may differ from
            # spec.timeout_seconds, and the old hard-coded value hid exactly the
            # shortfall this ticket exists to make visible.
            error=f"Timeout after {duration_ms / 1000:.1f}s",
            stop_reason="deadline",
            why="the worker's outer deadline fired with no time left to write",
        )

    # FRE-1379 had an `except LLMTimeout` here, for the client's own generation
    # budget firing. ADR-0149 removes it, because nothing can reach it any more:
    # both `respond()` call sites are inside the loop, and both are already
    # handled — the round call by `_run_tool_loop`'s own `except LLMTimeout`,
    # which attempts one synthesis, and the synthesis call by
    # `_forced_synthesis`'s `except Exception`, of which `LLMTimeout` is one.
    # Keeping it would have been worse than dead: it hardcoded
    # `stop_reason="timeout"`, so had it ever fired it would have relabelled a
    # capped worker's failed synthesis as a timeout — the mislabelling the
    # in-loop handling exists to avoid. Anything genuinely unforeseen still
    # lands in the `except Exception` below, honestly labelled `error`.
    except asyncio.CancelledError:
        # The outer dispatch can cancel us: a turn-level cancellation, or the user's
        # Stop during the expansion (FRE-1776, executor._run_expansion_unless_cancelled).
        # CancelledError is a BaseException — not caught by `except Exception` — so we
        # emit the audit record here (FRE-505) and re-raise to preserve cancellation.
        duration_ms = int(time.monotonic() * 1000) - start_ms
        cancelled = _killed_result(
            task_id,
            spec,
            duration_ms,
            state,
            error="cancelled (dispatch cancelled)",
            stop_reason="cancelled",
            why="the dispatcher cancelled the worker",
        )
        # ADR-0149 D3: the ledger goes to the CAPTURE and the cancellation is
        # re-raised. No result reaches _run_dispatch, which catches only
        # Exception — and a global cancel ends the turn, so no caller could use
        # one anyway. The obligation on this path is the audit record.
        _emit_sub_agent_capture(
            cancelled,
            spec,
            _context_breakdown,
            trace_id,
            session_id,
            eval_mode,
            rounds=state.capture_rounds(),
        )
        _warn_if_clipped(cancelled, trace_id, session_id)
        raise

    except Exception as exc:
        duration_ms = int(time.monotonic() * 1000) - start_ms
        # FRE-1501: the model server answered 5xx after the client's own retries.
        # Named apart from `error` so the dispatcher stops sending siblings into
        # it. Only the local path's mapper raises this. A connection error is
        # left as `error`: a tunnel interruption does not show the origin is down.
        result = _killed_result(
            task_id,
            spec,
            duration_ms,
            state,
            error=str(exc),
            stop_reason="origin_error" if isinstance(exc, LLMServerError) else "error",
            why=f"the worker raised before it could report: {exc}",
        )
    finally:
        # ADR-0156 D9.4: the grant ends with the task.
        read_grant.close()

    _full_output_chars = len(result.full_output)
    _digest_chars = len(result.summary)
    logger.info(
        "sub_agent_complete",
        task_id=task_id_str,
        success=result.success,
        token_count=result.token_count,
        digest_chars=_digest_chars,
        full_output_chars=_full_output_chars,
        truncation_ratio=(_digest_chars / _full_output_chars if _full_output_chars else 0.0),
        error=result.error,
        cost_usd=round(result.cost_usd, 6),
        tokens_generated=result.tokens_generated,
        elapsed_generation_ms=result.elapsed_generation_ms,
        trace_id=trace_id,
        session_id=session_id,
    )

    # FRE-505: durable per-sub-agent audit record (input context + full output +
    # injected digest + truncation ratio) so a decomposition turn is reconstructable
    # from telemetry alone. Best-effort; never raises.
    _emit_sub_agent_capture(
        result,
        spec,
        _context_breakdown,
        trace_id,
        session_id,
        eval_mode,
        rounds=state.capture_rounds(),
    )
    _warn_if_clipped(result, trace_id, session_id)
    _warn_if_narrative_synthesized(result, trace_id, session_id)

    return result


def _parse_llm_response(response: Any) -> str:
    """Extract the content string from a respond() result.

    Real ``llm_client.respond`` returns an ``LLMResponse`` mapping; the
    PARALLEL_INFERENCE path and some tests return a bare string. Both are
    handled so callers never assume a shape they didn't get.

    Args:
        response: The value returned by ``llm_client.respond``.

    Returns:
        The response content string.
    """
    if isinstance(response, Mapping):
        return str(response.get("content") or "")
    return str(response)
