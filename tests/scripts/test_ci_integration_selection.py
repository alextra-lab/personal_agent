# ruff: noqa: D103
"""The CI integration step selects the budget tests of the gateway (FRE-1826 review, note 1).

The step runs ``pytest -m integration -k "<expression>"``. A test file whose path matches no word of
the expression runs nowhere in CI. These tests read the expression from ``ci.yml`` and evaluate it
the way ``-k`` does.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from _pytest.mark.expression import Expression

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _expression() -> str:
    text = CI.read_text()
    found = re.findall(r'-m integration \\\s*\n\s*-k "([^"]+)"', text)
    assert len(found) == 1, "the integration step must have one -k expression"
    return found[0]


def _selected(node_id: str) -> bool:
    names = {part.lower() for part in re.split(r"[/:]+", node_id) if part}
    names |= {n.removesuffix(".py") for n in names}

    def matcher(name: str, **kwargs: object) -> bool:
        return any(name.lower() in n for n in names)

    return Expression.compile(_expression()).evaluate(matcher)


@pytest.mark.parametrize(
    "node_id",
    [
        "tests/personal_agent/dev_agent/test_budget_steps.py::TestExtend::test_x",
        "tests/personal_agent/dev_agent/test_supervisor_budget.py::TestStop::test_x",
        "tests/personal_agent/dev_agent/test_budget_ws.py::test_x",
    ],
)
def test_the_gateway_budget_tests_run_in_ci(node_id: str) -> None:
    assert _selected(node_id)


@pytest.mark.parametrize(
    "node_id",
    [
        "tests/personal_agent/dev_agent/test_repo_live.py::TestWholePath::test_x",
        "tests/personal_agent/second_brain/test_attempts.py::test_budget_denied_records_denial_reason",
    ],
)
def test_a_live_docker_test_and_an_unrelated_budget_test_are_not_pulled_in(node_id: str) -> None:
    assert not _selected(node_id)
