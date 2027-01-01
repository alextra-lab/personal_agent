"""Shared per-call tool dispatch boundary.

`dispatch_tool_call` executes one validated, gate-allowed tool call and returns
its result payload. It is the single dispatch path invoked by both the primary
executor loop (`orchestrator.executor.step_tool_execution`) and the sub-agent
loop (`orchestrator.sub_agent.run_sub_agent`), so it does not re-implement
tool permissions, action-boundary governance (ADR-0063), and per-call
telemetry/``trace_id`` threading (ADR-0074) — all inherited from
`ToolExecutionLayer.execute_tool`; this function adds only parameter
validation, skill-load dedup, per-principal parameter clamping (FRE-1473), and
error formatting.

The function takes the few request primitives it needs (``trace_id``,
``session_id``, ``loaded_skills``) rather than an ``ExecutionContext`` so a
caller without a full primary context can still use it. The gate fields
(``gate_result``, ``loop_policy``, ``args_hash``) are optional: the primary
passes its real loop-gate state; a caller without a loop-gate FSM omits them
and they echo back as ``None`` in the contract dict.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from personal_agent.governance.sub_agent_tools import clamp_sub_agent_tool_params
from personal_agent.orchestrator.loop_gate import GateResult, ToolLoopPolicy, stable_hash
from personal_agent.orchestrator.skills import providers_of
from personal_agent.telemetry import TOOL_CALL_COMPLETED, get_logger
from personal_agent.telemetry.events import SUB_AGENT_TOOL_PARAM_CLAMPED
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.contract import (
    dispatch_error,
    failure_payload,
    render_content,
    render_json,
)
from personal_agent.tools.types import RESULT_TOKEN_CEILING, ToolErrorDetail

if TYPE_CHECKING:
    from personal_agent.governance.worker_read_grant import ReadGrant
    from personal_agent.tools import ToolExecutionLayer
    from personal_agent.transport.events import ToolEndEvent, ToolStartEvent

log = get_logger(__name__)


def _clamp_value_field(name: str, value: object) -> dict[str, object]:
    """Name a clamp value by its type, so one log field holds one type (FRE-1904).

    The log index maps ``requested`` and ``applied`` as numbers. A flag goes under ``<name>_flag``
    and any other value under ``<name>_text``, or Elasticsearch rejects the whole event.

    Args:
        name: ``requested`` or ``applied``.
        value: The value before or after the clamp.

    Returns:
        A one-entry mapping from the field name to the value.
    """
    if isinstance(value, bool):
        return {f"{name}_flag": value}
    if isinstance(value, (int, float)):
        return {name: value}
    return {f"{name}_text": str(value)}


_tool_execution_layer: "ToolExecutionLayer | None" = None


def get_shared_tool_execution_layer() -> "ToolExecutionLayer":
    """Get or create the module-level tool execution layer for non-primary callers.

    A separate singleton from ``executor.py``'s own private
    ``_get_tool_execution_layer`` — that one is module-private to a file large
    enough that a sub-agent loop should not import from it. Both wrap the same
    underlying stateless registry/governance config, so having two instances
    changes no correctness guarantee.

    The layer carries an AG-UI transport, like the primary's, so that a worker's ask
    reaches the same approval card per call (ADR-0156 D8.3, D9.3).

    Returns:
        ToolExecutionLayer instance with the default tool registry.
    """
    global _tool_execution_layer
    if _tool_execution_layer is None:
        from personal_agent.tools import ToolExecutionLayer, get_default_registry  # noqa: PLC0415
        from personal_agent.transport.agui.transport import AGUITransport  # noqa: PLC0415

        _tool_execution_layer = ToolExecutionLayer(
            get_default_registry(), transport=AGUITransport()
        )
    return _tool_execution_layer


def deliver_mid_turn_note(messages: list[dict[str, Any]], note: str) -> str | None:
    """Add a harness note to the history without opening a new user turn (FRE-1524, FRE-1865).

    A ``user`` message after the tool results becomes the turn's last user turn. With
    ``preserve_thinking`` off, the Qwen chat templates then drop the reasoning of every
    earlier assistant message, so the rendered prefix changes and the backend re-prefills
    the whole turn. A ``system`` message in the middle is not an option either: the
    Flash-Next template raises on it. So the note rides on the last tool result: the
    rendered prefix keeps every earlier byte, and the model reads the note after the result.

    The last message is replaced by a copy, never edited in place, because other holders
    can share the dict.

    Args:
        messages: The turn's history. Extended or changed at its tail, in place.
        note: The note text for the model.

    Returns:
        The ``tool_call_id`` of the tool result that carries the note, or ``None`` when the note
        went in as a user message. The caller keeps the id: a result with a note is not what the
        tool returned, and the store does not keep it as sent (FRE-1990).
    """
    last = messages[-1] if messages else None
    if last is not None and last.get("role") == "tool" and isinstance(last.get("content"), str):
        messages[-1] = {**last, "content": f"{last['content']}\n\n{note}"}
        return str(last.get("tool_call_id") or "") or None
    # No tool result ends the list. Either no round has run yet, so no earlier assistant
    # reasoning follows the user's query and there is no cached turn prefix to protect, or the
    # tail is a user message that already ended the cached prefix. The note keeps its old form.
    messages.append({"role": "user", "content": note})
    return None


def not_revealed_error(tool_name: str) -> ToolErrorDetail:
    """Build the refusal of a skill-provided tool that the session has not revealed.

    ADR-0156 A5.5 step 2: the error lists every skill that provides the tool.

    Args:
        tool_name: The skill-provided tool the primary called.

    Returns:
        The model-facing failure.
    """
    providers = ", ".join(providers_of(tool_name)) or "none"
    return dispatch_error(
        "tool_not_revealed",
        f"{tool_name} is not available yet: a skill provides it, and none of its skills is "
        f"loaded in this session. Skills that provide it: {providers}.",
        retryable=True,
        next_action=(
            f"Call read_skill with one of these skills: {providers}. After its result arrives, "
            f"call {tool_name} in a later response."
        ),
    )


def undispatched_failure(tool_name: str, detail: ToolErrorDetail, *, trace_id: str) -> str:
    """Log a call that failed before the execution layer, and return its content.

    Covers the failures that dispatch and the tool loops build themselves: a missing
    parameter, malformed argument JSON, a tool outside a worker's set, and a loop-gate block.
    Each logs ``tool_call_completed`` with ``success: false`` (ADR-0156 D6.3).

    Args:
        tool_name: The tool the model called.
        detail: The model-facing failure.
        trace_id: Request trace identifier.

    Returns:
        The tool message content in the contract shape.
    """
    log.info(
        TOOL_CALL_COMPLETED,
        tool_name=tool_name,
        success=False,
        error_code=detail.code,
        retryable=detail.retryable,
        executed=False,
        trace_id=trace_id,
    )
    return render_json(failure_payload(detail))


def tool_exception_error(tool_name: str, exc: BaseException) -> ToolErrorDetail:
    """Build the failure of a tool call whose dispatch raised.

    Args:
        tool_name: The tool the model called.
        exc: The exception that escaped.

    Returns:
        The model-facing failure, code ``tool_exception``.
    """
    return dispatch_error(
        "tool_exception",
        f"{tool_name} failed to execute: {type(exc).__name__}: {exc}",
        retryable=False,
        next_action="Do not repeat the same call. Use another tool.",
    )


def failure_detail(content: str) -> ToolErrorDetail | None:
    """Read the failure out of a tool message, if it is one (ADR-0156 D6.1).

    Args:
        content: The tool message content.

    Returns:
        The contract failure (code, message, retryable, next_action), or ``None`` when the
        content is a success or is not in the contract shape.
    """
    try:
        payload = json.loads(content)
    except TypeError, ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return None
    try:
        return ToolErrorDetail.model_validate(payload.get("error"))
    except ValidationError:
        return None


async def emit_tool_event(event: "ToolStartEvent | ToolEndEvent", *, trace_id: str) -> None:
    """Send a tool lifecycle event to the turn's session (best-effort, FRE-1547)."""
    from personal_agent.transport.agui.transport import AGUITransport  # noqa: PLC0415

    try:
        await AGUITransport().send_tool_event(event, event.session_id)
    except Exception:
        log.debug(
            "tool_event_emit_failed",
            trace_id=trace_id,
            session_id=event.session_id,
            tool_name=event.tool_name,
        )


async def announce_failed_call(
    *,
    tool_name: str,
    tool_call_id: str,
    content: str,
    session_id: str | None,
    trace_id: str,
) -> None:
    """Show a call that failed without passing through the announced dispatch (FRE-1930).

    A refusal before dispatch (malformed arguments, an unrevealed skill tool, a loop-gate
    block) and a worker's call never run between a ``TOOL_CALL_START`` and its end. This
    sends the pair for one such call, so the user sees the failure as for any other call.
    A success, or a content that is no contract failure, sends nothing. The event carries
    the tool, the code and the message, never the call's arguments.

    Args:
        tool_name: The tool the model called.
        tool_call_id: The model's id for the call.
        content: The tool message content that the model reads.
        session_id: The turn's session, or ``None`` (no panel, no events).
        trace_id: The turn's trace id, for logs.
    """
    detail = failure_detail(content)
    if detail is None or not session_id:
        return
    from personal_agent.transport.events import ToolEndEvent, ToolStartEvent  # noqa: PLC0415

    await emit_tool_event(
        ToolStartEvent(
            tool_name=tool_name, args={}, session_id=session_id, tool_call_id=tool_call_id
        ),
        trace_id=trace_id,
    )
    await emit_tool_event(
        ToolEndEvent(
            tool_name=tool_name,
            result_summary="failed",
            session_id=session_id,
            tool_call_id=tool_call_id,
            error_code=detail.code,
            error_message=detail.message,
        ),
        trace_id=trace_id,
    )


async def dispatch_tool_call(
    *,
    tool_call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    tool_layer: "ToolExecutionLayer",
    trace_ctx: TraceContext,
    trace_id: str,
    session_id: str | None,
    loaded_skills: set[str],
    args_hash: str = "",
    gate_result: GateResult | None = None,
    loop_policy: ToolLoopPolicy | None = None,
    principal: Literal["primary", "sub_agent"] = "primary",
    worker: str | None = None,
    read_grant: ReadGrant | None = None,
    revealed_tools: Collection[str] = (),
) -> dict[str, Any]:
    """Execute one validated tool call and return its result payload.

    This coroutine handles param validation, skill dedup, tool execution (with full governance via ``execute_tool``), and error
    formatting. It does NOT mutate any loop-gate state — gate FSM mutations stay
    sequential in the primary's ``step_tool_execution``.

    Args:
        tool_call_id: Identifier of the tool call from the LLM response.
        tool_name: Name of the tool to execute.
        arguments: Parsed tool arguments.
        tool_layer: Tool execution layer (governance + execution).
        trace_ctx: Trace context for telemetry correlation.
        trace_id: Request trace identifier (for structured logs).
        session_id: Originating session id for cost attribution (ADR-0074).
        loaded_skills: Mutable set of already-loaded skill names (read_skill
            dedup); updated in place when ``read_skill`` loads a new skill.
        args_hash: Stable hash of ``arguments``; echoed back for the primary's
            Phase-3 gate record. Defaults to "" for callers without a gate.
        gate_result: Loop-gate decision from the primary, or ``None``.
        loop_policy: Loop policy from the primary, or ``None``.
        principal: Which governance principal issued this call (FRE-1473).
            ``"sub_agent"`` runs ``arguments`` through
            ``clamp_sub_agent_tool_params`` before anything else, reducing any
            parameter over that principal's declared ceiling and logging each
            reduction. Defaults to ``"primary"``, which never calls the clamp
            function at all — the primary's own tool policy is untouched by
            this parameter's existence, not merely by its value.
        worker: The worker type that makes the call, or ``None`` for the primary.
            An ask from a worker shows the same approval card, per call, with the
            worker named (ADR-0156 D8.3, D9.3).
        read_grant: The worker task's file grant (ADR-0156 D9.4), passed on to ``read``.
            A ``sub_agent`` call to ``read`` without one is refused before it runs.
        revealed_tools: The skill-provided tools that the primary's session revealed
            (ADR-0156 A5.5). A ``primary`` call to a skill-provided tool outside this set is
            refused before it runs. The default reveals nothing, so a caller that omits it
            fails closed. A worker holds its tools from its closed list and ignores it.

    Returns:
        A dict with keys: ``tool_call_id``, ``tool_name``, ``content``,
        ``success``, ``latency_ms``, ``output_hash`` (None on error),
        ``gate_result``, ``args_hash``, ``loop_policy``, ``tool_layer_output``,
        ``tool_layer_error``, ``terminal``, ``terminal_reason``,
        ``terminal_next_step``.
    """
    if principal == "sub_agent":
        arguments, param_clamps = clamp_sub_agent_tool_params(
            tool_name, arguments, tool_layer.governance_config
        )
        for clamp in param_clamps:
            log.info(
                SUB_AGENT_TOOL_PARAM_CLAMPED,
                trace_id=trace_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                principal=principal,
                param=clamp.param,
                **_clamp_value_field("requested", clamp.requested),
                **_clamp_value_field("applied", clamp.applied),
            )

        # ADR-0156 D9.4: a worker reads only the files its task names. A worker path that
        # passes no grant cannot read at all, rather than read without limit.
        if tool_name == "read" and read_grant is None:
            detail = dispatch_error(
                "not_available_to_worker",
                "read is not available to this sub-agent: it holds no file grant.",
                retryable=False,
                next_action="Do not call read. Use the other tools this sub-agent holds.",
            )
            return {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "content": undispatched_failure(tool_name, detail, trace_id=trace_id),
                "success": False,
                "latency_ms": 0,
                "output_hash": None,
                "gate_result": gate_result,
                "args_hash": args_hash,
                "loop_policy": loop_policy,
                "tool_layer_output": None,
                "tool_layer_error": "no_read_grant",
            }

    tool_info = tool_layer.registry.get_tool(tool_name)

    # ADR-0156 A5.5 step 2, at the dispatch boundary: the primary's tool loop refuses an
    # unrevealed skill-provided tool before the loop gate; this refuses it for any other
    # primary caller too.
    if (
        principal == "primary"
        and tool_info is not None
        and tool_info[0].skill_provided
        and tool_name not in revealed_tools
    ):
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": undispatched_failure(
                tool_name, not_revealed_error(tool_name), trace_id=trace_id
            ),
            "success": False,
            "latency_ms": 0,
            "output_hash": None,
            "gate_result": gate_result,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": None,
            "tool_layer_error": "tool_not_revealed",
        }

    # Validate required parameters against the tool definition.
    if tool_info:
        tool_def, _ = tool_info
        required_params = [p.name for p in tool_def.parameters if p.required]
        missing_params = [p for p in required_params if p not in arguments or arguments[p] is None]
        if missing_params:
            log.warning(
                "tool_call_missing_required_params",
                trace_id=trace_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                missing_params=missing_params,
                required_params=required_params,
            )
            detail = dispatch_error(
                "missing_parameter",
                f"{tool_name} is missing required parameters: {', '.join(missing_params)}.",
                retryable=True,
                next_action=f"Call {tool_name} again with {', '.join(missing_params)} included.",
            )
            return {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "content": undispatched_failure(tool_name, detail, trace_id=trace_id),
                "success": False,
                "latency_ms": 0,
                "output_hash": None,
                "gate_result": gate_result,
                "args_hash": args_hash,
                "loop_policy": loop_policy,
                "tool_layer_output": None,
                "tool_layer_error": "missing_required_params",
            }

    # Skill dedup: a body that read_skill already returned this turn stays in the context
    # (ADR-0156 D2.4), so a second body read returns a marker. A file read (``path``) is not
    # deduplicated.
    if tool_name == "read_skill" and not arguments.get("path"):
        _skill_name_arg = str(arguments.get("name", ""))
        if _skill_name_arg and _skill_name_arg in loaded_skills:
            log.debug(
                "read_skill_dedup",
                skill_name=_skill_name_arg,
                trace_id=trace_id,
            )
            return {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "content": render_content(
                    output={
                        "skill_name": _skill_name_arg,
                        "body": f"<skill: {_skill_name_arg} already loaded earlier in this turn>",
                    },
                    error_detail=None,
                ),
                "success": True,
                "latency_ms": 0,
                "output_hash": None,
                "gate_result": gate_result,
                "args_hash": args_hash,
                "loop_policy": loop_policy,
                "tool_layer_output": None,
                "tool_layer_error": None,
            }

    # Execute tool (governance + telemetry happen inside execute_tool).
    try:
        result = await tool_layer.execute_tool(
            tool_name,
            arguments,
            trace_ctx,
            session_id=session_id,
            worker=worker,
            read_grant=read_grant,
            tool_call_id=tool_call_id,
        )

        tool_info = tool_layer.registry.get_tool(tool_name)
        bound_def = tool_info[0] if tool_info else None
        output_hash: str | None = None
        if result.success:
            output_hash = stable_hash(result.output)

            # Track the skills whose body is loaded (ADR-0156 D2). The read_skill tool logs
            # read_skill_invoked itself; no other tool result carries a skill hint.
            if (
                tool_name == "read_skill"
                and isinstance(result.output, dict)
                and "body" in result.output
            ):
                _loaded_name = str(result.output.get("skill_name", ""))
                if _loaded_name:
                    loaded_skills.add(_loaded_name)

        # ADR-0156 D6: one shape for every result. A failure carries its full message
        # (bounded at 2,000 characters), never a clip; a success is bounded per tool.
        content = render_content(
            output=result.output,
            error_detail=None if result.success else result.error_detail,
            max_result_tokens=bound_def.max_result_tokens if bound_def else RESULT_TOKEN_CEILING,
            truncation_next_action=(
                bound_def.truncation_next_action
                if bound_def
                else "Narrow the request and call again."
            ),
            approval=result.metadata.get("approval"),
        )

        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": content,
            "success": result.success,
            "latency_ms": result.latency_ms,
            "output_hash": output_hash,
            "gate_result": gate_result,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": result.output,
            "tool_layer_error": result.error,
            # FRE-402: tools mark non-recoverable failures via ToolResult.metadata.
            "terminal": bool(result.metadata.get("terminal")),
            "terminal_reason": result.metadata.get("terminal_reason"),
            "terminal_next_step": result.metadata.get("terminal_next_step"),
        }

    except Exception as e:
        log.error(
            "tool_execution_exception",
            trace_id=trace_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            error=str(e),
            exc_info=True,
        )
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": undispatched_failure(
                tool_name, tool_exception_error(tool_name, e), trace_id=trace_id
            ),
            "success": False,
            "latency_ms": 0,
            "output_hash": None,
            "gate_result": gate_result,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": None,
            "tool_layer_error": str(e),
            "terminal": False,
            "terminal_reason": None,
            "terminal_next_step": None,
        }
