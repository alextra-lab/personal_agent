"""Tool execution layer with governance, validation, and telemetry.

This module provides the ToolExecutionLayer class that handles tool invocation
with permission checks, argument validation, execution, and telemetry.
"""

import asyncio
import hashlib
import inspect
import json
import os
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any, Literal, Protocol, assert_never
from uuid import uuid4

import httpx
from opentelemetry.trace import Status, StatusCode

from personal_agent.brainstem import ModeManager, get_mode_manager
from personal_agent.config import load_governance_config, settings
from personal_agent.config.governance_loader import LiveGovernanceConfig
from personal_agent.governance.models import GovernanceConfig, Mode
from personal_agent.owner_context import closed_arguments, tool_is_hidden
from personal_agent.probe_context import is_probe_turn
from personal_agent.telemetry import (
    POLICY_VIOLATION,
    TOOL_CALL_COMPLETED,
    TOOL_CALL_FAILED,
    TOOL_CALL_STARTED,
    TraceContext,
    get_logger,
)
from personal_agent.telemetry.events import TOOL_SCHEMA_VALIDATION_FAILED
from personal_agent.telemetry.spans import tool_call_span
from personal_agent.tools.argument_aliases import canonical_arguments
from personal_agent.tools.contract import (
    DispatchCode,
    ToolError,
    dispatch_error,
    legacy_failure_marker,
    render_json,
)
from personal_agent.tools.contract import (
    TerminalToolError as TerminalToolError,
)
from personal_agent.tools.contract import (
    ToolExecutionError as ToolExecutionError,
)
from personal_agent.tools.private_arguments import (
    mask_arguments,
    private_names,
    scrub_text,
)
from personal_agent.tools.registry import ModelChoiceProvider, PreCardCheck, ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolErrorDetail, ToolResult

if TYPE_CHECKING:
    from personal_agent.governance.worker_read_grant import ReadGrant
    from personal_agent.transport.agui.transport import AGUITransport, ApprovalOutcome
    from personal_agent.transport.agui.ws_endpoint import ApprovalDecision
    from personal_agent.transport.events import ApprovalModelChoice

log = get_logger(__name__)

# Name of the executor parameter that receives the injected approval callable
# (ADR-0153 D7). Reserved: the layer removes any model-supplied value of this name
# and sets the real callable, so a tool definition cannot expose it to the model.
_APPROVE_PARAM = "approve"

# Name of the executor parameter that receives a worker task's file grant (ADR-0156
# D9.4). Reserved the same way: a model-supplied value is removed, and the layer sets
# the grant that the worker loop passed.
_READ_GRANT_PARAM = "read_grant"

# Name of the executor parameter that receives the approved card's grant (ADR-0159 D10.3).
# Reserved the same way. It is set only when the call ran because the user approved its card.
_APPROVAL_PARAM = "approval"
_RESERVED_PARAMS = frozenset({_APPROVE_PARAM, _READ_GRANT_PARAM, _APPROVAL_PARAM})

#: What the model reads in a tool result after the owner approved the call (FRE-1917). A call
#: that needed no approval carries no field. A denied call already says so in its error.
_APPROVAL_NOTES: dict[str, str] = {
    "once": "approved once by the owner",
    "session": "approved for this session by the owner",
    "session_rule": "allowed by the owner's earlier approval for this session",
}

#: The longest wait for a durable decision write (ADR-0159 D10.3).
_DURABLE_RECORD_TIMEOUT_SECONDS = 10.0

#: Decision writes that run in the background, held so the event loop does not drop them.
_BACKGROUND_RECORDS: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class ApprovalGrant:
    """The approved card that let this call run (ADR-0159 D10.3).

    The permission layer persisted the decision in ``tool_approval_decisions`` before it built
    the grant, when the write succeeded. A consumer that needs durable consent checks that row.

    Attributes:
        request_id: The card's request id.
        tool_call_id: The model's tool call id, or ``None``.
        args_hash: :func:`approval_args_hash` of ``args``.
        args: The arguments that the card showed.
        model: The model that the owner chose on a card that offered a choice (ADR-0159
            Amendment 1, Q2), or ``None`` for a card with no choice. The decision row holds the
            same value. It is never an argument.
    """

    request_id: str
    tool_call_id: str | None
    args_hash: str
    args: Mapping[str, object]
    model: str | None = None


def approval_args_hash(args: Mapping[str, object]) -> str:
    """Return the SHA-256 of a card's arguments as canonical JSON.

    Args:
        args: The arguments that the card showed.

    Returns:
        64 lowercase hex characters.
    """
    canonical = json.dumps(dict(args), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApproveFn(Protocol):
    """The approval callable injected into executors that declare ``approve``."""

    async def __call__(self, *, args: Mapping[str, Any], reason: str) -> "ApprovalDecision":
        """Send one approval request and return the owner's decision.

        Args:
            args: The trusted values the owner sees on the approval card.
            reason: Why the tool asks for approval.

        Returns:
            The decision. ``deny`` when no approval channel exists.
        """
        ...


@dataclass(frozen=True)
class PermissionGranted:
    """A permission check that lets the call run.

    Attributes:
        approval: The approved card, when the call ran because the user approved it.
        approval_scope: What the model reads about the approval. ``once`` and ``session`` are set
            with ``approval``: ``session`` only for an unmatched call that the user allowed for
            the session, and an answer for the session to an explicit ask rule runs this call
            once. ``session_rule`` has no ``approval``: a later call that ran through the
            session rule that an owner approval created, with no card (FRE-1917). A standing
            allow rule of the permissions file sets none.
    """

    approval: ApprovalGrant | None = None
    approval_scope: Literal["once", "session", "session_rule"] | None = None
    allowed: Literal[True] = True


@dataclass(frozen=True)
class PermissionRefused:
    """A permission check that refuses the call.

    Attributes:
        reason: Short machine-readable reason, logged and kept in ``ToolResult.error``.
        error: The failure the model gets (ADR-0156 D6.1). A refusal cannot exist without it.
    """

    reason: str
    error: ToolErrorDetail
    allowed: Literal[False] = False


#: Result of a permission check.
PermissionResult = PermissionGranted | PermissionRefused


#: One approval card at a time per session. The PWA shows a single card, and a round's tool
#: calls (and a fan-out's workers) can ask at the same moment: without this a second card
#: would replace the first, which would then time out unanswered (FRE-1574 review).
_APPROVAL_LOCKS: dict[str, asyncio.Lock] = {}


def argument_length(arguments: str | Mapping[str, Any]) -> int:
    """Return the size of a tool call's arguments in characters, without their text.

    Args:
        arguments: The raw argument string a client hands over, or the parsed arguments.

    Returns:
        The string length, or the length of the arguments as JSON.
    """
    if isinstance(arguments, str):
        return len(arguments)
    return len(json.dumps(arguments, default=str))


def _permission_refusal(
    *,
    tool_name: str,
    reason: str,
    code: DispatchCode,
    message: str,
    next_action: str,
) -> PermissionRefused:
    """Build a refusal whose error tells the model what was refused and what to do next.

    Args:
        tool_name: The refused tool.
        reason: Short machine-readable reason, logged and kept in ``ToolResult.error``.
        code: Stable error code for the model.
        message: What was refused, by which rule, and why. Bounded at 2,000 characters.
        next_action: The next call that can work, or that none exists.

    Returns:
        The refusal.
    """
    return PermissionRefused(
        reason=reason,
        error=dispatch_error(
            code, f"{tool_name}: {message}", retryable=False, next_action=next_action
        ),
    )


def _logged_subject(
    tool_name: str,
    refused: str | None,
    arguments: Mapping[str, Any],
    private: frozenset[str],
) -> str | None:
    """Return the refused subject of a decision as a log record may hold it (FRE-1941).

    For a tool other than ``bash``, the subject is the arguments as canonical JSON. It is
    rebuilt from the masked arguments. Any other subject is scrubbed of the private values.

    Args:
        tool_name: The tool of the call.
        refused: The subject that the decision names, or ``None``.
        arguments: The call's arguments.
        private: The private parameter names of the tool.

    Returns:
        The subject with each private value masked.
    """
    if refused is None or not private:
        return refused
    # Imported here, for the reason given in ``_check_permissions``.
    from personal_agent.governance.permissions import canonical_arguments  # noqa: PLC0415

    try:
        if refused == canonical_arguments(arguments):
            return canonical_arguments(mask_arguments(arguments, private))
    except TypeError:
        pass
    return scrub_text(refused, arguments, private)


def _quote(text: str | None, limit: int = 600) -> str:
    """Quote a refused subcommand or argument set for a message.

    Args:
        text: The refused text.
        limit: Longest text kept.

    Returns:
        The text in backticks, cut to ``limit`` characters.
    """
    value = text or ""
    if len(value) > limit:
        value = value[:limit] + "…"
    return f"`{value}`"


def _expand_path(path: str) -> str:
    """Expand the home directory in a model's path. ``$VAR`` stays literal text (FRE-1729).

    Args:
        path: Path string from a model.

    Returns:
        Expanded path string.
    """
    return os.path.expanduser(path)


def _expand_pattern(pattern: str) -> str:
    """Expand an operator's pattern with environment variables and the home directory.

    Args:
        pattern: Glob pattern from the governance config.

    Returns:
        Expanded pattern string.
    """
    return os.path.expanduser(os.path.expandvars(pattern))


def _validate_path_against_patterns(path: str, patterns: list[str]) -> bool:
    """Check if path matches any pattern.

    Args:
        path: Path to check.
        patterns: List of glob patterns.

    Returns:
        True if path matches any pattern, False otherwise.
    """
    expanded_path = _expand_path(path)
    return any(fnmatch(expanded_path, _expand_pattern(pattern)) for pattern in patterns)


def _governance_refusal(
    code: DispatchCode, reason: str, next_action: str, *, retryable: bool = False
) -> PermissionRefused:
    """Build a mode or argument refusal with its model-facing failure.

    Args:
        code: The dispatch failure code.
        reason: What was refused and why; also the logged reason.
        next_action: The next call that can work.
        retryable: Whether a corrected call can succeed.

    Returns:
        The refusal.
    """
    return PermissionRefused(
        reason=reason,
        error=dispatch_error(code, reason, retryable=retryable, next_action=next_action),
    )


# FRE-1678: an artifact has no file path. Without this hint, the model searches the file system
# for the artifact it was asked about. ``read`` adds it to every path refusal.
_ARTIFACT_READ_HINT = (
    " An artifact has no file path. To read an artifact, call artifact_read with its artifact_id."
)

# The tools whose ``path`` may name ``/workspace``, the folder of the chat session (FRE-1862).
_SESSION_WORKSPACE_TOOLS = frozenset({"read", "write", "edit"})


def _names_session_workspace_path(path: str) -> bool:
    """Tell whether a path is ``/workspace`` or lies in the workspace volume (FRE-1875).

    The first is mapped to the real path of the own folder. The second is refused unless it lies
    in the own folder, so a path that the tool would refuse gets no approval card.

    Args:
        path: The ``path`` argument of ``read``, ``write`` or ``edit``.

    Returns:
        True when :func:`~personal_agent.tools.primitives.session_workspace.resolve_path` must
        decide the path.
    """
    if path == "/workspace" or path.startswith("/workspace/"):
        return True
    # Imported here: the primitive tools import this package.
    from personal_agent.tools.primitives.session_workspace import (  # noqa: PLC0415
        in_workspace_volume,
    )

    return in_workspace_volume(_expand_path(path))


def _validate_tool_arguments(
    tool_name: str,
    arguments: dict[str, Any],
    governance_config: GovernanceConfig,
    session_id: str | None = None,
    trace_id: str | None = None,
) -> PermissionResult:
    """Validate tool arguments against governance policies.

    A ``/workspace`` path of ``read``, ``write`` or ``edit`` is resolved to the real path in the
    session folder first, as the tool does, and the path rules apply to that real path. A path
    that leaves the folder, or lies in another session's folder, is refused here (FRE-1862). So is
    any other path in the workspace volume that is outside the own folder (FRE-1875).

    Args:
        tool_name: Name of the tool.
        arguments: Tool arguments to validate.
        governance_config: Governance configuration.
        session_id: The session id of the call. It names the folder behind ``/workspace``.
        trace_id: The trace id of the call. For ``read`` it names the scratch folder of this
            turn's ``run_python`` call, which stays readable (FRE-1875).

    Returns:
        PermissionResult indicating if validation passed.
    """
    tool_policy = governance_config.tools.get(tool_name)
    if not tool_policy:
        # No specific policy, allow (will be checked by mode check)
        return PermissionGranted()

    # Check path allowlists/denylists for file operations
    if "path" in arguments:
        path = arguments["path"]
        if not isinstance(path, str):
            return _governance_refusal(
                "invalid_arguments",
                "Path must be a string",
                "Call again with path as a string.",
                retryable=True,
            )

        if tool_name in _SESSION_WORKSPACE_TOOLS and _names_session_workspace_path(path):
            # Imported here: the primitive tools import this package.
            from personal_agent.tools.primitives.session_workspace import (  # noqa: PLC0415
                resolve_path,
            )

            try:
                path = str(
                    resolve_path(
                        _expand_path(path),
                        session_id,
                        trace_id=trace_id,
                        allow_own_scratch=tool_name == "read",
                    )
                )
            except ToolError as exc:
                return _governance_refusal(
                    "path_refused",
                    exc.message,
                    exc.next_action + (_ARTIFACT_READ_HINT if tool_name == "read" else ""),
                )
            except OSError, RuntimeError, ValueError:
                # A NUL byte or a lone surrogate makes the mapping raise ValueError; a link loop
                # raises OSError or RuntimeError. The policy check refuses, as it did before FRE-1862.
                return _governance_refusal(
                    "path_refused",
                    f"Path {path!r} is not a usable path",  # repr: a lone surrogate cannot encode
                    "Do not retry this path. Use a path that the path rules allow."
                    + (_ARTIFACT_READ_HINT if tool_name == "read" else ""),
                )

        # Check forbidden paths first (more restrictive)
        if tool_policy.forbidden_paths:
            if _validate_path_against_patterns(path, tool_policy.forbidden_paths):
                return _governance_refusal(
                    "path_refused",
                    f"Path {path} is in forbidden paths",
                    "Do not retry this path. Use a path that the path rules allow.",
                )

        # Check allowed paths (if specified)
        if tool_policy.allowed_paths:
            if not _validate_path_against_patterns(path, tool_policy.allowed_paths):
                next_action = "Do not retry this path. Use a path that the path rules allow."
                if tool_name == "read":
                    next_action += _ARTIFACT_READ_HINT
                return _governance_refusal(
                    "path_refused", f"Path {path} is not in allowed paths", next_action
                )

    # Check file size limits
    if "max_size_mb" in arguments and tool_policy.max_file_size_mb:
        max_size_mb = arguments.get("max_size_mb")
        if max_size_mb and max_size_mb > tool_policy.max_file_size_mb:
            return _governance_refusal(
                "invalid_arguments",
                f"Requested max_size_mb {max_size_mb} exceeds limit {tool_policy.max_file_size_mb}",
                f"Call again with max_size_mb at most {tool_policy.max_file_size_mb}.",
                retryable=True,
            )

    return PermissionGranted()


async def _record_decision(
    *,
    transport: "AGUITransport",
    request_id: str,
    tool_call_id: str | None,
    session_id: str,
    trace_ctx: TraceContext,
    tool_name: str,
    args_hash: str,
    decision: "ApprovalOutcome",
    durable: bool,
    model_id: str | None = None,
) -> None:
    """Persist a card's decision (ADR-0159 D10.3). A failure is logged and changes nothing.

    The outcome of the call does not depend on this write, so no tool's approval changes. A tool
    that requires durable consent declares ``approval``. For it the write completes before the
    call runs, and the tool checks the row itself. For every other tool the write runs in the
    background, so a slow database does not delay the approved call.

    Args:
        transport: The transport that showed the card.
        request_id: The card's request id.
        tool_call_id: The model's tool call id, or ``None``.
        session_id: The session of the card.
        trace_ctx: Trace context of this invocation.
        tool_name: The tool that asked.
        args_hash: :func:`approval_args_hash` of the card's arguments.
        decision: The decision that took effect.
        durable: Wait for the write. Set for an executor that declares ``approval``.
        model_id: The model that the owner chose on a card that offered a choice, or ``None``.
    """

    async def write() -> None:
        try:
            await transport.record_approval_decision(
                request_id=request_id,
                tool_call_id=tool_call_id,
                session_id=session_id,
                trace_id=trace_ctx.trace_id,
                tool=tool_name,
                args_hash=args_hash,
                decision=decision,
                model_id=model_id,
            )
        except Exception as exc:  # noqa: BLE001 — a failed record never changes the call's outcome
            log.warning(
                "approval_decision_persist_failed",
                tool_name=tool_name,
                request_id=request_id,
                decision=decision,
                error=type(exc).__name__,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return
        log.info(
            "approval_decision_persisted",
            tool_name=tool_name,
            request_id=request_id,
            tool_call_id=tool_call_id,
            decision=decision,
            trace_id=trace_ctx.trace_id,
            session_id=session_id,
        )

    if durable:
        try:
            # Bounded, so a stalled database does not hold the turn after the user answered. If
            # the cancel lands after the commit, the row exists, and the tool's insert reads it.
            await asyncio.wait_for(write(), timeout=_DURABLE_RECORD_TIMEOUT_SECONDS)
        except TimeoutError:
            log.warning(
                "approval_decision_persist_timed_out",
                tool_name=tool_name,
                request_id=request_id,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
        return
    task = asyncio.create_task(write())
    _BACKGROUND_RECORDS.add(task)
    task.add_done_callback(_BACKGROUND_RECORDS.discard)


def _outcome(answer: "ApprovalDecision", *, explicit: bool) -> "ApprovalOutcome":
    """Return the decision that took effect for an answer.

    Args:
        answer: The card's answer.
        explicit: Whether an explicit ask rule matched. A session answer to it runs once.

    Returns:
        The decision to record.
    """
    match answer.decision:
        case "approve_session":
            return "approve" if explicit else "approve_session"
        case "approve" | "deny" | "timeout" | "connection_lost":
            return answer.decision
        case _:
            assert_never(answer.decision)


async def _request_approval(
    *,
    transport: "AGUITransport",
    request_id: str,
    tool_name: str,
    args: Mapping[str, Any],
    reason: str,
    session_id: str,
    trace_ctx: TraceContext,
    worker: str | None = None,
    session_option: bool = False,
    model_choice: "ApprovalModelChoice | None" = None,
) -> "ApprovalDecision":
    """Send one approval request through the AG-UI transport and wait for the decision.

    Shared by the generic gate in :func:`_check_permissions` and the ``approve``
    callable injected into executors, so both send the same request.

    Args:
        transport: AG-UI transport for the round trip.
        request_id: The card's request id.
        tool_name: Tool awaiting approval.
        args: Values shown on the approval card.
        reason: Human-readable reason shown on the card.
        session_id: Session the request belongs to.
        trace_ctx: Trace context of this invocation.
        worker: The worker type that asks, or ``None`` for the primary (ADR-0156 D8.3).
        session_option: Whether the card offers "allow for this session". Only a call that
            matched no rule offers it (D8.3).
        model_choice: The models that the card lets the owner choose from, or ``None``.

    Returns:
        The owner's decision, or a timeout or connection-lost decision.
    """
    # Import here to avoid circular imports at module load time.
    from personal_agent.transport.agui.transport import phase_span  # noqa: PLC0415
    from personal_agent.transport.events import Phase  # noqa: PLC0415

    # ADR-0123 §1 (FRE-934): the turn is blocked on the user's approval —
    # an explicit WAITING_FOR_CHOICE phase (excluded from the AC-2 clock).
    lock = _APPROVAL_LOCKS.setdefault(session_id, asyncio.Lock())
    async with (
        lock,
        phase_span(session_id=session_id, phase=Phase.WAITING_FOR_CHOICE, detail=tool_name),
    ):
        return await transport.request_tool_approval(
            request_id=request_id,
            trace_id=trace_ctx.trace_id,
            session_id=session_id,
            tool=tool_name,
            args=args,
            risk_level="high",  # primitives will pass the real level later
            reason=reason,
            timeout_seconds=settings.approval_timeout_seconds,
            worker=worker,
            session_option=session_option,
            model_choice=model_choice,
        )


def mode_refusal(
    tool_name: str,
    tool_def: ToolDefinition,
    mode: Mode,
    governance_config: GovernanceConfig,
) -> PermissionRefused | None:
    """Refuse a call that the current mode does not allow.

    The governance policy's allowed_in_modes is authoritative when a policy is configured for
    this tool (ADR-0063 §D1, FRE-1358) — an empty list means "allowed nowhere", not "unset".
    tool_def.allowed_modes is the fallback for tools with no governance entry. The primary's
    tool loop also runs this check before the loop gate for a skill-provided tool (ADR-0156
    A5.5 step 3).

    Args:
        tool_name: Name of the tool.
        tool_def: Tool definition.
        mode: The current operational mode.
        governance_config: Governance configuration.

    Returns:
        The refusal, or ``None`` when the mode allows the tool.
    """
    mode_str = mode.value
    tool_policy = governance_config.tools.get(tool_name)
    mode_next = (
        f"Do not retry {tool_name} while the agent is in {mode_str} mode. "
        "Use another tool, or tell the user that the mode blocks it."
    )
    if tool_policy is not None:
        if mode_str not in tool_policy.allowed_in_modes:
            return _governance_refusal(
                "mode_refused", f"Tool not allowed in {mode_str} mode", mode_next
            )
    elif mode_str not in tool_def.allowed_modes:
        return _governance_refusal(
            "mode_refused", f"Tool not allowed in {mode_str} mode", mode_next
        )

    # Check tool policy for forbidden modes
    if tool_policy and mode_str in tool_policy.forbidden_in_modes:
        return _governance_refusal("mode_refused", f"Tool forbidden in {mode_str} mode", mode_next)
    return None


async def _check_permissions(
    tool_name: str,
    tool_def: Any,
    arguments: dict[str, Any],
    current_mode: Mode,
    governance_config: GovernanceConfig,
    transport: "AGUITransport | None" = None,
    session_id: str | None = None,
    *,
    trace_ctx: TraceContext,
    worker: str | None = None,
    tool_call_id: str | None = None,
    durable: bool = False,
    pre_card_check: PreCardCheck | None = None,
    model_choice: ModelChoiceProvider | None = None,
) -> PermissionResult:
    """Check whether a call may run: mode, arguments, then the permission rules.

    The permission rules (ADR-0156 D8, ``config/governance/permissions.yaml``) decide deny,
    ask or allow. An ask shows the approval card and runs only on the user's yes. With no
    approval surface (``approval_ui_enabled`` false, no session id, no transport, no PWA
    client) an ask is denied (D8.4, ADR-0063 Amendment B). A rule-load error or an evaluation
    error denies (D8.1). Every refusal carries an error that names the refused subcommand and
    the rule, so the model can choose its next call.

    Args:
        tool_name: Name of the tool.
        tool_def: Tool definition.
        arguments: Tool arguments.
        current_mode: Current operational mode.
        governance_config: Governance configuration.
        transport: AG-UI transport for the approval card, or ``None``.
        session_id: Session identifier forwarded to the approval waiter.
        trace_ctx: Trace context for telemetry correlation in approval events.
        worker: The worker type that makes the call, or ``None`` for the primary. Shown on
            the card (D8.3).
        tool_call_id: The model's tool call id, recorded with the card's decision.
        durable: Write the decision before the call runs (an executor that declares
            ``approval``). Otherwise the write runs in the background.
        pre_card_check: The tool's check that runs just before the card, or ``None``. A
            ``ToolError`` from it refuses the call with no card (FRE-1687).
        model_choice: The tool's source of the models that its card offers, or ``None``. The
            card shows them, and the owner's answer names one (ADR-0159 Amendment 1, Q2). A
            name that the card did not offer refuses the call. An answer with no name means the
            card's default.

    Returns:
        PermissionResult indicating if execution is allowed. A call that ran because the user
        approved its card carries the :class:`ApprovalGrant`. Every card's decision is persisted
        (ADR-0159 D10.3).
    """
    # Imported here: the rules import the bash matcher, which imports a tools module, and
    # this module is imported while ``personal_agent.tools`` initialises.
    from personal_agent.governance.permissions import decide_permission  # noqa: PLC0415
    from personal_agent.governance.session_rules import (  # noqa: PLC0415
        add_session_rule,
        session_rules,
    )

    # 1. Mode check.
    mode_str = current_mode.value
    refused_by_mode = mode_refusal(tool_name, tool_def, current_mode, governance_config)
    if refused_by_mode is not None:
        return refused_by_mode

    # 2. Argument validation, before the card: never ask the user about a call that a path
    # rule refuses anyway.
    # The tool maps ``/workspace`` with the session id of its trace context, so the check does too.
    validation_result = _validate_tool_arguments(
        tool_name, arguments, governance_config, trace_ctx.session_id, trace_ctx.trace_id
    )
    if isinstance(validation_result, PermissionRefused):
        return validation_result

    # 3. The permission rules (ADR-0156 D8). FRE-1747: they see the declared parameters only. The
    # execution layer drops an undeclared argument later, so the decision, its refusal text, the
    # card, the stored session rule and the later match of that rule are about the same call. An
    # undeclared key can neither reach the owner's card nor make a session rule miss. A declared
    # argument that differs still changes the call, so a rule never widens. The pre-card check
    # still reads the arguments as the model sent them.
    sent_arguments = arguments
    if tool_def is not None:
        declared = {p.name for p in tool_def.parameters}
        arguments = {k: v for k, v in sent_arguments.items() if k in declared}
    decision = decide_permission(
        tool_name, arguments, mode_str, session_rules=session_rules(session_id)
    )
    # FRE-1941: the refused subject of a tool call is its arguments as JSON. The log holds it
    # with each private value masked. The card and the refusal text keep the real one.
    private = private_names(tool_def) if tool_def is not None else frozenset()
    logged_subject = _logged_subject(tool_name, decision.refused, arguments, private)
    # A session rule is a call's arguments as JSON, so its text holds the values too.
    logged_rule = scrub_text(decision.rule, arguments, private) if decision.rule else None
    log.info(
        "permission_evaluated",
        tool_name=tool_name,
        mode=mode_str,
        decision=decision.decision,
        rule=logged_rule,
        refused_subject=logged_subject,
        reason=decision.reason,
        explicit_ask=decision.explicit,
        worker=worker,
        trace_id=trace_ctx.trace_id,
        session_id=session_id,
    )
    if decision.decision == "allow":
        # FRE-1917: a session rule is the owner's earlier approval. Only that form has the
        # ``tool(=`` text (a rules file may not hold it, D8.3), so a standing allow rule never
        # matches here.
        if decision.rule is not None and decision.rule.startswith(f"{tool_name}(="):
            return PermissionGranted(approval_scope="session_rule")
        return PermissionGranted()
    if decision.decision == "deny":
        return _permission_refusal(
            tool_name=tool_name,
            reason="permission_deny_rule" if decision.rule else "permission_rules_error",
            code="permission_denied" if decision.rule else "permission_rules_unavailable",
            message=(
                f"refused {_quote(decision.refused)}. Rule: {decision.rule or 'none'}. "
                f"{decision.reason}"
            ),
            next_action=(
                "Do not retry this call. Use another tool or a different command."
                if decision.rule
                else "No call can run until the permission rules load. Tell the user."
            ),
        )

    # 4. Ask: the card, or a denial when there is no approval surface (D8.4).
    asked = (
        f"{_quote(decision.refused)} needs the user's approval "
        f"({decision.reason}; rule: {decision.rule or 'no rule allows it'})"
    )
    unanswered_next = (
        "Do not retry the same call. Use a command or tool that the allow rules cover, "
        "or tell the user what you need to run and why."
    )

    def unanswered(cause: str, event: str, reason: str) -> PermissionResult:
        log.warning(
            event,
            tool_name=tool_name,
            mode=mode_str,
            refused_subject=logged_subject,
            rule=logged_rule,
            worker=worker,
            trace_id=trace_ctx.trace_id,
            session_id=session_id,
        )
        return _permission_refusal(
            tool_name=tool_name,
            reason=reason,
            code="approval_unavailable",
            message=f"{asked}, and {cause}. It did not run.",
            next_action=unanswered_next,
        )

    if not settings.approval_ui_enabled:
        return unanswered(
            "the approval UI is disabled on this deployment",
            "approval_ui_disabled_denied",
            "approval_ui_disabled",
        )
    if not session_id:
        return unanswered(
            "this call has no session to ask in",
            "approval_denied_no_session_id",
            "approval_no_session_id",
        )
    if transport is None:
        return unanswered(
            "no approval channel is attached",
            "approval_denied_no_transport",
            "approval_no_transport",
        )

    card_fields: Mapping[str, object] | None = None
    if pre_card_check is not None:
        try:
            card_fields = await pre_card_check(sent_arguments, trace_ctx)
        except ToolError as refused:
            log.info(
                "tool_refused_before_card",
                tool_name=tool_name,
                error_code=refused.code,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return PermissionRefused(reason=f"pre_card_{refused.code}", error=refused.detail)
        except Exception as exc:  # noqa: BLE001 — a card without its check is not shown (FRE-1828)
            log.warning(
                "tool_pre_card_check_failed",
                tool_name=tool_name,
                error=type(exc).__name__,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _permission_refusal(
                tool_name=tool_name,
                reason="pre_card_check_failed",
                code="approval_unavailable",
                message=f"{asked}, and the check before its card failed. It did not run.",
                next_action="Retry once. If it fails again, tell the user.",
            )
    if card_fields:
        # FRE-1828: the gateway's fields win over the model's, and they enter the card, the hash
        # and the grant, so the owner approves what the executor will use. The executor gets the
        # model's arguments, filtered to the tool's parameters. A card field with the name of a
        # parameter or of a reserved one would show a value that the tool never receives.
        clash = sorted(
            set(card_fields) & ({p.name for p in tool_def.parameters} | _RESERVED_PARAMS)
        )
        if clash:
            log.error(
                "tool_pre_card_field_clash",
                tool_name=tool_name,
                fields=clash,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _permission_refusal(
                tool_name=tool_name,
                reason="pre_card_field_clash",
                code="approval_unavailable",
                message=f"{asked}, and the check before its card named a parameter of the tool. "
                "It did not run.",
                next_action="Do not retry. Tell the user that the tool is misconfigured.",
            )
        arguments = {**arguments, **card_fields}

    choice: "ApprovalModelChoice | None" = None
    if model_choice is not None:
        try:
            choice = await model_choice()
        except Exception as exc:  # noqa: BLE001 — a card that cannot offer its models is not shown
            log.warning(
                "approval_model_choice_unavailable",
                tool_name=tool_name,
                error=type(exc).__name__,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return unanswered(
                "the models that its card offers could not be read",
                "approval_model_choice_unavailable",
                "approval_model_choice_unavailable",
            )

    request_id = str(uuid4())
    answer = await _request_approval(
        transport=transport,
        request_id=request_id,
        tool_name=tool_name,
        args=arguments,
        reason=decision.reason if decision.explicit else f"{decision.reason}: {decision.refused}",
        session_id=session_id,
        trace_ctx=trace_ctx,
        worker=worker,
        session_option=not decision.explicit,
        model_choice=choice,
    )
    args_hash = approval_args_hash(arguments)
    outcome_now = _outcome(answer, explicit=decision.explicit)
    # The owner's model. An approval with no name takes the card's default. A name that the card
    # did not offer is not an approval: it is recorded as a denial and refuses the call.
    chosen: str | None = None
    model_refused = False
    if choice is not None and outcome_now in ("approve", "approve_session"):
        chosen = choice.default if answer.model is None else answer.model
        if chosen not in choice.ids:
            log.warning(
                "approval_model_not_offered",
                tool_name=tool_name,
                request_id=request_id,
                offered=sorted(choice.ids),
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            chosen = None
            outcome_now = "deny"
            model_refused = True
    await _record_decision(
        transport=transport,
        request_id=request_id,
        tool_call_id=tool_call_id,
        session_id=session_id,
        trace_ctx=trace_ctx,
        tool_name=tool_name,
        args_hash=args_hash,
        decision=outcome_now,
        durable=durable,
        model_id=chosen,
    )
    if model_refused:
        return _permission_refusal(
            tool_name=tool_name,
            reason="approval_model_not_offered",
            code="denied_by_user",
            message=f"{asked}, and the answer named a model that the card did not offer. "
            "It did not run.",
            next_action=unanswered_next,
        )
    grant = ApprovalGrant(
        request_id=request_id,
        tool_call_id=tool_call_id,
        args_hash=args_hash,
        args=dict(arguments),
        model=chosen,
    )
    if answer.decision == "approve":
        log.info(
            "approval_granted",
            tool_name=tool_name,
            scope="once",
            worker=worker,
            trace_id=trace_ctx.trace_id,
            session_id=session_id,
        )
        return PermissionGranted(approval=grant, approval_scope="once")
    if answer.decision == "approve_session":
        # Only an unmatched call may add a session rule; an explicit ask is never
        # overridden (D8.3). A session answer to an explicit ask runs this call once.
        scope: Literal["once", "session"] = "once"
        if not decision.explicit:
            rule_text = add_session_rule(session_id, tool_name, arguments)
            scope = "session"
            log.info(
                "approval_session_rule_added",
                tool_name=tool_name,
                rule=scrub_text(rule_text, arguments, private),
                worker=worker,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
        log.info(
            "approval_granted",
            tool_name=tool_name,
            scope=scope,
            worker=worker,
            trace_id=trace_ctx.trace_id,
            session_id=session_id,
        )
        return PermissionGranted(approval=grant, approval_scope=scope)

    outcomes: dict[str, tuple[str, str, DispatchCode]] = {
        "deny": ("the user denied it", "approval_denied_by_user", "denied_by_user"),
        "timeout": (
            "the card timed out with no answer",
            "approval_timeout",
            "approval_timed_out",
        ),
        "connection_lost": (
            "no PWA client is connected to answer",
            "approval_no_client",
            "approval_unavailable",
        ),
    }
    outcome = outcomes.get(
        answer.decision,
        ("the answer was not an approval", "approval_not_approved", "denied_by_user"),
    )
    log.warning(
        "approval_denied",
        tool_name=tool_name,
        mode=mode_str,
        decision=answer.decision,
        refused_subject=logged_subject,
        worker=worker,
        trace_id=trace_ctx.trace_id,
        session_id=session_id,
    )
    return _permission_refusal(
        tool_name=tool_name,
        reason=outcome[1],
        code=outcome[2],
        message=f"{asked}, and {outcome[0]}. It did not run.",
        next_action=unanswered_next,
    )


def _argument_is_on(value: object) -> bool:
    """Return whether a model-supplied flag is on. A string such as ``"false"`` is off."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off")
    return bool(value)


class ToolExecutionLayer:
    """Handles tool invocation with governance, validation, and telemetry."""

    def __init__(
        self,
        registry: ToolRegistry,
        governance_config: GovernanceConfig | None = None,
        mode_manager: ModeManager | None = None,
        transport: "AGUITransport | None" = None,
    ) -> None:
        """Initialize tool execution layer.

        Args:
            registry: Tool registry containing registered tools.
            governance_config: Governance configuration. If None, loads from default.
            mode_manager: Mode manager. If None, uses global instance.
            transport: Optional AG-UI transport used for interactive tool-approval
                round-trips (FRE-261).  When ``None`` and the approval UI is
                enabled, approval-required tools are denied (FRE-1535).
        """
        self.registry = registry
        # With no config passed, the layer follows the stored overrides (FRE-1724).
        self._live_governance = (
            LiveGovernanceConfig(load_governance_config) if governance_config is None else None
        )
        self._governance_config = governance_config

        if mode_manager is None:
            self.mode_manager = get_mode_manager()
        else:
            self.mode_manager = mode_manager

        self.transport = transport

        log.debug("tool_execution_layer_initialized")

    @property
    def governance_config(self) -> GovernanceConfig:
        """Return the config passed to this layer, or the live config with the stored overrides."""
        if self._governance_config is not None:
            return self._governance_config
        assert self._live_governance is not None
        return self._live_governance.get()

    @governance_config.setter
    def governance_config(self, config: GovernanceConfig) -> None:
        self._governance_config = config

    def _build_approve(
        self,
        tool_name: str,
        session_id: str | None,
        trace_ctx: TraceContext,
        tool_call_id: str | None = None,
    ) -> ApproveFn:
        """Build the approval callable for one invocation (ADR-0153 D7).

        The callable sends one request through this layer's transport.  It fails
        closed: with the approval UI disabled, no session id, or no transport it
        returns ``deny`` and sends nothing.

        Args:
            tool_name: Tool the request is made for.
            session_id: Session of this invocation.
            trace_ctx: Trace context of this invocation.
            tool_call_id: The model's tool call id, recorded with each decision.

        Returns:
            The callable bound to this invocation. Each decision it receives is persisted
            (ADR-0159 D10.3).
        """
        transport = self.transport

        async def approve(*, args: Mapping[str, Any], reason: str) -> "ApprovalDecision":
            from personal_agent.transport.agui.ws_endpoint import (  # noqa: PLC0415
                ApprovalDecision,
            )

            if not settings.approval_ui_enabled:
                cause = "ui_disabled"
            elif not session_id:
                cause = "no_session_id"
            elif transport is None:
                cause = "no_transport"
            else:
                request_id = str(uuid4())
                answer = await _request_approval(
                    transport=transport,
                    request_id=request_id,
                    tool_name=tool_name,
                    args=args,
                    reason=reason,
                    session_id=session_id,
                    trace_ctx=trace_ctx,
                )
                await _record_decision(
                    transport=transport,
                    request_id=request_id,
                    tool_call_id=tool_call_id,
                    session_id=session_id,
                    trace_ctx=trace_ctx,
                    tool_name=tool_name,
                    args_hash=approval_args_hash(args),
                    decision=_outcome(answer, explicit=True),
                    durable=False,
                )
                return answer
            log.warning(
                "approval_callable_denied",
                tool_name=tool_name,
                cause=cause,
                trace_id=trace_ctx.trace_id,
            )
            return ApprovalDecision(decision="deny", reason=cause)

        return approve

    async def execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        trace_ctx: TraceContext,
        session_id: str | None = None,
        worker: str | None = None,
        read_grant: "ReadGrant | None" = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        """Execute a tool with full governance and observability.

        An executor that declares an ``approve`` parameter receives an
        :class:`ApproveFn` bound to this call (ADR-0153 D7).  The name is
        reserved: a model-supplied ``approve`` argument is always dropped.  Only
        async executors may declare it.

        An executor that declares a ``read_grant`` parameter receives
        ``read_grant`` (ADR-0156 D9.4), and a model-supplied value is dropped.
        A worker call to such an executor without a grant is refused before it
        runs, so a worker path that forgets the grant cannot read without limit.

        An executor that declares an ``approval`` parameter receives the
        :class:`ApprovalGrant` of the card that the user approved for this call,
        or ``None`` when no card was approved (ADR-0159 D10.3).  A model-supplied
        value is dropped.

        A tool registered with a ``pre_card_check`` can refuse the call just
        before its card (FRE-1687).

        Args:
            tool_name: Name of the tool to execute.
            arguments: Tool arguments (keyword arguments for executor).
            trace_ctx: Trace context for telemetry.
            session_id: Optional session identifier forwarded to the approval
                waiter so that approval requests are scoped to the originating
                session.
            worker: The worker type that makes the call, or ``None`` for the
                primary.  An ask from a worker shows the same card, per call,
                with the worker named (ADR-0156 D8.3, D9.3).
            read_grant: A worker task's file grant, injected into an executor
                that declares ``read_grant``.
            tool_call_id: The model's tool call id, recorded with a card's
                decision (ADR-0159 D10.3).

        Returns:
            ToolResult with execution outcome.
        """
        # FRE-1969: a caller that did not map an old parameter name (a test, a script) is mapped
        # here, before the permission rules, the logs and the schema check read the arguments.
        arguments = canonical_arguments(tool_name, arguments)

        # 0. FRE-1886: a probe turn holds only the tools of ``probe_tools``. This is the one
        # call path of the primary and of every sub-agent, so a denied call is refused here
        # even when the model names a tool it was never offered.
        if is_probe_turn() and tool_name not in self.governance_config.probe_tools:
            log.warning(
                POLICY_VIOLATION,
                tool_name=tool_name,
                reason="tool_not_in_probe_allow_list",
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "not_available_to_probe",
                    f"{tool_name} is not available to this identity.",
                    retryable=False,
                    next_action=f"Do not call {tool_name}. Use another tool, or answer without one.",
                ),
                trace_ctx=trace_ctx,
            )

        # 1. Retrieve tool
        tool_result = self.registry.get_tool(tool_name)
        if not tool_result:
            available_tools = self.registry.list_tool_names()
            error_msg = f"Tool '{tool_name}' not found. Available: {available_tools}"
            log.warning(
                TOOL_CALL_FAILED,
                tool_name=tool_name,
                error=error_msg,
                error_code="unknown_tool",
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "unknown_tool",
                    error_msg,
                    retryable=False,
                    next_action=f"Call one of the available tools: {', '.join(available_tools)}.",
                ),
                trace_ctx=trace_ctx,
            )

        tool_def, executor = tool_result

        # 1a. FRE-1747: a tool of the owner's own account runs for the owner's turn only. This is
        # the one call path of the primary and of every sub-agent, so a call from any other
        # identity is refused here even when the model names a tool it was never offered.
        if tool_is_hidden(
            owner_only=tool_def.owner_only, closed_to_other_users=tool_def.closed_to_other_users
        ):
            log.warning(
                POLICY_VIOLATION,
                tool_name=tool_name,
                reason="tool_is_owner_only",
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "not_available_to_identity",
                    f"{tool_name} is not available to this identity.",
                    retryable=False,
                    next_action=f"Do not call {tool_name}. Use another tool, or answer without one.",
                ),
                trace_ctx=trace_ctx,
            )

        # 1a'. FRE-2007: an argument that opens the network from the sandbox into the stack (the
        # Docker network of the services) is for the owner's turn only. The sandbox with no
        # network stays open to every identity. The refusal comes before the permission card, so
        # no one is asked to approve a call that cannot run.
        if any(_argument_is_on(arguments.get(arg)) for arg in closed_arguments(tool_name)):
            log.warning(
                POLICY_VIOLATION,
                tool_name=tool_name,
                reason="argument_is_owner_only",
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "not_available_to_identity",
                    f"{tool_name} with this argument is not available to this identity.",
                    retryable=False,
                    next_action=f"Call {tool_name} again without the argument, or answer without it.",
                ),
                trace_ctx=trace_ctx,
            )

        # 1b. ADR-0156 D9.4: a worker reads only through its task's grant.
        sig = inspect.signature(executor)
        if worker is not None and read_grant is None and _READ_GRANT_PARAM in sig.parameters:
            log.warning(
                "worker_read_without_grant_refused",
                tool_name=tool_name,
                worker=worker,
                trace_id=trace_ctx.trace_id,
                session_id=session_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "not_available_to_worker",
                    f"{tool_name} is not available to this sub-agent: it holds no file grant.",
                    retryable=False,
                    next_action=f"Do not call {tool_name}. Use the other tools you hold.",
                ),
                trace_ctx=trace_ctx,
            )

        # 2. Check permissions (async — may perform interactive approval round-trip)
        current_mode = self.mode_manager.get_current_mode()
        permission = await _check_permissions(
            tool_name,
            tool_def,
            arguments,
            current_mode,
            self.governance_config,
            transport=self.transport,
            session_id=session_id,
            trace_ctx=trace_ctx,
            worker=worker,
            tool_call_id=tool_call_id,
            durable=_APPROVAL_PARAM in sig.parameters,
            pre_card_check=self.registry.get_pre_card_check(tool_name),
            model_choice=self.registry.get_model_choice(tool_name),
        )

        if isinstance(permission, PermissionRefused):
            log.warning(
                POLICY_VIOLATION,
                tool_name=tool_name,
                reason=permission.reason,
                mode=current_mode.value,
                argument_length=argument_length(arguments),
                trace_id=trace_ctx.trace_id,
            )
            return _failed(
                tool_name,
                permission.error,
                trace_ctx=trace_ctx,
                error=f"Permission denied: {permission.reason}",
            )

        # FRE-1917: the model reads that the owner approved this call, so that a plain success
        # of a command that "always asks" does not read as an unapproved run.
        approval_metadata: dict[str, Any] = (
            {"approval": _APPROVAL_NOTES[permission.approval_scope]}
            if permission.approval_scope is not None
            else {}
        )

        # 3. Validate and filter arguments to match tool definition
        # This prevents LLM from sending extra/invalid parameters
        valid_param_names = {param.name for param in tool_def.parameters}
        filtered_arguments = {
            k: v
            for k, v in arguments.items()
            if k in valid_param_names and k not in _RESERVED_PARAMS
        }

        # Log if LLM sent invalid parameters
        invalid_params = set(arguments.keys()) - valid_param_names
        if invalid_params:
            log.warning(
                "tool_call_invalid_parameters_filtered",
                tool_name=tool_name,
                invalid_parameters=list(invalid_params),
                valid_parameters=list(valid_param_names),
                trace_id=trace_ctx.trace_id,
            )
            if tool_def.skill_provided:
                # ADR-0156 A5 (FRE-1596): a skill-provided tool is one of a pair that split one
                # tool by data source, and the model learns its arguments from the reveal. A
                # silent drop would let it read an unfiltered figure as a filtered one.
                return _failed(
                    tool_name,
                    dispatch_error(
                        "invalid_arguments",
                        f"{tool_name} does not take {', '.join(sorted(invalid_params))}. "
                        f"Its arguments are: {', '.join(sorted(valid_param_names))}.",
                        retryable=True,
                        next_action=f"Call {tool_name} again with only those arguments.",
                    ),
                    trace_ctx=trace_ctx,
                )

        # 3b. Full schema validation (required fields, types, nested structures)
        from personal_agent.tools.schema_validator import (
            coerce_whole_numbers,
            read_json_text,
            validate_tool_arguments,
        )

        private = private_names(tool_def)
        # FRE-1978: 82.0 for a whole-number field is 82. 82.5 stays and the validator refuses it.
        filtered_arguments = coerce_whole_numbers(tool_def, filtered_arguments)
        # FRE-2004: an array or object parameter that arrives as JSON text is parsed (a missing
        # opening quote of a key is repaired). A text that is not JSON is refused with the reason and
        # the position. The excerpt goes to the model only: the log and the capture get none.
        filtered_arguments, text_problems = read_json_text(tool_def, filtered_arguments)
        if text_problems:
            log.warning(
                TOOL_SCHEMA_VALIDATION_FAILED,
                tool_name=tool_name,
                schema_errors=[p.for_record() for p in text_problems],
                arguments_preview={
                    k: repr(v)[:80] for k, v in mask_arguments(filtered_arguments, private).items()
                },
                trace_id=trace_ctx.trace_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "invalid_arguments",
                    f"Invalid arguments for {tool_name}: "
                    + "; ".join(p.for_model() for p in text_problems),
                    retryable=True,
                    next_action="Call again with the arguments as JSON values, not as text.",
                ),
                trace_ctx=trace_ctx,
                error=f"Invalid arguments for {tool_name}: "
                + "; ".join(p.for_record() for p in text_problems),
            )
        schema_errors = validate_tool_arguments(tool_def, filtered_arguments)
        if schema_errors:
            log.warning(
                TOOL_SCHEMA_VALIDATION_FAILED,
                tool_name=tool_name,
                # jsonschema repeats the value ("'x' is not of type 'number'"). The model keeps the
                # full text below; only the log record is scrubbed.
                schema_errors=[scrub_text(e, filtered_arguments, private) for e in schema_errors],
                arguments_preview={
                    k: repr(v)[:80] for k, v in mask_arguments(filtered_arguments, private).items()
                },
                trace_id=trace_ctx.trace_id,
            )
            return _failed(
                tool_name,
                dispatch_error(
                    "invalid_arguments",
                    f"Invalid arguments for {tool_name}: {'; '.join(schema_errors)}",
                    retryable=True,
                    next_action="Call again with the arguments corrected as the message states.",
                ),
                trace_ctx=trace_ctx,
            )

        # 4. Emit telemetry (start) — ADR-0129 D3 / FRE-1067: a real OTel span,
        # child of the currently open step span. span_id used in the retained
        # log records below (D3, AC-11) is the span's own id, not a hand-minted one.
        # FRE-1941: the values of the call before the reserved parameters join them.
        sent_values = dict(filtered_arguments)
        with tool_call_span(tool_name=tool_name) as span:
            span_id = format(span.get_span_context().span_id, "016x")
            log.info(
                TOOL_CALL_STARTED,
                tool_name=tool_name,
                # FRE-1941: a private value is logged as its type and length.
                arguments=mask_arguments(filtered_arguments, private),
                trace_id=trace_ctx.trace_id,
                span_id=span_id,
            )

            # 5. Execute
            start_time = time.time()

            try:
                # Execute tool (async or sync executor). Pass ctx to executors that accept it.
                pass_ctx = "ctx" in sig.parameters
                if _READ_GRANT_PARAM in sig.parameters:
                    filtered_arguments = {**filtered_arguments, _READ_GRANT_PARAM: read_grant}
                if _APPROVAL_PARAM in sig.parameters:
                    # ADR-0159 D10.3: the approved card, or None when no card was approved.
                    filtered_arguments = {
                        **filtered_arguments,
                        _APPROVAL_PARAM: permission.approval,
                    }
                if pass_ctx:
                    filtered_arguments = {**filtered_arguments, "ctx": trace_ctx}
                if _APPROVE_PARAM in sig.parameters:
                    if not inspect.iscoroutinefunction(executor):
                        raise ToolExecutionError(
                            f"Tool '{tool_name}' declares '{_APPROVE_PARAM}' but its executor "
                            "is not async; it cannot await the approval"
                        )
                    filtered_arguments = {
                        **filtered_arguments,
                        _APPROVE_PARAM: self._build_approve(
                            tool_name, session_id, trace_ctx, tool_call_id
                        ),
                    }

                if inspect.iscoroutinefunction(executor):
                    result = await executor(**filtered_arguments)
                else:
                    # Sync executor - run in thread pool to avoid blocking
                    loop = asyncio.get_event_loop()
                    result = await loop.run_in_executor(
                        None, lambda: executor(**filtered_arguments)
                    )
            except Exception as e:
                latency_ms = (time.time() - start_time) * 1000
                span.record_exception(e)
                span.set_status(Status(StatusCode.ERROR, str(e)))
                detail = _exception_detail(tool_name, tool_def.error_codes, e, trace_ctx)
                # FRE-1941: an error text can repeat an argument. The log holds the text with
                # each private value masked, and for a call with one, a traceback built from it.
                logged: dict[str, Any] = {}
                if isinstance(e, ToolError):
                    logged["exc_info"] = False
                elif private and any(name in sent_values for name in private):
                    logged["exc_info"] = False
                    logged["exception"] = scrub_text(
                        "".join(traceback.format_exception(e)), sent_values, private
                    )
                else:
                    logged["exc_info"] = True
                (log.warning if isinstance(e, ToolError) else log.error)(
                    TOOL_CALL_FAILED,
                    tool_name=tool_name,
                    error=scrub_text(str(e), sent_values, private),
                    error_code=detail.code,
                    trace_id=trace_ctx.trace_id,
                    session_id=session_id,
                    span_id=span_id,
                    **logged,
                )
                # FRE-402: preserve terminality (and its user-facing guidance) through
                # the flatten so the orchestrator can short-circuit the reasoning loop.
                metadata: dict[str, Any] = dict(approval_metadata)
                if isinstance(e, TerminalToolError):
                    metadata = {
                        "terminal": True,
                        "terminal_reason": e.reason,
                        "terminal_next_step": e.next_step,
                    }
                return _completed_failure(
                    tool_name,
                    detail,
                    latency_ms=latency_ms,
                    error=str(e),
                    metadata=metadata,
                    trace_ctx=trace_ctx,
                    span_id=span_id,
                )

            latency_ms = (time.time() - start_time) * 1000

            # 6. A returned error dict is not a success (ADR-0156 D6.3): refuse it.
            violation = legacy_failure_marker(result)
            if violation is not None:
                log.error(
                    "tool_contract_violation",
                    tool_name=tool_name,
                    violation=violation,
                    trace_id=trace_ctx.trace_id,
                    span_id=span_id,
                )
                span.set_status(Status(StatusCode.ERROR, violation))
                return _completed_failure(
                    tool_name,
                    dispatch_error(
                        "contract_violation",
                        f"{tool_name} returned an error in a pre-contract shape ({violation}): "
                        f"{render_json(result)}",
                        retryable=False,
                        next_action="Do not retry this call. Use another tool.",
                    ),
                    latency_ms=latency_ms,
                    error=violation,
                    metadata=dict(approval_metadata),
                    trace_ctx=trace_ctx,
                    span_id=span_id,
                )

            # 7. Emit telemetry (complete)
            log.info(
                TOOL_CALL_COMPLETED,
                tool_name=tool_name,
                success=True,
                trace_id=trace_ctx.trace_id,
                span_id=span_id,
            )

            return ToolResult(
                tool_name=tool_name,
                success=True,
                output=result,
                error=None,
                latency_ms=latency_ms,
                metadata=dict(approval_metadata),
            )


def _failed(
    tool_name: str,
    detail: ToolErrorDetail,
    *,
    trace_ctx: TraceContext,
    error: str | None = None,
) -> ToolResult:
    """Log a call refused before it ran as a failure, and build its result (ADR-0156 D6.3).

    Args:
        tool_name: The refused tool.
        detail: The model-facing failure.
        trace_ctx: Trace context of the call.
        error: The durable error text; ``detail.message`` when omitted.

    Returns:
        A failed :class:`ToolResult` with zero latency.
    """
    log.info(
        TOOL_CALL_COMPLETED,
        tool_name=tool_name,
        success=False,
        error_code=detail.code,
        retryable=detail.retryable,
        executed=False,
        trace_id=trace_ctx.trace_id,
    )
    return ToolResult(
        tool_name=tool_name,
        success=False,
        output={},
        error=error if error is not None else detail.message,
        error_detail=detail,
        latency_ms=0.0,
    )


def _completed_failure(
    tool_name: str,
    detail: ToolErrorDetail,
    *,
    latency_ms: float,
    error: str,
    metadata: dict[str, Any],
    trace_ctx: TraceContext,
    span_id: str,
) -> ToolResult:
    """Log a call that ran and failed as a failure, and build its result (ADR-0156 D6.3).

    Args:
        tool_name: The tool that ran.
        detail: The model-facing failure.
        latency_ms: How long the call ran.
        error: The durable error text.
        metadata: Extra result context (for example terminality).
        trace_ctx: Trace context of the call.
        span_id: The tool span's id.

    Returns:
        A failed :class:`ToolResult`.
    """
    log.info(
        TOOL_CALL_COMPLETED,
        tool_name=tool_name,
        success=False,
        error_code=detail.code,
        retryable=detail.retryable,
        executed=True,
        trace_id=trace_ctx.trace_id,
        span_id=span_id,
    )
    return ToolResult(
        tool_name=tool_name,
        success=False,
        output={},
        error=error,
        error_detail=detail,
        latency_ms=latency_ms,
        metadata=metadata,
    )


def _exception_detail(
    tool_name: str,
    declared: frozenset[str],
    exc: Exception,
    trace_ctx: TraceContext,
) -> ToolErrorDetail:
    """Map an executor exception onto the one failure shape.

    Args:
        tool_name: The tool that raised.
        declared: The tool's declared failure codes.
        exc: The exception.
        trace_ctx: Trace context of the call.

    Returns:
        The tool's own failure when it raised its typed error with a declared code. A
        ``timeout`` for a timeout, an ``undeclared_error_code`` for a typed error whose code
        the tool did not declare, and a ``tool_exception`` for anything else.
    """
    if isinstance(exc, ToolError):
        if exc.code in declared:
            return exc.detail
        log.error(
            "tool_contract_violation",
            tool_name=tool_name,
            violation="undeclared_error_code",
            error_code=exc.code,
            trace_id=trace_ctx.trace_id,
        )
        return dispatch_error(
            "undeclared_error_code",
            f"{tool_name} failed with code {exc.code!r}, which it does not declare: {exc.message}",
            retryable=exc.retryable,
            next_action=exc.next_action,
        )
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return dispatch_error(
            "timeout",
            f"{tool_name} timed out: {exc or type(exc).__name__}",
            retryable=True,
            next_action="Call again once, or with a narrower request; if it times out again, "
            "use another tool.",
        )
    return dispatch_error(
        "tool_exception",
        f"{tool_name} failed: {type(exc).__name__}: {exc}",
        retryable=False,
        next_action="Do not repeat the same call. Change the arguments or use another tool.",
    )
