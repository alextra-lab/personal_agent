"""FRE-2024: the link of a covered item to the turn where its subject began (pure code, invented talk)."""

# ruff: noqa: D103

from __future__ import annotations

import pytest

from personal_agent import conversation_outline as ol
from personal_agent.conversation_outline import Cursor, Item, Talk

T1, T2, T3, T4, T5, T6 = (f"2024000{i}-0000-4000-8000-00000000000{i}" for i in range(1, 7))
FOREIGN = "20240099-0000-4000-8000-000000000099"
OPENINGS = {
    T1: "make me an outline of ancient egypt",
    T2: "how were the pyramids built?",
    T3: "and who did the work",
    T4: "ok. now what about their gods",
    T5: "tell me about the nile",
    T6: "what did people eat",
}


def _talk(current: str | None, cursor: Cursor | None = None, upto: str = T6) -> Talk:
    turns = tuple(t for t in OPENINGS if t <= upto)
    return Talk(
        current=current,
        turns=turns,
        openings=tuple(ol.normalize(OPENINGS[t]) for t in turns),
        cursor=cursor,
    )


def _outline() -> ol.Outline:
    change = ol.build(None, ["Pyramids", "- Blocks", "- Workers", "Gods", "Nile", "Food"])
    assert change.outline is not None
    return change.outline


def _turns(outline: ol.Outline) -> list[str | None]:
    flat: list[str | None] = []
    for item in outline:
        flat.append(item.turn)
        flat.extend(sub.turn for sub in item.sub)
    return flat


# -- the point of the build ----------------------------------------------------------------------------


def test_build_is_the_first_point_and_links_nothing() -> None:
    change = ol.build(None, ["A", "- A1"], _talk(T1, upto=T1))
    assert change.cursor == Cursor(last=T1, since=T1)
    assert change.outline is not None and _turns(change.outline) == [None, None]


def test_build_without_a_stored_question_sets_no_point() -> None:
    assert ol.build(None, ["A"], _talk(None)).cursor is None
    assert ol.build(None, ["A"]).cursor is None


# -- mark: the rule ------------------------------------------------------------------------------------


def test_with_no_earlier_point_the_item_leads_to_the_turn_of_the_mark() -> None:
    change = ol.mark(_outline(), "1", True, _talk(T4, upto=T4))
    assert change.outline is not None
    assert _turns(change.outline)[0] == T4
    assert change.cursor == Cursor(last=T4, since=T4)


def test_the_subject_began_in_the_first_turn_after_the_latest_earlier_point() -> None:
    # Built in turn 1; four messages about pyramids; marked in turn 4: the link is turn 2.
    change = ol.mark(_outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4))
    assert change.outline is not None and _turns(change.outline)[0] == T2
    assert change.cursor == Cursor(last=T4, since=T2)


def test_the_next_subject_starts_after_the_mark_before() -> None:
    outline = ol.mark(_outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4)).outline
    change = ol.mark(outline, "3", True, _talk(T6, Cursor(T4, T2)))
    assert change.outline is not None and _turns(change.outline)[4] == T5
    assert change.cursor == Cursor(last=T6, since=T5)


def test_one_call_with_several_items_and_a_sub_item_leads_all_to_one_place() -> None:
    change = ol.mark(_outline(), "1, 1.1, 3", True, _talk(T4, Cursor(T1, T1), upto=T4))
    assert change.outline is not None
    assert _turns(change.outline) == [T2, T2, None, None, T2, None]
    assert change.outline[0].sub[0].turn == T2


def test_a_second_mark_in_the_same_turn_leads_to_the_same_place() -> None:
    first = ol.mark(_outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4))
    second = ol.mark(first.outline, "2", True, _talk(T4, first.cursor, upto=T4))
    assert second.outline is not None
    assert _turns(second.outline)[0] == T2 and _turns(second.outline)[3] == T2
    assert second.cursor == first.cursor


def test_a_point_that_is_no_turn_of_this_conversation_falls_back_to_this_turn() -> None:
    change = ol.mark(_outline(), "1", True, _talk(T4, Cursor(FOREIGN, FOREIGN), upto=T4))
    assert change.outline is not None and _turns(change.outline)[0] == T4


def test_a_turn_whose_question_is_not_stored_gets_no_link_and_moves_no_point() -> None:
    change = ol.mark(_outline(), "1", True, _talk(None, Cursor(T1, T1)))
    assert change.outline is not None and _turns(change.outline)[0] is None
    assert change.cursor is None
    assert ol.mark(_outline(), "1").outline is not None  # no talk at all: still works
    assert _turns(ol.mark(_outline(), "1").outline or ()) == [None] * 6


# -- mark: start ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        ("How were the   Pyramids", T2),  # case and spaces do not matter
        ("ok. now what about", T4),
        ("make me", T1),
    ],
)
def test_start_with_one_match_names_the_turn(start: str, expected: str) -> None:
    change = ol.mark(_outline(), "1", True, _talk(T6, Cursor(T1, T1)), start)
    assert change.outline is not None and _turns(change.outline)[0] == expected
    # The rule still moves the point: start only picks the link of this call.
    assert change.cursor == Cursor(last=T6, since=T2)


@pytest.mark.parametrize("start", ["nothing like this", "", "   ", None, 5])
def test_start_with_no_match_uses_the_rule(start: object) -> None:
    change = ol.mark(_outline(), "1", True, _talk(T6, Cursor(T1, T1)), start)
    assert change.outline is not None and _turns(change.outline)[0] == T2


def test_start_with_several_matches_uses_the_rule() -> None:
    talk = Talk(
        current=T6,
        turns=(T1, T2, T3, T6),
        openings=("tell me about a", "tell me about b", "tell me about c", "x"),
        cursor=Cursor(T1, T1),
    )
    change = ol.mark(_outline(), "1", True, talk, "tell me about")
    assert change.outline is not None and _turns(change.outline)[0] == T2  # the rule, not a guess


def test_start_cannot_name_a_turn_of_another_conversation() -> None:
    # The talk holds only this conversation, so the words of a foreign question match nothing.
    change = ol.mark(
        _outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4), "a question from elsewhere"
    )
    assert change.outline is not None and _turns(change.outline)[0] == T2


# -- mark: open again, kept links ----------------------------------------------------------------------


def test_done_false_removes_the_link_and_moves_no_point() -> None:
    marked = ol.mark(_outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4)).outline
    change = ol.mark(marked, "1", False, _talk(T5, Cursor(T4, T2), upto=T5))
    assert change.outline is not None and _turns(change.outline)[0] is None
    assert not change.outline[0].done
    assert change.cursor is None


def test_a_covered_item_keeps_its_link_when_marked_again_and_start_replaces_it() -> None:
    marked = ol.mark(_outline(), "1", True, _talk(T4, Cursor(T1, T1), upto=T4)).outline
    again = ol.mark(marked, "1", True, _talk(T6, Cursor(T4, T2)))
    assert again.outline is not None and _turns(again.outline)[0] == T2
    named = ol.mark(marked, "1", True, _talk(T6, Cursor(T4, T2)), "tell me about the nile")
    assert named.outline is not None and _turns(named.outline)[0] == T5


def test_change_and_move_keep_the_link_and_add_has_none() -> None:
    marked = ol.mark(_outline(), "1.1", True, _talk(T4, Cursor(T1, T1), upto=T4)).outline
    renamed = ol.change(marked, "1", "Great pyramids").outline
    assert renamed is not None and renamed[0].sub[0].turn == T2
    moved = ol.move(marked, "1.1", at=1).outline
    assert moved is not None and moved[0].turn == T2 and moved[0].text == "Blocks"
    added = ol.add(marked, ["New"]).outline
    assert added is not None and added[-1].turn is None


# -- the stored and the shown form ---------------------------------------------------------------------


def test_an_old_outline_without_the_field_is_valid() -> None:
    old = [{"text": "A", "done": True, "sub": [{"text": "A1", "done": False}]}]
    outline, cursor = ol.from_stored(old)
    assert cursor is None
    assert outline == (Item("A", True, (Item("A1", False),)),)
    assert ol.to_json(outline) == old  # no new key appears for an item without a link


def test_the_stored_value_is_a_bare_list_without_a_point_and_an_object_with_one() -> None:
    outline = (Item("A", True, turn=T2),)
    assert ol.to_stored(outline, None) == [{"text": "A", "done": True, "turn": T2, "sub": []}]
    stored = ol.to_stored(outline, Cursor(T4, T2))
    assert isinstance(stored, dict)
    assert ol.from_stored(stored) == (outline, Cursor(T4, T2))


@pytest.mark.parametrize("bad", ['x" onclick="y', "a b", "", 5, None, "z" * 65, "<script>"])
def test_a_link_that_is_not_a_plain_id_is_dropped_on_reading(bad: object) -> None:
    outline = ol.from_json(
        [{"text": "A", "done": True, "turn": bad, "sub": [{"text": "B", "turn": bad}]}]
    )
    assert _turns(outline) == [None, None]
    assert (
        ol.from_stored({"items": [{"text": "A"}], "cursor": {"last": bad, "since": T1}})[1] is None
    )


def test_the_store_confines_the_links_to_the_turns_of_the_conversation() -> None:
    outline = (
        Item("A", True, (Item("A1", True, turn=FOREIGN),), turn=T2),
        Item("B", True, turn=FOREIGN),
    )
    confined = ol.confine(outline, [T1, T2])
    assert _turns(confined) == [T2, None, None]
    assert ol.confine(confined, [T1, T2]) is confined  # nothing foreign: the same list


def test_the_link_is_in_neither_text_that_the_model_reads() -> None:
    plain = _outline()
    linked = ol.mark(plain, "1, 1.1, 4", True, _talk(T4, Cursor(T1, T1), upto=T4)).outline
    assert linked is not None
    unlinked = tuple(
        Item(i.text, i.done, tuple(Item(s.text, s.done) for s in i.sub)) for i in linked
    )
    assert ol.turn_block(linked) == ol.turn_block(unlinked)
    assert ol.render(linked) == ol.render(unlinked)
    assert ol.short_form(linked) == ol.short_form(unlinked)
    assert not any(t in ol.turn_block(linked) + ol.render(linked) for t in (T1, T2, T3, T4))
