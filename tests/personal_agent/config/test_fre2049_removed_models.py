"""FRE-2049: three models left the catalog (criteria 1 and 2).

``qwen3.8-27b-ovh``, ``claude_sonnet_5_5`` and ``claude_haiku`` (Haiku 4.5) are no longer in
``config/models.yaml``. Old session rows and saved choices can still name them. The keys are
literals here: the entries are gone, so the catalog cannot supply them.

The catalog golden (``catalog_snapshot_golden.json``) holds bound roles only, so the absence of an
entry that no role binds is pinned here, not there.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from personal_agent.config import load_model_config, resolve_role_model_key
from personal_agent.config.model_loader import (
    is_selectable_binding,
    resolve_selected_deployment,
    role_candidates,
)
from personal_agent.orchestrator.constraint_options import (
    artifact_builder_default_key,
    resolve_artifact_builder_key,
)

REMOVED_KEYS = ("qwen3.8-27b-ovh", "claude_sonnet_5_5", "claude_haiku")

#: Every provider of the catalog is up, so a missing candidate can only be a missing entry.
_ALL_UP: Callable[[str], bool] = lambda _provider: True  # noqa: E731


def test_the_three_entries_are_not_in_the_catalog() -> None:
    """Criterion 1: no entry, and no provider entry that only they used."""
    config = load_model_config()
    for key in REMOVED_KEYS:
        assert key not in config.models, key
    # The OVH embedding keeps its own provider entry (`ovh`); `ovhcloud` served only the Qwen entry.
    assert "ovhcloud" not in config.providers
    assert config.models["embedding"].provider == "ovh"
    assert "ovh" in config.providers


def test_the_picker_offers_none_of_the_three() -> None:
    """Criterion 1: the model menu (``role_candidates`` of the open primary) lists none of them."""
    config = load_model_config()
    served = {provider: frozenset[str]() for provider in config.providers}
    offered = role_candidates(
        "primary",
        config,
        {provider: True for provider in config.providers},
        served_model_ids=served,
    )
    assert offered, "the picker must offer models, or this test proves nothing"
    assert not set(REMOVED_KEYS) & set(offered)
    assert "claude_haiku_5_5" in offered  # the replacement of Haiku 4.5 is offered


@pytest.mark.parametrize("key", REMOVED_KEYS)
def test_a_saved_choice_of_a_removed_model_resolves_to_the_default(key: str) -> None:
    """Criterion 2: the stored key is not selectable, and the resolver answers the binding default."""
    config = load_model_config()
    assert not is_selectable_binding("primary", key, config)
    assert resolve_selected_deployment("primary", key, config) == resolve_role_model_key("primary")


@pytest.mark.parametrize("key", REMOVED_KEYS)
def test_a_saved_artifact_builder_choice_of_a_removed_model_falls_to_the_default(key: str) -> None:
    """Criterion 2: a standing artifact-builder preference that names a removed key does not raise."""
    config = load_model_config()
    chosen = resolve_artifact_builder_key(
        key,
        config,
        is_provider_available=_ALL_UP,
    )
    assert chosen == artifact_builder_default_key(config)
