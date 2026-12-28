"""FRE-2028: Glimmer is the bound primary, Qwen4 is the bound ``sub_agent``.

These tests read the real ``config/model_roles.yaml`` and ``config/models.yaml``. They pin the
first trial of the models baseline: Glimmer thinks and writes, Qwen4 searches and reads. The
property "a ``sub_agent`` that binds ``inherit`` follows the primary" is covered in
``test_selection_resolver.py`` and ``test_deployment_timeout_cap.py`` with their own fixtures.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from personal_agent.config.model_loader import (
    is_selectable_binding,
    load_model_config,
    resolve_active_deployment,
    resolve_role_target,
)
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.llm_client.models import ModelConfig

PRIMARY = "muse-glimmer-1.5"
HELPER = "qwen4-35b-a3b"
PAID = "claude_sonnet"


@pytest.fixture
def catalog() -> ModelConfig:
    return load_model_config()


@pytest.fixture
def paid_primary_selected() -> Iterator[None]:
    token = set_current_selection({"primary": PAID})
    try:
        yield
    finally:
        reset_current_selection(token)


class TestTheBindingsAsShipped:
    """AC-1: with no choice of the owner, the primary is Glimmer and the helpers are Qwen4."""

    def test_a_new_conversation_runs_on_glimmer_in_its_default_mode_at_medium_effort(
        self, catalog: ModelConfig
    ) -> None:
        key, definition = resolve_role_target("primary", config=catalog)
        assert key == PRIMARY
        assert definition is not None
        assert definition.default_mode == "default"
        assert definition.resolve_mode().reasoning_effort == "medium"

    def test_the_standard_level_leaves_glimmer_in_its_default_mode(
        self, catalog: ModelConfig
    ) -> None:
        """A real turn takes its mode from the effort level. Standard names none, so the default stays.

        ``fast`` and ``deep`` name a mode, and Glimmer declares both (low and high effort).
        """
        from personal_agent.config.seshat_effort import effort_spec, mode_for_spec

        assert mode_for_spec(effort_spec("standard"), PRIMARY) is None
        assert catalog.models[PRIMARY].default_mode == "default"
        for level in ("fast", "deep"):
            mode = mode_for_spec(effort_spec(level), PRIMARY)  # type: ignore[arg-type]
            assert mode is None or mode in catalog.models[PRIMARY].modes

    def test_the_helpers_run_on_qwen4_in_the_worker_mode_without_thinking(
        self, catalog: ModelConfig
    ) -> None:
        key, definition = resolve_role_target("sub_agent", config=catalog)
        assert key == HELPER
        assert definition is not None
        assert definition.default_mode == "worker"
        assert definition.resolve_mode().enable_thinking is False

    def test_the_sub_agent_keeps_its_budget_rank_and_selectability(
        self, catalog: ModelConfig
    ) -> None:
        binding = catalog.roles["sub_agent"]
        assert binding.deployment == HELPER
        assert binding.mode == "worker"
        assert binding.max_tokens == 8192
        assert binding.default_timeout == 600
        assert binding.open is True
        assert binding.priority.name == "ELEVATED"

    def test_both_are_local_and_unpriced(self) -> None:
        primary = resolve_active_deployment("primary")
        helper = resolve_active_deployment("sub_agent")
        assert primary is not None and primary.deployment_key == PRIMARY and primary.is_local
        assert helper is not None and helper.deployment_key == HELPER and helper.is_local


class TestTheOwnerStillPicksThePrimary:
    """AC-3: Qwen4 and a paid model stay selectable, and the helpers stay on Qwen4."""

    @pytest.mark.parametrize("key", [HELPER, PAID, PRIMARY])
    def test_the_primary_is_open_to_a_selection_of(self, catalog: ModelConfig, key: str) -> None:
        assert is_selectable_binding("primary", key, catalog)

    @pytest.mark.parametrize("key", [HELPER, PAID])
    def test_a_selected_primary_is_the_primary_of_the_turn(self, key: str) -> None:
        token = set_current_selection({"primary": key})
        try:
            active = resolve_active_deployment("primary")
        finally:
            reset_current_selection(token)
        assert active is not None and active.deployment_key == key

    def test_a_paid_primary_does_not_move_the_helpers(
        self, catalog: ModelConfig, paid_primary_selected: None
    ) -> None:
        """The consequence the owner accepted: the helpers are Qwen4 on the Mac, whatever he picks."""
        primary = resolve_active_deployment("primary")
        helper = resolve_active_deployment("sub_agent")
        assert primary is not None and primary.deployment_key == PAID
        assert primary.is_local is False
        assert helper is not None and helper.deployment_key == HELPER
        assert helper.is_local is True
        _, definition = resolve_role_target("sub_agent", config=catalog)
        assert definition is not None and definition.default_mode == "worker"


class TestTheHealthProbeFollowsThePrimary:
    """AC-4 (probe half): the generation check targets Glimmer and sends no template kwargs."""

    def test_the_generation_check_targets_glimmer(self, catalog: ModelConfig) -> None:
        from personal_agent.observability.slm_health.probe import (
            _resolve_primary_local_deployment,
        )

        target, reason = _resolve_primary_local_deployment()
        assert reason is None
        assert target == ("slm_local", catalog.models[PRIMARY].id)

    def test_the_generation_check_body_has_no_template_kwargs_for_glimmer(self) -> None:
        from personal_agent.observability.slm_health.probe import _primary_chat_template_kwargs

        assert _primary_chat_template_kwargs() is None
