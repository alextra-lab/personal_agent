"""Central exception types for the personal_agent package.

CLAUDE.md instructs contributors to raise errors from
``personal_agent.exceptions`` rather than ``ValueError`` / bare ``except:``.
This module exists to satisfy that contract; for now it carries the small
set of errors introduced by ADR-0074 (FRE-376) and stays intentionally
minimal — additional exceptions can be migrated here in their own changes.
"""

from __future__ import annotations


class MissingIdentityError(ValueError):
    """Raised when an event sink is asked to write a row without identity.

    ADR-0074 (FRE-376) makes ``(trace_id, session_id)`` a hard precondition
    on every observability write so cost rows, log lines, and graph nodes
    can be joined to the session and request that produced them. Sinks like
    ``CostTracker.record_api_call`` raise this rather than silently inserting
    NULL.
    """


class InvalidMessageError(ValueError):
    """Raised when a message persisted to ``sessions.messages[]`` is malformed.

    Phase 1 of ADR-0074 (FRE-376) requires every assistant message to record
    ``model``, ``model_role``, and ``model_config_path`` so per-message model
    attribution survives in Postgres. ``SessionRepository.append_message``
    raises this when those fields are missing.
    """


class UnknownSessionError(ValueError):
    """Raised when a transport event is appended for a session that does not exist.

    The AG-UI event buffer allocates ``seq`` from the session's own counter
    (``sessions.last_event_seq``, FRE-1040), so a missing session row means no
    sequence number can be issued. Raised rather than skipped because the client
    renders strictly in sequence order: dropping the write silently would leave
    the response persisted but never delivered, which is the exact failure this
    numbering scheme exists to prevent.
    """


class ESHandlerLoopError(RuntimeError):
    """Raised when the Elasticsearch log handler is driven from a foreign loop.

    FRE-1055 binds the handler's queue, consumer task and Elasticsearch client
    to a single owner event loop captured at ``connect()``. Lifecycle calls
    (``drain``, ``disconnect``) touch all three, so running one on a different
    loop would mutate structures another loop owns. Raised rather than tolerated
    because the silent version of this bug — work scheduled onto the wrong loop
    and never run — is exactly the class of loss this ticket exists to remove.

    ``emit()`` deliberately does not raise this: it must remain callable from
    any thread or loop, and hands off via ``call_soon_threadsafe`` instead.
    """


class VocabularyViolationError(ValueError):
    """Raised when a telemetry document violates the governed field vocabulary.

    ADR-0133 D2/D3: :func:`personal_agent.telemetry.vocabulary.validate_document`
    checks the ``agent-logs`` document assembled by
    ``ElasticsearchLogger.log_event`` against three rules — a declared retired
    spelling, a near-miss of a governed name, or a governed name carrying the
    wrong declared type — and raises this rather than a bare ``ValueError`` so
    the violated field and rule are always attached to the failure.
    """

    def __init__(self, message: str, *, field: str, rule: str) -> None:
        """Initialize with the offending field and the rule it violated.

        Args:
            message: Human-readable description of the violation.
            field: The document key that violated the vocabulary.
            rule: Which rule was violated — ``"retired_spelling"``,
                ``"near_miss"``, or ``"declared_type"``.
        """
        self.field = field
        self.rule = rule
        super().__init__(message)


class AttachmentUnsupportedError(ValueError):
    """Raised when a turn's attachment cannot be delivered to the model.

    Covers two related fail-closed cases (ADR-0101): routing (§5/§8a) — no
    reachable model can serve the attachment, no vision-capable model on the
    bound profile, escalation forbidden, or a ``"local"`` override with no
    capable local model; and resolution (§6, FRE-666) — a guardrail cap is
    exceeded after transformation, or the declared content type is neither a
    supported raster type nor a known non-raster type. Always raised with a
    message naming the unsupported modality, surfaced to the user verbatim.
    """


class FactsWriteFailedError(RuntimeError):
    """Raised when the facts of a turn could not be stored (FRE-2002).

    The consolidation writes the facts BEFORE the Turn node, and the Turn is the sign that a
    capture is consolidated. A write that failed must stop the Turn write, so that the next run
    extracts the capture again. Returning 0 would look like "no facts" and the Turn would seal the loss.
    """


class RecallArmFailedError(RuntimeError):
    """Raised when a recall arm cannot run to completion (ADR-0148 D1, FRE-1476).

    The multi-path core records a raising arm in ``MultiPathRecallResult.arms_failed``
    and keeps the surviving arms, so raising is how an arm reports a cause rather than
    how it fails a turn. It exists because the alternative — returning an empty list —
    is the same value an arm returns when it honestly found nothing, and the turn cannot
    claim absence on a path that did not complete.

    The ordinary embedder failure has this shape and no other: ``generate_embedding``
    catches every provider exception and returns a zero vector rather than raising, so an
    arm that only stopped swallowing exceptions would still report a clean empty result.
    """


class LinearProjectNotFoundError(ValueError):
    """Raised when a configured Linear project name does not exist on the team.

    FRE-1354 AC-4: ``settings.linear_promotion_project`` defaulted to a project
    (``"2.3 Homeostasis & Feedback"``) that no longer existed, and issue creation
    logged a warning and filed the issue with no project at all. A silent fallback
    hides the misconfiguration for as long as nobody reads the log, so the
    promotion path now fails loudly instead.
    """

    def __init__(self, project: str, team: str) -> None:
        """Initialize the error.

        Args:
            project: The configured project name that did not resolve.
            team: The Linear team searched.
        """
        self.project = project
        self.team = team
        super().__init__(f"Linear project {project!r} does not exist on team {team!r}.")


class SeshatEffortConfigError(ValueError):
    """Raised when ``config/seshat_effort.yaml`` is invalid (ADR-0157 D3).

    The gateway refuses to start on it: an unknown level, planner policy or mode name, a level
    round budget above ``sub_agent_max_tool_iterations``, or a set
    ``sub_agent_rounds_by_thoroughness``.
    """


class PlannerInputTooLargeError(ValueError):
    """Raised when the planner's query and digest alone exceed the input bound.

    ADR-0154 D1 bounds the planner user message at ``planner_input_max_chars``.
    The query is never cut and the digest keeps its own bounds, so when those two
    exceed the bound there is nothing left to trim: the planner is not called and
    the attempt fails with reason ``input_too_large``.
    """

    def __init__(self, message_chars: int, digest_chars: int, max_chars: int) -> None:
        """Initialize the error.

        Args:
            message_chars: Length of the framed query, from ``Strategy:`` to the closing instruction.
            digest_chars: Length of the memory digest text (0 when there is none).
            max_chars: The bound that the message and the digest exceeded.
        """
        self.message_chars = message_chars
        self.digest_chars = digest_chars
        self.max_chars = max_chars
        super().__init__(
            f"planner input too large: message {message_chars} + digest {digest_chars} "
            f"chars exceed the {max_chars}-char bound."
        )


class BrokerStartupError(RuntimeError):
    """Raised when the dev-agent broker cannot start safely (ADR-0159 D4.3, D4.4; FRE-1683).

    The broker refuses to start rather than listen on the wrong interface, run without its control
    secret, or dispatch under an egress guard that allows more than its one provider.
    """


class ElasticsearchCredentialsMissingError(RuntimeError):
    """Raised when the cloud gateway has no Elasticsearch credential (FRE-361).

    A plain exception, not a pydantic validator: a ``ValidationError`` prints a tail of the raw
    settings, and the settings hold secrets. The message is fixed and holds no value.
    """


class InvalidRequest(ValueError):
    """Raised when the dev-agent broker refuses a part of the agent's request (FRE-1808).

    The message is fixed text that is safe to return to the agent in a 400. Nothing is reserved
    and no provider request is sent.
    """


class LeaseLostError(RuntimeError):
    """Raised when a dev-agent job supervisor no longer holds the job's lease (ADR-0159 D9.4, D9.5).

    The fenced action that raises it did not run. The supervisor stops all work on the job, and
    recovery cleans the job up under a new lease.
    """


class DevAgentLaunchError(RuntimeError):
    """Raised when the dev-agent launcher cannot start, stop or remove a job's containers (FRE-1684).

    Examples: the toolkit volume is missing, ``docker create`` fails, or a container or volume of
    the job remains after removal.
    """


class DevAgentToolkitError(DevAgentLaunchError):
    """Raised when the dev-agent toolkit is wrong, or its volume cannot be built (FRE-1751).

    Examples: an asset has no pinned SRI, fetched bytes differ from the pin, or the volume holds a
    file that is missing, changed or extra. It is a launch error, so the supervisor refuses the job.
    """


class DevAgentRepoError(RuntimeError):
    """Raised when a dev-agent repo operation fails (ADR-0159 D8; FRE-1685).

    Examples: a GitHub API call fails, a git command in the gateway's mirror fails, or a repo with
    the job's name exists but is not private.
    """


class DevJobRefusedError(RuntimeError):
    """Raised when a dev-agent job cannot go on, for a reason that the job records (FRE-1685).

    The supervisor ends the job as ``failed`` with :attr:`reason`. Examples: the fix source is not
    an HTML artifact of the requesting user (``source_not_found``), or the agent's head does not
    descend from the base commit (``head_not_descendant``).

    Attributes:
        reason: The failure reason stored on the job.
    """

    def __init__(self, reason: str) -> None:
        """Create the error.

        Args:
            reason: The failure reason stored on the job.
        """
        super().__init__(reason)
        self.reason = reason
