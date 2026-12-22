"""FRE-1691 — the client for ``artifact_builder`` is the bound deployment's (AC-1).

The owner decided the swap to ``gpt-6.1-sol`` after the FRE-1668 pilot: Sol built all three rich
pages, and Sonnet 5 and Sonnet 5.5 each built one of three before the 32,768-token output ceiling.
FRE-1920: the binding itself (deployment, ``open: true``) is stated in
``catalog_snapshot_golden.json``, not here. Offline: reads the committed config only.
"""

from __future__ import annotations

from personal_agent.config import load_model_config
from personal_agent.config.model_loader import resolve_role_model_key
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.litellm_client import LiteLLMClient


def test_the_client_built_for_the_role_uses_its_bound_deployment() -> None:
    """AC-1: the client that the factory builds for ``artifact_builder`` is the bound deployment's."""
    key = resolve_role_model_key("artifact_builder")

    client = get_llm_client(role_name="artifact_builder")

    assert isinstance(client, LiteLLMClient)
    assert client.budget_role == "artifact_builder"
    assert client.model_id == load_model_config().models[key].id
