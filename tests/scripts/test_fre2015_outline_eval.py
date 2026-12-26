"""FRE-2015: the checker and the plan of the outline evaluation script (no model, no database)."""

from __future__ import annotations

from scripts.eval.fre2015_outline import run
from scripts.eval.fre2015_outline.talks import TALKS

from personal_agent.conversation_outline import Item


def _outline() -> tuple[Item, ...]:
    return (
        Item("Pyramids", False, (Item("Blocks", True, ()),)),
        Item("Religion", True, ()),
    )


def test_the_plan_is_twenty_talks_with_six_forgotten_histories() -> None:
    assert len(TALKS) == 20
    assert len({t.name for t in TALKS}) == 20
    assert sum(s.forget for t in TALKS for s in t.steps) >= 5


def test_flatten_numbers_the_items_like_the_program() -> None:
    assert run.flatten(_outline()) == [
        ("1", "Pyramids", False),
        ("1.1", "Blocks", True),
        ("2", "Religion", True),
    ]


def test_a_matching_state_has_no_finding() -> None:
    expected = (("1", "pyramids", False), ("1.1", "blocks", True), ("2", "religion", None))
    assert run.check_state(expected, run.flatten(_outline())).ok


def test_a_lost_item_an_invented_item_and_a_wrong_number_are_told_apart() -> None:
    actual = run.flatten(_outline())
    lost = run.check_state(
        (("1", "pyramids", None), ("2", "religion", None), ("3", "writing", None)), actual
    )
    assert lost.lost == ["3 writing"] and lost.invented == ["1.1 Blocks"]
    moved = run.check_state(
        (("1", "religion", None), ("2", "pyramids", None), ("2.1", "blocks", None)), actual
    )
    assert moved.lost == [] and moved.invented == []
    assert len(moved.wrong_number) == 3
    done = run.check_state(
        (("1", "pyramids", True), ("1.1", "blocks", True), ("2", "religion", True)), actual
    )
    assert done.wrong_done == ["pyramids: expected done=True, found False"]


def test_no_outline_expected_means_an_empty_state() -> None:
    assert run.check_state(None, []).ok
    assert run.check_state(None, run.flatten(_outline())).invented


def test_a_show_answer_must_hold_every_item_text() -> None:
    actual = run.flatten(_outline())
    assert run.check_show("1. Pyramids\n 1.1 Blocks\n 2. Religion", actual) == []
    assert run.check_show("1. Pyramids and 2. Religion", actual) == ["Blocks"]


def test_the_run_refuses_a_database_that_is_not_the_test_stack(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from personal_agent.config import settings

    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://u:p@db:5432/x")
    try:
        run.assert_test_stack()
    except SystemExit as exc:
        assert "test stack" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("the guard did not refuse")
