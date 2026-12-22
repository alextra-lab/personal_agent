"""FRE-1646 — ``captains_log`` bound ``gpt-6.1-sol`` (AC-1); FRE-1911 moved it to local Qwen4.

FRE-1911 (owner, 2026-12-20): the binding is ``qwen4-35b-a3b`` in ``default`` mode, so the
assertions on the binding follow it. ``gpt-6.1-sol`` stays the rollback target and keeps its
own mode test below. ``test_fre1911_reflection_qwen4_binding.py`` pins the new binding's wire.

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


def test_captains_log_resolves_to_qwen4_and_session_summary_has_its_own_binding() -> None:
    """AC-1: the reflection role moves to Qwen4 (FRE-1911); the summariser keeps its own (FRE-1907)."""
    assert resolve_role_model_key("captains_log") == "qwen4-35b-a3b"
    assert load_model_config().models["gpt-6.1-sol"].id == "gpt-6.1-sol"
    assert resolve_role_model_key("session_summary") == "qwen4-35b-a3b"


def test_the_binding_is_declared_in_model_roles_yaml() -> None:
    """The committed binding names the deployment (no inherit, no override)."""
    bindings = _bindings()

    assert bindings["captains_log"] == {"deployment": "qwen4-35b-a3b", "mode": "default"}
    assert bindings["session_summary"] == {"deployment": "qwen4-35b-a3b", "mode": "worker"}


def test_only_artifact_builder_binds_sol() -> None:
    """Sol binds the role the owner chose (FRE-1691); FRE-1911 took captains_log off it."""
    resolved = {role: resolve_role_model_key(role) for role in _bindings()}

    assert {role for role, key in resolved.items() if key == "gpt-6.1-sol"} == {"artifact_builder"}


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
