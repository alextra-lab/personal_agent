# ruff: noqa: D101, D102, D103
"""FRE-1925: the two src seams that the Mac eval stack needs.

1. ``AGENT_LLM_SESSION_ID_PREFIX``: every request that carries ``X-Session-Id`` to the model server
   starts the value with the prefix, so the model server's owner can exclude evaluation traffic.
   Empty by default: production sends the same headers as before.
2. ``AGENT_LOCAL_INFERENCE_CONCURRENCY_CAP``: clamps the in-flight ceiling of every local-placement
   provider and deployment. ``None`` by default: the catalog values stay.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from personal_agent.config.model_loader import load_model_config
from personal_agent.config.settings import AppConfig, get_settings
from personal_agent.llm_client import concurrency as concurrency_module
from personal_agent.llm_client.concurrency import (
    get_inference_concurrency_controller,
    set_inference_concurrency_controller,
)
from personal_agent.llm_client.session_header import session_header_value


@pytest.fixture(autouse=True)
def _reset_controller() -> Iterator[None]:
    set_inference_concurrency_controller(None)
    yield
    set_inference_concurrency_controller(None)


class TestSessionHeaderValue:
    """The helper both senders call (the chat client and the reranker)."""

    def test_empty_prefix_leaves_a_session_id_unchanged(self) -> None:
        assert session_header_value("abc-123", prefix="") == "abc-123"

    def test_empty_prefix_keeps_the_header_absent_without_a_session(self) -> None:
        assert session_header_value(None, prefix="") is None

    def test_prefix_is_put_in_front_of_a_session_id(self) -> None:
        assert session_header_value("abc-123", prefix="seshat-eval-") == "seshat-eval-abc-123"

    def test_prefix_is_not_applied_twice(self) -> None:
        # An eval script may already send a seshat-eval- session id.
        value = session_header_value("seshat-eval-abc", prefix="seshat-eval-")
        assert value == "seshat-eval-abc"

    @pytest.mark.parametrize("missing", [None, ""])
    def test_a_request_without_a_session_still_carries_the_prefix(
        self, missing: str | None
    ) -> None:
        # Background calls (reflection, warm-up) have no session. "Every request" must hold.
        value = session_header_value(missing, prefix="seshat-eval-")
        assert value is not None
        assert value.startswith("seshat-eval-")


class TestSettingDefaults:
    def test_prefix_is_empty_by_default(self) -> None:
        assert AppConfig.model_fields["llm_session_id_prefix"].default == ""

    def test_cap_is_unset_by_default(self) -> None:
        assert AppConfig.model_fields["local_inference_concurrency_cap"].default is None


class TestRerankerSendsThePrefix:
    """The reranker is the second sender; the chat client is tested on the wire elsewhere."""

    def test_reranker_uses_the_helper(self) -> None:
        source = (
            Path(__file__).parents[3] / "src" / "personal_agent" / "memory" / "reranker.py"
        ).read_text()
        assert "session_header_value(" in source
        assert 'headers["X-Session-Id"] = session_id' not in source


def _local_provider_names() -> list[str]:
    config = load_model_config()
    return [name for name, p in config.providers.items() if p.placement.value == "local"]


class TestLocalConcurrencyCap:
    def test_without_a_cap_the_catalog_ceiling_stands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(get_settings(), "local_inference_concurrency_cap", None)
        controller = get_inference_concurrency_controller()
        status = controller.get_status()
        for name in _local_provider_names():
            declared = load_model_config().providers[name].max_concurrency
            assert status["providers"][name]["limit"] == declared

    def test_a_cap_of_one_clamps_every_local_provider_and_deployment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(get_settings(), "local_inference_concurrency_cap", 1)
        controller = get_inference_concurrency_controller()
        status = controller.get_status()
        config = load_model_config()
        local = _local_provider_names()
        assert local, "the catalog must declare a local provider"
        for name in local:
            assert status["providers"][name]["limit"] == 1
        for key in config.models:
            if config.placement_of(key).value == "local":
                assert status["models"][key]["limit"] == 1
                assert controller.effective_ceiling(key, default=99) == 1

    def test_a_cap_never_touches_a_cloud_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(get_settings(), "local_inference_concurrency_cap", 1)
        status = get_inference_concurrency_controller().get_status()
        config = load_model_config()
        for name, provider in config.providers.items():
            if provider.placement.value == "cloud":
                assert status["providers"][name]["limit"] == provider.max_concurrency

    def test_a_cap_above_the_catalog_value_does_not_raise_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(get_settings(), "local_inference_concurrency_cap", 50)
        status = get_inference_concurrency_controller().get_status()
        for name in _local_provider_names():
            declared = load_model_config().providers[name].max_concurrency
            assert status["providers"][name]["limit"] == min(declared, 50)

    def test_module_exposes_the_builder(self) -> None:
        assert hasattr(concurrency_module, "_build_controller_from_catalog")
