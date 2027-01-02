"""FRE-2048, review round: four corrections to the first build.

Offline. The tests drive the real catalog and the real health cache (``set_cached_snapshot``).
No call reaches a model and no network is opened.

1. A page build keeps the limit of the bound primary while the fallback is active.
2. A hosted fallback needs its credential, in dispatch and in the picker alike.
3. The fallback switches only on a confirmed ``down``: two consecutive observations.
4. The Mac health hint does not go onto an error of a deployment that is not local.
"""

from __future__ import annotations

import itertools
import socket
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from personal_agent.config import settings
from personal_agent.config.model_loader import (
    active_fallback_target,
    load_model_config,
    resolve_role_definition,
    resolve_role_route,
    resolve_role_target,
    role_candidates,
)
from personal_agent.config.selection import (
    _current_selection,
    get_turn_fallback,
    pin_turn_fallback,
    reset_turn_fallback,
)
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.models import ModelConfig
from personal_agent.observability.slm_health.cache import (
    clear_cache,
    get_cached_snapshot,
    set_cached_snapshot,
    verdict_is_down,
)
from personal_agent.observability.slm_health.scheduler_runner import slm_health_probe_interval_s
from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot

GLIMMER = "muse-glimmer-1.5"
GLIMMER_NB = "muse-glimmer-1.5-nextbit"
QWEN = "qwen4-35b-a3b"
QWEN_NB = "qwen4-35b-nextbit"
_CREDENTIAL = "pk_test-not-a-real-key"
_TICK = itertools.count(1)


def observe(
    status: str,
    *,
    writer: str = "probe",
    generation_ok: bool | None = None,
    trace_id: str | None = None,
) -> bool:
    """Store one observation in the real cache. Each call is newer than the one before."""
    n = next(_TICK)
    snapshot = SlmHealthSnapshot(
        status=status,  # type: ignore[arg-type]
        reachable=status != "down",
        generation_ok=generation_ok,
        writer=writer,  # type: ignore[arg-type]
        probed_at=datetime.now(UTC),
        trace_id=trace_id or f"obs-{n}",
        observed_monotonic=time.monotonic() - 1000.0 + n * 0.001,
    )
    return set_cached_snapshot(snapshot)


def clear_the_down() -> None:
    """A probe whose generation check worked: the observation that clears a ``down``."""
    observe("up", generation_ok=True)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No verdict, no selection, and the credential of the hosted provider set."""
    clear_cache()
    token = _current_selection.set({})
    monkeypatch.setattr(settings, "nextbit_api_key", _CREDENTIAL)
    try:
        yield
    finally:
        _current_selection.reset(token)
        clear_cache()


@pytest.fixture
def catalog() -> ModelConfig:
    return load_model_config()


def _switched(key: str, catalog: ModelConfig) -> bool:
    """Whether the primary on ``key`` resolves to another deployment now."""
    resolved = resolve_role_route("primary", model_key=key, config=catalog)[0]
    client_key = get_llm_client("primary", selection_key=key).model_key
    assert (resolved != key) is (client_key != key), "the two doors disagree"
    return resolved != key


# ── 1. The limit of a page build ─────────────────────────────────────────────────────────────


class TestThePageBuildKeepsItsLimit:
    def test_the_limit_is_the_bound_primarys_while_the_fallback_is_active(
        self, catalog: ModelConfig
    ) -> None:
        from personal_agent.tools.artifact_tools import _draft_timeout_s

        assert _draft_timeout_s() == 600.0
        observe("down")
        observe("down")
        # The fallback is active: the whole Nextbit entry (180 s) answers the primary.
        active = resolve_role_definition("primary", config=catalog)
        assert active is not None and active.default_timeout == 180
        assert _draft_timeout_s() == 600.0

    def test_the_bound_entry_can_be_read_without_the_fallback(self, catalog: ModelConfig) -> None:
        observe("down")
        observe("down")
        assert resolve_role_target("primary", config=catalog)[0] == GLIMMER_NB
        key, definition = resolve_role_target("primary", config=catalog, allow_fallback=False)
        assert key == GLIMMER
        assert definition is not None and definition.provider != "nextbit"
        assert resolve_role_route("primary", config=catalog, allow_fallback=False)[2] is None


# ── 2. The credential ────────────────────────────────────────────────────────────────────────


class TestAFallbackNeedsItsCredential:
    @pytest.mark.parametrize("local, hosted", [(GLIMMER, GLIMMER_NB), (QWEN, QWEN_NB)])
    def test_without_the_credential_the_local_key_stays(
        self,
        catalog: ModelConfig,
        monkeypatch: pytest.MonkeyPatch,
        local: str,
        hosted: str,
    ) -> None:
        observe("down")
        observe("down")
        assert resolve_role_route("primary", model_key=local, config=catalog)[0] == hosted
        for missing in (None, ""):
            monkeypatch.setattr(settings, "nextbit_api_key", missing)
            assert active_fallback_target("primary", local, catalog) is None
            assert resolve_role_route("primary", model_key=local, config=catalog)[::2] == (
                local,
                None,
            )
            client = get_llm_client("primary", selection_key=local)
            assert client.model_key == local
            assert client.fallback_from is None

    def test_the_picker_does_not_mark_a_fallback_that_cannot_answer(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.gateway.session_api import _deployment_view

        observe("down")
        observe("down")
        marked = _deployment_view(GLIMMER, catalog.models[GLIMMER], catalog, role="primary")
        assert marked["in_fallback"] is True
        monkeypatch.setattr(settings, "nextbit_api_key", None)
        unmarked = _deployment_view(GLIMMER, catalog.models[GLIMMER], catalog, role="primary")
        assert unmarked["in_fallback"] is False
        assert unmarked["fallback_provider"] is None

    def test_the_candidate_list_agrees_with_dispatch(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A picker that reads the provider list as available must still ask the credential."""
        observe("down")
        observe("down")
        monkeypatch.setattr(settings, "nextbit_api_key", None)
        local_provider = catalog.models[GLIMMER].provider
        provider_availability = {key: key != local_provider for key in catalog.providers}
        offered = role_candidates(
            "primary",
            catalog,
            provider_availability,
            served_model_ids={},
            is_listed=None,
        )
        assert GLIMMER not in offered
        assert QWEN not in offered
        assert resolve_role_route("primary", model_key=GLIMMER, config=catalog)[0] == GLIMMER

    def test_the_check_opens_no_connection(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observe("down")
        observe("down")

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("a network call was opened")

        monkeypatch.setattr(socket.socket, "connect", refuse)
        assert active_fallback_target("primary", GLIMMER, catalog) == GLIMMER_NB
        monkeypatch.setattr(settings, "nextbit_api_key", None)
        assert active_fallback_target("primary", GLIMMER, catalog) is None


# ── 3. A confirmed down ──────────────────────────────────────────────────────────────────────


class TestTheSwitchNeedsTwoObservations:
    @pytest.mark.parametrize("writer", ["probe", "call"])
    def test_one_down_does_not_send_text_to_the_hosted_provider(
        self, catalog: ModelConfig, writer: str
    ) -> None:
        observe("down", writer=writer)
        assert verdict_is_down()  # the meaning of the old reader is kept
        assert not _switched(GLIMMER, catalog)
        assert not _switched(QWEN, catalog)

    def test_two_probes_that_fail_switch(self, catalog: ModelConfig) -> None:
        observe("down")
        observe("down")
        assert _switched(GLIMMER, catalog)
        assert _switched(QWEN, catalog)

    def test_a_failed_call_then_a_failed_probe_count_as_two(self, catalog: ModelConfig) -> None:
        observe("down", writer="call", trace_id="turn-a")
        assert not _switched(GLIMMER, catalog)
        observe("down")
        assert _switched(GLIMMER, catalog)
        stored = get_cached_snapshot(ttl=300.0)
        assert stored is not None and stored.writer == "call"  # the provenance stays

    def test_a_failed_probe_then_a_failed_call_count_as_two(self, catalog: ModelConfig) -> None:
        observe("down")
        observe("down", writer="call", trace_id="turn-b")
        assert _switched(GLIMMER, catalog)

    def test_the_retries_of_one_call_count_once(self, catalog: ModelConfig) -> None:
        for _ in range(4):
            observe("down", writer="call", trace_id="turn-retry")
        assert not _switched(GLIMMER, catalog)
        observe("down")
        assert _switched(GLIMMER, catalog)

    def test_an_observation_that_clears_the_down_resets_the_count(
        self, catalog: ModelConfig
    ) -> None:
        observe("down")
        clear_the_down()
        assert not verdict_is_down()
        observe("down")
        assert not _switched(GLIMMER, catalog)
        observe("down")
        assert _switched(GLIMMER, catalog)

    def test_a_call_that_completed_resets_the_count(self, catalog: ModelConfig) -> None:
        observe("down")
        observe("up", writer="call", generation_ok=True)
        observe("down")
        assert not _switched(GLIMMER, catalog)

    def test_a_liveness_up_over_a_call_down_does_not_clear_and_does_not_reset(
        self, catalog: ModelConfig
    ) -> None:
        """Rule 3 of the cache: a ``/health`` that answers does not clear a call-written down."""
        observe("down", writer="call", trace_id="turn-c")
        assert observe("up", generation_ok=None) is False
        assert verdict_is_down()
        observe("down")
        assert _switched(GLIMMER, catalog)

    def test_an_older_observation_is_not_counted(self, catalog: ModelConfig) -> None:
        observe("down")
        older = SlmHealthSnapshot(
            status="down",
            reachable=False,
            probed_at=datetime.now(UTC),
            trace_id="older",
            observed_monotonic=time.monotonic() - 5000.0,
        )
        assert set_cached_snapshot(older) is False
        assert not _switched(GLIMMER, catalog)

    def test_the_same_observation_written_twice_counts_once(self, catalog: ModelConfig) -> None:
        snapshot = SlmHealthSnapshot(
            status="down",
            reachable=False,
            probed_at=datetime.now(UTC),
            trace_id="twice",
            observed_monotonic=time.monotonic() - 500.0,
        )
        set_cached_snapshot(snapshot)
        set_cached_snapshot(snapshot)
        assert not _switched(GLIMMER, catalog)

    def test_the_confirmed_state_is_its_own_function(self) -> None:
        from personal_agent.observability.slm_health.cache import verdict_is_confirmed_down

        assert not verdict_is_confirmed_down()
        observe("down")
        assert verdict_is_down() and not verdict_is_confirmed_down()
        observe("down")
        assert verdict_is_down() and verdict_is_confirmed_down()
        clear_the_down()
        assert not verdict_is_down() and not verdict_is_confirmed_down()

    def test_the_first_down_still_shortens_the_probe_interval(self) -> None:
        """The probe must confirm a down fast: the down interval starts with the first down."""
        assert slm_health_probe_interval_s(normal_s=300.0, down_s=60.0) == 300.0
        observe("down")
        assert slm_health_probe_interval_s(normal_s=300.0, down_s=60.0) == 60.0

    def test_the_turn_pin_reads_the_confirmed_state(self) -> None:
        observe("down")
        token = pin_turn_fallback()
        try:
            assert get_turn_fallback() is False
        finally:
            reset_turn_fallback(token)
        observe("down")
        token = pin_turn_fallback()
        try:
            assert get_turn_fallback() is True
        finally:
            reset_turn_fallback(token)

    def test_the_picker_mark_reads_the_confirmed_state(self, catalog: ModelConfig) -> None:
        from personal_agent.gateway.session_api import _deployment_view

        def marked() -> bool:
            view = _deployment_view(GLIMMER, catalog.models[GLIMMER], catalog, role="primary")
            return bool(view["in_fallback"])

        observe("down")
        assert marked() is False
        observe("down")
        assert marked() is True
        clear_the_down()
        assert marked() is False

    def test_a_single_down_does_not_turn_the_list_into_a_hosted_list(
        self, catalog: ModelConfig
    ) -> None:
        local_provider = catalog.models[GLIMMER].provider
        provider_availability = {key: key != local_provider for key in catalog.providers}

        def offered() -> list[str]:
            return list(
                role_candidates(
                    "primary", catalog, provider_availability, served_model_ids={}, is_listed=None
                )
            )

        observe("down")
        assert GLIMMER not in offered()  # the Mac is down and no fallback is confirmed
        observe("down")
        assert GLIMMER in offered()  # now it is offered as a fallback


# ── 4. The health hint ───────────────────────────────────────────────────────────────────────


class TestTheMacHintStaysOffAnErrorOfAnotherDeployment:
    @staticmethod
    def _hint(answering_key: Any) -> str:
        from personal_agent.error_classification import classify_error
        from personal_agent.llm_client.types import LLMTimeout
        from personal_agent.orchestrator.executor import _with_slm_health_hint

        error = LLMTimeout("timed out")
        ctx = MagicMock(trace_id="t-fre2048", session_id="s-fre2048")
        ctx.answering_model_key = answering_key
        return _with_slm_health_hint(error, classify_error(error), ctx).reason

    def test_an_error_of_the_fallback_deployment_gets_no_mac_text(self) -> None:
        observe("down", writer="call", trace_id="turn-d")
        assert "SLM unreachable" not in self._hint(GLIMMER_NB)
        assert "SLM unreachable" not in self._hint(QWEN_NB)

    def test_an_error_of_a_paid_deployment_gets_no_mac_text(self) -> None:
        observe("down", writer="call", trace_id="turn-e")
        assert "SLM unreachable" not in self._hint("claude_sonnet")

    def test_an_error_of_the_local_deployment_still_gets_the_hint(self) -> None:
        observe("down", writer="call", trace_id="turn-f")
        assert "[SLM unreachable]" in self._hint(GLIMMER)
        assert "[SLM unreachable]" in self._hint(QWEN)

    @pytest.mark.parametrize("unknown", [None, "no-such-key", 7])
    def test_an_unknown_deployment_keeps_the_old_behaviour(self, unknown: Any) -> None:
        observe("down", writer="call", trace_id="turn-g")
        assert "[SLM unreachable]" in self._hint(unknown)


# ── The probe rate ───────────────────────────────────────────────────────────────────────────


class TestTheProbeRunsEveryMinute:
    """Owner, 2027-01-02: one minute is the standard, so a confirmed ``down`` takes about two."""

    def test_the_default_interval_is_sixty_seconds(self) -> None:
        from personal_agent.config.settings import AppConfig

        assert AppConfig.model_fields["slm_health_probe_interval_seconds"].default == 60.0

    def test_the_down_interval_cannot_exceed_the_normal_one(self) -> None:
        assert slm_health_probe_interval_s(normal_s=60.0, down_s=60.0) == 60.0
