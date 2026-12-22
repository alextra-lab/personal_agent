"""FRE-1646 — ``captains_log`` bound ``gpt-6.1-sol`` (AC-1); FRE-1911 moved it to local Qwen4.

FRE-1920: which deployment each role resolves to, and in which mode, is stated in one place,
``catalog_snapshot_golden.json``. The tests here keep two rules: only ``artifact_builder`` binds
Sol, and the rollback deployment declares effort and no sampler.
``test_fre1911_reflection_qwen4_binding.py`` checks the reflection's wire.

The owner chose the binding on the FRE-1640 study (F4): ``gpt-6.1-sol`` was not worse than
the ``claude_sonnet`` control on 20 of 20 blind pairs (bar 16). ``session_summary`` shares the
``captains_log`` budget lane but keeps its own binding. Offline: reads the committed config only.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from personal_agent.config import load_model_config
from personal_agent.config.model_loader import resolve_role_model_key


def _bindings() -> dict[str, dict[str, object]]:
    return yaml.safe_load(Path("config/model_roles.yaml").read_text())["bindings"]


def test_only_artifact_builder_binds_sol() -> None:
    """The rule: no role but ``artifact_builder`` binds Sol (FRE-1691, FRE-1911).

    Moving ``artifact_builder`` off Sol keeps the rule true. Binding another role to Sol breaks it.
    """
    resolved = {role: resolve_role_model_key(role) for role in _bindings()}

    assert {role for role, key in resolved.items() if key == "gpt-6.1-sol"} <= {"artifact_builder"}


def test_the_rollback_deployment_declares_effort_and_no_sampler() -> None:
    """The rollback deployment (FRE-1911) declares effort, no sampler (scope 4).

    Sol cannot turn reasoning off and rejects a sampler, so a ``temperature`` here would
    be a provider error on every reflection. The reflection call (FRE-1938) sends what the
    deployment's mode declares and nothing of its own: ``test_fre1938_reflection_one_call.py``
    checks that the call passes no sampler.
    """
    mode = load_model_config().models["gpt-6.1-sol"].resolve_mode()

    assert mode.temperature is None
    assert mode.top_p is None
    assert mode.reasoning_effort == "medium"
