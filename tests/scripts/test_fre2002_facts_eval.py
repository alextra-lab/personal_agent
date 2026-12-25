"""FRE-2002: the measuring script refuses any graph but the test one and shows what the tool shows."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from scripts.eval.fre2002_facts import run

from personal_agent.memory.facts import FactHit
from personal_agent.memory.passages import Piece

_WHEN = datetime(2026, 2, 7, 10, 0, tzinfo=timezone.utc)


def test_the_script_refuses_a_graph_that_is_not_the_test_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = "bolt://localhost:" + "7687"  # the address of the production graph
    monkeypatch.setattr(run.settings, "neo4j_uri", other)
    with pytest.raises(SystemExit):
        run._guard_test_graph()


def test_the_script_accepts_the_test_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run.settings, "neo4j_uri", "bolt://localhost:7688")
    run._guard_test_graph()


def test_the_text_for_a_model_has_the_facts_first_then_the_passages() -> None:
    fact = FactHit(
        "f1", "The pump needs a hose.", ("Pump",), "assistant", "agent", _WHEN, "t1", "s"
    )
    liar = FactHit("f2", "The shop sells it.", (), "user", "agent", _WHEN, "t2", "s")
    early = Piece("t3", "s", _WHEN.replace(day=3), "user", 0, "I paid 480 euros.")
    text, n_facts, n_pieces = run._render(
        [fact, liar], [early], {"t1": "turn 1", "t2": "turn 2", "t3": "turn 3"}
    )
    lines = text.split("\n...\n")
    # The passage is the oldest item, and it still comes after both facts.
    assert (
        lines[0]
        == "(2026-02-07, turn 1) [fact, assistant said] The pump needs a hose. (about: Pump)"
    )
    assert lines[1] == "(2026-02-07, turn 2) [fact, user said] [unconfirmed] The shop sells it."
    assert lines[2] == "(2026-02-03, turn 3) User: I paid 480 euros."
    assert (n_facts, n_pieces) == (2, 1)


def test_the_script_measures_the_tool_result_with_the_bound_of_the_tool() -> None:
    fact = FactHit(
        "f1", "The pump needs a hose.", ("Pump",), "assistant", "agent", _WHEN, "t1", "s"
    )
    tokens, cut = run._tool_result_tokens([fact], [])
    assert 0 < tokens < 1_000 and not cut
    big = [
        FactHit(f"f{i}", "word " * 4_000, (), "user", "user", _WHEN, "t", "s") for i in range(10)
    ]
    assert run._tool_result_tokens(big, [])[1]  # a result over the bound is reported as cut


def test_the_ids_say_nothing_about_the_turn() -> None:
    assert run._opaque("turn", "claude1-3").startswith(run.PREFIX)
    assert "claude" not in run._opaque("turn", "claude1-3")
