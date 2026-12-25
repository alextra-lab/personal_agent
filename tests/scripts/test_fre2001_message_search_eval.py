"""FRE-2001: the measuring script keeps its baseline true and refuses any graph but the test one."""

from __future__ import annotations

import pytest

from scripts.eval.fre2001_message_search import baseline, run


def test_the_baseline_ranks_the_piece_with_the_rare_words_first() -> None:
    texts = ["bike bike bike weather", "the chain guard was scratched", "weather weather"]
    index = baseline.Index(texts)
    assert index.rank("chain guard scratched")[0] == 1


def test_the_baseline_fills_the_budget_and_no_more() -> None:
    texts = [("word%d " % i) * 300 for i in range(30)]  # about 2,000 characters each
    best = baseline.Index(texts).find("word3")
    assert 0 < len(best) <= 6
    assert sum(len(texts[k]) + 5 for k in best) <= baseline.LIMIT


def test_the_baseline_reads_ascii_words_only_as_the_study_did() -> None:
    """It is the instrument of the study, kept as it was: an accent splits a word."""
    assert baseline.tok("Küche") == ["k", "che"]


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
