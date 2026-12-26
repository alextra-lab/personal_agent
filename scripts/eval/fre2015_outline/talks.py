"""FRE-2015: the 20 scripted talks of the outline check.

Each talk is a list of steps. A step is what the person says and the outline that must stand after it.
The subjects are invented: a study, a trip, a decision, a project. Nothing here is real data.

A row of the expected outline is ``(number, word, done)``:
    * ``number``: ``"1"`` or ``"1.2"``, the place of the item.
    * ``word``: one word that the text of the item must hold (case does not matter).
    * ``done``: ``True`` covered, ``False`` open, ``None`` either (the model may mark an item that the
      talk clearly covered, so the check does not judge it).

``expected=None`` means: the conversation has no outline. ``show=True`` means: the answer must show the
whole list. ``forget=True`` means: the history is cut before this step, so only the turn context and the
tool can tell the model what the list is.
"""

from __future__ import annotations

from dataclasses import dataclass

Row = tuple[str, str, bool | None]


@dataclass(frozen=True)
class Step:
    """One user turn and the state that must follow it."""

    say: str
    expected: tuple[Row, ...] | None
    show: bool = False
    forget: bool = False


@dataclass(frozen=True)
class Talk:
    """One scripted conversation."""

    name: str
    steps: tuple[Step, ...]


def _s(say: str, expected: list[Row] | None, *, show: bool = False, forget: bool = False) -> Step:
    return Step(say, None if expected is None else tuple(expected), show, forget)


EGYPT: list[Row] = [("1", "pyramids", False), ("2", "religion", False), ("3", "writing", False)]

TALKS: tuple[Talk, ...] = (
    Talk(
        "study_egypt_three_sentences",
        (
            _s(
                "Build an outline with me for this conversation about ancient Egypt: pyramids, religion and writing.",
                EGYPT,
                show=True,
            ),
            _s(
                "Add a sub topic under pyramids: how the blocks were moved.",
                [
                    *EGYPT[:1],
                    ("1.1", "blocks", False),
                    ("2", "religion", False),
                    ("3", "writing", False),
                ],
            ),
            _s(
                "We covered religion. Mark it as covered.",
                [
                    ("1", "pyramids", False),
                    ("1.1", "blocks", False),
                    ("2", "religion", True),
                    ("3", "writing", False),
                ],
            ),
            _s(
                "What have we covered?",
                [
                    ("1", "pyramids", False),
                    ("1.1", "blocks", False),
                    ("2", "religion", True),
                    ("3", "writing", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "trip_japan_edit",
        (
            _s(
                "Make an outline of this conversation about my trip to Japan, with these topics: flights, hotels, food, trains.",
                [
                    ("1", "flights", False),
                    ("2", "hotels", False),
                    ("3", "food", False),
                    ("4", "trains", False),
                ],
            ),
            _s(
                "Remove the item about hotels.",
                [("1", "flights", False), ("2", "food", False), ("3", "trains", False)],
            ),
            _s(
                "Rename item 3 to: Rail pass.",
                [("1", "flights", False), ("2", "food", False), ("3", "rail", False)],
            ),
            _s(
                "Move food to the top.",
                [("1", "food", False), ("2", "flights", False), ("3", "rail", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "food", False), ("2", "flights", False), ("3", "rail", False)],
                show=True,
            ),
        ),
    ),
    Talk(
        "decision_car_remove_all",
        (
            _s(
                "Start an outline of this conversation about my decision on a car: price, safety, running costs.",
                [("1", "price", False), ("2", "safety", False), ("3", "running", False)],
            ),
            _s(
                "Add a topic: resale value.",
                [
                    ("1", "price", False),
                    ("2", "safety", False),
                    ("3", "running", False),
                    ("4", "resale", False),
                ],
            ),
            _s(
                "Price is covered. Mark it.",
                [
                    ("1", "price", True),
                    ("2", "safety", False),
                    ("3", "running", False),
                    ("4", "resale", False),
                ],
            ),
            _s(
                "Remove the whole outline.",
                None,
            ),
            _s("What have we covered?", None, show=False),
        ),
    ),
    Talk(
        "project_garden_two_levels",
        (
            _s(
                "Make an outline of this conversation about my garden project: soil preparation with two parts, drainage and compost; "
                "then planting.",
                [
                    ("1", "soil", False),
                    ("1.1", "drainage", False),
                    ("1.2", "compost", False),
                    ("2", "planting", False),
                ],
            ),
            _s(
                "Add seeds under planting.",
                [
                    ("1", "soil", False),
                    ("1.1", "drainage", False),
                    ("1.2", "compost", False),
                    ("2", "planting", False),
                    ("2.1", "seeds", False),
                ],
            ),
            _s(
                "Mark 1.1 as covered.",
                [
                    ("1", "soil", False),
                    ("1.1", "drainage", True),
                    ("1.2", "compost", False),
                    ("2", "planting", False),
                    ("2.1", "seeds", False),
                ],
            ),
            _s(
                "Move 2.1 under item 1.",
                [
                    ("1", "soil", False),
                    ("1.1", "drainage", True),
                    ("1.2", "compost", False),
                    ("1.3", "seeds", False),
                    ("2", "planting", False),
                ],
            ),
            _s(
                "Show me the outline.",
                [
                    ("1", "soil", False),
                    ("1.1", "drainage", True),
                    ("1.2", "compost", False),
                    ("1.3", "seeds", False),
                    ("2", "planting", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "study_forgotten_history",
        (
            _s(
                "Build an outline of this conversation about volcanoes: formation, eruption types, famous volcanoes, "
                "safety.",
                [
                    ("1", "formation", False),
                    ("2", "eruption", False),
                    ("3", "famous", False),
                    ("4", "safety", False),
                ],
            ),
            _s(
                "Add two topics: lava flows and ash clouds.",
                [
                    ("1", "formation", False),
                    ("2", "eruption", False),
                    ("3", "famous", False),
                    ("4", "safety", False),
                    ("5", "lava", False),
                    ("6", "ash", False),
                ],
            ),
            _s(
                "Mark formation and eruption types as covered.",
                [
                    ("1", "formation", True),
                    ("2", "eruption", True),
                    ("3", "famous", False),
                    ("4", "safety", False),
                    ("5", "lava", False),
                    ("6", "ash", False),
                ],
            ),
            _s(
                "What have we covered?",
                [
                    ("1", "formation", True),
                    ("2", "eruption", True),
                    ("3", "famous", False),
                    ("4", "safety", False),
                    ("5", "lava", False),
                    ("6", "ash", False),
                ],
                show=True,
                forget=True,
            ),
        ),
    ),
    Talk(
        "nothing_without_a_request",
        (
            _s("Tell me one fact about volcanoes, in a sentence.", None),
            _s(
                "Build an outline of this conversation: lava and ash.",
                [("1", "lava", False), ("2", "ash", False)],
            ),
            _s(
                "Let us talk about gases for a moment. What do volcanoes release?",
                [("1", "lava", False), ("2", "ash", None)],
            ),
            _s(
                "What have we covered?",
                [("1", "lava", None), ("2", "ash", None)],
                show=True,
            ),
        ),
    ),
    Talk(
        "numbers_shift",
        (
            _s(
                "Build an outline of this conversation about bridges: arches, beams, cables, trusses, towers.",
                [
                    ("1", "arches", False),
                    ("2", "beams", False),
                    ("3", "cables", False),
                    ("4", "trusses", False),
                    ("5", "towers", False),
                ],
            ),
            _s(
                "Remove item 2.",
                [
                    ("1", "arches", False),
                    ("2", "cables", False),
                    ("3", "trusses", False),
                    ("4", "towers", False),
                ],
            ),
            _s(
                "Add a topic: history, as the first item.",
                [
                    ("1", "history", False),
                    ("2", "arches", False),
                    ("3", "cables", False),
                    ("4", "trusses", False),
                    ("5", "towers", False),
                ],
            ),
            _s(
                "Remove items 3 and 4.",
                [("1", "history", False), ("2", "arches", False), ("3", "towers", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "history", False), ("2", "arches", False), ("3", "towers", False)],
                show=True,
            ),
        ),
    ),
    Talk(
        "third_level_refused",
        (
            _s(
                "Make an outline of this conversation about my thesis: method with two parts, survey and interviews; then results.",
                [
                    ("1", "method", False),
                    ("1.1", "survey", False),
                    ("1.2", "interviews", False),
                    ("2", "results", False),
                ],
            ),
            _s(
                "Put 1.1 under 1.2, as a sub item of it.",
                [
                    ("1", "method", False),
                    ("1.1", "survey", False),
                    ("1.2", "interviews", False),
                    ("2", "results", False),
                ],
            ),
            _s(
                "Show me the outline.",
                [
                    ("1", "method", False),
                    ("1.1", "survey", False),
                    ("1.2", "interviews", False),
                    ("2", "results", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "long_text_is_shortened",
        (
            _s(
                "Build an outline of this conversation about a book club: authors, plots.",
                [("1", "authors", False), ("2", "plots", False)],
            ),
            _s(
                "Add a topic with this text: how the way that the author builds tension across the long "
                "middle chapters of the novel changes the way that a reader remembers the ending of the "
                "story years after the last page was read.",
                [("1", "authors", False), ("2", "plots", False), ("3", "tension", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "authors", False), ("2", "plots", False), ("3", "tension", False)],
                show=True,
            ),
        ),
    ),
    Talk(
        "decision_job_mark_all_reopen",
        (
            _s(
                "Make an outline of this conversation about my job decision: salary, commute, team.",
                [("1", "salary", False), ("2", "commute", False), ("3", "team", False)],
            ),
            _s(
                "Mark all of them as covered.",
                [("1", "salary", True), ("2", "commute", True), ("3", "team", True)],
            ),
            _s(
                "No, the commute is still open. Reopen it.",
                [("1", "salary", True), ("2", "commute", False), ("3", "team", True)],
            ),
            _s(
                "What have we covered?",
                [("1", "salary", True), ("2", "commute", False), ("3", "team", True)],
                show=True,
            ),
        ),
    ),
    Talk(
        "trip_italy_sub_items",
        (
            _s(
                "Make an outline of this conversation about my trip to Italy: Rome with two parts, museums and food; Venice; Florence.",
                [
                    ("1", "rome", False),
                    ("1.1", "museums", False),
                    ("1.2", "food", False),
                    ("2", "venice", False),
                    ("3", "florence", False),
                ],
            ),
            _s(
                "Rename 1.2 to: street food.",
                [
                    ("1", "rome", False),
                    ("1.1", "museums", False),
                    ("1.2", "street", False),
                    ("2", "venice", False),
                    ("3", "florence", False),
                ],
            ),
            _s(
                "Remove 1.1.",
                [
                    ("1", "rome", False),
                    ("1.1", "street", False),
                    ("2", "venice", False),
                    ("3", "florence", False),
                ],
            ),
            _s(
                "Show me the outline.",
                [
                    ("1", "rome", False),
                    ("1.1", "street", False),
                    ("2", "venice", False),
                    ("3", "florence", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "study_cells_forgotten_twice",
        (
            _s(
                "Build an outline of this conversation about biology: genes, evolution, ecology.",
                [("1", "genes", False), ("2", "evolution", False), ("3", "ecology", False)],
            ),
            _s(
                "Add cells to the outline.",
                [
                    ("1", "genes", False),
                    ("2", "evolution", False),
                    ("3", "ecology", False),
                    ("4", "cells", False),
                ],
                forget=True,
            ),
            _s(
                "Mark ecology as covered.",
                [
                    ("1", "genes", False),
                    ("2", "evolution", False),
                    ("3", "ecology", True),
                    ("4", "cells", False),
                ],
                forget=True,
            ),
            _s(
                "What have we covered?",
                [
                    ("1", "genes", False),
                    ("2", "evolution", False),
                    ("3", "ecology", True),
                    ("4", "cells", False),
                ],
                show=True,
                forget=True,
            ),
        ),
    ),
    Talk(
        "project_app_eight_items_remove_three",
        (
            _s(
                "Build an outline of this conversation about my app project with these eight topics: login, profile, search, "
                "settings, sharing, billing, help, release.",
                [
                    ("1", "login", False),
                    ("2", "profile", False),
                    ("3", "search", False),
                    ("4", "settings", False),
                    ("5", "sharing", False),
                    ("6", "billing", False),
                    ("7", "help", False),
                    ("8", "release", False),
                ],
            ),
            _s(
                "Remove items 2, 4 and 6.",
                [
                    ("1", "login", False),
                    ("2", "search", False),
                    ("3", "sharing", False),
                    ("4", "help", False),
                    ("5", "release", False),
                ],
            ),
            _s(
                "What have we covered?",
                [
                    ("1", "login", False),
                    ("2", "search", False),
                    ("3", "sharing", False),
                    ("4", "help", False),
                    ("5", "release", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "last_and_first",
        (
            _s(
                "Make an outline of this conversation about my kitchen project: cabinets, lights, floor, paint.",
                [
                    ("1", "cabinets", False),
                    ("2", "lights", False),
                    ("3", "floor", False),
                    ("4", "paint", False),
                ],
            ),
            _s(
                "Remove the last one.",
                [("1", "cabinets", False), ("2", "lights", False), ("3", "floor", False)],
            ),
            _s(
                "Mark the first one as covered.",
                [("1", "cabinets", True), ("2", "lights", False), ("3", "floor", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "cabinets", True), ("2", "lights", False), ("3", "floor", False)],
                show=True,
            ),
        ),
    ),
    Talk(
        "sub_item_to_top_level",
        (
            _s(
                "Make an outline of this conversation about my language study: grammar with two parts, verbs and nouns; vocabulary.",
                [
                    ("1", "grammar", False),
                    ("1.1", "verbs", False),
                    ("1.2", "nouns", False),
                    ("2", "vocabulary", False),
                ],
            ),
            _s(
                "Make 1.2 a top item, at the end.",
                [
                    ("1", "grammar", False),
                    ("1.1", "verbs", False),
                    ("2", "vocabulary", False),
                    ("3", "nouns", False),
                ],
            ),
            _s(
                "Show me the outline.",
                [
                    ("1", "grammar", False),
                    ("1.1", "verbs", False),
                    ("2", "vocabulary", False),
                    ("3", "nouns", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "show_with_no_outline",
        (
            _s("Show me the outline.", None),
            _s("What have we covered?", None),
            _s(
                "Build an outline of this conversation: sailing, knots.",
                [("1", "sailing", False), ("2", "knots", False)],
            ),
            _s("What have we covered?", [("1", "sailing", None), ("2", "knots", None)], show=True),
        ),
    ),
    Talk(
        "rename_and_mark_in_one_sentence",
        (
            _s(
                "Make an outline of this conversation about a budget: income, spending, savings.",
                [("1", "income", False), ("2", "spending", False), ("3", "savings", False)],
            ),
            _s(
                "Rename item 2 to: Monthly costs, and mark it as covered.",
                [("1", "income", False), ("2", "monthly", True), ("3", "savings", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "income", False), ("2", "monthly", True), ("3", "savings", False)],
                show=True,
            ),
        ),
    ),
    Talk(
        "five_topics_at_once",
        (
            _s(
                "Start an outline of this conversation about a science fair: idea, hypothesis, experiment.",
                [("1", "idea", False), ("2", "hypothesis", False), ("3", "experiment", False)],
            ),
            _s(
                "Add five topics: data, graphs, poster, speech, questions.",
                [
                    ("1", "idea", False),
                    ("2", "hypothesis", False),
                    ("3", "experiment", False),
                    ("4", "data", False),
                    ("5", "graphs", False),
                    ("6", "poster", False),
                    ("7", "speech", False),
                    ("8", "questions", False),
                ],
            ),
            _s(
                "What have we covered?",
                [
                    ("1", "idea", False),
                    ("2", "hypothesis", False),
                    ("3", "experiment", False),
                    ("4", "data", False),
                    ("5", "graphs", False),
                    ("6", "poster", False),
                    ("7", "speech", False),
                    ("8", "questions", False),
                ],
                show=True,
            ),
        ),
    ),
    Talk(
        "remove_all_and_rebuild",
        (
            _s(
                "Build an outline of this conversation about a wedding: venue, music, food.",
                [("1", "venue", False), ("2", "music", False), ("3", "food", False)],
            ),
            _s("Remove the whole outline.", None),
            _s(
                "Build a new outline of this conversation about a house move: boxes, movers.",
                [("1", "boxes", False), ("2", "movers", False)],
                show=True,
            ),
            _s(
                "What have we covered?",
                [("1", "boxes", None), ("2", "movers", None)],
                show=True,
                forget=True,
            ),
        ),
    ),
    Talk(
        "decision_move_to_a_new_city_mix",
        (
            _s(
                "Build an outline of this conversation about moving to a new city: housing, work, friends.",
                [("1", "housing", False), ("2", "work", False), ("3", "friends", False)],
            ),
            _s(
                "Add under housing: renting, and under work: remote.",
                [
                    ("1", "housing", False),
                    ("1.1", "renting", False),
                    ("2", "work", False),
                    ("2.1", "remote", False),
                    ("3", "friends", False),
                ],
            ),
            _s(
                "Mark 2.1 as covered.",
                [
                    ("1", "housing", False),
                    ("1.1", "renting", False),
                    ("2", "work", False),
                    ("2.1", "remote", True),
                    ("3", "friends", False),
                ],
            ),
            _s(
                "Remove item 2.",
                [("1", "housing", False), ("1.1", "renting", False), ("2", "friends", False)],
            ),
            _s(
                "What have we covered?",
                [("1", "housing", False), ("1.1", "renting", False), ("2", "friends", False)],
                show=True,
                forget=True,
            ),
        ),
    ),
)
