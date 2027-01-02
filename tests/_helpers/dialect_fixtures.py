"""Fixture deployments of two dialects whose catalog entries were removed (FRE-2049).

The catalog held one entry each of the ``ovh_qwen`` dialect (``qwen3.8-27b-ovh``) and of the
``anthropic_budget`` dialect (``claude_haiku``, Haiku 4.5). FRE-2049 removed both entries. The
dialect code stays in ``src/``, and its tests need a deployment, so these builders give one with the
values that the removed entries declared. They are not catalog entries: no role, picker or price
check sees them.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from personal_agent.config import model_loader
from personal_agent.config.model_loader import CATALOG_PATH, ROLE_BINDINGS_PATH
from personal_agent.llm_client.litellm_client import LiteLLMClient
from personal_agent.llm_client.models import (
    Dialect,
    ModelDefinition,
    ModeSpec,
    Placement,
    ProviderDefinition,
)

OVH_QWEN_KEY = "fixture-ovh-qwen"
ANTHROPIC_BUDGET_KEY = "fixture-anthropic-budget"


def ovh_qwen_definition(modes: dict[str, ModeSpec] | None = None) -> ModelDefinition:
    """A deployment of the ``ovh_qwen`` dialect, with the values of the removed ``qwen3.8-27b-ovh``.

    Args:
        modes: The modes to declare. Default: ``default`` (effort ``medium``, temperature 1.0),
            ``worker`` and ``fast`` (effort ``none``), as the removed entry had.

    Returns:
        The definition, provider ``ovhcloud``, priced EUR 0.40 / 2.70 per MTok as the removed entry was.
    """
    return ModelDefinition(
        id="Qwen3.8-27B",
        provider="ovhcloud",
        dialect=Dialect.OVH_QWEN,
        max_tokens=32768,
        context_length=262144,
        max_concurrency=25,
        default_timeout=300,
        input_cost_per_token_eur=0.0000004,
        output_cost_per_token_eur=0.0000027,
        default_mode="default",
        modes=modes
        or {
            "default": ModeSpec(temperature=1.0, reasoning_effort="medium"),
            "worker": ModeSpec(reasoning_effort="none"),
            "fast": ModeSpec(reasoning_effort="none"),
        },
    )


def anthropic_budget_definition() -> ModelDefinition:
    """A deployment of the ``anthropic_budget`` dialect, with the values of the removed ``claude_haiku``.

    Returns:
        The definition, provider ``anthropic``, empty ``default`` and ``worker`` modes.
    """
    return ModelDefinition(
        id="claude-haiku-4-5-20251001",
        provider="anthropic",
        dialect=Dialect.ANTHROPIC_BUDGET,
        max_tokens=64000,
        context_length=200000,
        min_concurrency=1,
        max_concurrency=20,
        default_timeout=30,
        default_mode="default",
        modes={"default": ModeSpec(), "worker": ModeSpec()},
    )


@contextmanager
def catalog_with_fixture_entries() -> Iterator[Path]:
    """Point the catalog at a copy of ``config/models.yaml`` that also holds the two fixture entries.

    Adds the ``ovhcloud`` provider (the values that the file held before FRE-2049) and the two
    fixture deployments under ``OVH_QWEN_KEY`` and ``ANTHROPIC_BUDGET_KEY``. Everything that loads
    the catalog inside the block sees them: the factory, the picker, the resolver. The real file is
    never written. The client refuses to dispatch for a provider that the catalog does not declare,
    so a test that dispatches the ``ovh_qwen`` fixture needs the provider entry too.

    Yields:
        The path of the temporary catalog.
    """
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    provider = ProviderDefinition(
        base_url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
        auth_env="managed_embedding_token",
        placement=Placement.CLOUD,
        max_concurrency=50,
        summary="OVH AI Endpoints, managed chat inference (fixture)",
        dialect=Dialect.OVH_QWEN,
    )
    # The loader merges the role bindings into the real catalog path only, so merge them here.
    raw["roles"] = yaml.safe_load(ROLE_BINDINGS_PATH.read_text(encoding="utf-8"))["bindings"]
    raw["providers"]["ovhcloud"] = provider.model_dump(mode="json", exclude_none=True)
    raw["models"][OVH_QWEN_KEY] = ovh_qwen_definition().model_dump(mode="json", exclude_none=True)
    raw["models"][ANTHROPIC_BUDGET_KEY] = anthropic_budget_definition().model_dump(
        mode="json", exclude_none=True
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "models.yaml"
        path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        with patch.object(model_loader, "CATALOG_PATH", path):
            yield path


def client_for(definition: ModelDefinition, model_key: str) -> LiteLLMClient:
    """A cloud client for a fixture definition, on the ``captains_log`` budget lane.

    Args:
        definition: A definition from this module.
        model_key: The key to give the client (the fixture keys of this module).

    Returns:
        A client that dispatches like one that the factory builds for a catalog key.
    """
    return LiteLLMClient(
        model_id=definition.id,
        provider=definition.provider or "",
        max_tokens=definition.max_tokens or 1024,
        budget_role="captains_log",
        placement=Placement.CLOUD,
        model_def=definition,
        model_key=model_key,
    )
