# ruff: noqa: D103
"""FRE-1490 AC-7 — one permission rule, and it names the wrapper, not ``psql`` or ``cypher-shell``."""

from __future__ import annotations

import json

from tests.scripts.fre1490_diag_support import REPO, WRAPPER_PATH

SETTINGS = REPO / ".claude" / "settings.json"
RULE = "Bash(/opt/seshat/scripts/diag/seshat-diag:*)"


def _rules() -> dict[str, list[str]]:
    permissions: dict[str, list[str]] = json.loads(SETTINGS.read_text())["permissions"]
    return permissions


def test_exactly_one_rule_names_the_wrapper_and_it_is_an_allow_rule() -> None:
    rules = _rules()
    named = [(kind, r) for kind, rs in rules.items() for r in rs if "seshat-diag" in r]
    assert named == [("allow", RULE)]


def test_the_rule_points_at_the_production_tree_copy_of_the_real_wrapper() -> None:
    assert RULE == f"Bash(/opt/seshat/{WRAPPER_PATH.relative_to(REPO)}:*)"
    assert WRAPPER_PATH.is_file()
    assert WRAPPER_PATH.stat().st_mode & 0o111, "the wrapper must be executable"


def test_no_allow_rule_reaches_a_production_container_with_psql_or_cypher_shell() -> None:
    for rule in _rules()["allow"]:
        if "psql" in rule or "cypher-shell" in rule:
            assert "cloud-sim" not in rule, rule
            assert "-test-1" in rule, rule  # only the test-stack rules that already existed
