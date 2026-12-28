"""FRE-2026: ``op=link`` links the covered items of an existing outline on request (pure code, invented talk)."""

# ruff: noqa: D103

from __future__ import annotations

from typing import Any

import pytest

from personal_agent import conversation_outline as ol
from personal_agent.conversation_outline import Cursor, Item, OutlineRefused, Talk


def _turn(i: int) -> str:
    return f"2026{i:04d}-0000-4000-8000-{i:012d}"


def _talk(count: int, texts: dict[int, str] | None = None, current: int | None = None) -> Talk:
    """A conversation of ``count`` turns. Turn ``i`` (from 1) has an invented question and a time."""
    said = {i: f"Question number {i} about the pyramids" for i in range(1, count + 1)}
    said.update(texts or {})
    turns = tuple(_turn(i) for i in range(1, count + 1))
    return Talk(
        current=_turn(current) if current else None,
        turns=turns,
        openings=tuple(ol.normalize(said[i]) for i in range(1, count + 1)),
        texts=tuple(said[i] for i in range(1, count + 1)),
        stamps=tuple(
            f"2026-12-{(i % 28) + 1:02d}T09:{i % 60:02d}:30.123456+00:00"
            for i in range(1, count + 1)
        ),
    )


def _old_outline() -> ol.Outline:
    """An outline from before FRE-2024: no link and no cursor. Items 1, 1.1 and 3 are covered."""
    built = ol.build(None, ["Pyramids", "- Blocks", "- Workers", "Nile", "Gods"]).outline
    assert built is not None
    marked = ol.mark(built, "1, 1.1, 3").outline
    assert marked is not None
    return marked


def _turns(outline: ol.Outline) -> list[str | None]:
    flat: list[str | None] = []
    for item in outline:
        flat.append(item.turn)
        flat.extend(sub.turn for sub in item.sub)
    return flat


def _shape(outline: ol.Outline) -> list[Any]:
    return [(i.text, i.done, [(s.text, s.done) for s in i.sub]) for i in outline]


# -- step 1 ----------------------------------------------------------------------------------------------


def test_step_one_lists_the_covered_items_without_a_link_and_the_questions() -> None:
    old = _old_outline()
    change = ol.link(old, None, _talk(3))
    assert change.outline == old  # nothing changes
    offer = change.offer
    assert offer is not None
    assert offer.items == ("1 Pyramids", "1.1 Blocks", "3 Gods")
    assert offer.covered == 3 and offer.total == 3 and (offer.page, offer.pages) == (1, 1)
    assert offer.questions[0] == "1 | 2026-12-02 09:01 | Question number 1 about the pyramids"
    assert [q.split(" | ")[0] for q in offer.questions] == ["1", "2", "3"]


def test_an_item_with_a_link_is_offered_only_with_all() -> None:
    linked = ol.link(_old_outline(), [{"n": "1", "question": 2}], _talk(3)).outline
    assert linked is not None
    plain = ol.link(linked, None, _talk(3)).offer
    assert plain is not None and plain.items == ("1.1 Blocks", "3 Gods")
    everything = ol.link(linked, None, _talk(3), everything=True).offer
    assert everything is not None
    assert everything.items == ("1 Pyramids [linked]", "1.1 Blocks", "3 Gods")


def test_a_long_question_is_cut_to_160_characters_on_one_line() -> None:
    long = "abcdefgh " * 30
    # The store gives one line already (white space folded); the cut is at 160 characters.
    flat = _talk(1, {1: " ".join(long.split())})
    line = ol.link(_old_outline(), None, flat).offer
    assert line is not None
    words = line.questions[0].split(" | ", 2)[2]
    assert len(words) == 160 and "\n" not in words and words == (" ".join(long.split()))[:160]


def test_an_empty_question_reads_picture_or_file_only() -> None:
    offer = ol.link(_old_outline(), None, _talk(2, {1: ""})).offer
    assert offer is not None
    assert offer.questions[0] == "1 | 2026-12-02 09:01 | (picture or file only)"
    assert offer.questions[1].endswith("Question number 2 about the pyramids")


def test_a_missing_or_odd_time_reads_as_a_dash() -> None:
    talk = Talk(turns=(_turn(1),), openings=("a",), texts=("a",), stamps=("not a time",))
    offer = ol.link(_old_outline(), None, talk).offer
    assert offer is not None and offer.questions == ("1 | - | a",)
    bare = Talk(turns=(_turn(1),), openings=("a",))
    offer = ol.link(_old_outline(), None, bare).offer
    assert offer is not None and offer.questions == ("1 | - | (picture or file only)",)


def test_pages_hold_60_questions_and_the_result_says_how_many_pages() -> None:
    talk = _talk(130)
    first = ol.link(_old_outline(), None, talk).offer
    second = ol.link(_old_outline(), None, talk, page=2).offer
    last = ol.link(_old_outline(), None, talk, page=3).offer
    assert first is not None and second is not None and last is not None
    assert (first.page, first.pages, first.total) == (1, 3, 130)
    assert [len(o.questions) for o in (first, second, last)] == [60, 60, 10]
    assert first.questions[0].startswith("1 | ") and first.questions[-1].startswith("60 | ")
    assert second.questions[0].startswith("61 | ") and last.questions[-1].startswith("130 | ")
    assert max(len(q.split(" | ", 2)[2]) for q in first.questions) <= ol.QUESTION_CHARS


@pytest.mark.parametrize("page", [0, -1, 4, "x", True, 1.5])
def test_a_page_outside_the_pages_is_refused(page: object) -> None:
    with pytest.raises(OutlineRefused) as info:
        ol.link(_old_outline(), None, _talk(130), page=page)
    assert info.value.code == "invalid_arguments"


def test_with_no_covered_item_nothing_is_offered() -> None:
    built = ol.build(None, ["A", "B"]).outline
    offer = ol.link(built, None, _talk(3)).offer
    assert offer is not None and offer.items == () and offer.questions == () and offer.covered == 0


def test_without_an_outline_it_is_refused() -> None:
    with pytest.raises(OutlineRefused) as info:
        ol.link(None, None, _talk(3))
    assert info.value.code == "no_outline"


# -- step 2 ----------------------------------------------------------------------------------------------


def test_step_two_stores_the_turn_of_each_question_and_changes_nothing_else() -> None:
    old = _old_outline()
    change = ol.link(old, [{"n": "1", "question": 2}, {"n": "1.1", "question": "3"}], _talk(3))
    assert change.outline is not None
    assert _turns(change.outline) == [_turn(2), _turn(3), None, None, None]
    assert _shape(change.outline) == _shape(old)  # text, order and check marks are the same
    assert ol.render(change.outline) == ol.render(old)
    assert ol.short_form(change.outline) == ol.short_form(old)
    assert change.cursor is None and change.offer is None and not change.renumbered
    assert change.lines == (
        "Linked 1: Pyramids",
        "Linked 1.1: Blocks",
        "Not linked 3: Gods",
    )


def test_an_item_left_out_stays_plain() -> None:
    change = ol.link(_old_outline(), [{"n": 3, "question": 1}], _talk(3))
    assert change.outline is not None
    assert change.outline[2].turn == _turn(1)
    assert change.outline[0].turn is None and change.outline[0].sub[0].turn is None
    assert "Not linked 1: Pyramids" in change.lines and "Not linked 1.1: Blocks" in change.lines


def test_two_items_may_lead_to_one_question() -> None:
    change = ol.link(
        _old_outline(), [{"n": "1", "question": 2}, {"n": "3", "question": 2}], _talk(3)
    )
    assert change.outline is not None
    assert change.outline[0].turn == change.outline[2].turn == _turn(2)


def test_a_question_outside_the_list_is_refused_and_nothing_is_set() -> None:
    old = _old_outline()
    for bad in (0, 4, 99, -1):
        with pytest.raises(OutlineRefused) as info:
            ol.link(old, [{"n": "1", "question": 2}, {"n": "3", "question": bad}], _talk(3))
        assert info.value.code == "invalid_arguments"
        assert "3 questions" in info.value.message


@pytest.mark.parametrize("question", [True, 1.5, "x", None, [1]])
def test_a_question_that_is_no_whole_number_is_refused(question: object) -> None:
    with pytest.raises(OutlineRefused):
        ol.link(_old_outline(), [{"n": "1", "question": question}], _talk(3))


@pytest.mark.parametrize(
    ("pairs", "words"),
    [
        ([{"n": "9", "question": 1}], "no item 9"),
        ([{"n": "1.5", "question": 1}], "no item 1.5"),
        ([{"n": "2", "question": 1}], "not covered"),
        ([{"n": "1", "question": 1}, {"n": "1", "question": 2}], "twice"),
        ([{"n": "x", "question": 1}], "number looks like"),
        ([{"n": "1"}], "keys"),
        ([], "pairs is a list"),
        ("1", "pairs is a list"),
        ([1], "keys"),
    ],
)
def test_a_pair_that_does_not_fit_refuses_the_whole_call(pairs: object, words: str) -> None:
    with pytest.raises(OutlineRefused) as info:
        ol.link(_old_outline(), pairs, _talk(3))
    assert info.value.code == "invalid_arguments" and words in info.value.message


def test_an_item_with_a_link_needs_all_to_be_corrected() -> None:
    linked = ol.link(_old_outline(), [{"n": "1", "question": 2}], _talk(3)).outline
    with pytest.raises(OutlineRefused) as info:
        ol.link(linked, [{"n": "1", "question": 3}], _talk(3))
    assert "all=true" in info.value.message
    fixed = ol.link(linked, [{"n": "1", "question": 3}], _talk(3), everything=True)
    assert fixed.outline is not None and fixed.outline[0].turn == _turn(3)
    # An item that keeps its link is not reported as "not linked".
    assert all(not line.startswith("Not linked 1:") for line in fixed.lines)


def test_the_messages_of_a_refusal_hold_no_word_of_a_question_or_an_item() -> None:
    secret = "Wilma private plan"
    talk = _talk(3, {1: secret, 2: secret, 3: secret})
    built = ol.build(None, [secret, f"- {secret} sub"]).outline
    marked = ol.mark(built, "1").outline
    for pairs, page in (
        ([{"n": "1", "question": 9}], None),
        ([{"n": "2", "question": 1}], None),
        ([{"n": "5", "question": 1}], None),
        (None, 9),
    ):
        with pytest.raises(OutlineRefused) as info:
            ol.link(marked, pairs, talk, page=page)
        assert "Wilma" not in info.value.message


def test_links_are_kept_by_the_store_only_for_turns_of_this_conversation() -> None:
    change = ol.link(_old_outline(), [{"n": "1", "question": 3}], _talk(3))
    assert change.outline is not None
    assert ol.confine(change.outline, _talk(3).turns) == change.outline
    assert _turns(ol.confine(change.outline, _talk(2).turns))[0] is None


# -- the repair of mark ----------------------------------------------------------------------------------


def test_a_second_mark_of_a_covered_item_without_a_link_sets_no_link() -> None:
    talk = Talk(current=_turn(5), turns=tuple(_turn(i) for i in range(1, 6)), openings=("a",) * 5)
    again = ol.mark(_old_outline(), "1, 1.1", True, talk)
    assert again.outline is not None
    assert _turns(again.outline) == [None] * 5
    assert again.outline[0].done and again.outline[0].sub[0].done


def test_a_second_mark_with_start_names_the_turn_and_a_new_item_still_gets_the_rule() -> None:
    talk = _talk(5, current=5)
    named = ol.mark(_old_outline(), "1", True, talk, "question number 2")
    assert named.outline is not None and named.outline[0].turn == _turn(2)
    # Item 2 is open: it is covered now, and it gets the rule (this turn: no earlier point).
    fresh = ol.mark(_old_outline(), "2", True, talk)
    assert fresh.outline is not None and fresh.outline[1].turn == _turn(5)
    # The covered item of the same call keeps none.
    both = ol.mark(_old_outline(), "1, 2", True, talk)
    assert both.outline is not None
    assert both.outline[0].turn is None and both.outline[1].turn == _turn(5)


def test_a_covered_item_with_a_link_keeps_it_when_marked_again() -> None:
    linked = ol.link(_old_outline(), [{"n": "1", "question": 2}], _talk(3)).outline
    again = ol.mark(linked, "1", True, _talk(5, current=5, texts={}), None)
    assert again.outline is not None and again.outline[0].turn == _turn(2)


def test_the_cursor_logic_of_mark_is_unchanged() -> None:
    again = ol.mark(_old_outline(), "1", True, _talk(5, current=5))
    assert again.cursor == Cursor(last=_turn(5), since=_turn(5))


def test_item_class_has_not_changed() -> None:
    assert Item("a").turn is None
