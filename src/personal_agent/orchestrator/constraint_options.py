"""Constraint governance action-ID registry (ADR-0076).

Each governed constraint exposes a fixed set of options. Every option has a
stable ``action_id`` (snake_case) that is independent of the display label
shown in the PWA ``DecisionCard``. Stored preferences and wire messages carry
the ``action_id``, so renaming a button label never invalidates persisted
state.

Convention: the **last** option in each list is the safe default applied on
timeout, disconnect, or no active WebSocket connection.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from personal_agent.config.settings import AppConfig
    from personal_agent.llm_client.models import ModelConfig, ModelDefinition


@dataclass(frozen=True)
class ConstraintOption:
    """A single user-selectable option for a constraint pause.

    Attributes:
        action_id: Stable identifier persisted in preferences and sent on the
            wire. Never changes once shipped.
        label: Human-readable display label rendered by the PWA.
    """

    action_id: str
    label: str


CONSTRAINT_OPTIONS: dict[str, list[ConstraintOption]] = {
    "tool_iteration_limit": [
        ConstraintOption(action_id="continue_10", label="Continue (10 more)"),
        ConstraintOption(action_id="finish_now", label="Finish now"),
    ],
    # FRE-1863 (owner, 2026-12-16): no call site raises this constraint any more. Within-turn
    # compaction compacts and continues with no card. The entry stays because the wire literal
    # (transport/events.py), the PWA labels and stored preferences name it; removing it is a
    # wire change that belongs to its own ticket.
    "context_compression": [
        ConstraintOption(action_id="compress_continue", label="Compress and continue"),
        ConstraintOption(action_id="stop_here", label="Stop here instead"),
    ],
    # ADR-0101 §8b / FRE-691: pre-flight cloud-attachment cost confirmation. The
    # safe default (last) is keep_local — no cloud spend without explicit confirm.
    "attachment_cost": [
        ConstraintOption(action_id="proceed_cloud", label="Proceed on cloud"),
        ConstraintOption(action_id="keep_local", label="Keep local / free"),
    ],
    # ADR-0149 D4 / FRE-1484: a sub-agent fan-out returned with a failed landing
    # (a worker that did not finish, or a task the turn's budget never reached).
    # The safe default (last) is stop_and_show — no confident answer is composed
    # over gathered results nobody confirmed using.
    "sub_agent_fanout_incomplete": [
        ConstraintOption(action_id="answer_from_partial", label="Answer from what was gathered"),
        ConstraintOption(action_id="stop_and_show", label="Stop and show me the worker reports"),
    ],
    # ADR-0142 D2/D3/D4b / FRE-1393: tool iterations crossed a configured count
    # below the turn's effective ceiling. The safe default (last) is answer_now —
    # a turn nobody is watching does not keep spending past the review point
    # (D4c: headless/no-client turns terminate at this baseline, not the deadline).
    "spend_threshold": [
        ConstraintOption(action_id="continue_turn", label="Continue"),
        ConstraintOption(action_id="answer_now", label="Answer now"),
    ],
}


#: The constraint name whose options are computed from the ADR-0121 catalog at
#: pause time rather than looked up from :data:`CONSTRAINT_OPTIONS` (ADR-0122 §3).
ARTIFACT_BUILDER_CONSTRAINT = "artifact_builder"

#: Constraints whose option sets are computed, not static. Membership is what the
#: executor guard and the settings-validation surface branch on. Kept as a set (not
#: a bare equality on the one name) so a second computed decision type — the ADR-0122
#: pattern is designed to generalise — is a one-line addition, not a new branch.
COMPUTED_OPTION_CONSTRAINTS: frozenset[str] = frozenset({ARTIFACT_BUILDER_CONSTRAINT})

#: Constraints for which the turn never reads a saved choice: the executor pauses them with
#: ``allow_preference=False``, so the card always asks (FRE-1701). The preference write
#: refuses them, and the settings menu notes it on their rows.
PREFERENCE_NEVER_APPLIED: frozenset[str] = frozenset({"attachment_cost", "spend_threshold"})


@dataclass(frozen=True)
class ComputedConstraintOption:
    """A catalog-derived option for a computed-options constraint (ADR-0122 §3).

    Unlike :class:`ConstraintOption` (a static button label), an option here is a
    catalog deployment carrying the display detail the ADR-0076 ``DecisionCard``
    needs, so the user chooses on visible tradeoffs rather than a bare key. The
    detail is a pure projection of the ADR-0121 catalog — never hand-typed — so it
    cannot drift from what the model actually is.

    Attributes:
        action_id: The deployment key. Stable, persisted in preferences and sent on
            the wire — the same contract as :attr:`ConstraintOption.action_id`.
        label: Human-readable label rendered by the PWA (the deployment key today;
            the PWA card ticket refines display).
        summary: One-line intended-use string from the catalog definition.
        input_cost_per_token: USD per input token, or ``None`` for unpriced/local.
        output_cost_per_token: USD per output token, or ``None`` for unpriced/local.
        context_length: Maximum context window, in tokens.
        max_output_tokens: Maximum output tokens, or ``None`` for the provider
            default (the large-output axis the card surfaces — FRE-478 precedent).
    """

    action_id: str
    label: str
    summary: str
    input_cost_per_token: float | None
    output_cost_per_token: float | None
    context_length: int
    max_output_tokens: int | None


def option_ids(constraint: str) -> list[str]:
    """Return the valid ``action_id`` values for a constraint.

    Args:
        constraint: Constraint name (key of :data:`CONSTRAINT_OPTIONS`).

    Returns:
        List of stable ``action_id`` strings, in display order.

    Raises:
        KeyError: If ``constraint`` is not a known constraint name.
    """
    return [opt.action_id for opt in CONSTRAINT_OPTIONS[constraint]]


def default_action_id(constraint: str) -> str:
    """Return the safe default ``action_id`` for a constraint.

    The default is the last option in the constraint's option list — applied
    on timeout, disconnect, or when no WebSocket connection is active.

    Args:
        constraint: Constraint name (key of :data:`CONSTRAINT_OPTIONS`).

    Returns:
        The default option's stable ``action_id``.

    Raises:
        KeyError: If ``constraint`` is not a known constraint name.
    """
    return CONSTRAINT_OPTIONS[constraint][-1].action_id


# ── Computed-options decision type (ADR-0122 §3 / FRE-881) ────────────────────
# The static machinery above assumes a closed option set indexed by constraint
# name. The artifact builder's options are instead COMPUTED from the ADR-0121
# catalog at pause time. The functions below are the widening that admits that:
# an availability predicate, the option computation, the configured default, and
# the two dispatchers the executor guard and the settings-validation surface call.


def build_provider_availability(
    config: "ModelConfig", settings: "AppConfig"
) -> "Callable[[str], bool]":
    """Return a synchronous provider-availability predicate (ADR-0121 §3).

    Provider health here is config-derived and **synchronous**: a cloud provider is
    available when its credential is configured (the same secret-presence signal as
    ``llm_client.provider_health.is_provider_available`` and the
    ``/api/inference/status`` cloud branch); the no-auth local SLM tunnel is treated
    as available without a probe.

    The authoritative per-provider health source is
    :func:`personal_agent.llm_client.provider_health.check_all_providers` (FRE-918),
    which is **async**, and whose local path reads the published SLM-health verdict
    (FRE-1435). This predicate deliberately does not call it:
    ``resolve_options_and_default`` runs on the synchronous executor-guard path, and
    threading async + the local health refinement into it
    belongs with the build-boundary pause wiring (FRE-882 / ADR-0122 §4), which is
    already async and owns the fail-closed dispatch. The cloud logic is identical, so
    the two never disagree on a cloud provider; only the local live-probe refinement
    is deferred to that seam.

    This predicate decides per **provider**. The per-**model** check (FRE-1816: is this
    local model served, does the provider still list this cloud model) is
    :func:`build_model_offered`. It reads a cache that background tasks fill, so the card
    path stays free of network calls.

    Args:
        config: The catalog whose ``providers`` mapping is consulted.
        settings: The ``AppConfig`` holding provider credentials, read by the
            provider's ``auth_env`` field name.

    Returns:
        A predicate ``provider_name -> bool``. Fails closed: an unknown provider
        name is unavailable.
    """

    def _available(provider_name: str) -> bool:
        provider = config.providers.get(provider_name)
        if provider is None:
            return False
        if provider.auth_env is None:
            return True
        return bool(getattr(settings, provider.auth_env, None))

    return _available


def build_model_offered(config: "ModelConfig") -> "Callable[[str], bool]":
    """Return the live per-deployment predicate over the catalog (FRE-1816).

    It reads the caches that the background refreshers fill, so it is synchronous and makes
    no network call. See :mod:`personal_agent.llm_client.offered_models`.

    Args:
        config: The catalog whose deployments are checked.

    Returns:
        A predicate ``deployment_key -> bool``.
    """
    from personal_agent.llm_client.offered_models import is_model_offered

    return lambda key: is_model_offered(key, config)


def compute_artifact_builder_options(
    config: "ModelConfig",
    *,
    is_provider_available: "Callable[[str], bool]",
    is_model_offered: "Callable[[str], bool] | None" = None,
) -> list[ComputedConstraintOption]:
    """Compute the artifact builder's options from the catalog (ADR-0122 §3, AC-6).

    The option set is exactly the catalog deployments of ``kind: llm`` whose
    provider is available — asserted in both directions by AC-6: a non-llm
    deployment never leaks in, a deployment whose provider is down is absent, an
    available one is present. When the ``artifact_builder`` role binding itself is
    pinned (``open: false``), no deployment is ever a legal selection
    (:func:`personal_agent.config.model_loader.is_selectable_binding`, which
    :func:`resolve_artifact_builder_key` fail-closed-checks a card pick against) —
    so this returns no options rather than offering choices every one of which
    would silently be overridden to the default at build time (ADR-0122 §4).

    Args:
        config: The ADR-0121 catalog to read deployments and detail from.
        is_provider_available: Predicate deciding whether a deployment's provider
            is currently usable — injected so callers (and tests) control the
            availability source. Build the live one with
            :func:`build_provider_availability`.
        is_model_offered: Per-deployment predicate on the catalog key (FRE-1816): a
            deployment whose provider is available is still dropped when this is false (a
            local model the server does not serve, a cloud model its provider no longer
            lists). ``None`` applies no per-model check. The live one is
            :func:`personal_agent.llm_client.offered_models.is_model_offered`.

    Returns:
        The available llm deployments as :class:`ComputedConstraintOption` values,
        the configured default first (FRE-1928), the rest in catalog (insertion)
        order; empty when the role is pinned. A default that is not offered (its
        provider is down) leaves the catalog order unchanged.
    """
    from personal_agent.llm_client.models import ModelKind

    binding = config.roles.get(ARTIFACT_BUILDER_CONSTRAINT)
    if binding is None or not binding.open:
        return []

    options: list[ComputedConstraintOption] = []
    for key, definition in config.models.items():
        if definition.kind is not ModelKind.LLM:
            continue
        provider = definition.provider
        if provider is None or not is_provider_available(provider):
            continue
        if is_model_offered is not None and not is_model_offered(key):
            continue
        options.append(
            ComputedConstraintOption(
                action_id=key,
                label=key,
                summary=definition.summary,
                input_cost_per_token=definition.input_cost_per_token,
                output_cost_per_token=definition.output_cost_per_token,
                context_length=definition.context_length,
                max_output_tokens=definition.max_tokens,
            )
        )
    # FRE-1928: the configured default leads, so the card's first option is the one that builds
    # reliably. Read from the role binding (the same value the card sends as `default_option`),
    # never a model name written here. A stable sort keeps the catalog order of the rest.
    default_key = artifact_builder_default_key(config)
    options.sort(key=lambda option: option.action_id != default_key)
    return options


#: The catalog mode a deployment declares to build artifact pages (FRE-1928). A deployment
#: without a mode of this name builds in its own default mode, as before.
ARTIFACT_BUILDER_MODE = "builder"


def artifact_builder_mode(definition: "ModelDefinition") -> str | None:
    """Return the mode the artifact builder asks of a deployment, or ``None`` (FRE-1928).

    On a local thinking model the reasoning counts against the output limit, so a page can
    be cut off after the model has spent the limit on thinking (trace 483267bb: 16,384 tokens,
    37,843 characters of reasoning). The deployment therefore declares a ``builder`` mode with a
    low effort and ``thinking_budget_tokens``, a hard bound that the Qwen4 server honours
    (docs/reference/SLM_SERVER_CLIENT_SEMANTICS.md), and the builder asks for it. A deployment
    without that mode is not touched: a cloud builder keeps its measured default mode.

    Args:
        definition: The catalog definition of the deployment that builds the page.

    Returns:
        ``"builder"`` when the deployment declares that mode, else ``None``.
    """
    return ARTIFACT_BUILDER_MODE if ARTIFACT_BUILDER_MODE in definition.modes else None


def artifact_builder_reasoning_bound(definition: "ModelDefinition") -> int | None:
    """Return the reasoning bound of the deployment's builder mode, in tokens, or ``None``.

    The planning note uses it to state the page's share of the output limit: the reasoning
    counts against ``max_tokens``, so the page keeps the limit minus this bound (FRE-1928).

    Args:
        definition: The catalog definition of the deployment that builds the page.

    Returns:
        ``thinking_budget_tokens`` of the ``builder`` mode, or ``None`` when the deployment
        has no builder mode or the mode declares no bound.
    """
    mode_name = artifact_builder_mode(definition)
    if mode_name is None:
        return None
    return definition.modes[mode_name].thinking_budget_tokens


def artifact_builder_default_key(config: "ModelConfig") -> str:
    """Return the configured-default deployment key for the artifact builder.

    The safe fallback the card carries for timeout / disconnect / no active socket
    — the role's own ADR-0121 Layer-3 binding default (ADR-0122 §1/§4). Read from
    the binding directly and guarded: a catalog with no ``artifact_builder`` binding
    has no safe default to offer, so this raises rather than returning a role-name
    string that names no deployment and would later dispatch to a non-existent model.

    Note the timeout *dispatch* is not driven by this key — ADR-0122 §4 keeps the
    no-decision path on ``get_llm_client(role_name="artifact_builder")``; this is the
    action_id the event/card carries. Wiring the two together is the FRE-882 seam, so
    this deliberately returns the Layer-3 binding rather than threading the (being-
    deleted, ADR-0121) ExecutionProfile redirect.

    A binding default of ``INHERIT_DEPLOYMENT`` resolves to the session's
    primary deployment (ADR-0145 D1) rather than being returned as the literal
    sentinel — not a live path today (this role is hard-wired to
    ``artifact_builder``, never ``sub_agent``), but every reader of a
    binding's deployment must resolve the sentinel the same way.

    Args:
        config: The catalog carrying the ``artifact_builder`` role binding.

    Returns:
        The configured default deployment key.

    Raises:
        ModelConfigError: If the catalog defines no ``artifact_builder`` binding.
    """
    binding = config.roles.get(ARTIFACT_BUILDER_CONSTRAINT)
    if binding is None:
        from personal_agent.config.model_loader import ModelConfigError

        raise ModelConfigError(
            f"catalog defines no {ARTIFACT_BUILDER_CONSTRAINT!r} Layer-3 binding; "
            "cannot resolve the artifact-builder default (ADR-0122 §4)"
        )
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT

    if binding.deployment == INHERIT_DEPLOYMENT:
        from personal_agent.config.model_loader import resolve_inherited_deployment

        return resolve_inherited_deployment(config)
    return binding.deployment


def resolve_artifact_builder_key(
    selected_key: str,
    config: "ModelConfig",
    *,
    is_provider_available: "Callable[[str], bool]",
    is_model_offered: "Callable[[str], bool] | None" = None,
) -> str:
    """Fail-closed catalog check for a resolved artifact-builder key (ADR-0122 §4, AC-4).

    ``selected_key`` — the ``action_id`` from a card pick or a stored preference —
    must exist in the catalog, be ``kind: llm``, belong to the (open)
    ``artifact_builder`` role, and have an available provider. Any failure
    substitutes the configured default — never an arbitrary model, never no model.
    Existence/kind/open are :func:`personal_agent.config.model_loader.is_selectable_binding`'s
    own guardrail (ADR-0121 §6); this layers provider availability on top, the same
    signal :func:`compute_artifact_builder_options` filters the card's option set by.

    Args:
        selected_key: The resolved decision to validate.
        config: The catalog to validate against.
        is_provider_available: Provider-availability predicate — build the live one
            with :func:`build_provider_availability`.
        is_model_offered: Per-deployment predicate (FRE-1816), the same one the card's option
            set is filtered by. ``None`` applies no per-model check.

    Returns:
        ``selected_key`` when every check passes; otherwise
        :func:`artifact_builder_default_key`'s configured default.
    """
    from personal_agent.config.model_loader import is_selectable_binding

    if is_selectable_binding(ARTIFACT_BUILDER_CONSTRAINT, selected_key, config):
        provider = config.models[selected_key].provider
        if (
            provider is not None
            and is_provider_available(provider)
            and (is_model_offered is None or is_model_offered(selected_key))
        ):
            return selected_key
    return artifact_builder_default_key(config)


class ConstraintDecision(str):
    """A resolved constraint ``action_id``, carrying how it was resolved (ADR-0122 §4).

    Compares and hashes as the plain ``action_id`` string, so
    ``_maybe_pause_for_constraint``'s existing callers (which pattern-match a bare
    string, e.g. ``if decision == "proceed_cloud":``) are unaffected. Only a caller
    that must route differently for a genuine decision versus a no-decision
    fallback — the artifact-builder build boundary, which switches between
    ``get_llm_client_for_key`` and the role-name path — needs ``resolution``.

    Attributes:
        resolution: One of ``"preference_applied"`` (a standing preference
            pre-resolved silently), ``"user_choice"`` (an interactive card pick),
            ``"timeout_default"`` (no answer within the timeout),
            ``"connection_lost"`` (no active WebSocket connection), or
            ``"user_cancel"`` (the Stop button cancelled the pending pause).
    """

    resolution: str

    def __new__(cls, action_id: str, resolution: str) -> "ConstraintDecision":
        """Construct from the resolved ``action_id`` and how it was resolved.

        Args:
            action_id: The resolved action/deployment key — the instance's own
                string value.
            resolution: How resolution happened; see the class docstring.

        Returns:
            The new ``ConstraintDecision`` instance.
        """
        instance = super().__new__(cls, action_id)
        instance.resolution = resolution
        return instance


# ── Turn-scoped artifact-builder resolution carrier (ADR-0122 §2/§4 / FRE-930) ────
# The builder decision is raised at TURN START (``step_init``) but consumed at the
# build boundary inside ``artifact_draft`` — which, like every tool executor,
# receives only a ``TraceContext``, never the ``ExecutionContext``
# (``tools/executor.py`` passes ``ctx=trace_ctx``). So the resolution crosses that
# boundary through an async-safe ``ContextVar``, the same mechanism
# ``config.selection`` uses for per-turn model selection and
# ``observability.topology.seam`` uses for the topology label. ``asyncio.gather``
# child tasks inherit the creating task's context, so a value set in ``step_init``
# survives to an ``artifact_draft`` dispatched several tool iterations later (AC-1).
#
# The same resolution is also the authoritative turn-scoped state on
# ``ExecutionContext`` (``artifact_builder_resolution``, which AC-10a asserts
# directly); this ContextVar mirrors it purely to reach the tool boundary. ``None``
# means no ask ran yet for this turn. Since FRE-1999 a build that is about to start with no
# resolution raises the late card first (``step_tool_execution``), so a chat turn reaches the
# build boundary with a resolution. ``None`` there means a call outside the executor, which the
# boundary degrades to the configured default and logs (AC-11). ``step_init`` sets it and
# ``execute_task`` token-resets it in a ``finally`` so no pick outlives its turn (AC-10c).

_artifact_builder_resolution: contextvars.ContextVar[ConstraintDecision | None] = (
    contextvars.ContextVar("artifact_builder_resolution", default=None)
)


def set_artifact_builder_resolution(
    resolution: ConstraintDecision | None,
) -> contextvars.Token[ConstraintDecision | None]:
    """Publish this turn's artifact-builder resolution for the current async context.

    Args:
        resolution: The resolved :class:`ConstraintDecision` to carry to the build
            boundary, or ``None``.

    Returns:
        A token for :func:`reset_artifact_builder_resolution` (used by
        ``execute_task``'s lifecycle ``finally`` and by test isolation).
    """
    return _artifact_builder_resolution.set(resolution)


def get_artifact_builder_resolution() -> ConstraintDecision | None:
    """Return this turn's artifact-builder resolution, or ``None`` if the ask never ran.

    Returns:
        The :class:`ConstraintDecision` set by ``step_init`` for the current async
        context, or ``None`` when no turn-start ask touched the carrier (no signal, or
        a background/direct tool call) — which the build boundary treats as a missed
        prediction (AC-11).
    """
    return _artifact_builder_resolution.get()


def reset_artifact_builder_resolution(
    token: contextvars.Token[ConstraintDecision | None],
) -> None:
    """Restore the artifact-builder resolution to a prior value.

    Args:
        token: The token returned by :func:`set_artifact_builder_resolution`.
    """
    _artifact_builder_resolution.reset(token)


# ── Turn-scoped answering-model carrier (FRE-1999) ───────────────────────────────
# A page records the model that made it. ``artifact_draft`` knows its builder. ``artifact_write``
# and ``workspace_publish`` write what the answering model made, and a tool gets only a
# ``TraceContext``, so the catalog key of that model crosses the boundary here, the same way the
# builder resolution does. ``step_tool_execution`` sets it in the parent task before the tool
# calls start; ``execute_task`` token-resets it with the builder carrier.

_artifact_answering_model: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "artifact_answering_model", default=None
)


def set_artifact_answering_model(key: str | None) -> contextvars.Token[str | None]:
    """Publish the catalog key of the model that answers this turn, for the tool boundary.

    Args:
        key: The deployment key of the answering model, or ``None`` when it is not known.

    Returns:
        A token for :func:`reset_artifact_answering_model`.
    """
    return _artifact_answering_model.set(key)


def get_artifact_answering_model() -> str | None:
    """Return the catalog key of the model that answers this turn, or ``None``.

    Returns:
        The key set by ``step_tool_execution`` for the current async context, or ``None`` for
        a call outside a chat turn.
    """
    return _artifact_answering_model.get()


def reset_artifact_answering_model(token: contextvars.Token[str | None]) -> None:
    """Restore the answering-model carrier to a prior value.

    Args:
        token: The token returned by :func:`set_artifact_answering_model`.
    """
    _artifact_answering_model.reset(token)


def resolve_effective_artifact_builder_deployment(
    decision: "ConstraintDecision | None",
    config: "ModelConfig",
    *,
    is_provider_available: "Callable[[str], bool]",
    is_model_offered: "Callable[[str], bool] | None" = None,
) -> str:
    """Return the deployment key that will actually build this turn's artifact (ADR-0122 §5/T6).

    Single source of truth for "which model renders this build", regardless of how
    the turn-start decision resolved — mirrors the dispatch ``artifact_draft`` itself
    uses (:func:`personal_agent.tools.artifact_tools.artifact_draft_executor`): a
    genuine decision (``user_choice`` / ``preference_applied``) resolves its key
    fail-closed via :func:`resolve_artifact_builder_key`; a missed prediction
    (``decision is None``) or a no-answer resolution (``timeout_default`` /
    ``connection_lost`` / ``user_cancel``) both render on the configured default —
    the same deployment the role-name dispatch path
    (``get_llm_client(role_name="artifact_builder")``) resolves to. Used both to
    derive the output-token budget (:func:`effective_artifact_builder_max_tokens`)
    and to tell the planning step what that budget is, so the two never disagree on
    which deployment this turn's build actually runs on.

    Args:
        decision: This turn's resolution, or ``None`` if the turn-start ask never
            ran (no ``artifact_build_intent`` signal).
        config: The catalog to resolve against.
        is_provider_available: Provider-availability predicate — build the live one
            with :func:`build_provider_availability`.
        is_model_offered: Per-deployment predicate (FRE-1816); see
            :func:`resolve_artifact_builder_key`.

    Returns:
        A deployment key guaranteed to exist in ``config.models``.
    """
    if decision is not None and decision.resolution in ("user_choice", "preference_applied"):
        return resolve_artifact_builder_key(
            decision,
            config,
            is_provider_available=is_provider_available,
            is_model_offered=is_model_offered,
        )
    return artifact_builder_default_key(config)


def effective_artifact_builder_max_tokens(deployment_max_tokens: int | None, ceiling: int) -> int:
    """Output-token budget for a resolved artifact-builder deployment (ADR-0122 §5/T6).

    Never requests more than the deployment declares; never exceeds the operator's
    configured ceiling: ``min(deployment_max_tokens, ceiling)``.
    ``deployment_max_tokens is None`` means the deployment declares no cap (provider
    default), so the ceiling alone applies. Shared by
    :func:`personal_agent.tools.artifact_tools._draft_max_tokens` (the generation
    call and the truncation-warning threshold, which both read this same value) and
    the turn-start planning note, so neither ever sees a different number for the
    same build.

    Args:
        deployment_max_tokens: The resolved deployment's declared ``max_tokens``
            (``ModelDefinition.max_tokens``), or ``None``.
        ceiling: The operator-configured ceiling (``settings.artifact_draft_max_tokens``).

    Returns:
        The effective output-token budget.
    """
    if deployment_max_tokens is None:
        return ceiling
    return min(deployment_max_tokens, ceiling)


# ── Turn-scoped no-decision disclosure carrier (FRE-928 AC-3) ────────────────────
# When a constraint default is applied *without* a user decision, the user must be
# told plainly — and told which model ran. That fact is only known at the build
# boundary (inside a tool executor), but the disclosure has to reach synthesis, which
# appends it to ``ctx.final_reply`` deterministically rather than leaving the primary
# model to relay it (the ADR-0101 §6 / FRE-690 precedent: a guardrail alteration the
# model may silently drop is not a disclosure). Same ContextVar mechanism, and the
# same reason, as the builder-resolution carrier above.

_decision_disclosures: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "decision_disclosures", default=None
)


def start_decision_disclosures() -> contextvars.Token[list[str] | None]:
    """Begin a fresh per-turn disclosure list for the current async context.

    Returns:
        A token for :func:`reset_decision_disclosures`, so no disclosure outlives
        its turn.
    """
    return _decision_disclosures.set([])


def add_decision_disclosure(message: str) -> None:
    """Record a user-visible notice that a default was applied without a decision.

    A no-op when no turn has started a disclosure list (a background or direct tool
    call outside the executor's turn lifecycle).

    Args:
        message: Plain sentence shown to the user, naming the model that ran.
    """
    disclosures = _decision_disclosures.get()
    if disclosures is not None:
        disclosures.append(message)


def get_decision_disclosures() -> list[str]:
    """Return this turn's no-decision disclosures (empty when there are none)."""
    return list(_decision_disclosures.get() or [])


def reset_decision_disclosures(token: contextvars.Token[list[str] | None]) -> None:
    """Restore the disclosure carrier to a prior value.

    Args:
        token: The token returned by :func:`start_decision_disclosures`.
    """
    _decision_disclosures.reset(token)


def resolve_options_and_default(constraint: str) -> tuple[list[str], str]:
    """Return ``(action_ids, default_action_id)`` for a constraint — static or computed.

    The single entry the executor's pause helper calls, replacing the direct
    ``option_ids`` / ``default_action_id`` lookups so a computed constraint no
    longer ``KeyError``s the static registry (ADR-0122 §3 executor-guard seam).

    Args:
        constraint: The constraint name.

    Returns:
        The valid action-id list and the safe-default action id. For the computed
        path the ids are the availability-filtered catalog llm deployment keys (a local
        model only when the model server reported it served, a cloud model unless its
        provider's list lacks it — FRE-1816; both read a cache, no network call) and
        the default is the configured builder default; note the default is kept
        independent of the option set (it is the fail-closed fallback, and appending
        an unavailable default would break AC-6's "provider down → absent").
    """
    if constraint in COMPUTED_OPTION_CONSTRAINTS:
        from personal_agent.config import settings as live_settings
        from personal_agent.config.model_loader import load_model_config

        config = load_model_config()
        options = compute_artifact_builder_options(
            config,
            is_provider_available=build_provider_availability(config, live_settings),
            is_model_offered=build_model_offered(config),
        )
        return [opt.action_id for opt in options], artifact_builder_default_key(config)
    return option_ids(constraint), default_action_id(constraint)


def is_known_constraint(constraint: str) -> bool:
    """Whether ``constraint`` is a governed constraint (static or computed)."""
    return constraint in CONSTRAINT_OPTIONS or constraint in COMPUTED_OPTION_CONSTRAINTS


def _valid_preference_actions_for_config(constraint: str, config: "ModelConfig") -> set[str]:
    """Valid ``preferred_action`` values for a computed constraint, given a catalog.

    Split from :func:`valid_preference_actions` so it can be unit-tested against a
    hand-built catalog. A saved preference names a model to *always* use, so it is
    validated on catalog membership (``kind: llm``) — deliberately **not**
    availability-filtered, so a stored preference survives a transient provider
    outage (the pause-time options provider is the availability-filtered surface).

    Args:
        constraint: The computed constraint name (currently ``artifact_builder``).
        config: The catalog whose llm keys are the valid actions.

    Returns:
        ``{"always_pause"} ∪ catalog llm keys``.
    """
    return {"always_pause", *_catalog_llm_keys(config)}


def valid_preference_actions(constraint: str) -> set[str]:
    """Valid ``preferred_action`` values for a constraint (settings validation).

    The computed path consults the ADR-0121 catalog (ADR-0122 §3 settings seam);
    static constraints keep registry-based validation.

    Args:
        constraint: The constraint name.

    Returns:
        The set of accepted ``preferred_action`` values, always including the
        reserved ``always_pause``.
    """
    if constraint in COMPUTED_OPTION_CONSTRAINTS:
        from personal_agent.config.model_loader import load_model_config

        return _valid_preference_actions_for_config(constraint, load_model_config())
    return {"always_pause", *option_ids(constraint)}


def preference_options(constraint: str, config: "ModelConfig | None") -> list[str]:
    """Return the values of :func:`valid_preference_actions` in display order (FRE-1722).

    Args:
        constraint: The constraint name.
        config: The catalog, which a computed constraint reads. A static one ignores it.

    Returns:
        The option list, then the reserved ``always_pause``.
    """
    if constraint in COMPUTED_OPTION_CONSTRAINTS:
        return [*(_catalog_llm_keys(config) if config is not None else []), "always_pause"]
    return [*option_ids(constraint), "always_pause"]


def _catalog_llm_keys(config: "ModelConfig") -> list[str]:
    """Return the catalog deployment keys of ``kind: llm``, in catalog order."""
    from personal_agent.llm_client.models import ModelKind

    return [key for key, definition in config.models.items() if definition.kind is ModelKind.LLM]
