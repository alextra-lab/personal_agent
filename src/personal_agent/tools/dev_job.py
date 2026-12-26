"""The tool that starts a dev-agent job (ADR-0159 D10.1–D10.5; FRE-1687).

``start_dev_job`` hands a build or a fix of an interactive page, or a build of a Python, Rust or Go
program, to the development agent (``kind`` ``page``, ``python``, ``rust`` or ``go``, ADR-0159
Amendments 1 and 2). Every
call asks: ``config/governance/permissions.yaml`` holds an explicit ``ask`` rule for it in every
mode, so the card offers "allow once" only (D10.2).

The executor creates the ``dev_jobs`` row and returns at once. The job supervisor takes the job
from the row, so the turn does not wait for the job (D10.5). The row is created only when
``tool_approval_decisions`` holds the ``approve`` decision of this call's card, under the unique
approval request id (D10.3). A denied card, a card that timed out and a reused approval create no
row, and so no container.

The owner chooses the job's model on the card (ADR-0159 Amendment 1, Q2). The card offers the
models of ``card_models`` in ``config/dev_agent/broker.yaml``, with their catalog prices. The
choice is part of the decision row, and the job runs on that model only when it matches the row.
The model is never a tool argument: a call whose arguments name one is refused before the card.

The repo of a new job is named ``<type>-<name>-<8 hex of the job id>`` (FRE-1828). The model
proposes ``type`` and ``name``. The gateway checks them before the card, mints the job id, and adds
``job_id`` and ``repo`` to the card's arguments. The card so shows the final repo name, and the
approval hash covers it. The executor takes the job id and the repo from the approved card, and
refuses a card whose repo does not match its own id, type and name.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from personal_agent.config import settings
from personal_agent.dev_agent.github_app import check_repo_parts, repo_name
from personal_agent.dev_agent.jobs import (
    ApprovalEvidence,
    JobCreated,
    JobKind,
    JobStore,
    RefusalReason,
)
from personal_agent.dev_broker.clock import month_start
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.llm_client.models import Placement
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.executor import ApprovalGrant
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.transport.events import ApprovalModelChoice, ApprovalModelOption

log = get_logger(__name__)

TOOL_NAME = "start_dev_job"

#: The longest task text that a job takes.
MAX_TASK_CHARS = 8000

#: The only arguments of the tool. The model is not one of them (ADR-0159 Amendment 1, Q2). The
#: gateway's own card fields (``job_id``, ``repo``, ``type_default``) are not either: only the check
#: adds them.
_ARGUMENT_NAMES = frozenset({"task", "mode", "kind", "artifact_id", "type", "name"})

#: The kinds of job (ADR-0159 A3.1).
_KINDS: tuple[JobKind, ...] = ("page", "python", "rust", "go")

#: The ``type`` of a new repo when the model leaves it out (FRE-1991): a page is a "page", any
#: program is a "script". The card shows it as ``type_default``, so the owner approves it.
_DEFAULT_TYPE: dict[JobKind, str] = {
    "page": "page",
    "python": "script",
    "rust": "script",
    "go": "script",
}

#: Added to every task text, after the model's own text (ADR-0159 A3.2). It states the rule that
#: each ``AGENTS.md`` states too, so the agent reads it in the task and in the repo.
_REQUIREMENTS: dict[JobKind, str] = {
    "page": (
        "Requirements that apply to this job: write tests and a validation that fit this page, "
        "and run them before you end. The repo's AGENTS.md says how."
    ),
    "python": (
        "Requirements that apply to this job: this is a uv project. Write tests and a validation "
        "that fit this program, and run them before you end. Run the tests with no install, "
        "through PYTHONPATH, with no test that starts a console script by name or reads "
        "installed package metadata. The repo's AGENTS.md says how."
    ),
    "rust": (
        "Requirements that apply to this job: this is a Cargo project. Write tests and a "
        "validation that fit this program, and run them before you end. Use only crates from "
        "crates.io, commit Cargo.lock, and pass cargo clippy with warnings as errors. The "
        "repo's AGENTS.md says how."
    ),
    "go": (
        "Requirements that apply to this job: this is a Go module. Write tests and a "
        "validation that fit this program, and run them before you end. Use only modules from "
        "proxy.golang.org, commit go.mod and go.sum, pass go vet, and keep the code free of "
        "cgo and portable to macOS on Apple silicon (arm64). The repo's AGENTS.md says how."
    ),
}

_ONE_MILLION = Decimal(1_000_000)

DevJobCode = Literal[
    "approval_required",
    "source_not_found",
    "source_repo_deleted",
    "not_available",
    "invalid_arguments",
    "job_active",
    "month_cap_reached",
    "approval_missing",
    "approval_used",
]


class DevJobError(ToolError[DevJobCode]):
    """A ``start_dev_job`` failure (ADR-0156 D6.1)."""


start_dev_job_tool = ToolDefinition(
    name=TOOL_NAME,
    closed_to_other_users=True,  # FRE-2007: it reaches text of other users
    description=(
        "Start a development agent job for a build that needs its own git repo and its own "
        "tests. kind 'page' builds or fixes one interactive HTML page, tests it in a browser, and "
        "publishes it as an artifact. kind 'python', 'rust' or 'go' builds a program with its own "
        "tests and publishes no artifact: the result is the repo. Rust and Go are built only with "
        "this tool: no other tool has cargo or go. For a quick draft of a page with no repo and no "
        "tests, use artifact_draft. The user approves every job on a card that shows its kind. "
        "The call returns at once; the job runs for minutes, and its result arrives on the job "
        "card. mode 'fix' works only for kind 'page'. Only one job runs at a time. The repo is "
        "named <type>-<name>-<job id>. The task text is fixed at the start: finish it first, and "
        "ask the owner if it is not final. The owner can stop a job on its card."
    ),
    category="dev_agent",
    parameters=[
        ToolParameter(
            name="task",
            type="string",
            description=(
                "What to build or fix, in full: the agent sees only this text "
                f"and, for a fix, the page. At most {MAX_TASK_CHARS} characters."
            ),
            required=True,
        ),
        ToolParameter(
            name="mode",
            type="string",
            description="'build' for something new, or 'fix' for an existing page artifact.",
            required=True,
            json_schema={"type": "string", "enum": ["build", "fix"]},
        ),
        ToolParameter(
            name="kind",
            type="string",
            description="'page', 'python', 'rust' or 'go'.",
            required=True,
            json_schema={"type": "string", "enum": ["page", "python", "rust", "go"]},
        ),
        ToolParameter(
            name="artifact_id",
            type="string",
            description="The artifact to fix. Required for mode 'fix'. Omit it for 'build'.",
            required=False,
        ),
        ToolParameter(
            name="type",
            type="string",
            description=(
                "What the new repo contains, not its language: 'page' (a web page), 'app' (own "
                "interface or service), 'script' (command-line tool or automation) or 'lib' (code "
                "that other code imports). Leave it out for a page or a plain program: the card "
                "then shows 'page' or 'script' and the user can refuse it."
            ),
            required=False,
            json_schema={"type": "string", "enum": ["page", "app", "script", "lib"]},
        ),
        ToolParameter(
            name="name",
            type="string",
            description=(
                "What the repo holds, in 2 to 5 words: lowercase a-z and 0-9, words joined by "
                "single hyphens, at most 40 characters, for example 'click-counter'. Required "
                "for mode 'build'."
            ),
            required=False,
        ),
    ],
    risk_level="high",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    timeout_seconds=30,
    error_codes=error_codes(DevJobError),
)

#: What the model gets for each refusal of the job store: (message, next action).
_REFUSALS: dict[RefusalReason, tuple[str, str]] = {
    "job_active": (
        "A development job is running already. Only one job runs at a time.",
        "Tell the user that a job is running, and that they can ask again when it ends.",
    ),
    "month_cap_reached": (
        "The development agent reached its spend cap for this calendar month (UTC).",
        "Do not retry this month. Tell the user that the monthly cap is reached.",
    ),
    "approval_missing": (
        "No stored approval matches this call, so no job was created.",
        "Do not retry the same call. Tell the user that the approval was not recorded.",
    ),
    "approval_used": (
        "This approval created a job already. One approval starts one job.",
        "Do not retry. Call start_dev_job again only if the user asks for another job.",
    ),
}


def _refuse(code: DevJobCode, message: str, next_action: str) -> DevJobError:
    return DevJobError(code, f"{TOOL_NAME}: {message}", retryable=False, next_action=next_action)


def _artifact_uuid(mode: str, artifact_id: str | None) -> UUID | None:
    """Validate the mode and the artifact id.

    Args:
        mode: ``build`` or ``fix``.
        artifact_id: The artifact to fix, or ``None``.

    Returns:
        The artifact id for ``fix``, ``None`` for ``build``.

    Raises:
        DevJobError: ``invalid_arguments`` for any other combination.
    """
    if mode == "build":
        if artifact_id:
            raise _refuse(
                "invalid_arguments",
                "mode 'build' takes no artifact_id.",
                "Call again with mode 'fix' to change that artifact, or without artifact_id.",
            )
        return None
    if mode != "fix":
        raise _refuse("invalid_arguments", "mode must be 'build' or 'fix'.", "Call again.")
    if not artifact_id:
        raise _refuse(
            "invalid_arguments",
            "mode 'fix' needs the artifact_id of the page to fix.",
            "Find the id with artifact_list, then call again.",
        )
    try:
        return UUID(artifact_id)
    except ValueError:
        raise _refuse(
            "invalid_arguments",
            f"artifact_id {artifact_id[:80]!r} is not an artifact id.",
            "Find the id with artifact_list, then call again.",
        ) from None


def _job_kind(kind: object, mode: str) -> JobKind:
    """Validate the kind, and refuse a program job with mode ``fix`` (ADR-0159 A3.1, Amendment 2 B8).

    Args:
        kind: The kind argument.
        mode: The mode, already checked.

    Returns:
        The kind.

    Raises:
        DevJobError: ``invalid_arguments`` for a missing or unknown kind, or a program kind
            (``python``, ``rust``, ``go``) with ``fix``.
    """
    if kind in ("python", "rust", "go") and mode == "fix":
        raise _refuse(
            "invalid_arguments",
            f"kind '{kind}' takes mode 'build' only: a program job publishes no artifact that a "
            "fix could name.",
            "Call again with mode 'build', or with kind 'page' to fix a page.",
        )
    if kind == "page" or kind == "python" or kind == "rust" or kind == "go":
        return kind
    raise _refuse(
        "invalid_arguments",
        "kind must be 'page', 'python', 'rust' or 'go'.",
        "Call again with kind 'page' for an interactive page, 'python', 'rust' or 'go' for a "
        "program.",
    )


@dataclass(frozen=True)
class _Checked:
    """A call that passed the checks that need no approval."""

    store: JobStore
    broker: BrokerConfig
    user_id: UUID
    session_id: UUID
    task: str
    kind: JobKind
    source: UUID | None
    repo_type: object
    repo_name_part: object


async def _check(
    task: object,
    mode: object,
    kind: object,
    artifact_id: object,
    ctx: TraceContext | None,
    repo_type: object = None,
    name: object = None,
) -> _Checked:
    """Run every check that needs no approval. Used before the card and again after it.

    Args:
        task: The task argument.
        mode: The mode argument.
        kind: The kind argument.
        artifact_id: The artifact id argument, or ``None``.
        ctx: The call's trace context.
        repo_type: The type argument, or ``None``. :func:`_final_repo` checks it.
        name: The name argument, or ``None``. :func:`_final_repo` checks it.

    Returns:
        The validated call, with the running supervisor's job store and the broker config.

    Raises:
        DevJobError: ``not_available`` or ``invalid_arguments``.
    """
    store = _running_job_store() if settings.dev_agent_supervisor_enabled else None
    if store is None:
        raise _refuse(
            "not_available",
            "the development agent is not running on this deployment.",
            "Tell the user that the development agent is not available.",
        )
    try:
        user_id = UUID(str(ctx.user_id)) if ctx is not None and ctx.user_id else None
        session_id = UUID(str(ctx.session_id)) if ctx is not None and ctx.session_id else None
    except ValueError:
        user_id = session_id = None
    if user_id is None or session_id is None:
        raise _refuse(
            "not_available",
            "this call has no user or no session, and a job belongs to both.",
            "Tell the user that a job can start only from a signed-in chat session.",
        )
    if not isinstance(task, str) or not task.strip() or len(task.strip()) > MAX_TASK_CHARS:
        raise _refuse(
            "invalid_arguments",
            f"task must hold 1 to {MAX_TASK_CHARS} characters.",
            "Call again with the task in full, inside the limit.",
        )
    if not isinstance(mode, str) or not (artifact_id is None or isinstance(artifact_id, str)):
        raise _refuse("invalid_arguments", "mode and artifact_id must be strings.", "Call again.")
    source = _artifact_uuid(mode, artifact_id)
    job_kind = _job_kind(kind, mode)
    try:
        broker = await _broker_config()
    except Exception as exc:  # noqa: BLE001 — a broken broker config means no job can run
        log.error(
            "dev_job_broker_config_unavailable",
            error=type(exc).__name__,
            trace_id=ctx.trace_id if ctx is not None else None,
        )
        raise _refuse(
            "not_available",
            "the development agent's configuration did not load.",
            "Tell the user that the development agent is not available.",
        ) from None
    return _Checked(
        store, broker, user_id, session_id, task.strip(), job_kind, source, repo_type, name
    )


async def _final_repo(checked: _Checked, job_id: UUID) -> tuple[str, str | None]:
    """Return the repo that the job will use, and the type that was defaulted (FRE-1828, FRE-1991).

    A fix of a page that a job built before keeps that job's repo. Any other job gets a new repo
    named from the checked ``type`` and ``name`` and the job id. A missing ``type`` takes the
    default of the kind (:data:`_DEFAULT_TYPE`).

    Args:
        checked: The validated call.
        job_id: The job's id, minted before the card.

    Returns:
        The repo name, and the defaulted type (``None`` when the repo is kept or the model sent a
        type).

    Raises:
        DevJobError: ``invalid_arguments`` for a type outside the list or a name that breaks a
            rule.
    """
    if checked.source is not None:
        existing = await checked.store.fix_source_repo(checked.source, checked.user_id)
        if existing is not None:
            if checked.repo_type is not None or checked.repo_name_part is not None:
                # The source repo is kept, and the model need not name one. A value that it does
                # send is still checked, so a bad name never reaches the approval.
                try:
                    check_repo_parts(checked.repo_type, checked.repo_name_part)
                except ValueError as exc:
                    raise _refuse(
                        "invalid_arguments",
                        f"{exc}.",
                        "Call again without type and name, or with valid ones.",
                    ) from None
            return existing, None
    defaulted = _DEFAULT_TYPE[checked.kind] if checked.repo_type is None else None
    try:
        repo = repo_name(
            defaulted or checked.repo_type,  # type: ignore[arg-type]
            checked.repo_name_part,  # type: ignore[arg-type]
            job_id,
        )
        return repo, defaulted
    except ValueError as exc:
        raise _refuse(
            "invalid_arguments",
            f"{exc}.",
            "Call again with a type of 'page', 'app', 'script' or 'lib' (or none), and a name of 2 "
            "to 5 lowercase words joined by hyphens, at most 40 characters.",
        ) from None


async def start_dev_job_pre_card_check(
    arguments: Mapping[str, object], ctx: TraceContext
) -> dict[str, object]:
    """Refuse before the card a call that is certain to fail (FRE-1687). Writes nothing.

    Args:
        arguments: The call's arguments.
        ctx: The call's trace context.

    Returns:
        The fields that the card adds (FRE-1828): ``job_id``, the id that the job will have, and
        ``repo``, the repo that it will use. When the call left out ``type``, also
        ``type_default`` (FRE-1991): the type that the gateway chose, so that the card shows it.
        The approval covers all of them.

    Raises:
        DevJobError: ``not_available``, ``source_repo_deleted``, ``invalid_arguments`` (also for
            an argument that is not one of the tool's six, for a type or name that breaks a rule,
            and for a program kind with ``fix``), ``job_active`` or ``month_cap_reached``.
    """
    extra = sorted(str(name) for name in arguments if name not in _ARGUMENT_NAMES)
    if extra:
        # A model argument would show on the card and enter its hash, but the owner chooses the
        # model on the card, so no argument may name one (ADR-0159 Amendment 1, Q2, AC-16).
        raise _refuse(
            "invalid_arguments",
            "the tool takes only task, mode, kind, artifact_id, type and name, "
            f"not {', '.join(extra)[:120]}. The user chooses the model on the approval card.",
            "Call again with only those arguments. Do not name a model.",
        )
    checked = await _check(
        arguments.get("task"),
        arguments.get("mode"),
        arguments.get("kind"),
        arguments.get("artifact_id"),
        ctx,
        arguments.get("type"),
        arguments.get("name"),
    )
    if checked.source is not None and not await checked.store.fix_source_exists(
        checked.source, checked.user_id
    ):
        raise _refuse(
            "source_not_found",
            "no HTML artifact of this user has that artifact_id.",
            "Find the id of the user's page with artifact_list, then call again.",
        )
    if checked.source is not None and await checked.store.fix_source_repo_deleted(
        checked.source, checked.user_id
    ):
        # FRE-1976: the owner deleted the repo of this page. The page stays published, so the
        # check above finds it. A fix needs that repo.
        raise _refuse(
            "source_repo_deleted",
            "the owner deleted the repo of this page, so it cannot be fixed.",
            "Tell the user that the repo of this page was deleted. Offer a new build in a new "
            "repo (mode 'build') if they want the page again.",
        )
    # The job id is minted here so that the card can show the final repo name. A model value of
    # the same name is refused above, and the layer replaces it anyway.
    job_id = uuid4()
    repo, defaulted = await _final_repo(checked, job_id)
    reason = await checked.store.refusal_before_card(
        month_start(datetime.now(UTC)), checked.broker.month_cap_usd
    )
    if reason is not None:
        message, next_action = _REFUSALS[reason]
        raise _refuse(reason, message, next_action)
    fields: dict[str, object] = {"job_id": str(job_id), "repo": repo}
    if defaulted is not None:
        fields["type_default"] = defaulted
    return fields


def _per_mtok(price_per_token: float | None, *, free: bool = False) -> str:
    """Return a catalog price per token as USD per million tokens, for the card.

    Args:
        price_per_token: USD per token, or ``None`` for an unpriced entry.
        free: The model runs on a local provider and costs nothing, whatever its catalog entry holds.

    Returns:
        The price with two decimals, or ``"unpriced"``.
    """
    if free:
        return "0.00"
    if price_per_token is None:
        return "unpriced"
    return f"{(Decimal(str(price_per_token)) * _ONE_MILLION):.2f}"


async def start_dev_job_model_choice() -> ApprovalModelChoice:
    """Return the models that the card of ``start_dev_job`` offers (ADR-0159 Amendment 1, Q2).

    The list is ``card_models`` of ``config/dev_agent/broker.yaml``. The prices are the catalog's
    (``config/models.yaml``), so the owner can compare. The default is the broker's
    ``default_model``.

    Returns:
        The models in display order, and the default.

    Raises:
        Exception: When the broker config or the catalog does not load, or a model has no catalog
            entry. The call is then refused with no card.
    """
    from personal_agent.config import load_model_config  # noqa: PLC0415

    broker = await _broker_config()
    config = await asyncio.to_thread(load_model_config)
    catalog = config.models
    # A local model (Qwen4 on the owner's Mac, FRE-1864) has no catalog price and costs nothing.
    free = {c.model for c in broker.card_models if config.placement_of(c.model) is Placement.LOCAL}
    return ApprovalModelChoice(
        options=tuple(
            ApprovalModelOption(
                id=card.model,
                label=card.label,
                input_usd_per_mtok=_per_mtok(
                    catalog[card.model].input_cost_per_token, free=card.model in free
                ),
                output_usd_per_mtok=_per_mtok(
                    catalog[card.model].output_cost_per_token, free=card.model in free
                ),
            )
            for card in broker.card_models
        ),
        default=broker.default_model,
    )


async def start_dev_job_executor(
    task: str,
    mode: str,
    kind: str | None = None,
    artifact_id: str | None = None,
    type: str | None = None,  # noqa: A002 — the tool's argument name (FRE-1828)
    name: str | None = None,
    ctx: TraceContext | None = None,
    approval: ApprovalGrant | None = None,
) -> dict[str, str]:
    """Create a ``queued`` dev-agent job for an approved card, and return at once.

    Args:
        task: The task for the agent.
        mode: ``build`` or ``fix``.
        kind: ``page``, ``python``, ``rust`` or ``go``. Every kind but ``page`` takes mode ``build`` only.
        artifact_id: The artifact to fix, for ``fix``.
        type: What the new repo contains: ``page``, ``app``, ``script`` or ``lib``.
        name: The repo's content in 2 to 5 words.
        ctx: The turn's trace context, with the user and the session.
        approval: The approved card, set by the execution layer. ``None`` when no card was
            approved. It carries the model that the owner chose on the card.

    Returns:
        The job id, its state and a "build started" message.

    Raises:
        DevJobError: When the call has no approved card, the agent is not available, the
            arguments are invalid, a job is active, the month cap is reached, or the approval is
            missing or used.
    """
    trace_id = ctx.trace_id if ctx is not None else None
    if approval is None:
        raise _refuse(
            "approval_required",
            "a job starts only after the user approves its card, and this call had no approval.",
            "Do not retry. Tell the user that the job needs their approval on the card.",
        )
    checked = await _check(task, mode, kind, artifact_id, ctx, type, name)
    job_id, repo = await _approved_job_and_repo(checked, approval)
    # The owner's model, or the default for a card with no choice. The store creates the job only
    # when the decision row holds this same model (AC-16).
    model_id = approval.model if approval.model is not None else checked.broker.default_model
    if model_id not in {card.model for card in checked.broker.card_models}:
        raise _refuse(
            "invalid_arguments",
            "the approved model is not one that the card offers.",
            "Do not retry. Tell the user that the approval named an unknown model.",
        )
    result = await checked.store.create_approved_job(
        job_id=job_id,
        user_id=checked.user_id,
        session_id=checked.session_id,
        trace_id=uuid4(),
        approval=ApprovalEvidence(
            request_id=approval.request_id,
            tool_call_id=approval.tool_call_id,
            tool=TOOL_NAME,
            args_hash=approval.args_hash,
            model_id=approval.model,
        ),
        mode="fix" if checked.source is not None else "build",
        kind=checked.kind,
        task_text=f"{checked.task}\n\n{_REQUIREMENTS[checked.kind]}",
        model_id=model_id,
        month=month_start(datetime.now(UTC)),
        month_cap_usd=checked.broker.month_cap_usd,
        source_artifact_id=checked.source,
        planned_repo=repo,
    )
    if not isinstance(result, JobCreated):
        log.warning(
            "dev_job_refused",
            reason=result.reason,
            request_id=approval.request_id,
            trace_id=trace_id,
            session_id=str(checked.session_id),
        )
        message, next_action = _REFUSALS[result.reason]
        raise _refuse(result.reason, message, next_action)
    job = result.job
    return {
        "job_id": str(job.id),
        "state": job.state.value,
        "message": (
            "Build started. The job runs for some minutes, and its card shows the progress and "
            "the result. Do not wait for it in this turn."
        ),
    }


async def _approved_job_and_repo(checked: _Checked, approval: ApprovalGrant) -> tuple[UUID, str]:
    """Read the job id and the repo from the approved card, and check them (FRE-1828).

    The card holds what the pre-card check added. A card without them, or with a repo that is not
    the one that this call's type, name and job id give, is not an approval of this call.

    Args:
        checked: The validated call.
        approval: The approved card.

    Returns:
        The job id and the repo.

    Raises:
        DevJobError: ``approval_missing`` for a card that holds no valid job id or repo, and
            ``invalid_arguments`` for a type or name that breaks a rule.
    """
    raw_id, raw_repo = approval.args.get("job_id"), approval.args.get("repo")
    try:
        job_id = UUID(str(raw_id)) if isinstance(raw_id, str) else None
    except ValueError:
        job_id = None
    if job_id is None or not isinstance(raw_repo, str):
        message, next_action = _REFUSALS["approval_missing"]
        raise _refuse("approval_missing", message, next_action)
    repo, defaulted = await _final_repo(checked, job_id)
    # A defaulted type must be on the approved card, as the card showed it (FRE-1991).
    if raw_repo != repo or approval.args.get("type_default") != defaulted:
        message, next_action = _REFUSALS["approval_missing"]
        raise _refuse("approval_missing", message, next_action)
    return job_id, raw_repo


_BROKER_CONFIG: BrokerConfig | None = None


async def _broker_config() -> BrokerConfig:
    """Load the broker config once per process, in a thread (it reads a file).

    Returns:
        The config that the broker enforces.
    """
    global _BROKER_CONFIG
    if _BROKER_CONFIG is None:
        _BROKER_CONFIG = await asyncio.to_thread(load_broker_config)
    return _BROKER_CONFIG


def _running_job_store() -> JobStore | None:
    # Imported here: the gateway wiring imports the launcher and the GitHub client, which a
    # process that registers this tool does not need at import time.
    from personal_agent.dev_agent.gateway import running_job_store  # noqa: PLC0415

    return running_job_store()
