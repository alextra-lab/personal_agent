"""FRE-2011: the rule of the facts check, on the 20 fixtures of the study of FRE-2009 and on synthetic cases.

The fixtures hold the stored probabilities of the decision judge for the passages 1 to 3. No model is called.
The passages of the study are other people's pages, so they are not in the repository.
"""

from __future__ import annotations

import pytest

from personal_agent.fact_check.rule import Limits, Reading, needs_loop, raw_red, verdict
from personal_agent.fact_check.typerule import tolerant
from tests.personal_agent.fact_check.fixtures_data import FIXTURES


def _reads(probs: list[tuple[float, float, float]]) -> list[Reading]:
    return [Reading(*p) for p in probs]


@pytest.mark.parametrize("fx", FIXTURES, ids=[str(f["id"]) for f in FIXTURES])
def test_the_20_fixtures_at_the_thresholds_of_the_study(fx: dict[str, object]) -> None:
    """0.9 and 0.9 give the verdicts of the study (red is called wrong here)."""
    reads = _reads(fx["probs"])  # type: ignore[arg-type]
    assert verdict(str(fx["statement"]), reads, (), Limits(0.9, 0.9)) == fx["at_09"]


@pytest.mark.parametrize("fx", FIXTURES, ids=[str(f["id"]) for f in FIXTURES])
def test_the_20_fixtures_at_the_default_thresholds(fx: dict[str, object]) -> None:
    """0.5 against and 0.9 for (the default of FRE-2011) on the same fixtures."""
    reads = _reads(fx["probs"])  # type: ignore[arg-type]
    assert verdict(str(fx["statement"]), reads, (), Limits()) == fx["at_05"]


def test_the_fixture_set_covers_every_verdict_but_no_source() -> None:
    """The 20 fixtures give wrong, values_differ, confirmed and unclear."""
    assert {f["at_05"] for f in FIXTURES} == {"wrong", "values_differ", "confirmed", "unclear"}
    assert len(FIXTURES) == 20


def test_the_type_rule_matches_the_label_of_every_fixture() -> None:
    """A fixture with values_differ holds a tolerant statement, and no other one does."""
    for fx in FIXTURES:
        assert (fx["at_09"] == "values_differ") == tolerant(str(fx["statement"]))


def test_the_default_limits_are_half_against_and_nine_tenths_for() -> None:
    """The coordinator's default: 0.5 against, 0.9 for."""
    assert Limits() == Limits(against=0.5, support=0.9)


def test_the_two_thresholds_change_the_verdict() -> None:
    """Two passages at 0.6 vote against with 0.5, and not with 0.9."""
    reads = [Reading(0.1, 0.6, 0.3), Reading(0.1, 0.6, 0.3), Reading(0.0, 0.0, 1.0)]
    assert verdict("The tower is in Paris.", reads, (), Limits(0.5, 0.9)) == "wrong"
    assert verdict("The tower is in Paris.", reads, (), Limits(0.9, 0.9)) == "unclear"


def test_one_supporting_passage_stops_the_red() -> None:
    """Two against and one for: not wrong."""
    reads = [Reading(0.0, 1.0, 0.0), Reading(0.0, 1.0, 0.0), Reading(0.95, 0.0, 0.05)]
    assert not raw_red(reads, Limits())
    assert verdict("Paris is in France.", reads) == "unclear"


def test_the_safe_loop_removes_a_red_when_passage_5_supports() -> None:
    """A red that the type rule lets through: passage 5 with supported >= 0.9 removes it."""
    first = [Reading(0.0, 1.0, 0.0), Reading(0.0, 1.0, 0.0), Reading(0.0, 1.0, 0.0)]
    statement = "The tower opened in 1889."
    assert needs_loop(statement, first, Limits())
    more = [Reading(0.0, 0.0, 1.0), Reading(0.97, 0.0, 0.03), Reading(0.0, 1.0, 0.0)]
    assert verdict(statement, first, more) == "unclear"
    assert verdict(statement, first, [Reading(0.0, 1.0, 0.0)] * 3) == "wrong"


def test_the_safe_loop_can_never_create_a_red() -> None:
    """Passages 4 to 6 that contradict change nothing when the first three are not red."""
    first = [Reading(0.95, 0.0, 0.05), Reading(0.0, 0.0, 1.0), Reading(0.0, 0.0, 1.0)]
    statement = "The tower opened in 1889."
    assert not needs_loop(statement, first, Limits())
    assert verdict(statement, first, [Reading(0.0, 1.0, 0.0)] * 3) == "confirmed"


def test_a_tolerant_statement_is_never_wrong_and_needs_no_loop() -> None:
    """The type rule: roughly 20 minutes gives values_differ, and the loop does not run."""
    first = [Reading(0.0, 1.0, 0.0)] * 3
    statement = "It takes roughly 20 minutes per 500 g."
    assert tolerant(statement)
    assert not needs_loop(statement, first, Limits())
    assert verdict(statement, first, [Reading(0.99, 0.0, 0.01)] * 3) == "values_differ"


def test_no_passage_is_no_source_and_the_other_verdicts_need_a_passage() -> None:
    """Nothing found gives no_source. One passage cannot make a red."""
    assert verdict("Paris is in France.", []) == "no_source"
    assert verdict("Paris is in Spain.", [Reading(0.0, 1.0, 0.0)]) == "unclear"
    assert verdict("Paris is in France.", [Reading(0.99, 0.0, 0.01)]) == "confirmed"


def test_every_verdict_of_the_contract_can_be_reached() -> None:
    """confirmed, wrong, unclear, values_differ and no_source all come out of the rule."""
    got = {
        verdict("A is B.", []),
        verdict("A is B.", [Reading(1, 0, 0)]),
        verdict("A is B.", [Reading(0, 1, 0)] * 2),
        verdict("A is about 5 km from B.", [Reading(0, 1, 0)] * 2),
        verdict("A is B.", [Reading(0, 0, 1)]),
    }
    assert got == {"no_source", "confirmed", "wrong", "values_differ", "unclear"}


@pytest.mark.parametrize(
    "text",
    [
        "AA cells hold 2,000–3,000 mAh.",
        "It costs 0,5 à 1,5 kg.",
        "Bake at 60 to 70°C.",
        "It takes roughly 1 hour and 15 minutes.",
        "La vitesse est d'environ 930 mètres.",
        "Neapolitan pizza dough should rest 24 hours.",
        "Il mesure entre 64 et 75 mètres.",
    ],
)
def test_the_type_rule_marks_a_quantity_with_a_tolerance(text: str) -> None:
    """The examples of the study."""
    assert tolerant(text)


@pytest.mark.parametrize(
    "text",
    [
        "The match ended 2.5–2.5.",
        "La garantie est prévue à l'article L217-4 du Code.",
        "Built between 1698 and 1705.",
        "Support ends in April 2029.",
        "The tower is 746 feet tall.",
        "The bridge was built from 1882 to 1884.",
    ],
)
def test_the_type_rule_leaves_exact_statements_alone(text: str) -> None:
    """A score, an article number, a range of years and an exact value are not tolerant."""
    assert not tolerant(text)
