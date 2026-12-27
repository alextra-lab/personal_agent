"""High-level orchestrator API.

This module provides the public API for the orchestrator, matching
the interface defined in ORCHESTRATOR_CORE_SPEC_v0.1.md.
"""

from collections.abc import Sequence
from uuid import UUID

from personal_agent.brainstem import get_current_mode
from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.executor import execute_task_safe
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import (
    AttachmentRef,
    ExecutionContext,
    MidTurnConfirm,
    MidTurnTake,
    OrchestratorResult,
)
from personal_agent.probe_context import bind_probe_turn, is_probe_turn, reset_probe_turn
from personal_agent.request_gateway.types import GatewayOutput
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.trace import TraceContext

log = get_logger(__name__)


class Orchestrator:
    """High-level orchestrator interface.

    This class provides the main entry point for user requests as defined
    in the orchestrator specification.
    """

    def __init__(self, session_manager: SessionManager | None = None) -> None:
        """Initialize orchestrator with optional session manager.

        Args:
            session_manager: Optional session manager. If None, creates a new one.
        """
        self.session_manager = session_manager or SessionManager()

    async def handle_user_request(
        self,
        session_id: str,
        user_message: str,
        mode: Mode | None = None,
        channel: Channel | None = None,
        trace_id: str | None = None,
        gateway_output: GatewayOutput | None = None,
        user_id: UUID | None = None,
        user_email: str | None = None,
        user_display_name: str | None = None,
        eval_mode: bool = False,
        authenticated: bool = False,
        attachments: Sequence[AttachmentRef] | None = None,
        expansion_budget: int | None = None,
        turn_place: TurnPlace | None = None,
        *,
        probe_turn: bool,
        retrieved_pieces: str | None = None,
        session_visibility: str = "private",
        midturn_take: MidTurnTake | None = None,
        midturn_confirm: MidTurnConfirm | None = None,
    ) -> OrchestratorResult:
        """Top-level entrypoint for a single user turn.

        This is the main public API for the orchestrator. It creates an
        execution context and runs it through the state machine.

        Args:
            session_id: Session identifier for multi-turn conversations.
            user_message: The user's input message.
            mode: Optional operational mode. If None, queries brainstem
                for current mode.
            channel: Optional communication channel. If None, defaults to CHAT.
            trace_id: Optional trace ID from the entry point (e.g. service/CLI).
                If provided, used for request-to-reply latency tracing.
            gateway_output: Optional GatewayOutput from the request gateway pipeline.
                When present, executor skips inline routing and uses pre-assembled context.
            user_id: Authenticated user UUID — passed through to TaskCapture for
                visibility scoping of written memory nodes (FRE-229).
            user_email: CF Access email of the connected user (FRE-213).
            user_display_name: Display name from the users table, if set (FRE-213).
            eval_mode: When True, side-effecting tools (e.g. create_linear_issue)
                refuse to execute. Set by the /chat endpoint when channel=EVAL.
            authenticated: Whether the request carries a verified CF Access identity.
                Threaded into the executor's memory-recall visibility scoping so
                'group'-visibility memory is revealed (FRE-229 / FRE-673).
            attachments: Structured attachment references for this turn (FRE-661 /
                ADR-0101 §2), kept separate from user_message so Captain's Log and
                entity extraction never see attachment metadata (AC-5).
            expansion_budget: The per-turn expansion budget the entry point computed
                (ADR-0154 D6, FRE-1512). Carried because ``gateway_output`` is ``None``
                when the gateway pipeline failed, and the route-trace row records the
                budget on every turn.
            turn_place: Where the turn takes place (FRE-1883), built once at request ingress.
                ``None`` (CLI, eval) leaves the unknown place in the fallback zone.
            probe_turn: Whether the verified identity is the automated test identity
                (FRE-1886). Required, with no default: an entry point that forgets it fails
                at the call, not silently in memory. A probe turn writes no capture, no
                Captain's Log entry and no location, and holds the probe tool allow-list.
                A context already marked as a probe turn wins over ``False``.
            session_visibility: The value of the conversation, ``private`` or ``group``
                (FRE-674), read from its session row. The capture carries it to the
                consolidator. Anything else is ``private``.
            retrieved_pieces: The pieces of removed tool results that the service found for this
                turn's question (FRE-1990), as the text of the ``earlier_results`` tool result.
                ``None`` when the search is off or found nothing.
            midturn_take: How this turn takes the messages that the owner sends while it runs
                (FRE-1997, stage 2). ``None``: the turn takes none.
            midturn_confirm: Tells the client that the call that held a taken batch returned.

        Returns:
            OrchestratorResult with reply, steps, and trace_id.
        """
        # FRE-1886: a marked context stays marked, whatever the caller passed.
        if is_probe_turn() and not probe_turn:
            log.warning("probe_turn_flag_mismatch", trace_id=trace_id, session_id=session_id)
            probe_turn = True

        # Query current mode from brainstem if not provided
        if mode is None:
            mode = get_current_mode()
            log.debug(
                "mode_queried_from_brainstem",
                mode=mode.value,
                trace_id=trace_id,
                session_id=session_id,
            )

        # Default to CHAT channel if not provided
        if channel is None:
            channel = Channel.CHAT

        # Create or get session
        session = self.session_manager.get_session(session_id)
        if not session:
            # Create new session with the provided session_id if it doesn't exist
            self.session_manager.create_session(mode, channel, session_id=session_id)
            session = self.session_manager.get_session(session_id)

        # Use provided trace_id for request-to-reply tracing, or create new.
        # Propagate user_id / session_id so tool executors that receive
        # `ctx` can scope per-user (notes_*, recall_personal_history).
        if trace_id is not None:
            trace_ctx = TraceContext(trace_id=trace_id, user_id=user_id, session_id=session_id)
        else:
            trace_ctx = TraceContext.new_trace(user_id=user_id, session_id=session_id)

        # Create execution context
        ctx = ExecutionContext(
            session_id=session_id,
            trace_id=trace_ctx.trace_id,
            user_message=user_message,
            mode=mode,
            channel=channel,
            gateway_output=gateway_output,
            user_id=user_id,
            user_email=user_email,
            user_display_name=user_display_name,
            eval_mode=eval_mode,
            probe_turn=probe_turn,
            authenticated=authenticated,
            attachments=tuple(attachments or ()),
            expansion_budget=expansion_budget,
            turn_place=turn_place if turn_place is not None else TurnPlace(),
            retrieved_pieces=retrieved_pieces,
            session_visibility="group" if session_visibility == "group" else "private",
            midturn_take=midturn_take,
            midturn_confirm=midturn_confirm,
        )

        # FRE-1883: tools that have no ExecutionContext (get_location) read the turn's place
        # here. The turn runs in this task, so the value is local to it.
        place_token = current_turn_place.set(ctx.turn_place)
        probe_token = bind_probe_turn(probe_turn and not is_probe_turn())
        try:
            return await execute_task_safe(ctx, self.session_manager)
        finally:
            current_turn_place.reset(place_token)
            reset_probe_turn(probe_token)
