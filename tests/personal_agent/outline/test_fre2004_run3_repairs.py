"""FRE-2004: the repairs after the third to fifth runs of the driver. Invented data only.

The faults that the runs showed, each with the exact call of the model (the words are invented):

* run 4, conversation 2 turn 12: ``correct`` with ``when`` 1990 left ``to`` at 1989-12-31 ("from is after
  to"), and with an empty ``to`` it left the end empty: half of the old range, half of the new one.
* run 3, conversation 1 turn 4 (k3): ``when`` 2012 and ``to`` 2012 left ``from`` at 2011.
* run 3, p18 and p34: a refused operation was not sent again, and the person's words were lost.
* run 3 and run 4, x3, x4: a pair that the near hint named was told to the person and recorded nowhere.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from scripts.eval.fre2004_outline import score as scorer

from personal_agent.outline import render
from personal_agent.outline.engine import Applied, OutlineState, Refused, apply_op
from personal_agent.outline.model import parse_op
from personal_agent.outline.periods import read_when, resolve_period
from personal_agent.tools.outline import _with_sent

SORRY_BICYCLE = "Sorry, I got my first bicycle in 1990, not 1989."
HELKA_TURN = "No, Helka stayed with us in 2012, the year after we bought the house."
CRUISE_TURN = "I mixed it up: the cruise to the Skerry Deeps was in 2005."


def _state(turn: str | None = None) -> OutlineState:
    return OutlineState(uuid4(), [], 1, turn_text=turn)


def _run(state: OutlineState, raw: dict[str, Any], turn: str | None = None) -> Applied:
    if turn is not None:
        state.turn_text = turn
    return apply_op(
        state, parse_op({"reason": "the person said it", "basis": "said", **raw}, 0), "assistant"
    )  # type: ignore[arg-type]


def _add(state: OutlineState, title: str, section: str = "Life", **more: Any) -> Applied:
    return _run(state, {"op": "add", "section": section, "title": title, **more})


# ── the whole range, never half of the old one ──────────────────────────────


def test_run_4_a_correction_with_when_and_from_and_an_empty_to_sets_the_whole_year() -> None:
    state = _state()
    bicycle = _add(state, "First bicycle", when="1989", **{"from": "1989", "to": "1989"}).after
    done = _run(
        state,
        {
            "op": "correct",
            "from": "1990",
            "n": bicycle.n,
            "quote": SORRY_BICYCLE,
            "text": "Got my first bicycle.",
            "title": "Got my first bicycle",
            "to": "",
            "v": 1,
            "when": "1990",
        },
        turn=f"{SORRY_BICYCLE} I broke my arm falling off a garden wall in 1990.",
    )
    assert (done.after.when_text, done.after.when_from, done.after.when_to) == (
        "1990",
        date(1990, 1, 1),
        date(1990, 12, 31),
    )
    assert "to 1989-12-31 -> 1990-12-31" in done.line and "none" not in done.line.split("to ")[-1]


def test_run_4_the_first_try_of_the_same_turn_no_longer_fails_with_from_after_to() -> None:
    """The model sent when 1990 and from 1990, and no `to`: the old end 1989-12-31 stayed."""
    state = _state()
    bicycle = _add(state, "First bicycle", when="1989", **{"from": "1989", "to": "1989"}).after
    done = _run(
        state,
        {
            "op": "correct",
            "n": bicycle.n,
            "v": 1,
            "when": "1990",
            "from": "1990",
            "title": "Got my first bicycle in 1990",
            "text": "Got my first bicycle.",
            "quote": SORRY_BICYCLE,
        },
        turn=SORRY_BICYCLE,
    )
    assert (done.after.when_from, done.after.when_to) == (date(1990, 1, 1), date(1990, 12, 31))


def test_run_3_k3_when_and_to_only_do_not_leave_the_old_from() -> None:
    state = _state()
    helka = _add(
        state,
        "Helka stayed with us for a month",
        section="Family",
        when="in 2011",
        **{"from": "2011", "to": "2011"},
    ).after
    done = _run(
        state,
        {
            "op": "correct",
            "n": helka.n,
            "v": 1,
            "quote": "No, Helka stayed with us in 2012",
            "to": "2012",
            "when": "in 2012",
        },
        turn=HELKA_TURN,
    )
    assert (done.after.when_from, done.after.when_to) == (date(2012, 1, 1), date(2012, 12, 31))


def test_the_model_needs_no_from_and_to_at_all() -> None:
    state = _state()
    cruise = _add(state, "Research cruise to the Skerry Deeps", when="in 2004").after
    assert (cruise.when_from, cruise.when_to) == (date(2004, 1, 1), date(2004, 12, 31))
    fixed = _run(
        state,
        {"op": "correct", "n": cruise.n, "v": 1, "when": "2005", "quote": CRUISE_TURN},
        turn=CRUISE_TURN,
    )
    assert (fixed.after.when_from, fixed.after.when_to) == (date(2005, 1, 1), date(2005, 12, 31))
    assert "from 2004-01-01 -> 2005-01-01" in fixed.line


def test_when_that_cannot_be_read_empties_the_range_and_the_entry_keeps_the_words() -> None:
    state = _state()
    job = _add(state, "Aquarium job", when="2001", **{"from": "2001", "to": "2001"}).after
    done = _run(
        state,
        {
            "op": "correct",
            "n": job.n,
            "v": 1,
            "when": "about two months (year not given)",
            "quote": "No, the aquarium job lasted about two months, not a year.",
        },
        turn="No, the aquarium job lasted about two months, not a year.",
    )
    assert done.after.when_text == "about two months (year not given)"
    assert (done.after.when_from, done.after.when_to) == (None, None)
    assert done.notes and "empty" in done.notes[0]


def test_a_lone_to_with_words_that_hold_a_start_takes_the_start_from_the_words() -> None:
    assert resolve_period("March 2003 to June 2005", None, None) == (
        date(2003, 3, 1),
        date(2005, 6, 30),
    )
    assert resolve_period("", None, (date(2012, 1, 1), date(2012, 12, 31))) == (
        None,
        date(2012, 12, 31),
    )
    assert resolve_period("", None, None) is None


@pytest.mark.parametrize(
    ("words", "first", "last"),
    [
        ("about 1987", date(1987, 1, 1), date(1987, 12, 31)),
        ("in 2012", date(2012, 1, 1), date(2012, 12, 31)),
        ("summer 1988", date(1988, 6, 1), date(1988, 8, 31)),
        ("été 1988", date(1988, 6, 1), date(1988, 8, 31)),
        ("im Sommer 1988", date(1988, 6, 1), date(1988, 8, 31)),
        ("winter 1999", date(1999, 12, 1), date(2000, 2, 29)),
        ("2003-2007", date(2003, 1, 1), date(2007, 12, 31)),
        ("2003–2007", date(2003, 1, 1), date(2007, 12, 31)),
        ("from March 2003 to June 2005", date(2003, 3, 1), date(2005, 6, 30)),
        ("entre mars 2001 et mai 2003", date(2001, 3, 1), date(2003, 5, 31)),
        ("June 2008", date(2008, 6, 1), date(2008, 6, 30)),
        ("juin 2008", date(2008, 6, 1), date(2008, 6, 30)),
        ("Juni 2008", date(2008, 6, 1), date(2008, 6, 30)),
        ("septembre 1993", date(1993, 9, 1), date(1993, 9, 30)),
        ("15 June 2008", date(2008, 6, 15), date(2008, 6, 15)),
        ("2008-06", date(2008, 6, 1), date(2008, 6, 30)),
        ("the 1980s", date(1980, 1, 1), date(1989, 12, 31)),
        ("2011 (the year before Helka stayed)", date(2011, 1, 1), date(2011, 12, 31)),
        ("summer 2001 – October 2001", date(2001, 6, 1), date(2001, 10, 31)),
    ],
)
def test_the_words_of_the_person_give_year_month_season_or_range(
    words: str, first: date, last: date
) -> None:
    assert read_when(words) == (first, last)


@pytest.mark.parametrize(
    "words",
    [
        "",
        "now",
        "about two months (year not given)",
        "in October",
        "my first year",
        "1999 and 2001",
        "1999, 2001",
    ],
)
def test_words_that_name_no_single_period_give_none(words: str) -> None:
    assert read_when(words) is None


def test_a_from_that_is_not_a_date_but_a_year_in_words_is_read() -> None:
    state = _state()
    entry = _add(state, "Moved", **{"from": "in 2012"}).after
    assert (entry.when_from, entry.when_to) == (date(2012, 1, 1), date(2012, 12, 31))
    with pytest.raises(Exception, match="from must be"):
        parse_op({"op": "add", "section": "S", "title": "T", "from": "long ago", "reason": "r"}, 0)


# ── a refused operation: the words of the person stay in the result ─────────


def test_a_refused_result_repeats_what_was_sent_and_names_an_unreadable_operation() -> None:
    sent = [
        {"op": "add", "section": "Education", "text": "I studied marine biology.", "reason": "r"},
        {"op": "add", "section": "Home", "title": "Bought the house", "reason": "r"},
    ]
    refused = _with_sent(
        {"i": 0, "op": "", "ok": False, "code": "invalid", "message": "title is required"}, sent
    )
    assert refused["op"] == "add"
    assert refused["sent"] == sent[0], "the text of the person is in the result"
    applied = {"i": 1, "op": "add", "ok": True, "n": 5, "line": "#5 added"}
    assert _with_sent(dict(applied), sent) == applied, "an applied result stays short"
    long = [{"op": "add", "text": "x" * 4000}]
    cut = _with_sent({"i": 0, "op": "add", "ok": False, "code": "invalid", "message": "m"}, long)
    assert isinstance(cut["sent"], str) and len(cut["sent"]) < 1600 and cut["sent"].endswith("...")
    assert json.loads(json.dumps(refused)) == refused


def test_run_3_p34_a_later_event_of_a_disputed_entry_is_pointed_to_its_own_entry() -> None:
    state = _state("My father Anselm retired in 2018.")
    ferry = _add(
        state,
        "Anselm worked as a ferry pilot",
        text="My father Anselm worked as a ferry pilot.",
        people=["Anselm"],
    ).after
    _run(
        state,
        {
            "op": "contradict",
            "a": ferry.n,
            "title": "Anselm was a customs officer",
            "text": "My father Anselm was a customs officer all his life.",
            "people": ["Anselm"],
        },
    )
    with pytest.raises(Refused) as refused:  # the exact call of the model
        _run(
            state,
            {
                "op": "correct",
                "n": ferry.n,
                "v": 1,
                "text": "Anselm worked as a ferry pilot; he retired in 2018.",
            },
        )
    assert refused.value.code == "in_open_contradiction"
    assert "own entry" in refused.value.message and "add" in refused.value.message
    own = _add(
        state,
        "Anselm retired",
        text="My father Anselm retired in 2018.",
        when="in 2018",
        people=["Anselm"],
    )
    assert own.after.when_from == date(2018, 1, 1)
    assert state.entries[ferry.n].version == 1


def test_run_3_p18_a_new_fact_folded_into_an_entry_is_pointed_to_its_own_entry() -> None:
    state = _state("I had a summer job at the Quay aquarium in 2001.")
    job = _add(
        state,
        "The aquarium job lasted two months",
        text="The aquarium job lasted two months.",
        when="about two months (year not given)",
    ).after
    with pytest.raises(Refused) as refused:  # the exact call of the model
        _run(
            state,
            {
                "op": "correct",
                "n": job.n,
                "v": 1,
                "text": "The aquarium job was a summer job at the Quay aquarium and lasted two months.",
                "to": "2001",
                "when": "in 2001",
            },
        )
    assert refused.value.code == "not_a_correction"
    assert "its own entry" in refused.value.message
    added = _add(state, "Summer job at the Quay aquarium", when="in 2001")
    assert (added.after.when_from, added.after.when_to) == (date(2001, 1, 1), date(2001, 12, 31))


# ── a pair that may disagree is shown at the start of a session ─────────────


def _seagrass() -> tuple[OutlineState, int, int]:
    state = _state()
    project = _add(state, "Seagrass restoration project", section="Work", when="in 2012").after
    trust = _add(
        state,
        "Founded the Seagrass Trust",
        section="Work",
        text="I left teaching to found the Seagrass Trust.",
        when="in 2020",
    )
    return state, project.n, trust.after.n


def test_run_3_the_overview_lists_a_near_pair_with_both_texts_for_the_next_conversation() -> None:
    state, project, trust = _seagrass()
    entries = list(state.entries.values())
    overview = render.overview("My life", entries)
    (pair,) = overview["possible_contradictions"]
    assert (pair["a"], pair["b"]) == (project, trust)
    assert pair["a_says"] == "Seagrass restoration project (in 2012)"
    assert pair["b_says"] == "Founded the Seagrass Trust (in 2020)"
    assert any("has not been asked" in note for note in overview["notes"])
    assert render.possible_export(entries) == [{"a": project, "b": trust}]
    _run(
        state,
        {
            "op": "contradict",
            "a": project,
            "b": trust,
            "text": "Both can be true.",
            "note": "Two projects.",
        },
    )
    assert render.possible_export(list(state.entries.values())) == []


# ── the scorer: possible is a class of its own ──────────────────────────────


def _story() -> dict[str, Any]:
    from pathlib import Path

    return json.loads(Path(scorer.__file__).with_name("life_story.json").read_text("utf-8"))


def _row(n: int, title: str, **more: Any) -> dict[str, Any]:
    return {
        "n": n,
        "kind": "entry",
        "state": "active",
        "title": title,
        "text": "",
        "when_text": "",
        "when_from": None,
        "when_to": None,
        "people": [],
        "places": [],
        "links": [],
        **more,
    }


def test_a_pair_that_the_program_holds_as_possible_is_counted_apart_from_kept_and_lost() -> None:
    story = _story()
    x3 = next(c for c in story["contradictions"] if c["id"] == "x3")
    only = {**story, "facts": [], "corrections": [], "contradictions": [x3]}
    entries = [
        _row(9, "Pellam moved away with his family in 1998"),
        _row(43, "Pellam and I sat the same exams together in 2000"),
    ]
    quiet = scorer.score(only, {"entries": entries})
    assert quiet["contradictions"]["kept"] == 0 and quiet["contradictions"]["possible"] == []
    held = scorer.score(only, {"entries": entries, "possible": [{"a": 9, "b": 43}]})
    assert held["contradictions"]["kept"] == 0, "possible is not kept"
    assert held["contradictions"]["lost"] == ["x3"], "perfect stays false"
    assert held["contradictions"]["possible"] == ["x3"]
    assert held["contradictions"]["possible_pairs"] == {"x3": [[9, 43]]}
    told = [
        "You said Pellam moved away in 1998 and also that you sat the same exams together in 2000."
    ]
    assert scorer.noticed_not_recorded(only, quiet, told) == ["x3"]
    assert scorer.noticed_not_recorded(only, held, told) == [], "recorded as possible, not lost"
