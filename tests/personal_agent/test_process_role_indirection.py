"""Guard-rail tests for self-analysis stream model indirection (spec 4.1.1).

These tests verify the MECHANISM — configurable process-role keys and
provider-based dispatch — not specific provider values. They must pass
regardless of whether streams point at cloud or local models.
"""

import inspect

from personal_agent.config import load_model_config, resolve_role_model_key


def test_process_role_keys_resolve_to_valid_models() -> None:
    """Process-role keys must resolve to entries in the models registry.

    Defense-in-depth: resolve_role_model_key already validates this at
    resolution time (ADR-0099 D1 stage 2, FRE-650), but we assert it
    explicitly so a refactoring that removes the check is caught immediately.
    """
    config = load_model_config()

    for role_name in ("entity_extraction", "captains_log", "insights"):
        role_value = resolve_role_model_key(role_name)
        assert role_value in config.models, (
            f"{role_name}={role_value!r} does not match any entry in models"
        )


def test_self_analysis_consumers_use_process_role_indirection() -> None:
    """Consumers must read model assignment from config, not hardcode a ModelRole."""
    from personal_agent.captains_log import reflection
    from personal_agent.second_brain import entity_extraction

    ee_source = inspect.getsource(entity_extraction)
    refl_source = inspect.getsource(reflection)

    # Must reference the configurable process-role key (not a hardcoded ModelRole)
    assert "entity_extraction_role" in ee_source
    assert "captains_log_role" in refl_source

    # entity_extraction.py must branch on .provider directly (its own dispatch)
    assert ".provider" in ee_source

    # reflection.py resolves the key through the process role and hands it to the factory
    # (FRE-1938): the provider branch lives in the client, not in reflection.py.
    assert "resolve_role_model_key" in refl_source
    assert "get_llm_client_for_key" in refl_source

    # NOTE: insights/engine.py does not yet use LLM-based analysis.
    # When insights_role dispatch is added to engine.py, add assertions here.
    # See spec Section 4.1.1 invariant.
