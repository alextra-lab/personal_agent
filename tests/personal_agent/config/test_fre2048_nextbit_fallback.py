"""FRE-2048: Nextbit answers for Glimmer and Qwen4 while the Mac is down.

Offline. The tests read the real ``config/models.yaml`` and ``config/model_roles.yaml``, and
they set the health verdict through the real cache (``set_cached_snapshot``). No call reaches a model.

The switch lives in one place, ``resolve_role_target`` (through ``resolve_role_route``). Every
reader of the primary asks it, so the tests drive that seam, the two factory doors, and the readers that
answer other questions about the same deployment (context length, attribution, picker view).
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from personal_agent.config import settings as live_settings
from personal_agent.config.model_loader import (
    ModelConfigError,
    _read_catalog_content,
    _validate_catalog,
    active_fallback_target,
    load_model_config,
    resolve_active_attribution,
    resolve_active_context_length,
    resolve_active_deployment,
    resolve_role_route,
    resolve_role_target,
    role_candidates,
)
from personal_agent.config.selection import (
    _current_selection,
    get_turn_fallback,
    pin_turn_fallback,
    reset_turn_fallback,
    set_current_selection,
)
from personal_agent.llm_client.factory import get_llm_client, get_llm_client_for_key
from personal_agent.llm_client.models import (
    INHERIT_DEPLOYMENT,
    Dialect,
    ModelConfig,
    ModelDefinition,
    ModelKind,
    ModeSpec,
    Placement,
    ProviderDefinition,
    RoleBinding,
)
from personal_agent.observability.slm_health.cache import (
    clear_cache,
    set_cached_snapshot,
    verdict_is_down,
)
from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot

GLIMMER = "muse-glimmer-1.5"
GLIMMER_NB = "muse-glimmer-1.5-nextbit"
QWEN = "qwen4-35b-a3b"
QWEN_NB = "qwen4-35b-nextbit"
PAID = "claude_sonnet"
#: The roles of the catalog that may fall back (the owner's decision of 2027-01-02).
PERMITTED = frozenset({"primary", "sub_agent"})
#: The four roles that read whole conversations. They never reach Nextbit in this ticket.
PRIVATE_ROLES = ("compressor", "session_summary", "entity_extraction", "captains_log")


_SEQ = itertools.count(1)


def publish(
    status: str,
    *,
    generation_ok: bool | None = None,
    writer: str = "probe",
    age_s: float = 0.0,
    observations: int | None = None,
) -> None:
    """Store a verdict in the real cache, observed ``age_s`` seconds ago.

    A ``down`` is published as two consecutive observations, because the fallback switches only
    on a confirmed ``down``. Pass ``observations=1`` for a single failed probe.
    """
    count = observations if observations is not None else (2 if status == "down" else 1)
    for _ in range(count):
        n = next(_SEQ)
        snapshot = SlmHealthSnapshot(
            status=status,  # type: ignore[arg-type]
            reachable=status != "down",
            generation_ok=generation_ok,
            writer=writer,  # type: ignore[arg-type]
            probed_at=datetime.now(UTC),
            trace_id=f"fre2048-test-{n}",
            observed_monotonic=time.monotonic() - age_s + n * 1e-6,
        )
        assert set_cached_snapshot(snapshot)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test starts with no verdict, no selection, no pinned state and a hosted credential."""
    clear_cache()
    monkeypatch.setattr(live_settings, "nextbit_api_key", "pk_test-not-a-real-key")
    selection_token = _current_selection.set({})
    try:
        yield
    finally:
        _current_selection.reset(selection_token)
        clear_cache()


@pytest.fixture
def catalog() -> ModelConfig:
    return load_model_config()


# ── The catalog ───────────────────────────────────────────────────────────────────────────────


class TestTheCatalogAsShipped:
    def test_each_local_entry_names_its_nextbit_entry(self, catalog: ModelConfig) -> None:
        assert catalog.models[GLIMMER].fallback == GLIMMER_NB
        assert catalog.models[QWEN].fallback == QWEN_NB
        assert catalog.placement_of(GLIMMER_NB) is Placement.CLOUD
        assert catalog.placement_of(QWEN_NB) is Placement.CLOUD

    def test_only_primary_and_sub_agent_may_fall_back(self, catalog: ModelConfig) -> None:
        permitted = {role for role, binding in catalog.roles.items() if binding.fallback}
        assert permitted == PERMITTED

    def test_the_four_private_roles_are_off(self, catalog: ModelConfig) -> None:
        for role in PRIVATE_ROLES:
            assert catalog.roles[role].fallback is False

    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    def test_the_two_entries_of_a_pair_take_the_same_mode_names(
        self, catalog: ModelConfig, local: str
    ) -> None:
        """The mode that a turn asked for stays: every Mac mode exists at Nextbit."""
        target = catalog.models[local].fallback
        assert target is not None
        assert set(catalog.models[local].modes) <= set(catalog.models[target].modes)


def _pair(**local_fields: Any) -> dict[str, ModelDefinition]:
    """A catalog of two hosted and one local entry; ``local_fields`` edit the local entry."""
    base: dict[str, Any] = {
        "context_length": 131072,
        "max_concurrency": 3,
        "default_timeout": 90,
        "modes": {"default": ModeSpec()},
        "default_mode": "default",
    }
    return {
        "local": ModelDefinition(
            id="local-model", provider="mac", **{**base, "fallback": "hosted", **local_fields}
        ),
        "hosted": ModelDefinition(id="hosted-model", provider="host", **base),
        "hosted_two": ModelDefinition(id="hosted-two", provider="host", **base),
        "other_local": ModelDefinition(id="other-local", provider="mac", **base),
    }


def _providers() -> dict[str, ProviderDefinition]:
    return {
        "mac": ProviderDefinition(
            placement=Placement.LOCAL, max_concurrency=3, dialect=Dialect.LLAMACPP_QWEN
        ),
        "host": ProviderDefinition(
            placement=Placement.CLOUD, max_concurrency=9, dialect=Dialect.OVH_QWEN
        ),
    }


class TestRefusedConfigurations:
    """Criterion 5: each refused shape fails at load."""

    def test_a_valid_pair_loads(self) -> None:
        ModelConfig(providers=_providers(), models=_pair())

    def test_an_unknown_key_fails(self) -> None:
        with pytest.raises(ValueError, match="not defined under models"):
            ModelConfig(providers=_providers(), models=_pair(fallback="nowhere"))

    def test_a_fallback_on_an_entry_that_is_not_local_fails(self) -> None:
        models = _pair()
        # `hosted_two` is no entry's target, so the only fault is a fallback on a hosted entry.
        models["hosted_two"] = models["hosted_two"].model_copy(update={"fallback": "hosted"})
        with pytest.raises(ValueError, match="not local"):
            ModelConfig(providers=_providers(), models=models)

    def test_a_fallback_that_is_itself_local_fails(self) -> None:
        with pytest.raises(ValueError, match="which is local"):
            ModelConfig(providers=_providers(), models=_pair(fallback="other_local"))

    def test_a_fallback_that_has_its_own_fallback_fails(self) -> None:
        models = _pair()
        models["hosted"] = models["hosted"].model_copy(update={"fallback": "hosted_two"})
        with pytest.raises(ValueError, match="has a fallback of its own"):
            ModelConfig(providers=_providers(), models=models)

    def test_a_fallback_of_another_kind_fails(self) -> None:
        models = _pair()
        models["hosted"] = models["hosted"].model_copy(update={"kind": ModelKind.EMBEDDING})
        with pytest.raises(ValueError, match="both must be kind 'llm'"):
            ModelConfig(providers=_providers(), models=models)

    def test_the_real_file_refuses_an_unknown_key_at_load(self) -> None:
        from personal_agent.config.model_loader import CATALOG_PATH

        content = dict(_read_catalog_content(CATALOG_PATH))
        models = dict(content["models"])  # type: ignore[call-overload]
        models[QWEN] = {**models[QWEN], "fallback": "no-such-key"}
        with pytest.raises(ModelConfigError, match="no-such-key"):
            _validate_catalog({**content, "models": models})

    def test_the_real_file_refuses_a_fallback_on_a_hosted_entry(self) -> None:
        from personal_agent.config.model_loader import CATALOG_PATH

        content = dict(_read_catalog_content(CATALOG_PATH))
        models = dict(content["models"])  # type: ignore[call-overload]
        flash = "deepseek-v4.1-flash-nextbit"  # no local entry names it as a fallback
        models[flash] = {**models[flash], "fallback": GLIMMER_NB}
        with pytest.raises(ModelConfigError, match="not local"):
            _validate_catalog({**content, "models": models})


# ── The switch ────────────────────────────────────────────────────────────────────────────────


class TestTheSwitch:
    @pytest.mark.parametrize("local, hosted", [(GLIMMER, GLIMMER_NB), (QWEN, QWEN_NB)])
    def test_health_down_sends_the_primary_to_the_nextbit_entry_whole(
        self, catalog: ModelConfig, local: str, hosted: str
    ) -> None:
        """Criterion 1: the whole entry answers, not only the address."""
        publish("down")
        key, definition, replaced = resolve_role_route("primary", model_key=local, config=catalog)
        assert (key, replaced) == (hosted, local)
        assert definition is not None
        hosted_entry = catalog.models[hosted]
        assert catalog.placement_of(key) is Placement.CLOUD
        assert definition.id == hosted_entry.id
        assert definition.provider == hosted_entry.provider == "nextbit"
        assert definition.context_length == hosted_entry.context_length
        assert definition.input_cost_per_token == hosted_entry.input_cost_per_token
        assert definition.output_cost_per_token == hosted_entry.output_cost_per_token
        assert definition.cached_input_cost_per_token == hosted_entry.cached_input_cost_per_token
        assert definition.modes == hosted_entry.modes

    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    @pytest.mark.parametrize("mode", ["default", "fast", "deep"])
    def test_the_mode_that_was_asked_for_stays(self, local: str, mode: str) -> None:
        publish("down")
        client = get_llm_client("primary", selection_key=local, mode=mode)
        assert client.model_key == load_model_config().models[local].fallback
        assert client.model_def.default_mode == mode

    @pytest.mark.parametrize("local, hosted", [(GLIMMER, GLIMMER_NB), (QWEN, QWEN_NB)])
    def test_the_client_is_built_from_the_nextbit_entry(self, local: str, hosted: str) -> None:
        publish("down")
        client = get_llm_client("primary", selection_key=local)
        assert client.model_key == hosted
        assert client.provider == "nextbit"
        assert client.placement is Placement.CLOUD
        assert client.fallback_from == local

    def test_the_binding_default_is_replaced_too(self) -> None:
        """No selection carried: the binding default (Glimmer) falls back."""
        publish("down")
        assert get_llm_client("primary").model_key == GLIMMER_NB

    def test_a_paid_selection_is_never_touched(self, catalog: ModelConfig) -> None:
        publish("down")
        assert resolve_role_route("primary", model_key=PAID, config=catalog)[::2] == (PAID, None)

    @pytest.mark.parametrize(
        "make_state",
        [
            pytest.param(lambda: None, id="unknown-no-verdict"),
            pytest.param(lambda: publish("up", generation_ok=True), id="up"),
            pytest.param(lambda: publish("degraded", generation_ok=False), id="degraded"),
            pytest.param(lambda: publish("up", generation_ok=True, age_s=10_000.0), id="expired"),
        ],
    )
    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    def test_any_state_but_down_changes_nothing(
        self, catalog: ModelConfig, make_state: Any, local: str
    ) -> None:
        """Criterion 2."""
        make_state()
        assert not verdict_is_down()
        assert resolve_role_route("primary", model_key=local, config=catalog)[::2] == (local, None)
        client = get_llm_client("primary", selection_key=local)
        assert client.model_key == local
        assert client.fallback_from is None

    def test_down_then_up_returns_to_the_mac_with_no_restart(self, catalog: ModelConfig) -> None:
        """Criterion 3: the next call after a clearing verdict uses the Mac."""
        publish("down")
        assert get_llm_client("primary", selection_key=QWEN).model_key == QWEN_NB
        publish("up", generation_ok=True)
        assert get_llm_client("primary", selection_key=QWEN).model_key == QWEN
        publish("down", writer="call")
        assert get_llm_client("primary", selection_key=QWEN).model_key == QWEN_NB

    def test_the_stored_selection_is_never_the_nextbit_key(self, catalog: ModelConfig) -> None:
        """The switch changes the resolved key only. The selection of the turn stays local."""
        publish("down")
        set_current_selection({"primary": GLIMMER})
        get_llm_client("primary")
        assert _current_selection.get() == {"primary": GLIMMER}


class TestEveryRoleThroughItsOwnDoor:
    """Criterion 4: a role without permission never falls back, whichever door it uses."""

    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    @pytest.mark.parametrize("role", sorted(load_model_config().roles))
    def test_the_resolver_swaps_only_a_permitted_role(
        self, catalog: ModelConfig, role: str, local: str
    ) -> None:
        publish("down")
        key, _ = resolve_role_target(role, model_key=local, config=catalog)
        if role in PERMITTED:
            assert key == catalog.models[local].fallback
        else:
            assert key == local

    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    @pytest.mark.parametrize(
        "role",
        sorted(
            role
            for role, binding in load_model_config().roles.items()
            if load_model_config().models[binding.deployment].kind is ModelKind.LLM
            if binding.deployment != INHERIT_DEPLOYMENT
        ),
    )
    def test_the_role_door_of_the_factory_swaps_only_a_permitted_role(
        self, role: str, local: str
    ) -> None:
        """The door that a role call uses: ``get_llm_client(role, selection_key=...)``.

        A role that is not open ignores the selection (the guardrail), so this also covers the
        roles whose own binding is the Mac entry: ``compressor`` and the others.
        """
        publish("down")
        client = get_llm_client(role, selection_key=local)
        config = load_model_config()
        binding = config.roles[role]
        chosen = local if binding.open else binding.deployment
        if role in PERMITTED and config.models[chosen].fallback:
            assert client.model_key == config.models[chosen].fallback
        else:
            assert client.model_key == chosen
            assert client.fallback_from is None

    @pytest.mark.parametrize("local", [GLIMMER, QWEN])
    @pytest.mark.parametrize("budget_role", ["main_inference", "captains_log", "entity_extraction"])
    def test_the_key_door_never_swaps(self, local: str, budget_role: str) -> None:
        """``get_llm_client_for_key`` has no role, so it has no permission to read. It never swaps."""
        publish("down")
        client = get_llm_client_for_key(local, budget_role=budget_role)
        assert client.model_key == local
        assert client.fallback_from is None

    def test_a_name_with_no_binding_never_falls_back(self, catalog: ModelConfig) -> None:
        publish("down")
        assert resolve_role_target(GLIMMER, config=catalog)[0] == GLIMMER


class TestSubAgentInBothForms:
    """The saved setting of the owner binds ``sub_agent`` to ``inherit``. The file binds Qwen4."""

    def test_the_direct_binding_falls_back_with_its_mode_and_the_nextbit_ceiling(
        self, catalog: ModelConfig
    ) -> None:
        publish("down")
        key, definition = resolve_role_target("sub_agent", config=catalog)
        assert key == QWEN_NB
        assert definition is not None
        assert definition.default_mode == "worker"
        # the binding asks for 600 s; the Nextbit entry has max_timeout 180
        assert catalog.roles["sub_agent"].default_timeout == 600
        assert definition.default_timeout == 180

    @pytest.mark.parametrize("primary, hosted", [(GLIMMER, GLIMMER_NB), (QWEN, QWEN_NB)])
    def test_inherit_follows_the_primary_into_its_fallback(
        self, catalog: ModelConfig, primary: str, hosted: str
    ) -> None:
        inherit = catalog.model_copy(
            update={
                "roles": {
                    **catalog.roles,
                    "sub_agent": catalog.roles["sub_agent"].model_copy(
                        update={"deployment": INHERIT_DEPLOYMENT}
                    ),
                }
            }
        )
        publish("down")
        set_current_selection({"primary": primary})
        key, definition = resolve_role_target("sub_agent", config=inherit)
        assert key == hosted
        assert definition is not None
        assert definition.default_mode == "worker"
        assert definition.default_timeout == 180
        with patch("personal_agent.llm_client.factory.load_model_config", return_value=inherit):
            assert get_llm_client("sub_agent").model_key == hosted

    def test_inherit_with_a_paid_primary_stays_paid(self, catalog: ModelConfig) -> None:
        inherit = catalog.model_copy(
            update={
                "roles": {
                    **catalog.roles,
                    "sub_agent": catalog.roles["sub_agent"].model_copy(
                        update={"deployment": INHERIT_DEPLOYMENT}
                    ),
                }
            }
        )
        publish("down")
        set_current_selection({"primary": PAID})
        assert resolve_role_target("sub_agent", config=inherit)[0] == PAID


# ── One reading per turn ──────────────────────────────────────────────────────────────────────


class TestOneReadingPerTurn:
    def test_a_pinned_state_holds_when_the_verdict_flips(self, catalog: ModelConfig) -> None:
        publish("down")
        token = pin_turn_fallback()
        try:
            assert get_turn_fallback() is True
            publish("up", generation_ok=True)
            assert not verdict_is_down()
            # the verdict is up now, and the turn still names Nextbit in every reader
            assert (
                resolve_role_target("primary", model_key=GLIMMER, config=catalog)[0] == GLIMMER_NB
            )
            assert get_llm_client("primary", selection_key=GLIMMER).model_key == GLIMMER_NB
            assert resolve_active_deployment("primary", model_key=None) is not None
        finally:
            reset_turn_fallback(token)
        assert resolve_role_target("primary", model_key=GLIMMER, config=catalog)[0] == GLIMMER

    def test_a_pinned_up_state_holds_when_the_verdict_goes_down(self, catalog: ModelConfig) -> None:
        token = pin_turn_fallback()  # no verdict yet: pinned as "not down"
        try:
            assert get_turn_fallback() is False
            publish("down")
            assert resolve_role_target("primary", model_key=GLIMMER, config=catalog)[0] == GLIMMER
        finally:
            reset_turn_fallback(token)

    def test_a_task_started_in_the_turn_inherits_the_pin(self, catalog: ModelConfig) -> None:
        import asyncio

        async def _turn() -> str:
            publish("down")
            pin_turn_fallback()
            publish("up", generation_ok=True)

            async def _sub_agent() -> str:
                return resolve_role_target("sub_agent", config=catalog)[0]

            return await asyncio.create_task(_sub_agent())

        assert asyncio.run(_turn()) == QWEN_NB

    def test_every_reader_names_the_deployment_that_answers(self, catalog: ModelConfig) -> None:
        """Criterion 6 at the readers: limits, the stored attribution and the active facts agree."""
        publish("down")
        set_current_selection({"primary": GLIMMER})
        client = get_llm_client("primary")
        hosted = catalog.models[GLIMMER_NB]
        assert client.model_key == GLIMMER_NB
        assert resolve_active_context_length("primary", fallback=1) == hosted.context_length
        assert (
            resolve_active_context_length("primary", fallback=1)
            != catalog.models[GLIMMER].context_length
        )
        active = resolve_active_deployment("primary")
        assert active is not None
        assert active.deployment_key == GLIMMER_NB
        assert active.is_local is False  # priced and hosted: the cautious limits apply
        assert active.context_length == hosted.context_length
        model_id, _ = resolve_active_attribution()
        assert model_id == hosted.id == client.model_id


# ── The picker ────────────────────────────────────────────────────────────────────────────────


def _availability(mac: bool, nextbit: bool = True) -> dict[str, bool]:
    return {"slm_local": mac, "nextbit": nextbit, "anthropic": True}


class TestThePicker:
    def test_a_mac_that_is_not_served_drops_the_local_models_when_it_is_not_down(
        self, catalog: ModelConfig
    ) -> None:
        offered = role_candidates(
            "primary", catalog, _availability(mac=False), served_model_ids={}, is_listed=None
        )
        assert GLIMMER not in offered
        assert QWEN not in offered

    def test_down_keeps_a_local_model_that_has_a_usable_fallback(
        self, catalog: ModelConfig
    ) -> None:
        publish("down")
        offered = role_candidates(
            "primary", catalog, _availability(mac=False), served_model_ids={}, is_listed=None
        )
        assert GLIMMER in offered
        assert QWEN in offered

    def test_down_and_a_role_without_permission_still_drops_them(
        self, catalog: ModelConfig
    ) -> None:
        """``artifact_builder`` is open, but has no permission: it keeps the old rule."""
        publish("down")
        offered = role_candidates(
            "artifact_builder",
            catalog,
            _availability(mac=False),
            served_model_ids={},
            is_listed=None,
        )
        assert GLIMMER not in offered
        assert QWEN not in offered

    def test_an_unavailable_nextbit_drops_the_local_models_too(self, catalog: ModelConfig) -> None:
        publish("down")
        offered = role_candidates(
            "primary",
            catalog,
            _availability(mac=False, nextbit=False),
            served_model_ids={},
            is_listed=None,
        )
        assert GLIMMER not in offered
        assert QWEN not in offered

    def test_a_nextbit_model_that_its_list_lacks_is_not_a_usable_fallback(
        self, catalog: ModelConfig
    ) -> None:
        publish("down")
        offered = role_candidates(
            "primary",
            catalog,
            _availability(mac=False),
            served_model_ids={},
            is_listed=lambda key: key != QWEN_NB,
        )
        assert GLIMMER in offered
        assert QWEN not in offered

    def test_the_view_says_in_fallback_from_the_server_and_only_while_down(
        self, catalog: ModelConfig
    ) -> None:
        from personal_agent.gateway.session_api import _deployment_view

        def local_view() -> dict[str, Any]:
            return _deployment_view(GLIMMER, catalog.models[GLIMMER], catalog, role="primary")

        assert local_view()["in_fallback"] is False
        assert local_view()["fallback_provider"] is None
        publish("down")
        assert local_view()["in_fallback"] is True
        assert local_view()["fallback_provider"] == "nextbit"
        assert local_view()["placement"] == "local"  # the row is the Mac entry, marked
        paid = _deployment_view(PAID, catalog.models[PAID], catalog, role="primary")
        assert paid["in_fallback"] is False
        # a role without permission never shows the mark
        private = _deployment_view(GLIMMER, catalog.models[GLIMMER], catalog, role="compressor")
        assert private["in_fallback"] is False
        publish("up", generation_ok=True)
        assert local_view()["in_fallback"] is False

    def test_the_view_agrees_with_the_switch(self, catalog: ModelConfig) -> None:
        from personal_agent.gateway.session_api import _deployment_view

        for state in ("down", "up"):
            publish(state, generation_ok=True if state == "up" else None)
            for role in ("primary", "sub_agent", "compressor"):
                for key in (GLIMMER, QWEN):
                    view = _deployment_view(key, catalog.models[key], catalog, role=role)
                    switched = resolve_role_target(role, model_key=key, config=catalog)[0] != key
                    assert view["in_fallback"] is switched
                    assert (active_fallback_target(role, key, catalog) is not None) is switched
            clear_cache()


def test_a_role_binding_defaults_to_no_fallback() -> None:
    assert RoleBinding(deployment="x").fallback is False
