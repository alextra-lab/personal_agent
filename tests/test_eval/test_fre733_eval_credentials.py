# ruff: noqa: D103
"""FRE-733: the eval harness reads the eval stack's own passwords, never production's."""

from __future__ import annotations

import pytest
from scripts.eval.eval_credentials import eval_neo4j_password, eval_postgres_password

PROD = {"NEO4J_PASSWORD": "prod-neo4j-value", "POSTGRES_PASSWORD": "prod-postgres-value"}


def test_the_eval_passwords_come_from_the_eval_variables() -> None:
    env = {**PROD, "EVAL_NEO4J_PASSWORD": "eval-n", "EVAL_POSTGRES_PASSWORD": "eval-p"}
    assert eval_neo4j_password(env) == "eval-n"
    assert eval_postgres_password(env) == "eval-p"


def test_the_production_variables_are_never_read() -> None:
    assert eval_neo4j_password(PROD) not in PROD.values()
    assert eval_postgres_password(PROD) not in PROD.values()


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_variable_gives_the_compose_default(value: str | None) -> None:
    env = {} if value is None else {"EVAL_NEO4J_PASSWORD": value, "EVAL_POSTGRES_PASSWORD": value}
    expected = "neo4j_dev_password"  # fre-375-allow: the eval compose default, a test-only value
    assert eval_neo4j_password(env) == expected
    assert eval_postgres_password(env) == "agent_dev_password"
