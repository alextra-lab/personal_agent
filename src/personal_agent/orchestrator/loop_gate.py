"""Tool loop detection gate using per-tool finite state machines.

Each tool call in a request is evaluated against three signals:
  1. Call identity: same (tool, args) pair called more than loop_max_per_signature times
  2. Output identity: same (tool, args) produced identical output on ≥2 prior executions
  3. Consecutiveness: same tool called N times in a row (loop_max_consecutive)
     — a terminal stop (loop_consecutive_terminal) counts FAILED calls in a row instead

Signal severity (ADR-0063 §D5):
  - Output identity: terminal (BLOCK_OUTPUT). Identical output is pathological.
  - Call identity: advisory (ADVISE_IDENTITY) up to max+2, then terminal (BLOCK_IDENTITY).
    Retries after transient errors are often legitimate.
  - Consecutiveness: advisory only (WARN_CONSECUTIVE). Reading N files in a row is legitimate.
    Exception (FRE-279, FRE-1956): a tool with loop_consecutive_terminal (bash, run_python)
    is stopped (BLOCK_CONSECUTIVE) after loop_max_consecutive FAILED calls in a row. A call
    that succeeds sets that count back to zero, so a long row of successful shell work is
    never a loop. The rounds limit of the turn is the upper bound for that work.

The gate is a registry of per-tool ToolFSM instances. ExecutionContext
holds one ToolLoopGate per request. All decisions are returned as GateResult
dataclasses for structured telemetry logging.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

#: Number of advisory calls permitted above loop_max_per_signature before
#: the identity signal escalates to terminal BLOCK_IDENTITY.
IDENTITY_TERMINAL_OFFSET = 2


class ToolCallState(str, Enum):
    """FSM states for a single tool's call history within a request."""

    IDLE = "idle"  # not yet called this request
    ACTIVE = "active"  # called, within all thresholds
    BLOCKED = "blocked"  # terminal; all further calls return a blocked result


class GateDecision(str, Enum):
    """Gate verdict — maps directly to FSM transitions.

    Advisory decisions (ADVISE_IDENTITY, WARN_CONSECUTIVE) allow execution
    but inject a hint into the tool result content. Terminal decisions
    (BLOCK_IDENTITY, BLOCK_OUTPUT, BLOCK_CONSECUTIVE) skip dispatch entirely.
    """

    ALLOW = "allow"  # IDLE→ACTIVE or ACTIVE→ACTIVE
    WARN_CONSECUTIVE = "warn_consecutive"  # advisory: same tool N times in a row (execute + hint)
    ADVISE_IDENTITY = "advise_identity"  # advisory: same args > max (execute + hint)
    BLOCK_IDENTITY = "block_identity"  # terminal: same args > max + IDENTITY_TERMINAL_OFFSET
    BLOCK_OUTPUT = "block_output"  # terminal: same output hash seen ≥2x
    BLOCK_CONSECUTIVE = (
        "block_consecutive"  # terminal: N failed calls in a row when loop_consecutive_terminal=True
    )


@dataclass(frozen=True)
class GateResult:
    """Structured record of a gate decision — logged as telemetry event."""

    decision: GateDecision
    tool_name: str
    state_before: ToolCallState
    state_after: ToolCallState
    reason: str
    consecutive_count: int
    total_calls: int
    #: Failed calls of this tool in a row, as recorded before this check (FRE-1956).
    consecutive_failures: int = 0


@dataclass
class ToolLoopPolicy:
    """Loop-specific policy for a tool. Extracted from governance ToolPolicy by executor."""

    loop_max_per_signature: int = 1  # max executions of same (tool, args) before advisory
    loop_max_consecutive: int = 2  # WARN_CONSECUTIVE fires at N consecutive calls
    loop_output_sensitive: bool = False  # if True, skip output-identity blocking
    loop_consecutive_terminal: bool = (
        False  # if True, loop_max_consecutive FAILED calls in a row block (BLOCK_CONSECUTIVE)
    )


@dataclass
class ToolFSM:
    """Per-tool finite state machine tracking call patterns within a request."""

    state: ToolCallState = ToolCallState.IDLE
    total_calls: int = 0
    consecutive_count: int = 0
    # Failed calls in a row, set back to 0 by a success (FRE-1956). Read by the terminal stop.
    consecutive_failures: int = 0
    # args_hash → call count (incremented in check_before before any blocking)
    signature_counts: dict[str, int] = field(default_factory=dict)
    # args_hash → [output_hash, ...] populated by record_output after each execution
    output_history: dict[str, list[str]] = field(default_factory=dict)


def stable_hash(value: Any) -> str:
    """Compute a stable 16-char hex hash of any JSON-serializable value.

    Uses sort_keys=True for dict stability. Falls back to repr() for
    non-serializable values.
    """
    try:
        serialized = json.dumps(value, sort_keys=True, default=str)
    except TypeError, ValueError:
        serialized = repr(value)
    return hashlib.sha256(serialized.encode()).hexdigest()[:16]


#: Exit code of a process that SIGPIPE ended (128 + 13). Benign in a pipeline (FRE-470).
_SIGPIPE_EXIT_CODE = 141


def call_failed(success: bool, output: Any) -> bool:
    """Say whether one executed call counts as a failure for the terminal stop (FRE-1956).

    A call failed when the tool layer refused it or raised (``success`` is False), or when
    the command ran and exited with a non-zero ``exit_code``. The second case matters:
    ``bash`` and ``run_python`` return a non-zero exit as a normal result, so the tool layer
    reports ``success=True`` for an unknown command (exit 127) or a script that raised.
    An exit 141 that carries the ``note`` of a benign pipe close (``bash``, FRE-470) is not
    a failure.

    Args:
        success: The ``success`` flag of the tool result.
        output: The ``output`` of the tool result.

    Returns:
        True when the call counts as one failure in a row.
    """
    if not success:
        return True
    if not isinstance(output, dict):
        return False
    exit_code = output.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code == 0:
        return False
    return not (exit_code == _SIGPIPE_EXIT_CODE and bool(output.get("note")))


@dataclass
class ToolLoopGate:
    """Per-request registry of per-tool FSMs for deterministic loop detection.

    Instantiate one per request in ExecutionContext. Call check_before() before
    each tool execution and record_output() after. Optionally call begin_turn()
    before each batch of parallel tool dispatches (e.g. when the executor
    transitions into TOOL_EXECUTION) so that within-turn parallel calls do not
    inflate the cross-turn consecutive counter.
    """

    _fsms: dict[str, ToolFSM] = field(default_factory=dict)
    _last_tool_name: str | None = None
    # Tools already counted toward consecutive_count in the current turn.
    # Populated by begin_turn(); ignored when _in_turn is False (legacy path).
    _tools_called_in_turn: set[str] = field(default_factory=set)
    # Tools whose results of the current round were already recorded, by outcome.
    _failed_in_turn: set[str] = field(default_factory=set)
    _succeeded_in_turn: set[str] = field(default_factory=set)
    _in_turn: bool = False

    def begin_turn(self) -> None:
        """Mark the start of a new tool dispatch batch (e.g. one assistant turn).

        Within a turn, multiple parallel calls to the same tool count once
        toward ``consecutive_count``. Only the first call to a given tool in a
        turn advances the counter; subsequent within-turn calls leave it
        unchanged. Cross-turn invocations of the same tool still accumulate.

        Call this from the executor when entering tool_execution. When never
        called, ``check_before`` falls back to legacy behaviour (every call is
        its own consecutive event) so existing tests remain valid.
        """
        self._tools_called_in_turn = set()
        self._failed_in_turn = set()
        self._succeeded_in_turn = set()
        self._in_turn = True

    def _get_or_create_fsm(self, tool_name: str) -> ToolFSM:
        if tool_name not in self._fsms:
            self._fsms[tool_name] = ToolFSM()
        return self._fsms[tool_name]

    def check_before(
        self,
        tool_name: str,
        args_hash: str,
        policy: ToolLoopPolicy,
    ) -> GateResult:
        """Pre-execution check. Drives FSM transition. Returns gate decision.

        Evaluation order (first match wins):
          1. Call identity terminal: count > max + IDENTITY_TERMINAL_OFFSET → BLOCK_IDENTITY
          2. Call identity advisory: count > max → ADVISE_IDENTITY (execute + hint)
          3. Consecutive: count >= loop_max_consecutive → WARN_CONSECUTIVE (execute + hint).
             With loop_consecutive_terminal the signal counts FAILED calls in a row instead
             (see record_result) and blocks at loop_max_consecutive failures → BLOCK_CONSECUTIVE.
          4. Output identity: ≥2 prior identical outputs for same args → BLOCK_OUTPUT
          5. Allow
        """
        fsm = self._get_or_create_fsm(tool_name)
        state_before = fsm.state

        # Update consecutive counter — reset when a different tool runs.
        # Within a turn (begin_turn() was called), repeat calls to the same
        # tool are parallel dispatches, not consecutive retries: skip the
        # counter update so a single batch of N parallel calls counts as 1.
        is_within_turn_repeat = self._in_turn and tool_name in self._tools_called_in_turn
        if not is_within_turn_repeat:
            if self._last_tool_name == tool_name:
                fsm.consecutive_count += 1
            else:
                fsm.consecutive_count = 1
            self._last_tool_name = tool_name
            if self._in_turn:
                self._tools_called_in_turn.add(tool_name)

        # Increment signature call count and total before any blocking check
        fsm.signature_counts[args_hash] = fsm.signature_counts.get(args_hash, 0) + 1
        fsm.total_calls += 1

        # Signal 1a: Call identity terminal
        terminal_threshold = policy.loop_max_per_signature + IDENTITY_TERMINAL_OFFSET
        if fsm.signature_counts[args_hash] > terminal_threshold:
            fsm.state = ToolCallState.BLOCKED
            return GateResult(
                decision=GateDecision.BLOCK_IDENTITY,
                tool_name=tool_name,
                state_before=state_before,
                state_after=ToolCallState.BLOCKED,
                reason=(
                    f"Same args called {fsm.signature_counts[args_hash]}x, "
                    f"terminal ceiling={terminal_threshold}"
                ),
                consecutive_count=fsm.consecutive_count,
                total_calls=fsm.total_calls,
                consecutive_failures=fsm.consecutive_failures,
            )

        # Signal 1b: Call identity advisory — allow execution but inject hint
        if fsm.signature_counts[args_hash] > policy.loop_max_per_signature:
            return GateResult(
                decision=GateDecision.ADVISE_IDENTITY,
                tool_name=tool_name,
                state_before=state_before,
                state_after=fsm.state,  # stays ACTIVE — advisory does not block
                reason=(
                    f"Same args called {fsm.signature_counts[args_hash]}x "
                    f"(advisory window: >{policy.loop_max_per_signature} to <={terminal_threshold})"
                ),
                consecutive_count=fsm.consecutive_count,
                total_calls=fsm.total_calls,
                consecutive_failures=fsm.consecutive_failures,
            )

        # Signal 3: Consecutive. A terminal tool counts failed calls in a row (FRE-1956);
        # any other tool warns on calls in a row (advisory).
        if policy.loop_consecutive_terminal:
            if fsm.consecutive_failures >= policy.loop_max_consecutive:
                fsm.state = ToolCallState.BLOCKED
                return GateResult(
                    decision=GateDecision.BLOCK_CONSECUTIVE,
                    tool_name=tool_name,
                    state_before=state_before,
                    state_after=ToolCallState.BLOCKED,
                    reason=(
                        f"Failed calls in a row reached the terminal threshold "
                        f"({fsm.consecutive_failures}/{policy.loop_max_consecutive}); "
                        "loop_consecutive_terminal=True"
                    ),
                    consecutive_count=fsm.consecutive_count,
                    total_calls=fsm.total_calls,
                    consecutive_failures=fsm.consecutive_failures,
                )
        elif fsm.consecutive_count >= policy.loop_max_consecutive:
            return GateResult(
                decision=GateDecision.WARN_CONSECUTIVE,
                tool_name=tool_name,
                state_before=state_before,
                state_after=fsm.state,  # stays ACTIVE — advisory does not block
                reason=(
                    f"Consecutive threshold reached "
                    f"({fsm.consecutive_count}/{policy.loop_max_consecutive})"
                ),
                consecutive_count=fsm.consecutive_count,
                total_calls=fsm.total_calls,
                consecutive_failures=fsm.consecutive_failures,
            )

        # Signal 2: Output identity (skipped for output-sensitive tools)
        if not policy.loop_output_sensitive:
            prior_outputs = fsm.output_history.get(args_hash, [])
            if len(prior_outputs) >= 2 and len(set(prior_outputs)) == 1:
                fsm.state = ToolCallState.BLOCKED
                return GateResult(
                    decision=GateDecision.BLOCK_OUTPUT,
                    tool_name=tool_name,
                    state_before=state_before,
                    state_after=ToolCallState.BLOCKED,
                    reason=(
                        f"Identical output seen {len(prior_outputs)}x for same args "
                        f"(hash={prior_outputs[0][:8]})"
                    ),
                    consecutive_count=fsm.consecutive_count,
                    total_calls=fsm.total_calls,
                    consecutive_failures=fsm.consecutive_failures,
                )

        # Allow — transition IDLE → ACTIVE on first call
        if fsm.state == ToolCallState.IDLE:
            fsm.state = ToolCallState.ACTIVE
        return GateResult(
            decision=GateDecision.ALLOW,
            tool_name=tool_name,
            state_before=state_before,
            state_after=fsm.state,
            reason="within thresholds",
            consecutive_count=fsm.consecutive_count,
            total_calls=fsm.total_calls,
            consecutive_failures=fsm.consecutive_failures,
        )

    def record_output(
        self,
        tool_name: str,
        args_hash: str,
        output_hash: str,
        policy: ToolLoopPolicy,  # noqa: ARG002 — reserved for future per-tool recording config
    ) -> None:
        """Post-execution hook. Records output hash for output-identity detection.

        Always records even for output_sensitive=True tools, so future telemetry
        and feedback loop analysis can observe actual output variation.
        """
        fsm = self._get_or_create_fsm(tool_name)
        if args_hash not in fsm.output_history:
            fsm.output_history[args_hash] = []
        fsm.output_history[args_hash].append(output_hash)

    def record_result(self, tool_name: str, *, failed: bool) -> None:
        """Post-execution hook. Records whether one executed call failed (FRE-1956).

        Feeds the terminal stop of a ``loop_consecutive_terminal`` tool. A success sets the
        failures in a row back to zero. A failure adds one.

        Parallel calls of one round are one event, as in ``begin_turn``. A round whose
        calls all failed adds one failure. A round with at least one success sets the count
        back to zero, whatever the order of its results. A blocked or refused call never ran
        and is not recorded. Without ``begin_turn``, every call is its own event.

        Args:
            tool_name: The tool that ran.
            failed: True when the call counts as failed (see ``call_failed``).
        """
        fsm = self._get_or_create_fsm(tool_name)
        if not failed:
            fsm.consecutive_failures = 0
            self._succeeded_in_turn.add(tool_name)
            return
        if self._in_turn and (
            tool_name in self._succeeded_in_turn or tool_name in self._failed_in_turn
        ):
            return
        fsm.consecutive_failures += 1
        self._failed_in_turn.add(tool_name)
