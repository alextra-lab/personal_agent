"""Tests for the catalog-backed computed-options decision type (ADR-0122 §3 / FRE-881).

Proves AC-6: the artifact_builder option set equals exactly the availability-filtered
set of catalog deployments of ``kind: llm`` — asserted in both directions — and the
settings-validation surface consults the catalog rather than the static registry.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from personal_agent.config import resolve_role_model_key
from personal_agent.llm_client import offered_models as om
from personal_agent.llm_client.models import (
    ModelConfig,
    ModelDefinition,
    ModelKind,
    ModeSpec,
    Placement,
    ProviderDefinition,
    RoleBinding,
)
from personal_agent.orchestrator import constraint_options as co

#: Trivial mode (ADR-0145 D3a) — this suite tests option computation, not dialect
#: vocabulary.
_TRIVIAL_MODES = {"default": ModeSpec()}


def _provider(
    *, auth_env: str | None, placement: Placement = Placement.CLOUD
) -> ProviderDefinition:
    dialect = "llamacpp_qwen" if placement is Placement.LOCAL else "anthropic_adaptive"
    return ProviderDefinition(
        auth_env=auth_env, placement=placement, max_concurrency=10, dialect=dialect
    )


def _model(
    *,
    provider: str,
    kind: ModelKind = ModelKind.LLM,
    summary: str = "",
    input_cost: float | None = None,
    output_cost: float | None = None,
    context_length: int = 8192,
    max_tokens: int | None = None,
    dimensions: int | None = None,
) -> ModelDefinition:
    return ModelDefinition(
        id=f"vendor/{provider}",
        provider=provider,
        kind=kind,
        summary=summary,
        input_cost_per_token=input_cost,
        output_cost_per_token=output_cost,
        context_length=context_length,
        max_tokens=max_tokens,
        dimensions=dimensions,
        max_concurrency=4,
        default_timeout=30,
        modes=_TRIVIAL_MODES if kind is ModelKind.LLM else {},
        default_mode="default" if kind is ModelKind.LLM else None,
    )


def _catalog() -> ModelConfig:
    """A 3-llm (2 providers) + 1-embedding catalog with artifact_builder bound local."""
    return ModelConfig(
        providers={
            "local_p": _provider(auth_env=None, placement=Placement.LOCAL),
            "cloud_up": _provider(auth_env="cloud_up_key"),
            "cloud_down": _provider(auth_env="cloud_down_key"),
        },
        models={
            "m_local": _model(provider="local_p"),
            "m_cloud_up": _model(
                provider="cloud_up",
                summary="fast cloud builder",
                input_cost=0.000003,
                output_cost=0.000015,
                context_length=200000,
                max_tokens=32768,
            ),
            "m_cloud_down": _model(provider="cloud_down"),
            "m_embed": _model(provider="cloud_up", kind=ModelKind.EMBEDDING, dimensions=1024),
        },
        roles={"artifact_builder": RoleBinding(deployment="m_local", open=True)},
    )


# ── AC-6 core: option set == availability-filtered kind:llm deployments, both ways ──


def test_computed_options_equal_available_llm_deployments_both_directions() -> None:
    config = _catalog()
    # cloud_down provider is unavailable; local_p + cloud_up are up.
    available = {"local_p", "cloud_up"}
    options = co.compute_artifact_builder_options(
        config, is_provider_available=lambda p: p in available
    )
    keys = {o.action_id for o in options}

    # forward: only available llm deployments are present
    assert keys == {"m_local", "m_cloud_up"}
    # reverse, three failure modes each individually asserted:
    assert "m_cloud_down" not in keys  # a deployment whose provider is down is absent
    assert "m_embed" not in keys  # a non-llm deployment never leaks in
    assert "m_cloud_up" in keys  # an available one is present
    # no non-catalog key can leak in
    assert keys <= set(config.models)


def test_computed_options_empty_when_role_pinned() -> None:
    """A pinned role offers nothing — matches resolve_artifact_builder_key's own
    open-role requirement (is_selectable_binding), so a pinned config never offers
    a card selection that would silently be overridden to the default.
    """
    pinned = _catalog()
    pinned.roles["artifact_builder"] = RoleBinding(deployment="m_local", open=False)
    options = co.compute_artifact_builder_options(pinned, is_provider_available=lambda _p: True)
    assert options == []


def test_configured_default_comes_first_in_the_option_list() -> None:
    """FRE-1928 AC-2: the configured default leads the list, whatever the catalog order is.

    The options used to come in catalog order, so a local model ahead of the configured
    default (gpt-6.1-sol) was the first button on the card. The rest keep catalog order.
    """
    config = _catalog()
    config.roles["artifact_builder"] = RoleBinding(deployment="m_cloud_up", open=True)
    assert list(config.models)[0] == "m_local"  # catalog order puts the local model first
    options = co.compute_artifact_builder_options(config, is_provider_available=lambda _p: True)
    assert [o.action_id for o in options] == ["m_cloud_up", "m_local", "m_cloud_down"]
    assert options[0].action_id == co.artifact_builder_default_key(config)


def test_option_list_has_no_default_when_the_default_is_not_offered() -> None:
    """The default is dropped when its provider is down: the rest stay in catalog order."""
    config = _catalog()
    config.roles["artifact_builder"] = RoleBinding(deployment="m_cloud_down", open=True)
    options = co.compute_artifact_builder_options(
        config, is_provider_available=lambda p: p != "cloud_down"
    )
    assert [o.action_id for o in options] == ["m_local", "m_cloud_up"]


def test_resolve_options_and_default_lists_the_default_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pause helper's own entry returns the default as the first option id."""
    config = _catalog()
    config.roles["artifact_builder"] = RoleBinding(deployment="m_cloud_up", open=True)
    monkeypatch.setattr("personal_agent.config.model_loader.load_model_config", lambda: config)
    monkeypatch.setattr(co, "build_provider_availability", lambda _c, _s: lambda _p: True)
    monkeypatch.setattr(co, "build_model_offered", lambda _c: lambda _k: True)
    ids, default = co.resolve_options_and_default("artifact_builder")
    assert default == "m_cloud_up"
    assert ids[0] == default


def test_computed_option_carries_catalog_display_detail() -> None:
    """The card detail (cost, context, max output, summary) is projected from the catalog."""
    config = _catalog()
    options = co.compute_artifact_builder_options(config, is_provider_available=lambda _p: True)
    by_key = {o.action_id: o for o in options}

    up = by_key["m_cloud_up"]
    assert up.label == "m_cloud_up"
    assert up.summary == "fast cloud builder"
    assert up.input_cost_per_token == pytest.approx(0.000003)
    assert up.output_cost_per_token == pytest.approx(0.000015)
    assert up.context_length == 200000
    assert up.max_output_tokens == 32768


# ── availability predicate ──


def test_build_provider_availability_predicate() -> None:
    config = _catalog()
    settings = SimpleNamespace(cloud_up_key="sk-present", cloud_down_key="")
    available = co.build_provider_availability(config, settings)  # type: ignore[arg-type]

    assert available("local_p") is True  # no-auth (local tunnel) provider
    assert available("cloud_up") is True  # credential present
    assert available("cloud_down") is False  # credential empty
    assert available("nonexistent") is False  # dangling → fail closed


def test_artifact_builder_default_key_is_the_binding_deployment() -> None:
    assert co.artifact_builder_default_key(_catalog()) == "m_local"


def test_artifact_builder_default_key_raises_when_unbound() -> None:
    """No artifact_builder binding → raise, never return a non-deployment role name."""
    from personal_agent.config.model_loader import ModelConfigError

    unbound = ModelConfig(
        providers={"local_p": _provider(auth_env=None, placement=Placement.LOCAL)},
        models={"m_local": _model(provider="local_p")},
        roles={},
    )
    with pytest.raises(ModelConfigError):
        co.artifact_builder_default_key(unbound)


# ── inherit sentinel (ADR-0145 D1, FRE-1443 AC-3, path 6) ──
#
# Not a live path today: this role is hard-wired to artifact_builder, never
# sub_agent (the ADR's own note). Covered anyway — every reader of a
# binding's deployment must resolve the sentinel the same way.


def test_artifact_builder_default_key_resolves_inherit_to_primarys_selection() -> None:
    from personal_agent.config.selection import _current_selection, set_current_selection
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT

    config = _catalog()
    config.roles["primary"] = RoleBinding(deployment="m_local", open=True)
    config.roles["artifact_builder"] = RoleBinding(deployment=INHERIT_DEPLOYMENT)

    token = _current_selection.set({})
    try:
        set_current_selection({"primary": "m_cloud_up"})
        assert co.artifact_builder_default_key(config) == "m_cloud_up"
    finally:
        _current_selection.reset(token)


def test_artifact_builder_default_key_inherit_with_no_selection_uses_primarys_default() -> None:
    from personal_agent.config.selection import _current_selection
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT

    config = _catalog()
    config.roles["primary"] = RoleBinding(deployment="m_local", open=True)
    config.roles["artifact_builder"] = RoleBinding(deployment=INHERIT_DEPLOYMENT)

    token = _current_selection.set({})
    try:
        assert co.artifact_builder_default_key(config) == "m_local"
    finally:
        _current_selection.reset(token)


# ── resolve_artifact_builder_key — fail-closed catalog check (ADR-0122 §4, AC-4) ──


def test_resolve_artifact_builder_key_accepts_valid_available_key() -> None:
    config = _catalog()
    resolved = co.resolve_artifact_builder_key(
        "m_cloud_up", config, is_provider_available=lambda p: p in {"local_p", "cloud_up"}
    )
    assert resolved == "m_cloud_up"


def test_resolve_artifact_builder_key_falls_back_on_unknown_key() -> None:
    """AC-4(a): a key absent from the catalog substitutes the configured default."""
    config = _catalog()
    resolved = co.resolve_artifact_builder_key(
        "not-a-real-model", config, is_provider_available=lambda _p: True
    )
    assert resolved == "m_local"  # the binding's own default, never an arbitrary model


def test_resolve_artifact_builder_key_falls_back_on_embedding_kind() -> None:
    """AC-4(b): a catalog key of kind embedding substitutes the configured default."""
    config = _catalog()
    resolved = co.resolve_artifact_builder_key(
        "m_embed", config, is_provider_available=lambda _p: True
    )
    assert resolved == "m_local"


def test_resolve_artifact_builder_key_falls_back_on_unavailable_provider() -> None:
    """AC-4(c): a valid, kind-compatible key whose provider is down substitutes the default."""
    config = _catalog()
    resolved = co.resolve_artifact_builder_key(
        "m_cloud_down", config, is_provider_available=lambda p: p != "cloud_down"
    )
    assert resolved == "m_local"


def test_resolve_artifact_builder_key_never_revalidates_the_fallback_default() -> None:
    """The substituted default is unconditional.

    It is the trusted binding, not itself subject to the availability check
    applied to the requested key.
    """
    config = _catalog()
    resolved = co.resolve_artifact_builder_key(
        "m_embed", config, is_provider_available=lambda _p: False
    )
    assert resolved == "m_local"


# ── settings-validation surface (consults catalog, unfiltered by availability) ──


def test_valid_preference_actions_for_artifact_builder_uses_catalog_llm_keys() -> None:
    config = _catalog()
    actions = co._valid_preference_actions_for_config("artifact_builder", config)
    # every kind:llm catalog key is valid regardless of availability (a saved
    # preference survives a transient outage); non-llm keys are not.
    assert actions == {"always_pause", "m_local", "m_cloud_up", "m_cloud_down"}
    assert "m_embed" not in actions


def test_is_known_constraint_admits_static_and_computed() -> None:
    assert co.is_known_constraint("tool_iteration_limit") is True
    assert co.is_known_constraint("attachment_cost") is True
    assert co.is_known_constraint("artifact_builder") is True
    assert co.is_known_constraint("nope") is False


def test_static_constraints_unchanged() -> None:
    assert co.option_ids("tool_iteration_limit") == ["continue_10", "finish_now"]
    assert co.default_action_id("context_compression") == "stop_here"
    opts, default = co.resolve_options_and_default("tool_iteration_limit")
    assert opts == ["continue_10", "finish_now"]
    assert default == "finish_now"


# ── live wiring against the real catalog (env-independent assertions) ──


def test_resolve_options_and_default_artifact_builder_against_real_catalog() -> None:
    """The computed path dispatches to the real catalog; served local llm keys are present."""
    om.clear_offered_models()
    om.record_local_served("slm_local", {"unsloth/qwen4-35b-a3b", "unsloth/qwen3.8-flash-next"})
    opts, default = co.resolve_options_and_default("artifact_builder")
    # slm_local has no auth_env, and both ids are recorded as served above
    assert "qwen4-35b-a3b" in opts
    assert "qwen3.8-flash-next" in opts
    # non-llm deployments are never options
    assert "embedding" not in opts
    assert "reranker" not in opts
    # the configured default is the artifact_builder binding's deployment
    assert default == resolve_role_model_key("artifact_builder")


def test_valid_preference_actions_artifact_builder_against_real_catalog() -> None:
    actions = co.valid_preference_actions("artifact_builder")
    assert "always_pause" in actions
    assert {"qwen4-35b-a3b", "qwen3.8-flash-next"} <= actions
    assert "claude_sonnet" in actions  # llm, unfiltered by availability
    assert "embedding" not in actions
    assert "reranker" not in actions


# ── resolve_effective_artifact_builder_deployment (ADR-0122 §5/T6) ──────────────────
# Single source of truth for "which deployment builds this turn's artifact", used by
# both the output-budget derivation and the turn-start planning note.


def test_effective_deployment_resolves_user_choice_via_fail_closed_check() -> None:
    """A genuine card pick resolves through the same fail-closed check as the build."""
    config = _catalog()
    decision = co.ConstraintDecision("m_cloud_up", "user_choice")
    resolved = co.resolve_effective_artifact_builder_deployment(
        decision, config, is_provider_available=lambda p: p in {"local_p", "cloud_up"}
    )
    assert resolved == "m_cloud_up"


def test_effective_deployment_resolves_preference_applied_via_fail_closed_check() -> None:
    config = _catalog()
    decision = co.ConstraintDecision("m_cloud_up", "preference_applied")
    resolved = co.resolve_effective_artifact_builder_deployment(
        decision, config, is_provider_available=lambda p: p in {"local_p", "cloud_up"}
    )
    assert resolved == "m_cloud_up"


def test_effective_deployment_falls_back_on_invalid_user_choice() -> None:
    """A stale/invalid card pick substitutes the configured default (AC-4)."""
    config = _catalog()
    decision = co.ConstraintDecision("not-a-real-model", "user_choice")
    resolved = co.resolve_effective_artifact_builder_deployment(
        decision, config, is_provider_available=lambda _p: True
    )
    assert resolved == "m_local"


@pytest.mark.parametrize("resolution", ["timeout_default", "connection_lost", "user_cancel"])
def test_effective_deployment_ignores_carried_key_on_no_answer(resolution: str) -> None:
    """A no-answer resolution always renders on the configured default.

    The carried action_id is never a confirmed choice, so it must not be used even
    when it happens to name a real, available deployment.
    """
    config = _catalog()
    decision = co.ConstraintDecision("m_cloud_up", resolution)
    resolved = co.resolve_effective_artifact_builder_deployment(
        decision, config, is_provider_available=lambda _p: True
    )
    assert resolved == "m_local"  # the binding's own default, not the carried key


def test_effective_deployment_missed_prediction_uses_configured_default() -> None:
    """``decision is None`` (the turn-start ask never ran) also uses the default."""
    config = _catalog()
    resolved = co.resolve_effective_artifact_builder_deployment(
        None, config, is_provider_available=lambda _p: True
    )
    assert resolved == "m_local"


# ── effective_artifact_builder_max_tokens (ADR-0122 §5/T6, AC-12) ───────────────────


def test_effective_max_tokens_model_below_ceiling_model_wins() -> None:
    """AC-12(a): the model's declared cap wins when it is under the ceiling."""
    assert co.effective_artifact_builder_max_tokens(4096, 32768) == 4096


def test_effective_max_tokens_model_above_ceiling_ceiling_wins() -> None:
    """AC-12(b): the ceiling wins when the model's declared cap exceeds it."""
    assert co.effective_artifact_builder_max_tokens(32768, 2048) == 2048


def test_effective_max_tokens_no_declared_cap_uses_ceiling_alone() -> None:
    """No declared cap (provider default) → the ceiling alone applies."""
    assert co.effective_artifact_builder_max_tokens(None, 12345) == 12345


#: The four old local catalog keys that FRE-1818 removed.
_REMOVED_LOCAL_KEYS = frozenset(
    {
        "qwen3.6-35b-thinking",
        "qwen3.8-27b-mtplx",
        "qwen3.8-flash-next-mtplx",
        "gemma-4-26b-a4b",
    }
)


def test_artifact_builder_card_options_list_no_removed_local_key() -> None:
    """FRE-1818 AC-3: the options computed from the real catalog name no removed key.

    The two kept local entries stay on the card.
    """
    om.clear_offered_models()
    om.record_local_served("slm_local", {"unsloth/qwen4-35b-a3b", "unsloth/qwen3.8-flash-next"})
    opts, _default = co.resolve_options_and_default("artifact_builder")
    assert not _REMOVED_LOCAL_KEYS & set(opts)
    assert not _REMOVED_LOCAL_KEYS & co.valid_preference_actions("artifact_builder")
    assert {"qwen4-35b-a3b", "qwen3.8-flash-next"} <= set(opts)


# ── FRE-1816: the card offers only served and listed models ──


@pytest.fixture
def _clean_offered_cache():
    om.clear_offered_models()
    yield
    om.clear_offered_models()


def _two_local_catalog() -> ModelConfig:
    """A catalog with two local models (distinct ids), one scaleway-style cloud pair."""
    config = _catalog()
    config.models["m_local_old"] = _model(provider="local_p").model_copy(
        update={"id": "vendor/old"}
    )
    config.models["m_local"] = config.models["m_local"].model_copy(update={"id": "vendor/new"})
    config.models["m_cloud_gone"] = _model(provider="cloud_up").model_copy(
        update={"id": "vendor/gone"}
    )
    return config


def _keys(config: ModelConfig, *, up: set[str]) -> set[str]:
    return {
        o.action_id
        for o in co.compute_artifact_builder_options(
            config,
            is_provider_available=lambda p: p in up,
            is_model_offered=lambda k: om.is_model_offered(k, config),
        )
    }


@pytest.mark.usefixtures("_clean_offered_cache")
def test_ac1_only_the_served_local_model_is_offered() -> None:
    """AC-1: with only the new model served, the card offers no other local model."""
    config = _two_local_catalog()
    om.record_local_served("local_p", {"vendor/new"})
    keys = _keys(config, up={"local_p"})
    assert keys == {"m_local"}
    assert "m_local_old" not in keys


@pytest.mark.usefixtures("_clean_offered_cache")
def test_ac2_a_cloud_entry_missing_from_its_provider_list_is_not_offered() -> None:
    """AC-2: a cloud entry that its provider no longer lists does not appear."""
    config = _two_local_catalog()
    om.record_local_served("local_p", {"vendor/new"})
    om.record_cloud_list("cloud_up", {"vendor/cloud_up"})
    keys = _keys(config, up={"local_p", "cloud_up"})
    assert "m_cloud_up" in keys
    assert "m_cloud_gone" not in keys


@pytest.mark.usefixtures("_clean_offered_cache")
def test_seeded_unreadable_provider_list_keeps_the_cloud_entries() -> None:
    """A provider whose list was never read (the fetch failed) keeps all its entries."""
    config = _two_local_catalog()
    om.record_local_served("local_p", {"vendor/new"})
    keys = _keys(config, up={"local_p", "cloud_up"})
    assert {"m_cloud_up", "m_cloud_gone"} <= keys


@pytest.mark.usefixtures("_clean_offered_cache")
def test_ac3_unreadable_served_list_offers_no_local_model_and_keeps_the_default() -> None:
    """AC-3: no served list → no local option; a local pick falls back to the default."""
    config = _two_local_catalog()
    keys = _keys(config, up={"local_p", "cloud_up"})
    assert keys == {"m_cloud_up", "m_cloud_gone"}
    assert co.artifact_builder_default_key(config) == "m_local"  # the default is unchanged
    resolved = co.resolve_artifact_builder_key(
        "m_local_old",
        config,
        is_provider_available=lambda _p: True,
        is_model_offered=lambda k: om.is_model_offered(k, config),
    )
    assert resolved == "m_local"


@pytest.mark.usefixtures("_clean_offered_cache")
def test_a_pick_that_the_provider_no_longer_lists_resolves_to_the_default() -> None:
    config = _two_local_catalog()
    om.record_local_served("local_p", {"vendor/new"})
    om.record_cloud_list("cloud_up", {"vendor/cloud_up"})
    resolved = co.resolve_effective_artifact_builder_deployment(
        co.ConstraintDecision("m_cloud_gone", "user_choice"),
        config,
        is_provider_available=lambda _p: True,
        is_model_offered=lambda k: om.is_model_offered(k, config),
    )
    assert resolved == "m_local"


@pytest.mark.usefixtures("_clean_offered_cache")
def test_resolve_options_and_default_reads_the_cache_not_the_network() -> None:
    """The live card path uses the recorded served list: only Qwen4 served → no flash."""
    om.record_local_served("slm_local", {"unsloth/qwen4-35b-a3b"})
    opts, default = co.resolve_options_and_default("artifact_builder")
    assert "qwen4-35b-a3b" in opts
    assert "qwen3.8-flash-next" not in opts
    assert default == resolve_role_model_key("artifact_builder")


@pytest.mark.usefixtures("_clean_offered_cache")
def test_resolve_options_and_default_with_no_served_list_offers_no_local_model() -> None:
    opts, default = co.resolve_options_and_default("artifact_builder")
    assert not {"qwen4-35b-a3b", "qwen3.8-flash-next"} & set(opts)
    assert default == resolve_role_model_key("artifact_builder")
