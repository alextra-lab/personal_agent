"""Selection-path dispatch + guardrail (ADR-0121 §4/§6, FRE-917 — AC-4).

Exercises get_llm_client's real selection resolution against the live catalog
(no mocking of the resolution seam) — the direct proof that:
  * an open role honours a valid, kind-compatible selection (primary → cloud);
  * a non-catalog or wrong-kind selection for an open role falls back to the
    role default (AC-4c), never an empty/arbitrary model;
  * a pinned writer role IGNORES a selection by ANY route, including an explicit
    selection_key — the "by any route" half of AC-4 and the closed second door.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from personal_agent.config import load_model_config
from personal_agent.config.model_loader import resolve_role_model_key
from personal_agent.config.selection import _current_selection, set_current_selection
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.litellm_client import LiteLLMClient


@pytest.fixture(autouse=True)
def _reset_context() -> Iterator[None]:
    """No active selection leaks between tests in this module."""
    s_token = _current_selection.set({})
    try:
        yield
    finally:
        _current_selection.reset(s_token)


def _other_than(default_key: str) -> str:
    """A cloud chat deployment that is not ``default_key``, to inject as a selection."""
    return "claude_sonnet" if default_key != "claude_sonnet" else "claude_haiku_5_5"


class TestPrimarySelectionDispatch:
    """primary is open: a valid selection is honoured; a bad one falls back."""

    def test_valid_cloud_selection_honoured(self) -> None:
        """selection_key=claude_sonnet (open + kind=llm) → LiteLLMClient(claude_sonnet)."""
        client = get_llm_client("primary", selection_key="claude_sonnet")

        assert isinstance(client, LiteLLMClient)
        assert client.budget_role == "main_inference"
        assert client.model_id == load_model_config().models["claude_sonnet"].id

    def test_selection_via_contextvar_honoured(self) -> None:
        """The per-turn selection context is consulted when no explicit key is passed."""
        set_current_selection({"primary": "claude_sonnet"})

        client = get_llm_client("primary")

        assert isinstance(client, LiteLLMClient)
        assert client.model_id == load_model_config().models["claude_sonnet"].id

    def test_noncatalog_selection_falls_back_to_default(self) -> None:
        """AC-4c — a non-catalog key for primary → the bound default, not empty/arbitrary."""
        client = get_llm_client("primary", selection_key="no_such_model_xyz")

        # Since ADR-0141 D1 the class is the same for both placements, so what identifies the
        # fallback is the deployment that the client was built for.
        assert isinstance(client, LiteLLMClient)
        assert client.model_id == load_model_config().models[resolve_role_model_key("primary")].id

    @pytest.mark.parametrize("role", ["primary", "sub_agent"])
    def test_the_removed_flash_next_selection_falls_back_to_the_bound_model(
        self, role: str
    ) -> None:
        """FRE-1970 AC-2: a stored selection of the removed entry still answers, on the bound model.

        The key is a literal: the entry is gone from the catalog, and a session row may still
        name it. The turn must build a client for the role's own binding, not raise.
        """
        removed = "qwen3.8-flash-next"
        assert removed not in load_model_config().models

        client = get_llm_client(role, selection_key=removed)

        assert isinstance(client, LiteLLMClient)
        assert client.model_key == resolve_role_model_key(role)
        assert client.model_key != removed

    def test_wrong_kind_selection_falls_back_to_default(self) -> None:
        """A wrong-kind catalog key (embedding) for primary → the bound default."""
        client = get_llm_client("primary", selection_key="embedding")

        assert isinstance(client, LiteLLMClient)
        assert client.model_id == load_model_config().models[resolve_role_model_key("primary")].id


class TestPinnedRoleGuardrail:
    """AC-4 'by any route': a pinned role never honours a selection."""

    def test_pinned_role_ignores_explicit_selection_key(self) -> None:
        """entity_extraction (pinned) resolves to its default even with a selection_key."""
        default_key = resolve_role_model_key("entity_extraction")
        injected = _other_than(default_key)
        client = get_llm_client("entity_extraction", selection_key=injected)

        assert isinstance(client, LiteLLMClient)
        assert client.budget_role == "entity_extraction"
        # Its configured default, NOT the injected key.
        assert client.model_id == load_model_config().models[default_key].id
        assert client.model_id != load_model_config().models[injected].id

    def test_pinned_role_ignores_selection_context(self) -> None:
        """A selection context entry for a pinned role is structurally ignored."""
        default_key = resolve_role_model_key("entity_extraction")
        set_current_selection({"entity_extraction": _other_than(default_key)})

        client = get_llm_client("entity_extraction")

        assert isinstance(client, LiteLLMClient)
        assert client.model_id == load_model_config().models[default_key].id
