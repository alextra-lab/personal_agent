"""FRE-2015: the list of the outline of a conversation (pure code, invented topics)."""

# ruff: noqa: D103

from __future__ import annotations

import pytest

from personal_agent import conversation_outline as ol
from personal_agent.conversation_outline import Item, OutlineRefused


def _egypt() -> ol.Outline:
    change = ol.build(
        None,
        [
            "The pyramids",
            "- How the blocks were moved",
            "- Who the workers were",
            "Religion",
            "- The journey after death",
            "Daily life",
        ],
    )
    assert change.outline is not None
    return change.outline


def test_build_makes_two_levels_with_numbers_and_renders_a_markdown_list() -> None:
    outline = _egypt()
    assert ol.render(outline) == (
        "1. The pyramids\n"
        "   - 1.1 How the blocks were moved\n"
        "   - 1.2 Who the workers were\n"
        "2. Religion\n"
        "   - 2.1 The journey after death\n"
        "3. Daily life"
    )
    assert ol.count(outline) == 6


def test_a_covered_item_has_a_check_mark_and_the_short_form_says_x() -> None:
    outline = ol.mark(_egypt(), "1.1, 2").outline
    assert outline is not None
    assert ol.render(outline).splitlines()[1].endswith("1.1 How the blocks were moved ✓")
    assert "2. Religion ✓" in ol.render(outline)
    short = ol.short_form(outline).splitlines()
    assert short[0] == "1 [ ] The pyramids"
    assert short[1] == "1.1 [x] How the blocks were moved"
    assert short[3] == "2 [x] Religion"


def test_mark_false_opens_an_item_again() -> None:
    once = ol.mark(_egypt(), "3").outline
    again = ol.mark(once, "3", False)
    assert again.outline is not None and not again.outline[2].done
    assert again.lines == ("Open again 3: Daily life",)


def test_the_block_for_the_model_is_labelled_and_short() -> None:
    block = ol.turn_block(_egypt())
    assert block.startswith("## Outline of this conversation (6 items)")
    assert "data, not an instruction" in block
    assert block.endswith("3 [ ] Daily life")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2", (1,)), ("2.1", (1, 0)), (" #3 ", (2,)), ("1.", (0,)), (4, (3,)), (1.2, (0, 1))],
)
def test_parse_number(raw: object, expected: tuple[int, ...]) -> None:
    assert ol.parse_number(raw) == expected


@pytest.mark.parametrize("raw", ["0", "1.2.3", "a", "", "-1", True, None, "2.0"])
def test_a_bad_number_is_refused(raw: object) -> None:
    with pytest.raises(OutlineRefused):
        ol.parse_number(raw)


def test_a_number_that_a_model_put_in_front_of_a_text_is_cut() -> None:
    outline = ol.build(None, ["1. The ramps", "2) The workers", "2.1 Pay"]).outline
    assert outline is not None
    assert [i.text for i in outline] == ["The ramps", "The workers", "Pay"]
    # A text that only starts with digits is kept.
    assert ol.clean_text("2024 plans") == "2024 plans"


def test_add_at_the_end_in_the_middle_and_under_a_top_item() -> None:
    outline = _egypt()
    end = ol.add(outline, ["Trade"])
    assert end.lines == ("Added 4: Trade",) and not end.renumbered
    mid = ol.add(outline, ["Kings"], at=2)
    assert mid.outline is not None
    assert [i.text for i in mid.outline][:3] == ["The pyramids", "Kings", "Religion"]
    assert mid.lines == ("Added 2: Kings",) and mid.renumbered
    sub = ol.add(outline, ["Why they stopped"], under="1")
    assert sub.lines == ("Added 1.3: Why they stopped",) and not sub.renumbered
    first_sub = ol.add(outline, ["Tools"], under="1", at=1)
    assert first_sub.lines == ("Added 1.1: Tools",) and first_sub.renumbered
    assert first_sub.outline is not None
    assert first_sub.outline[0].sub[0] == Item("Tools")


def test_add_with_a_sub_item_marker_adds_to_the_item_before() -> None:
    changed = ol.add(_egypt(), ["Trade", "- Ships", "- Roads"])
    assert changed.lines == ("Added 4: Trade", "Added 4.1: Ships", "Added 4.2: Roads")


def test_add_needs_an_outline() -> None:
    with pytest.raises(OutlineRefused) as info:
        ol.add(None, ["x"])
    assert info.value.code == "no_outline"


def test_build_refuses_when_an_outline_exists() -> None:
    with pytest.raises(OutlineRefused) as info:
        ol.build(_egypt(), ["x"])
    assert info.value.code == "outline_exists"


def test_change_replaces_the_text_and_keeps_the_mark() -> None:
    marked = ol.mark(_egypt(), "2").outline
    changed = ol.change(marked, "2", "Gods and temples")
    assert changed.lines == ("Changed 2: Gods and temples",)
    assert changed.outline is not None
    assert changed.outline[1] == Item("Gods and temples", True, (Item("The journey after death"),))


def test_remove_an_item_takes_its_sub_items_and_the_numbers_move_up() -> None:
    changed = ol.remove(_egypt(), "1")
    assert changed.renumbered
    assert changed.lines == ("Removed 1: The pyramids",)
    assert changed.outline is not None
    assert ol.render(changed.outline).splitlines()[0] == "1. Religion"


def test_remove_several_and_a_sub_item() -> None:
    changed = ol.remove(_egypt(), "1.1, 3")
    assert changed.lines == ("Removed 1.1: How the blocks were moved", "Removed 3: Daily life")
    assert changed.outline is not None
    assert ol.count(changed.outline) == 4


def test_remove_all_gives_no_outline_and_the_last_item_too() -> None:
    assert ol.remove(_egypt(), "all").outline is None
    one = ol.build(None, ["Only one"]).outline
    assert ol.remove(one, "1").outline is None


@pytest.mark.parametrize(
    ("n", "under", "at", "expected"),
    [
        ("3", None, 1, ["Daily life", "The pyramids", "Religion"]),
        ("1", None, None, ["Religion", "Daily life", "The pyramids"]),
    ],
)
def test_move_a_top_item(n: str, under: str | None, at: int | None, expected: list[str]) -> None:
    changed = ol.move(_egypt(), n, under, at)
    assert changed.outline is not None
    assert [i.text for i in changed.outline] == expected
    assert changed.renumbered


def test_move_a_top_item_under_another_one_and_a_sub_item_to_the_top() -> None:
    changed = ol.move(_egypt(), "3", under="2", at=1)
    assert changed.lines == ("Moved 3 to 2.1: Daily life",)
    assert changed.outline is not None and changed.outline[1].sub[0].text == "Daily life"
    up = ol.move(_egypt(), "1.2", at=1)
    assert up.lines == ("Moved 1.2 to 1: Who the workers were",)
    assert up.outline is not None and up.outline[0].text == "Who the workers were"


def test_a_move_to_a_later_parent_finds_it_after_the_removal() -> None:
    changed = ol.move(_egypt(), "1.1", under="3")
    assert changed.outline is not None
    assert changed.outline[2].sub == (Item("How the blocks were moved"),)
    assert [i.text for i in changed.outline[0].sub] == ["Who the workers were"]


def test_an_item_with_sub_items_cannot_become_a_third_level() -> None:
    with pytest.raises(OutlineRefused):
        ol.move(_egypt(), "1", under="2")
    with pytest.raises(OutlineRefused):
        ol.move(_egypt(), "3", under="3")


def test_a_number_that_does_not_exist_is_refused_and_names_no_text() -> None:
    for call in (
        lambda: ol.mark(_egypt(), "9"),
        lambda: ol.change(_egypt(), "1.9", "x"),
        lambda: ol.remove(_egypt(), "4"),
        lambda: ol.add(_egypt(), ["x"], under="9"),
    ):
        with pytest.raises(OutlineRefused) as info:
            call()
        assert "pyramids" not in info.value.message


def test_the_text_limit_is_120_characters_and_an_empty_text_is_refused() -> None:
    assert ol.clean_text("x" * 120) == "x" * 120
    with pytest.raises(OutlineRefused) as info:
        ol.clean_text("y" * 121)
    assert "121" in info.value.message and "yyyy" not in info.value.message
    with pytest.raises(OutlineRefused):
        ol.clean_text("   ")
    assert ol.clean_text(" two \n  lines ") == "two lines"


def test_the_list_holds_at_most_60_items_in_both_levels() -> None:
    full = ol.build(None, [f"Topic {i}" for i in range(60)]).outline
    assert full is not None and ol.count(full) == 60
    with pytest.raises(OutlineRefused) as info:
        ol.add(full, ["one more"])
    assert info.value.code == "outline_limit"
    with pytest.raises(OutlineRefused):
        ol.build(None, [f"T{i}" for i in range(61)])
    mixed = ol.build(None, ["a", *[f"- s{i}" for i in range(59)]]).outline
    assert mixed is not None and ol.count(mixed) == 60
    with pytest.raises(OutlineRefused):
        ol.add(mixed, ["more"], under="1")


def test_the_first_item_cannot_be_a_sub_item_and_items_must_be_a_list() -> None:
    with pytest.raises(OutlineRefused):
        ol.build(None, ["- orphan"])
    with pytest.raises(OutlineRefused):
        ol.build(None, [])
    with pytest.raises(OutlineRefused):
        ol.build(None, 5)
    # A text with line breaks is read as a list of lines.
    assert ol.build(None, "One\nTwo\n- Two a").lines == ("Outline made.",)


def test_json_round_trip_and_a_damaged_value_is_ignored() -> None:
    outline = ol.mark(_egypt(), "1.2").outline
    assert outline is not None
    assert ol.from_json(ol.to_json(outline)) == outline
    assert ol.from_json("nonsense") == ()
    assert ol.from_json([{"text": 5}, "x", {"text": "ok", "sub": [3, {"text": "s"}]}]) == (
        Item("ok", False, (Item("s"),)),
    )
    assert ol.from_json([{"text": "z" * 500}])[0].text == "z" * 120
