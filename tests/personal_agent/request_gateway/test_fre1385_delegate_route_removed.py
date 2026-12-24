"""FRE-1385: the DELEGATE route, its flag and its composer are gone.

Coding requests keep their classification (FRE-1869: they stay SINGLE with the primary,
no planner and no helper). Nothing routes to an external target any more.
"""

from __future__ import annotations

import importlib

import pytest

from personal_agent.config.settings import AppConfig
from personal_agent.governance.models import Mode
from personal_agent.request_gateway.decomposition import assess_decomposition
from personal_agent.request_gateway.types import (
    Complexity,
    DecompositionStrategy,
    GovernanceContext,
    IntentResult,
    TaskType,
)

_INLINE_BUILD = (
    "Build a small Python command-line tool that converts a CSV file into a Markdown "
    "table, with unit tests. Write it and run the tests yourself here in the chat. "
    "Do not hand it to the development agent."
)


def test_the_delegate_strategy_does_not_exist() -> None:
    """The enum holds only the three strategies that exist."""
    assert {s.name for s in DecompositionStrategy} == {"SINGLE", "HYBRID", "DECOMPOSE"}


def test_the_flag_does_not_exist() -> None:
    """The settings class has no delegation flag."""
    assert "delegation_enabled" not in AppConfig.model_fields


def test_the_composer_module_does_not_exist() -> None:
    """The module that composed a DelegationPackage is deleted."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("personal_agent.request_gateway.delegation")


def test_assess_decomposition_takes_no_delegation_argument() -> None:
    """The matrix takes no delegation argument."""
    intent = IntentResult(
        task_type=TaskType.DELEGATION,
        complexity=Complexity.SIMPLE,
        confidence=0.9,
        signals=[],
    )
    governance = GovernanceContext(mode=Mode.NORMAL, expansion_permitted=True, expansion_budget=3)
    with pytest.raises(TypeError):
        assess_decomposition(intent, governance, delegation_enabled=True)  # type: ignore[call-arg]


@pytest.mark.parametrize("planner_mode_declared", [False, True])
@pytest.mark.parametrize("complexity", list(Complexity))
def test_a_coding_request_stays_single_with_the_primary(
    complexity: Complexity, planner_mode_declared: bool
) -> None:
    """The measured FRE-1869 prompt classifies as coding and stays SINGLE at every complexity."""
    from personal_agent.request_gateway.intent import classify_intent

    assert classify_intent(_INLINE_BUILD).task_type == TaskType.DELEGATION
    result = assess_decomposition(
        IntentResult(
            task_type=TaskType.DELEGATION,
            complexity=complexity,
            confidence=0.9,
            signals=[],
        ),
        GovernanceContext(mode=Mode.NORMAL, expansion_permitted=True, expansion_budget=3),
        planner_mode_declared=planner_mode_declared,
    )
    assert result.strategy == DecompositionStrategy.SINGLE
    assert result.reason == "coding_single"
