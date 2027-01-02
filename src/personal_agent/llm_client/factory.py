"""LLM client factory — one client for every placement (ADR-0141 D1).

Every LLM call, local and cloud, dispatches through :class:`LiteLLMClient` /
``litellm.acompletion()``. The placement branch this module used to carry is
gone: it produced two dispatch shapes, and the local one posted its
``extra_body`` block as a literal wire key that llama-server ignored, so four
declared sampler parameters and both thinking controls were inert (measured
2026-09-03, ADR-0141).

Placement still decides *how* the one client dispatches — local placement
carries the catalog's sampler parameters onto the wire, skips the cost gate,
and keeps the local error taxonomy — but not *which* client is built.

Usage:
    from personal_agent.llm_client.factory import get_llm_client
    from personal_agent.llm_client.types import ModelRole

    client = get_llm_client(role_name="primary")
    response = await client.respond(role=ModelRole.PRIMARY, messages=[...])
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from personal_agent.config import load_model_config
from personal_agent.llm_client.concurrency import InferencePriority
from personal_agent.llm_client.models import ModelConfig, ModelDefinition, Placement

if TYPE_CHECKING:
    from personal_agent.llm_client.types import LLMResponse, ModelRole
    from personal_agent.telemetry.trace import TraceContext


class LLMClient(Protocol):
    """Structural protocol for the LLM client.

    Retained as the executor's structural contract after the placement branch
    collapsed (ADR-0141 D1), so a caller still depends on the shape of
    ``respond()`` rather than on a concrete class. Extra client-specific
    params (priority, priority_timeout) are absorbed by **kwargs.
    """

    async def respond(
        self,
        role: ModelRole,
        messages: list[dict[str, Any]],
        *,
        trace_ctx: TraceContext,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
        reasoning_effort: str | None = None,
        previous_response_id: str | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Make a single-turn LLM call and return a normalized LLMResponse."""
        ...


def _build_client(
    model_key: str,
    model_def: ModelDefinition | None,
    budget_role: str,
    config: ModelConfig,
    priority: InferencePriority = InferencePriority.USER_FACING,
    fallback_from: str | None = None,
) -> Any:
    """Construct the client for a resolved deployment key + explicit budget lane.

    The single dispatch door (ADR-0121 §6): every path — role resolution and the
    key-bypass helper — resolves to a key, then enters here with an explicit
    ``budget_role``. Since ADR-0141 D1 there is one client for both placements;
    placement is passed to it rather than selecting between two classes.

    Args:
        model_key: The resolved catalog deployment key (drives placement).
        model_def: The effective :class:`ModelDefinition` for the call.
        budget_role: The cost-gate budget lane to bill against.
        config: The loaded :class:`ModelConfig`.
        priority: The role's own inference-scheduling rank (ADR-0145 D7),
            applied to every call this client makes unless a call site
            overrides it. ``USER_FACING`` for a caller with no role binding
            (e.g. :func:`get_llm_client_for_key`, which has no role concept).
        fallback_from: The local deployment key that ``model_key`` replaced while the local
            server is down (FRE-2048), or ``None``. The client logs it on each call.

    Returns:
        A :class:`LiteLLMClient` configured for the deployment's placement.

    Raises:
        LLMClientError: If ``model_def`` is None — the deployment resolved to
            no catalog definition. Before ADR-0141 this fell through to a bare
            local-only client construction that took no model key and
            therefore dispatched against whatever the catalog happened to
            resolve (FRE-1343). With one client per resolved key there is
            nothing to fall through to, and a silent wrong-model dispatch is
            the exact door the unification closes — so it fails loudly
            instead.
    """
    from personal_agent.llm_client.litellm_client import LiteLLMClient
    from personal_agent.llm_client.types import LLMClientError

    if model_def is None:
        raise LLMClientError(
            f"deployment key {model_key!r} resolves to no definition in the "
            "model catalog (config/models.yaml); refusing to dispatch without "
            "a known model (ADR-0141 D1)."
        )

    placement = config.placement_of(model_key)
    is_local = placement is Placement.LOCAL

    return LiteLLMClient(
        model_id=model_def.id,
        model_key=model_key,
        provider=model_def.provider or ("slm_local" if is_local else "anthropic"),
        # ADR-0141 D5: omit-means-unbounded is preserved for local placement.
        # The `or 8192` fallback stays a CLOUD default — on llama.cpp the
        # completion budget includes thinking, so applying it locally would
        # cap a primary whose thinking budget alone declares 32768.
        max_tokens=model_def.max_tokens if is_local else (model_def.max_tokens or 8192),
        budget_role=budget_role,
        # FRE-1007: both doors into this function pass an EFFECTIVE definition
        # — role-resolved (binding overrides merged) or key-resolved — so the
        # declared reasoning depth travels with the client either way. This is
        # the seam that makes the declaration effective for producers that
        # never named an effort at their call site. ADR-0145 D3a: the value now
        # comes from the model's resolved default mode, whichever dialect field
        # (`reasoning_effort` or `effort`) carries it.
        reasoning_effort=model_def.resolve_mode().resolved_reasoning_effort,
        placement=placement,
        model_def=model_def,
        default_priority=priority,
        fallback_from=fallback_from,
    )


def get_llm_client(
    role_name: str = "primary",
    *,
    selection_key: str | None = None,
    mode: str | None = None,
) -> Any:
    """Return the appropriate LLM client for a role, honouring a session selection.

    Resolution order (ADR-0121 §4/§6):

    1. **Selection** — an advisory key from ``selection_key`` or, when that is
       ``None``, the per-turn selection context
       (:func:`~personal_agent.config.selection.get_current_selection`, set once
       per turn from the server-authoritative selection store). It is passed
       through the fail-closed guardrail
       (:func:`~personal_agent.config.model_loader.resolve_selected_deployment`):
       honoured only for an ``open`` role naming a valid, kind-compatible key;
       otherwise the role's binding default wins. A user's model choice therefore
       never reaches a pinned writer role, by any route.
    2. **Binding default** — when no selection is carried, the role's own
       ``config/model_roles.yaml`` binding decides (ADR-0121 T5, FRE-920: the
       ``ExecutionProfile`` redirect this used to fall back to is gone — Path is
       removed).

    Both placements return a :class:`LiteLLMClient`, configured for the
    resolved deployment's placement (ADR-0141 D1).

    ``role_name`` must be a literal factory role name (``"primary"``,
    ``"captains_log"``, etc.) — ``budget_role_for(role_name)`` derives the
    cost-gate budget lane from it and only recognizes those names. A caller
    holding an already-resolved model key from **trusted config** (e.g.
    :func:`~personal_agent.config.model_loader.resolve_role_model_key`, the
    ADR-0099 ``model_roles.yaml`` matrix) should use :func:`get_llm_client_for_key`
    instead, which takes the budget role explicitly and fails loudly on an
    unknown key (FRE-869). A **user- or model-proposed** key must instead be
    passed as ``selection_key`` here so the §6 guardrail applies.

    Args:
        role_name: The factory role name (default: ``"primary"``).
        selection_key: An advisory selected deployment key for this role, applied
            through the guardrail. ``None`` falls back to the per-turn selection
            context, then the role's binding default.
        mode: A named mode this call site asks for (ADR-0154 D4). It resolves against
            the deployment the role finally lands on, after the selection and the
            binding: that deployment's own mode of this name, or its default mode
            with a logged fallback when it declares none. ``None`` keeps the
            role's own mode.

    Returns:
        An LLM client instance matching the resolved deployment's provider placement.
    """
    config = load_model_config()

    from personal_agent.config.model_loader import (
        resolve_role_route,
        resolve_selected_deployment,
        with_requested_mode,
    )
    from personal_agent.config.selection import get_current_selection

    selection = selection_key if selection_key is not None else get_current_selection(role_name)

    model_key: str | None
    if selection is not None:
        # Guardrailed: honoured only for an open role + valid kind-compatible key,
        # else the role's binding default (fail-closed, ADR-0121 §6 / AC-4c).
        model_key = resolve_selected_deployment(role_name, selection, config)
    else:
        # No selection carried — the role's own binding decides (ADR-0121 T5).
        model_key = None

    # FRE-2048: while the local server is down, a role that may fall back resolves to the hosted
    # entry of its local deployment, whole. `fallback_from` names the local key that it replaced.
    resolved_key, model_def, fallback_from = resolve_role_route(
        role_name, model_key=model_key, config=config
    )
    if mode is not None and model_def is not None:
        model_def = with_requested_mode(
            model_def, mode, role=role_name, deployment_key=resolved_key
        )

    from personal_agent.cost_gate import budget_role_for

    # ADR-0145 D7: the role's own scheduling rank, read directly off its binding
    # rather than threaded through resolve_role_target — the deployment key and
    # the priority are two different facts, and widening that resolver's return
    # would touch its 26+ call sites for no design reason (D7's own risk table).
    # A role with no binding (an unbound key used directly as its own role name)
    # falls back to USER_FACING, the pre-D7 behaviour.
    binding = config.roles.get(role_name)
    priority = binding.priority if binding is not None else InferencePriority.USER_FACING

    return _build_client(
        resolved_key,
        model_def,
        budget_role_for(role_name),
        config,
        priority,
        fallback_from=fallback_from,
    )


def get_llm_client_for_key(model_key: str, *, budget_role: str, mode: str | None = None) -> Any:
    """Return an LLM client for a specific model key from **trusted config**.

    This is the trusted-config door, not a user-selection door. Every call site
    passes a key resolved from configuration — the ADR-0099 ``model_roles.yaml``
    matrix (:func:`~personal_agent.config.model_loader.resolve_role_model_key`)
    or a ``settings.*_model_key`` — never a request-, user-, or model-proposed
    key. It deliberately does **not** apply the ADR-0121 §6 selection guardrail
    (``open``/``kind`` intersection): its keys are already config-validated, so
    it fails loudly on an unknown key rather than falling back. A user- or
    model-proposed key must instead go through :func:`get_llm_client`'s
    ``selection_key`` so the guardrail applies — keeping the guardrail's one door
    (the risk row's "second door" closed by construction). The future sub-agent
    ADR, where a *model* proposes a sub-agent key, routes that key through the
    guarded path for the same reason.

    This door never falls back to a hosted entry while the local server is down (FRE-2048): the
    key names the deployment that answers. The roles that read whole conversations
    (``compressor``, ``session_summary``, ``entity_extraction``, ``captains_log``) build their
    clients here, so they stay on their local deployment by construction. A role that may fall
    back (``primary``, ``sub_agent``) goes through :func:`get_llm_client`.

    Used for components that need a *specific* model regardless of the
    current selection — e.g. the Phase C skill router, which must use a
    remote model even when the primary agent runs locally (the local SLM
    server is currently single-threaded; running routing on it would
    serialize calls).
    Passing such a config-resolved key to :func:`get_llm_client` instead would
    silently mis-bill spend, since ``budget_role_for`` cannot map a resolved
    model key back to its budget lane (FRE-869).

    Args:
        model_key: Key in ``models.yaml`` (e.g. ``"claude_haiku_5_5"``,
            ``"qwen3.5-35b-a3b"``).
        budget_role: Cost-gate budget lane for this client. **Required and
            keyword-only** — it used to default to ``"skill_routing"``, a lane
            with a $0.10 daily cap, so any caller that forgot it billed against
            a near-zero budget while ``LiteLLMClient``'s own default billed the
            $10 user-facing one. FRE-989 finding three reconciled the three
            disagreeing defaults to none at all: the lane is always named at the
            door, and omitting it is a ``TypeError`` rather than an arbitrary
            bucket.
        mode: A named catalog mode this call site asks for (ADR-0157 D5: the Seshat
            effort level's mode on the vision escalation). The deployment's own mode of
            this name, or its default mode with a logged fallback when it declares none.
            ``None`` keeps the catalog's ``default_mode``.

    Returns:
        A :class:`LiteLLMClient` configured for the key's placement.

    Raises:
        ValueError: If ``model_key`` is not registered in ``models.yaml``.
    """
    config = load_model_config()
    model_def = config.models.get(model_key)
    if model_def is None:
        raise ValueError(
            f"Unknown model key '{model_key}'. Available: {sorted(config.models.keys())}"
        )
    if mode is not None:
        from personal_agent.config.model_loader import with_requested_mode

        model_def = with_requested_mode(model_def, mode, role=budget_role, deployment_key=model_key)

    return _build_client(model_key, model_def, budget_role, config)
