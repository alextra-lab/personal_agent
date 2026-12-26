"""FRE-2004: the rules of the living outline, with no database.

Every example is invented. Each test names one rule of the ticket: each operation, the refused stale
version, a contradiction that keeps both entries, the words of the person against what the assistant
concluded, one entry for one operation.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import uuid4

import pytest

from personal_agent.outline.engine import Applied, OutlineState, Refused, apply_op
from personal_agent.outline.model import (
    MAX_OPS_PER_CALL,
    OpInvalid,
    parse_date,
    parse_op,
    parse_ops,
)


def _state() -> OutlineState:
    return OutlineState(uuid4(), [], 1)


def _run(state: OutlineState, raw: dict[str, Any], author: str = "assistant") -> Applied:
    raw = {"reason": "the person said it", **raw}
    return apply_op(state, parse_op(raw, 0), author)  # type: ignore[arg-type]


def _add(state: OutlineState, title: str, section: str = "Childhood", **more: Any) -> Applied:
    return _run(state, {"op": "add", "section": section, "title": title, "basis": "said", **more})


def _snapshot(state: OutlineState) -> dict[int, Any]:
    return {n: e.value() for n, e in state.entries.items()}


def _changed_numbers(before: dict[int, Any], state: OutlineState) -> set[int]:
    after = _snapshot(state)
    return {n for n in after if before.get(n) != after[n]}


# ── add ─────────────────────────────────────────────────────────────────────


def test_add_makes_one_entry_with_a_number_a_version_and_dates() -> None:
    state = _state()
    applied = _add(
        state,
        "Moved to Exampleton",
        when="about 1987",
        **{"from": "1987", "to": "1987"},
        people=["Aunt Ada"],
        places=["Exampleton"],
    )
    entry = applied.after
    assert (entry.n, entry.version, entry.kind, entry.state) == (1, 1, "entry", "active")
    assert entry.when_text == "about 1987"
    assert (entry.when_from, entry.when_to) == (date(1987, 1, 1), date(1987, 12, 31))
    assert entry.people == ("Aunt Ada",)
    assert entry.certainty == "sure"
    assert "Moved to Exampleton" in applied.line


def test_a_date_is_as_precise_as_it_is_known() -> None:
    assert parse_date("1994", "from", end=False) == date(1994, 1, 1)
    assert parse_date("1994", "to", end=True) == date(1994, 12, 31)
    assert parse_date("1994-06", "from", end=False) == date(1994, 6, 1)
    assert parse_date("1994-06", "to", end=True) == date(1994, 6, 30)
    assert parse_date("1996-02", "to", end=True) == date(1996, 2, 29)
    assert parse_date("1994-06-15", "from", end=False) == date(1994, 6, 15)
    assert parse_date("", "from", end=False) is None
    with pytest.raises(OpInvalid):
        parse_date("last summer", "from", end=False)
    with pytest.raises(OpInvalid):
        parse_date("1994-02-31", "from", end=False)


def test_an_entry_may_have_no_date_at_all() -> None:
    entry = _add(_state(), "Learned to swim").after
    assert entry.when_text == "" and entry.when_from is None and entry.when_to is None


def test_a_period_that_ends_before_it_starts_is_invalid() -> None:
    with pytest.raises(OpInvalid):
        parse_op(
            {
                "op": "add",
                "section": "S",
                "title": "T",
                "reason": "r",
                "from": "1990",
                "to": "1980",
            },
            0,
        )


def test_what_the_assistant_concluded_itself_is_stored_as_to_check() -> None:
    inferred = _run(
        _state(),
        {
            "op": "add",
            "section": "Work",
            "title": "Probably left the harbour firm",
            "basis": "inferred",
        },
    ).after
    assert inferred.certainty == "to_check"
    said_but_unsure = _add(_state(), "Maybe had a red bicycle", certainty="to_check").after
    assert said_but_unsure.certainty == "to_check"


def test_the_assistant_must_say_who_said_it_but_the_owner_need_not() -> None:
    state = _state()
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "add", "section": "S", "title": "T"})
    assert refused.value.code == "basis_required"
    assert state.entries == {}
    owner = _run(state, {"op": "add", "section": "S", "title": "T"}, author="owner")
    assert owner.after.certainty == "sure"


def test_an_entry_with_the_same_title_is_refused_and_points_to_correct_and_contradict() -> None:
    state = _state()
    _add(state, "Started school")
    with pytest.raises(Refused) as refused:
        _add(state, "  started   SCHOOL ")
    assert refused.value.code == "similar_entry_exists"
    assert refused.value.current is not None and refused.value.current.n == 1
    assert "contradict" in refused.value.message and "correct" in refused.value.message
    assert len(state.entries) == 1


def test_a_section_keeps_the_spelling_that_the_outline_already_uses() -> None:
    state = _state()
    _add(state, "One", section="Early Years")
    two = _add(state, "Two", section="early  years").after
    assert two.section == "Early Years"
    assert state.sections() == ["Early Years"]


def test_entries_are_placed_at_the_end_or_after_a_named_entry() -> None:
    state = _state()
    a = _add(state, "A").after
    b = _add(state, "B").after
    c = _add(state, "C", after=a.n).after
    d = _add(state, "D", after=0).after
    order = [e.title for e in state.in_section("Childhood")]
    assert order == ["D", "A", "C", "B"]
    assert a.n < b.n < c.n < d.n


def test_many_inserts_between_two_entries_keep_the_order() -> None:
    state = _state()
    first = _add(state, "First").after
    _add(state, "Last")
    for index in range(60):
        _add(state, f"Between {index}", after=first.n)
    titles = [e.title for e in state.in_section("Childhood")]
    assert titles[0] == "First" and titles[-1] == "Last"
    assert len(titles) == 62
    assert titles[1] == "Between 59"


# ── correct ─────────────────────────────────────────────────────────────────


def test_correct_changes_the_named_fields_and_raises_the_version() -> None:
    state = _state()
    entry = _add(state, "Left school", when="about 1994", **{"from": "1994", "to": "1994"}).after
    before = _snapshot(state)
    said = "No, I left school in the summer of 1995, not in 1994."
    state.turn_text = said
    applied = _run(
        state,
        {
            "op": "correct",
            "n": entry.n,
            "v": entry.version,
            "basis": "said",
            "when": "summer 1995",
            "from": "1995-06",
            "to": "1995-08",
            "quote": said,
        },
    )
    assert applied.after.version == 2
    assert applied.after.when_text == "summer 1995"
    assert (applied.after.when_from, applied.after.when_to) == (date(1995, 6, 1), date(1995, 8, 31))
    assert applied.after.title == "Left school"
    assert _changed_numbers(before, state) == {entry.n}
    assert set(applied.changed) == {"when", "from", "to"}


def test_a_stale_version_is_refused_with_the_current_entry_and_nothing_changes() -> None:
    state = _state()
    entry = _add(state, "Left school").after
    _run(state, {"op": "correct", "n": entry.n, "v": 1, "basis": "said", "text": "At sixteen."})
    before = _snapshot(state)
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "correct", "n": entry.n, "v": 1, "basis": "said", "text": "Other."})
    assert refused.value.code == "stale_version"
    assert refused.value.current is not None
    assert refused.value.current.version == 2 and refused.value.current.text == "At sixteen."
    assert _snapshot(state) == before


def test_an_operation_on_an_entry_needs_the_version_that_was_read() -> None:
    with pytest.raises(OpInvalid):
        parse_op({"op": "correct", "n": 1, "text": "x", "basis": "said", "reason": "r"}, 0)
    with pytest.raises(OpInvalid):
        parse_op({"op": "retire", "n": 1, "reason": "r"}, 0)


@pytest.mark.parametrize("name", ["correct", "retire"])
def test_only_the_words_of_the_person_change_or_retire_an_entry(name: str) -> None:
    state = _state()
    entry = _add(state, "Had a dog").after
    raw: dict[str, Any] = {"op": name, "n": entry.n, "v": 1, "basis": "inferred"}
    if name == "correct":
        raw["text"] = "A grey dog."
    with pytest.raises(Refused) as refused:
        _run(state, raw)
    assert refused.value.code == "needs_person_words"
    assert state.entries[entry.n].version == 1


def test_a_correction_that_changes_nothing_is_refused() -> None:
    state = _state()
    entry = _add(state, "Had a dog", text="A grey dog.").after
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "correct", "n": entry.n, "v": 1, "basis": "said", "text": "A grey dog."})
    assert refused.value.code == "no_change"


def test_a_new_time_in_words_is_read_into_the_whole_range() -> None:
    state = _state()
    entry = _add(state, "Left school", when="about 1994", **{"from": "1994", "to": "1994"}).after
    said = "Sorry, I left school about 1995, not about 1994."
    state.turn_text = said
    applied = _run(
        state,
        {
            "op": "correct",
            "n": entry.n,
            "v": 1,
            "basis": "said",
            "when": "about 1995",
            "quote": said,
        },
    )
    assert (applied.after.when_from, applied.after.when_to) == (
        date(1995, 1, 1),
        date(1995, 12, 31),
    )
    assert not applied.notes


def test_a_correction_cannot_move_an_entry() -> None:
    with pytest.raises(OpInvalid):
        parse_op({"op": "correct", "n": 1, "v": 1, "section": "Other", "reason": "r"}, 0)


# ── move ────────────────────────────────────────────────────────────────────


def test_move_changes_the_section_and_the_place_of_one_entry_only() -> None:
    state = _state()
    a = _add(state, "A", section="Childhood").after
    b = _add(state, "B", section="Childhood").after
    before = _snapshot(state)
    applied = _run(state, {"op": "move", "n": a.n, "v": 1, "section": "School years"})
    assert applied.after.section == "School years" and applied.after.version == 2
    assert _changed_numbers(before, state) == {a.n}
    assert state.entries[b.n].version == 1
    back = _run(state, {"op": "move", "n": b.n, "v": 1, "after": 0})
    assert back.changed == ("place",) or "section" not in back.changed


def test_a_move_to_the_same_place_is_refused() -> None:
    state = _state()
    a = _add(state, "A").after
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "move", "n": a.n, "v": 1, "section": "Childhood"})
    assert refused.value.code == "no_change"


# ── retire ──────────────────────────────────────────────────────────────────


def test_a_retired_entry_stays_and_does_not_change_any_more() -> None:
    state = _state()
    entry = _add(state, "Had a red bicycle", text="Bought second hand.").after
    applied = _run(state, {"op": "retire", "n": entry.n, "v": 1, "basis": "said"})
    assert applied.after.state == "retired" and applied.after.text == "Bought second hand."
    assert entry.n in state.entries
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "correct", "n": entry.n, "v": 2, "basis": "said", "text": "x"})
    assert refused.value.code == "retired"
    with pytest.raises(Refused):
        _run(state, {"op": "retire", "n": entry.n, "v": 2, "basis": "said"})


# ── ask ─────────────────────────────────────────────────────────────────────


def test_ask_adds_an_open_question_that_may_name_an_entry() -> None:
    state = _state()
    entry = _add(state, "Moved to Exampleton").after
    applied = _run(state, {"op": "ask", "text": "Who moved with you?", "about": entry.n})
    question = applied.after
    assert (question.kind, question.state, question.links) == ("question", "active", (entry.n,))
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "ask", "text": "who moved   with you?"})
    assert refused.value.code == "already_asked"
    with pytest.raises(Refused) as missing:
        _run(state, {"op": "ask", "text": "Where?", "about": 99})
    assert missing.value.code == "not_found"


# ── contradict and resolve ──────────────────────────────────────────────────


def _two_that_disagree() -> tuple[OutlineState, int, int, int]:
    state = _state()
    a = _add(state, "Left school in 1994").after
    b = _add(state, "Left school in 1995", section="School years").after
    contradiction = _run(
        state,
        {"op": "contradict", "a": b.n, "b": a.n, "text": "The year of leaving school differs."},
    ).after
    return state, a.n, b.n, contradiction.n


def test_two_statements_that_disagree_become_a_contradiction_and_both_are_kept() -> None:
    state, a, b, c = _two_that_disagree()
    contradiction = state.entries[c]
    assert contradiction.kind == "contradiction" and contradiction.state == "active"
    assert contradiction.links == (a, b)
    assert state.entries[a].state == "active" and state.entries[b].state == "active"
    assert state.entries[a].version == 1 and state.entries[b].version == 1
    assert contradiction.certainty == "to_check"


def test_a_contradiction_names_two_active_entries_and_is_listed_once() -> None:
    state, a, b, _ = _two_that_disagree()
    with pytest.raises(Refused) as twice:
        _run(state, {"op": "contradict", "a": a, "b": b, "text": "again"})
    assert twice.value.code == "already_listed"
    with pytest.raises(Refused) as unknown:
        _run(state, {"op": "contradict", "a": a, "b": 99, "text": "x"})
    assert unknown.value.code == "not_found"
    with pytest.raises(OpInvalid):
        parse_op({"op": "contradict", "a": 1, "b": 1, "text": "x", "reason": "r"}, 0)


def test_while_a_contradiction_is_open_the_assistant_cannot_change_either_entry() -> None:
    state, a, b, c = _two_that_disagree()
    for name, extra in (("correct", {"title": "Left school in 1996"}), ("retire", {})):
        with pytest.raises(Refused) as refused:
            _run(state, {"op": name, "n": a, "v": 1, "basis": "said", **extra})
        assert refused.value.code == "in_open_contradiction", name
        assert str(c) in refused.value.message
    assert state.entries[a].version == 1


def test_the_owner_may_change_an_entry_of_an_open_contradiction() -> None:
    state, a, _, _ = _two_that_disagree()
    applied = _run(state, {"op": "correct", "n": a, "v": 1, "text": "Fixed."}, author="owner")
    assert applied.after.version == 2


def test_the_person_settles_a_contradiction_and_then_the_entries_can_change() -> None:
    state, a, b, c = _two_that_disagree()
    done = _run(
        state,
        {"op": "resolve", "n": c, "v": 1, "basis": "said", "note": "It was 1995.", "keep": b},
    )
    assert done.after.state == "resolved" and "It was 1995." in done.after.text
    assert f"Right: #{b}" in done.after.text
    retired = _run(state, {"op": "retire", "n": a, "v": 1, "basis": "said"})
    assert retired.after.state == "retired"
    assert state.entries[b].state == "active"


def test_the_assistant_cannot_settle_a_contradiction_on_its_own_conclusion() -> None:
    state, _, _, c = _two_that_disagree()
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "resolve", "n": c, "v": 1, "basis": "inferred", "note": "Guess."})
    assert refused.value.code == "needs_person_words"
    assert state.entries[c].state == "active"
    with pytest.raises(OpInvalid):
        parse_op({"op": "resolve", "n": c, "v": 1, "basis": "said", "reason": "r"}, 0)


def test_keep_must_name_one_of_the_two_entries() -> None:
    state, _, _, c = _two_that_disagree()
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "resolve", "n": c, "v": 1, "basis": "said", "note": "n", "keep": 77})
    assert refused.value.code == "invalid"


def test_a_question_is_resolved_with_the_answer_of_the_person() -> None:
    state = _state()
    question = _run(state, {"op": "ask", "text": "Which year did the family move?"}).after
    done = _run(
        state,
        {"op": "resolve", "n": question.n, "v": 1, "basis": "said", "note": "In 1987."},
    )
    assert done.after.state == "resolved"
    with pytest.raises(Refused) as entry_kind:
        _run(
            state,
            {"op": "resolve", "n": _add(state, "X").after.n, "v": 1, "basis": "said", "note": "n"},
        )
    assert entry_kind.value.code == "wrong_kind"


# ── one operation, one entry ────────────────────────────────────────────────


def test_no_operation_changes_more_than_one_entry() -> None:
    state, a, b, c = _two_that_disagree()
    steps: list[dict[str, Any]] = [
        {"op": "add", "section": "Work", "title": "First job", "basis": "said"},
        {"op": "add", "section": "Work", "title": "Second job", "basis": "said", "after": 0},
        {"op": "ask", "text": "Which job came first?"},
        {"op": "correct", "n": 4, "v": 1, "basis": "said", "text": "At the harbour."},
        {"op": "move", "n": 4, "v": 2, "section": "Childhood", "after": a},
        {"op": "resolve", "n": c, "v": 1, "basis": "said", "note": "1995", "keep": b},
        {"op": "retire", "n": a, "v": 1, "basis": "said"},
    ]
    for raw in steps:
        before = _snapshot(state)
        applied = _run(state, raw)
        changed = _changed_numbers(before, state)
        assert len(changed) == 1, raw
        assert changed == {applied.after.n}


def test_a_refused_operation_changes_nothing_at_all() -> None:
    state, a, _, _ = _two_that_disagree()
    before = _snapshot(state)
    counter = state.next_num
    for raw in (
        {"op": "correct", "n": a, "v": 9, "basis": "said", "text": "x"},
        {"op": "add", "section": "S", "title": "Left school in 1994", "basis": "said"},
        {"op": "retire", "n": a, "v": 1, "basis": "inferred"},
    ):
        with pytest.raises(Refused):
            _run(state, raw)
    assert _snapshot(state) == before and state.next_num == counter


# ── the list of operations ──────────────────────────────────────────────────


def test_a_call_holds_at_most_a_sane_number_of_operations() -> None:
    one = {"op": "ask", "text": "q", "reason": "r"}
    assert len(parse_ops([one] * MAX_OPS_PER_CALL)) == MAX_OPS_PER_CALL
    with pytest.raises(OpInvalid):
        parse_ops([one] * (MAX_OPS_PER_CALL + 1))
    with pytest.raises(OpInvalid):
        parse_ops([])
    with pytest.raises(OpInvalid):
        parse_ops("not a list")


def test_a_malformed_operation_does_not_stop_the_others() -> None:
    parsed = parse_ops(
        [
            {"op": "ask", "text": "q", "reason": "r"},
            {"op": "fly", "reason": "r"},
            {"op": "add", "section": "S", "title": "T", "reason": "r", "colour": "red"},
            {"op": "add", "section": "S", "title": "T", "reason": ""},
        ]
    )
    assert [type(p).__name__ for p in parsed] == ["Op", "OpInvalid", "OpInvalid", "OpInvalid"]


def test_the_fields_are_limited_in_size_and_clean() -> None:
    too_long = "x" * 3000
    with pytest.raises(OpInvalid):
        parse_op({"op": "add", "section": "S", "title": "T", "text": too_long, "reason": "r"}, 0)
    with pytest.raises(OpInvalid):
        parse_op({"op": "add", "section": "S", "title": "T\x00", "reason": "r"}, 0)
    with pytest.raises(OpInvalid):
        parse_op(
            {"op": "add", "section": "S", "title": "T", "people": ["a"] * 30, "reason": "r"}, 0
        )
