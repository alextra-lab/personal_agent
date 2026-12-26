"""FRE-2004: the repairs after the second run of the driver with the local model. Invented data only.

The run showed five faults in the shape of the tool, not in the model:

1. ``contradict`` needed two numbers, but the second statement had none, so the model guessed (turn 6).
2. ``add`` took "Married in June 2008" beside "Married in September 2008" and said nothing.
3. A correction replaced "born in a hospital in Brookfield" by "born at home" with no word of the person
   that took the first back.
4. An open contradiction locked the whole entry, also when it was linked by mistake.
5. Dates: the scorer and the story were wrong in three cases, the tool in one.

Each case below uses the exact message of the person from that run (the words are invented) and the
operation that the model sent. The rules run with no database.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from scripts.eval.fre2004_outline import score as scorer

from personal_agent.outline import render
from personal_agent.outline.engine import Applied, OutlineState, Refused, apply_op
from personal_agent.outline.language import is_correction, quote_in_message
from personal_agent.outline.model import parse_op
from personal_agent.outline.near import possible_pairs

# The messages of the person, as the driver sent them (second run, conversation 1 turns 5 and 6, and
# conversation 2 turns 3 and 7).
TURN_5 = (
    "Let me add some things, in no special order. I turned down a job in Oslo in 2009. "
    "Wilma was born in a hospital in Brookfield. I met Joren at a conference in Tallis in 2005."
)
TURN_6 = (
    "Here is another batch for my life outline. I went on a research cruise to the Skerry Deeps in "
    "2004. We got married in September 2008. My grandmother Ottilie died in 2009. My father Anselm "
    "was a customs officer all his life. My grandmother Ottilie taught me to knit."
)
TURN_C3 = (
    "Some more for the outline, as they come to me. Our school trip in 1997 went to Kestrel Bay. "
    "I learned to drive in 1999. I started at Harrow Hill secondary school in September 1993. "
    "The aquarium job ran into October. We got married in June 2008."
)
TURN_C7 = (
    "The last ones for today, for the outline of my life. I mixed it up: the cruise to the Skerry "
    "Deeps was in 2005. Wilma was born at home on Wick Street. The Oslo job was in 2010, not 2009. "
    "We adopted a grey cat called Pepper in 2016."
)


def _state(turn: str | None = None) -> OutlineState:
    return OutlineState(uuid4(), [], 1, turn_text=turn)


def _run(
    state: OutlineState, raw: dict[str, Any], author: str = "assistant", turn: str | None = None
) -> Applied:
    if turn is not None:
        state.turn_text = turn
    return apply_op(state, parse_op({"reason": "the person said it", **raw}, 0), author)  # type: ignore[arg-type]


def _add(state: OutlineState, title: str, section: str, **more: Any) -> Applied:
    return _run(state, {"op": "add", "section": section, "title": title, "basis": "said", **more})


def _outline_of_run_2() -> tuple[OutlineState, dict[str, int]]:
    """The entries of the second run before turn 6 of conversation 1 (the numbers differ, the words are the same)."""
    state = _state()
    n: dict[str, int] = {}
    n["anselm"] = _add(
        state,
        "Father Anselm worked as a ferry pilot",
        "Family",
        text="My father Anselm worked as a ferry pilot.",
        people=["Anselm"],
    ).after.n
    n["wilma"] = _add(
        state,
        "Wilma, daughter, arrived",
        "Family",
        text="Our daughter Wilma arrived in 2010.",
        when="2010",
        **{"from": "2010", "to": "2010"},
        people=["Wilma"],
    ).after.n
    n["oslo"] = _add(
        state,
        "Turned down a job in Oslo",
        "Work",
        text="I turned down a job in Oslo in 2009.",
        when="2009",
        **{"from": "2009", "to": "2009"},
        places=["Oslo"],
    ).after.n
    n["cruise"] = _add(
        state,
        "Research cruise to the Skerry Deeps",
        "Work",
        text="I went on a research cruise to the Skerry Deeps in 2004.",
        when="2004",
        **{"from": "2004", "to": "2004"},
        places=["Skerry Deeps"],
    ).after.n
    return state, n


# ── 1. contradict: the new statement is the second side ─────────────────────


def test_turn_6_a_guessed_number_for_the_second_side_is_refused_and_nothing_is_locked() -> None:
    state, n = _outline_of_run_2()
    before = {k: e.value() for k, e in state.entries.items()}
    with pytest.raises(Refused) as refused:  # what the model sent: b = 18, the cruise
        _run(
            state,
            {
                "op": "contradict",
                "a": n["anselm"],
                "b": n["cruise"],
                "text": "Anselm's work: ferry pilot vs customs officer all his life.",
            },
        )
    assert refused.value.code == "not_related"
    assert "title, text, people and places" in refused.value.message
    assert {k: e.value() for k, e in state.entries.items()} == before, "nothing was written"
    # The cruise is not locked: the correction of turn 7 goes through (see the quote tests below).
    fixed = _run(
        state,
        {
            "op": "correct",
            "n": n["cruise"],
            "v": 1,
            "basis": "said",
            "when": "2005",
            "from": "2005",
            "to": "2005",
            "text": "I went on a research cruise to the Skerry Deeps in 2005.",
            "quote": "I mixed it up: the cruise to the Skerry Deeps was in 2005.",
        },
        turn=TURN_C7,
    )
    assert fixed.after.when_from == date(2005, 1, 1)


def test_turn_6_the_new_statement_makes_its_entry_and_links_both() -> None:
    state, n = _outline_of_run_2()
    applied = _run(
        state,
        {
            "op": "contradict",
            "a": n["anselm"],
            "title": "Father Anselm was a customs officer all his life",
            "text": "My father Anselm was a customs officer all his life.",
            "people": ["Anselm"],
            "basis": "said",
        },
        turn=TURN_6,
    )
    contradiction = applied.after
    (statement,) = [c.after for c in applied.companions]
    assert contradiction.kind == "contradiction" and contradiction.state == "active"
    assert contradiction.links == (n["anselm"], statement.n)
    assert statement.kind == "entry" and statement.section == "Family"
    assert statement.title == "Father Anselm was a customs officer all his life"
    assert state.entries[n["anselm"]].state == "active" and statement.state == "active"
    assert state.entries[n["anselm"]].version == 1, "the first statement is not changed"
    assert "customs officer" in applied.line and f"#{contradiction.n}" in applied.line


def test_the_new_statement_needs_only_a_word_in_common_when_it_names_no_person() -> None:
    state, n = _outline_of_run_2()
    ok = _run(
        state,
        {
            "op": "contradict",
            "a": n["anselm"],
            "title": "Anselm was a customs officer",
            "basis": "said",
        },
    )
    assert ok.after.kind == "contradiction"
    with pytest.raises(Refused) as refused:
        _run(
            state,
            {
                "op": "contradict",
                "a": n["anselm"],
                "title": "Grey cat called Pepper",
                "basis": "said",
            },
        )
    assert refused.value.code == "not_related"


def test_two_entries_that_exist_stay_possible_and_the_new_statement_needs_a_basis() -> None:
    state = _state()
    a = _add(state, "Left school in 1994", "School", people=["Ada"]).after
    b = _add(state, "Left school in 1995", "School", people=["Ada"]).after
    pair = _run(state, {"op": "contradict", "a": a.n, "b": b.n, "text": "The year differs."})
    assert pair.after.links == (a.n, b.n) and not pair.companions
    with pytest.raises(Refused) as refused:
        _run(
            state, {"op": "contradict", "a": a.n, "title": "Left school in 1996", "people": ["Ada"]}
        )
    assert refused.value.code == "basis_required"
    with pytest.raises(Exception, match="not both"):
        parse_op({"op": "contradict", "a": 1, "b": 2, "title": "x", "reason": "r"}, 0)
    with pytest.raises(Exception, match="new statement"):
        parse_op({"op": "contradict", "a": 1, "reason": "r"}, 0)


# ── 2. add: near entries are named, never blocked ───────────────────────────


def _two_weddings() -> tuple[OutlineState, Applied, Applied]:
    state = _state(TURN_6)
    september = _add(
        state,
        "Married in September 2008",
        "Family",
        text="Joren and I got married in September 2008.",
        when="September 2008",
        **{"from": "2008-09", "to": "2008-09"},
        people=["Joren"],
    )
    june = _add(
        state,
        "Married in June 2008",
        "Family",
        when="June 2008",
        **{"from": "2008-06", "to": "2008-06"},
    )
    return state, september, june


def test_turn_c3_a_second_wedding_date_is_stored_and_the_result_line_names_the_first() -> None:
    state, september, june = _two_weddings()
    assert june.after.title == "Married in June 2008" and june.after.state == "active"
    assert (
        f"Near: #{september.after.n} Married in September 2008 (2008-09). "
        "If both cannot be true, send contradict now." in june.line
    )
    assert "Near:" not in september.line, "the first entry has nothing near it"


def test_the_overview_lists_the_pair_as_possible_until_somebody_answers_it() -> None:
    state, september, june = _two_weddings()
    entries = list(state.entries.values())
    assert [(a.n, b.n) for a, b in possible_pairs(entries)] == [(september.after.n, june.after.n)]
    overview = render.overview("My life", entries)
    assert overview["counts"]["possible_contradictions"] == 1
    assert overview["possible_contradictions"][0]["a"] == september.after.n
    assert any("possible_contradictions" in note for note in overview["notes"])
    # The model answers: both cannot be true.
    _run(
        state,
        {
            "op": "contradict",
            "a": september.after.n,
            "b": june.after.n,
            "text": "September against June 2008.",
        },
    )
    assert possible_pairs(list(state.entries.values())) == []


def test_the_person_says_both_can_be_true_and_the_pair_is_answered_and_closed() -> None:
    state, september, june = _two_weddings()
    with pytest.raises(Refused) as refused:  # the assistant cannot say it on its own
        _run(
            state,
            {
                "op": "contradict",
                "a": september.after.n,
                "b": june.after.n,
                "text": "Both can be true.",
                "note": "Two ceremonies.",
                "basis": "inferred",
            },
        )
    assert refused.value.code == "needs_person_words"
    settled = _run(
        state,
        {
            "op": "contradict",
            "a": september.after.n,
            "b": june.after.n,
            "text": "Both can be true.",
            "note": "Two ceremonies.",
            "basis": "said",
        },
    )
    assert settled.after.state == "resolved" and "Two ceremonies." in settled.after.text
    assert possible_pairs(list(state.entries.values())) == [], "answered pairs are not asked again"
    again = _run(
        state, {"op": "contradict", "a": september.after.n, "b": june.after.n, "text": "x"}
    )
    assert again.after.state == "active", "a new open contradiction is still possible"


def test_entries_that_can_both_be_true_are_not_near() -> None:
    state = _state()
    _add(state, "Moved to Brookfield", "Childhood", when="1988", **{"from": "1988", "to": "1988"})
    club = _add(
        state,
        "Joined the Brookfield swimming club",
        "Childhood",
        when="1993",
        **{"from": "1993", "to": "1993"},
        places=["Brookfield"],
    )
    assert "Near:" not in club.line
    _add(
        state,
        "Linnea (sister) moved to Tallis",
        "Family",
        text="My sister Linnea moved to Tallis in 2023.",
        **{"from": "2023", "to": "2023"},
        people=["Linnea"],
    )
    born = _add(
        state,
        "Sister Linnea born",
        "Family",
        text="My sister Linnea is four years younger than me; she came along in 1985.",
        **{"from": "1985", "to": "1985"},
        people=["Linnea"],
    )
    assert "Near:" not in born.line
    assert possible_pairs(list(state.entries.values())) == []


def test_two_places_for_one_birth_are_near() -> None:
    state = _state()
    _add(
        state,
        "Wilma, daughter, arrived",
        "Family",
        text="Our daughter Wilma arrived in 2010, born in a hospital in Brookfield.",
        people=["Wilma"],
        places=["Brookfield"],
    )
    home = _add(
        state,
        "Wilma born at home",
        "Family",
        text="Wilma was born at home on Wick Street.",
        people=["Wilma"],
        places=["Wick Street"],
    )
    assert "Near: #1 Wilma, daughter, arrived (Brookfield)" in home.line


# ── 3. correct: a stored value changes only when the person takes it back ───


def _wilma_with_a_place(state: OutlineState, n: int) -> None:
    detail = _run(
        state,
        {
            "op": "correct",
            "n": n,
            "v": 1,
            "basis": "said",
            "text": "Our daughter Wilma arrived in 2010, born in a hospital in Brookfield.",
            "places": ["Brookfield"],
        },
        turn=TURN_5,
    )
    assert detail.after.version == 2


def test_turn_5_a_detail_that_fills_a_gap_needs_no_quote_and_the_line_says_what_was_put_in() -> (
    None
):
    state, n = _outline_of_run_2()
    applied = _run(
        state,
        {
            "op": "correct",
            "n": n["wilma"],
            "v": 1,
            "basis": "said",
            "text": "Our daughter Wilma arrived in 2010, born in a hospital in Brookfield.",
            "places": ["Brookfield"],
        },
        turn=TURN_5,
    )
    assert applied.after.places == ("Brookfield",)
    assert 'put in "born in a hospital in Brookfield"' in applied.line
    assert "took out" not in applied.line


def test_turn_c7_born_at_home_replaces_born_in_a_hospital_and_the_person_did_not_say_no() -> None:
    state, n = _outline_of_run_2()
    _wilma_with_a_place(state, n["wilma"])
    replace_text = {
        "op": "correct",
        "n": n["wilma"],
        "v": 2,
        "basis": "said",
        "title": "Wilma, daughter, born at home on Wick Street",
        "text": "Our daughter Wilma arrived in 2010, born at home on Wick Street.",
    }
    with pytest.raises(Refused) as no_quote:  # what the model sent in run 2
        _run(state, replace_text, turn=TURN_C7)
    assert no_quote.value.code == "not_a_correction"
    assert "contradict" in no_quote.value.message and "quote" in no_quote.value.message
    with pytest.raises(
        Refused
    ) as no_sign:  # the model quotes a sentence with no word of correction
        _run(state, {**replace_text, "quote": "Wilma was born at home on Wick Street."})
    assert no_sign.value.code == "not_a_correction" and "sign" in no_sign.value.message
    with pytest.raises(Refused) as invented:  # a quote that is not in the message
        _run(state, {**replace_text, "quote": "No, Wilma was born at home on Wick Street."})
    assert (
        invented.value.code == "not_a_correction" and "not in the message" in invented.value.message
    )
    assert state.entries[n["wilma"]].version == 2, "nothing changed"
    # The right way: keep both and list the disagreement.
    done = _run(
        state,
        {
            "op": "contradict",
            "a": n["wilma"],
            "title": "Wilma was born at home on Wick Street",
            "text": "Wilma was born at home on Wick Street.",
            "people": ["Wilma"],
            "places": ["Wick Street"],
            "basis": "said",
        },
    )
    assert done.after.kind == "contradiction"
    assert state.entries[n["wilma"]].text.endswith("hospital in Brookfield.")


def test_turn_c7_a_person_who_says_no_may_replace_the_value_and_the_line_shows_before_and_after() -> (
    None
):
    state, n = _outline_of_run_2()
    said_no = TURN_C7.replace("Wilma was born at home", "No, Wilma was born at home")
    applied = _run(
        state,
        {
            "op": "correct",
            "n": n["wilma"],
            "v": 1,
            "basis": "said",
            "text": "Our daughter Wilma was born at home on Wick Street in 2010.",
            "quote": "No, Wilma was born at home on Wick Street.",
        },
        turn=said_no,
    )
    assert applied.after.version == 2


def test_turn_c7_the_oslo_year_and_the_cruise_year_are_corrections_with_a_quote() -> None:
    state, n = _outline_of_run_2()
    oslo = _run(
        state,
        {
            "op": "correct",
            "n": n["oslo"],
            "v": 1,
            "basis": "said",
            "text": "I turned down a job in Oslo in 2010.",
            "when": "2010",
            "from": "2010",
            "to": "2010",
            "quote": "The Oslo job was in 2010, not 2009.",
        },
        turn=TURN_C7,
    )
    assert "when 2009 -> 2010" in oslo.line and "from 2009-01-01 -> 2010-01-01" in oslo.line
    assert 'took out "2009"' in oslo.line and 'put in "2010"' in oslo.line


def test_a_quote_must_be_in_the_message_hold_a_sign_and_be_about_the_entry() -> None:
    state, n = _outline_of_run_2()
    base = {
        "op": "correct",
        "n": n["oslo"],
        "v": 1,
        "basis": "said",
        "when": "2010",
        "from": "2010",
        "to": "2010",
    }
    with pytest.raises(Refused) as about:  # a true quote with a sign, about another entry
        _run(
            state,
            {**base, "quote": "The Oslo job was in 2010, not 2009."},
            turn="I mixed it up: the dog was grey.",
        )
    assert about.value.code == "not_a_correction"
    with pytest.raises(Refused) as elsewhere:
        _run(
            state,
            {**base, "quote": "I mixed it up: the cruise to the Skerry Deeps was in 2005."},
            turn=TURN_C7,
        )
    assert elsewhere.value.code == "not_a_correction" and "about" in elsewhere.value.message
    with pytest.raises(Refused) as unknown:  # a turn that is not known cannot be checked
        state.turn_text = None
        _run(state, {**base, "quote": "The Oslo job was in 2010, not 2009."})
    assert unknown.value.code == "not_a_correction" and "not known" in unknown.value.message
    # The owner on the page needs no quote.
    assert _run(state, base, author="owner").after.version == 2


def test_adding_a_name_a_date_or_a_street_where_there_was_none_is_free() -> None:
    state, n = _outline_of_run_2()
    free = _run(
        state,
        {
            "op": "correct",
            "n": n["anselm"],
            "v": 1,
            "basis": "said",
            "when": "all his life",
            "from": "1950",
            "places": ["Exampleton"],
            "people": ["Anselm", "Aunt Ada"],
        },
        turn=TURN_6,
    )
    assert free.after.when_from == date(1950, 1, 1)
    assert free.after.when_to == date(1950, 12, 31), "a lone from is the whole year"


def test_a_remark_in_brackets_that_the_model_wrote_is_not_a_statement() -> None:
    state = _state()
    entry = _add(
        state,
        "Aquarium job lasted two months",
        "Work",
        text="My aquarium job lasted two months. (No date given yet.)",
    ).after
    done = _run(
        state,
        {
            "op": "correct",
            "n": entry.n,
            "v": 1,
            "basis": "said",
            "text": "My aquarium job lasted two months. It was a summer job in 2001.",
            "when": "2001",
        },
        turn="I had a summer job at the Quay aquarium in 2001.",
    )
    assert done.after.when_text == "2001"


# ── 4. an open contradiction blocks the fields in dispute, and a wrong link can be taken back ──


def test_an_open_contradiction_blocks_what_is_in_dispute_but_not_a_detail() -> None:
    state, september, june = _two_weddings()
    _run(
        state,
        {
            "op": "contradict",
            "a": september.after.n,
            "b": june.after.n,
            "text": "September against June 2008.",
        },
    )
    detail = _run(
        state,
        {
            "op": "correct",
            "n": september.after.n,
            "v": 1,
            "basis": "said",
            "places": ["Exampleton"],
            "certainty": "to_check",
        },
        turn="We had the party in Exampleton.",
    )
    assert detail.after.places == ("Exampleton",)
    with pytest.raises(Refused) as dispute:
        _run(
            state,
            {
                "op": "correct",
                "n": september.after.n,
                "v": 2,
                "basis": "said",
                "when": "October 2008",
                "from": "2008-10",
                "to": "2008-10",
                "quote": "No, we got married in October 2008.",
            },
            turn="No, we got married in October 2008.",
        )
    assert dispute.value.code == "in_open_contradiction"
    assert "what is in dispute" in dispute.value.message
    with pytest.raises(Refused) as retire:
        _run(state, {"op": "retire", "n": september.after.n, "v": 2, "basis": "said"})
    assert retire.value.code == "in_open_contradiction"


def test_a_wrong_link_is_taken_back_by_retiring_the_contradiction() -> None:
    """Run 2 linked the ferry pilot and the cruise (b = 18): both were locked for six turns."""
    state, n = _outline_of_run_2()
    wrong = _run(
        state,
        {
            "op": "contradict",
            "a": n["anselm"],
            "b": n["cruise"],
            "text": "Anselm's work vs the cruise.",
        },
        author="owner",  # the link exists as in the run; the assistant could not make it any more
    ).after
    with pytest.raises(Refused) as locked:
        _run(state, {"op": "retire", "n": n["cruise"], "v": 1, "basis": "said"})
    assert locked.value.code == "in_open_contradiction"
    back = _run(
        state, {"op": "retire", "n": wrong.n, "v": 1, "basis": "inferred", "reason": "wrong link"}
    )
    assert back.after.state == "retired" and "link taken back" in back.line
    assert state.entries[n["cruise"]].version == 1 and state.entries[n["anselm"]].version == 1
    _run(
        state,
        {
            "op": "correct",
            "n": n["cruise"],
            "v": 1,
            "basis": "said",
            "when": "2005",
            "quote": "I mixed it up: the cruise to the Skerry Deeps was in 2005.",
        },
        turn=TURN_C7,
    )


def test_a_link_that_something_supports_is_not_taken_back_without_the_person() -> None:
    state, september, june = _two_weddings()
    link = _run(
        state,
        {
            "op": "contradict",
            "a": september.after.n,
            "b": june.after.n,
            "text": "September against June 2008.",
        },
    ).after
    with pytest.raises(Refused) as refused:
        _run(state, {"op": "retire", "n": link.n, "v": 1, "basis": "inferred"})
    assert refused.value.code == "needs_person_words"
    assert (
        _run(state, {"op": "retire", "n": link.n, "v": 1, "basis": "said"}).after.state == "retired"
    )


# ── 5. dates ────────────────────────────────────────────────────────────────


def test_a_lone_from_stands_for_the_whole_month_or_year_that_it_names() -> None:
    """Run 1: 'September 2000' came as from=2000-09 with no `to`; the period was open."""
    state = _state()
    september = _add(
        state,
        "Moved to Harlow Quay for university",
        "University",
        when="September 2000",
        **{"from": "2000-09"},
    ).after
    assert (september.when_from, september.when_to) == (date(2000, 9, 1), date(2000, 9, 30))
    year = _add(state, "Learned to drive", "Childhood", **{"from": "1999"}).after
    assert (year.when_from, year.when_to) == (date(1999, 1, 1), date(1999, 12, 31))
    both = _add(state, "Worked at the survey", "Work", **{"from": "2003", "to": "2007"}).after
    assert both.when_to == date(2007, 12, 31), "an explicit `to` is kept"
    undated = _add(state, "Yellow dog", "Home").after
    assert undated.when_from is None and undated.when_to is None
    moved = _run(
        state,
        {"op": "correct", "n": undated.n, "v": 1, "basis": "said", "from": "2015-06"},
        turn="We had the dog from June 2015.",
    )
    assert (moved.after.when_from, moved.after.when_to) == (date(2015, 6, 1), date(2015, 6, 30))


# ── the words of a correction ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "quote",
    [
        "No, Helka stayed with us in 2012.",
        "Sorry, I got my first bicycle in 1990, not 1989.",
        "Correction: we repainted the house in 2015.",
        "I mixed it up: the cruise was in 2005.",
        "I meant 1990.",
        "It wasn’t 1989.",
        "Non, c'était en 1990.",
        "Désolé, je me suis trompé : 1990.",
        "Nein, das war 1990.",
        "Das war falsch, es war 1990.",
        "Eigentlich war es 1990.",
    ],
)
def test_a_sign_of_a_correction_is_found_in_english_french_and_german(quote: str) -> None:
    assert is_correction(quote)


@pytest.mark.parametrize(
    "quote",
    [
        "Wilma was born at home on Wick Street.",
        "We repainted the house yellow in 2014.",
        "I learned to play the cello in 2021.",
    ],
)
def test_a_plain_statement_is_not_a_correction(quote: str) -> None:
    assert not is_correction(quote)


def test_a_quote_is_found_in_the_message_whatever_the_case_the_spaces_and_the_apostrophes() -> None:
    message = "Sorry,  I got my first bicycle in 1990, not 1989.  I broke my arm."
    assert quote_in_message("sorry, i got my first bicycle in 1990, not 1989", message)
    assert quote_in_message("It wasn’t me", "It wasn't me, said Ada.")
    assert not quote_in_message("I got my first bicycle in 1991", message)
    assert not quote_in_message("Sorry", message), "one word proves nothing"
    assert not quote_in_message("", message)


# ── the scorer ──────────────────────────────────────────────────────────────


def _story() -> dict[str, Any]:
    import json
    from pathlib import Path

    return json.loads(Path(scorer.__file__).with_name("life_story.json").read_text("utf-8"))


def _export(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {"entries": entries}


def _row(
    n: int, title: str, start: str | None = None, end: str | None = None, **more: Any
) -> dict[str, Any]:
    return {
        "n": n,
        "kind": "entry",
        "state": "active",
        "title": title,
        "text": "",
        "when_text": "",
        "when_from": start,
        "when_to": end,
        "people": [],
        "places": [],
        "links": [],
        **more,
    }


def test_the_scorer_judges_the_entry_that_the_title_names_not_one_that_mentions_the_words() -> None:
    """Run 2, fact p15: the Dorrit entry holds 'university' and 'Harlow' in its text and came first."""
    story = _story()
    fact = next(f for f in story["facts"] if f["id"] == "p15")
    dorrit = _row(
        1,
        "Shared a flat with Dorrit in my first year",
        text="In my first year (at university, Harlow Quay, starting September 2000) I shared a flat.",
    )
    move = _row(2, "Moved to Harlow Quay for university", "2000-09-01", "2000-09-30")
    only = {**story, "facts": [fact], "corrections": [], "contradictions": []}
    assert scorer.score(only, _export([dorrit, move]))["dates"]["wrong"] == []


def test_a_statement_with_no_date_has_no_date_to_match_and_a_date_on_its_entry_is_invented() -> (
    None
):
    story = _story()
    for fact_id in ("p16", "p17"):
        fact = next(f for f in story["facts"] if f["id"] == fact_id)
        assert fact["from"] is None and fact["to"] is None, fact_id
    p17 = next(f for f in story["facts"] if f["id"] == "p17")
    only = {**story, "facts": [p17], "corrections": [], "contradictions": []}
    plain = scorer.score(only, _export([_row(1, "Shared a flat with Dorrit")]))
    assert plain["dates"]["wrong"] == [] and plain["invented"]["dates_without_a_statement"] == []
    guessed = scorer.score(
        only, _export([_row(1, "Shared a flat with Dorrit", "2000-01-01", "2000-12-31")])
    )
    assert guessed["invented"]["dates_without_a_statement"] == [1]


def test_a_year_for_a_summer_is_coarse_but_true_and_a_wrong_year_is_wrong() -> None:
    story = _story()
    fact = next(f for f in story["facts"] if f["id"] == "p04")
    only = {**story, "facts": [fact], "corrections": [], "contradictions": []}
    year = scorer.score(only, _export([_row(1, "Moved to Brookfield", "1988-01-01", "1988-12-31")]))
    assert year["dates"]["wrong"] == [] and year["dates"]["coarse"] == ["p04"]
    wrong = scorer.score(
        only, _export([_row(1, "Moved to Brookfield", "1989-01-01", "1989-12-31")])
    )
    assert wrong["dates"]["wrong"] == ["p04"]
    long = scorer.score(only, _export([_row(1, "Moved to Brookfield", "1985-01-01", "1990-12-31")]))
    assert long["dates"]["wrong"] == ["p04"], "a span of years is not a coarse year"


def test_a_contradiction_is_kept_whatever_the_order_of_the_statements_and_of_the_links() -> None:
    story = _story()
    pair = next(c for c in story["contradictions"] if c["id"] == "x1")
    only = {**story, "facts": [], "corrections": [], "contradictions": [pair]}
    june = _row(7, "Married in June 2008")
    september = _row(3, "Married in September 2008")
    for links in ([3, 7], [7, 3]):
        link = {
            "n": 9,
            "kind": "contradiction",
            "state": "active",
            "links": links,
            "title": "",
            "text": "",
        }
        for rows in ([june, september, link], [september, june, link]):
            assert scorer.score(only, _export(rows))["contradictions"]["kept"] == 1
    assert scorer.score(only, _export([june, september]))["contradictions"]["kept"] == 0


def test_a_contradiction_that_the_answer_names_but_the_outline_lacks_is_counted_apart() -> None:
    story = _story()
    pair = next(c for c in story["contradictions"] if c["id"] == "x1")
    only = {**story, "facts": [], "corrections": [], "contradictions": [pair]}
    report = scorer.score(
        only, _export([_row(3, "Married in September 2008"), _row(7, "Married in June 2008")])
    )
    told = "You said you married in June 2008, and before that you married in September 2008. Which is right?"
    quiet = "Added the wedding in June 2008."
    assert scorer.noticed_not_recorded(only, report, [quiet, told]) == ["x1"]
    assert scorer.noticed_not_recorded(only, report, [quiet]) == []
    kept = {"contradictions": {"lost": []}}
    assert scorer.noticed_not_recorded(only, kept, [told]) == []
