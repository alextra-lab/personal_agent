"""AC-8 regression guard (ADR-0119, superseded by ADR-0121; FRE-879, FRE-920).

A local-profile artifact build must stay on the local model, never silently cross to
a cloud model — that was AC-8's original shape, when Path/ExecutionProfile decided
artifact_builder's model. ADR-0121 T5 (FRE-920) removed Path: artifact_builder is
now a single Layer-3 binding (``config/model_roles.yaml``) with no profile
involvement at all — pinned to ``claude_sonnet`` (owner-directed 2026-07-20 at the
master gate on FRE-920's PR; neither the removed ``local`` nor ``cloud`` profile's
prior value carries forward as-is) until FRE-1691 (owner, 2026-10-24) moved it to
``gpt-6.1-sol``. The regression this guards against is
unchanged in spirit: artifact_builder must never silently resolve to the wrong model.
"""

from __future__ import annotations

from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.litellm_client import LiteLLMClient


class TestArtifactBuilderResolution:
    """artifact_builder resolves to its pinned binding, with no profile involved."""

    def test_resolves_to_the_bound_deployments_client(self) -> None:
        """artifact_builder dispatches to a LiteLLMClient for the bound deployment."""
        client = get_llm_client(role_name="artifact_builder")

        assert isinstance(client, LiteLLMClient)
        assert client.budget_role == "artifact_builder"

        from personal_agent.config import load_model_config, resolve_role_model_key

        expected_model_id = (
            load_model_config().models[resolve_role_model_key("artifact_builder")].id
        )
        assert client.model_id == expected_model_id
