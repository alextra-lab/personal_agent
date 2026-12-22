"""FRE-1884: place proximity is a bounded tie-breaker of the recall order, never a relevance term."""

from __future__ import annotations

import pytest

from personal_agent.memory.place_proximity import (
    PROXIMITY_WEIGHT,
    adjust_scores,
    proximity,
    reorder_by_proximity,
)


def test_a_strong_far_memory_stays_above_a_weak_near_one() -> None:
    """The case that the cue must never break: relevance first."""
    scores = {"far_strong": 0.9, "near_weak": 0.2}
    distances = {"far_strong": 5000.0, "near_weak": 0.0}

    assert reorder_by_proximity(["far_strong", "near_weak"], scores, distances) == [
        "far_strong",
        "near_weak",
    ]


def test_a_near_memory_wins_only_when_relevance_is_close() -> None:
    scores = {"a": 0.50, "b": 0.49, "c": 0.10}
    distances = {"a": 5000.0, "b": 0.0, "c": 0.0}

    assert reorder_by_proximity(["a", "b", "c"], scores, distances) == ["b", "a", "c"]


def test_the_gain_never_exceeds_the_weight_times_the_score_range() -> None:
    scores = {"a": 1.0, "b": 0.0}
    gains = adjust_scores(["a", "b"], scores, {"b": 0.0})

    assert gains["a"] == 1.0
    assert gains["b"] == pytest.approx(PROXIMITY_WEIGHT * 1.0)
    assert gains["b"] < gains["a"]


def test_a_memory_just_outside_the_margin_does_not_pass() -> None:
    scores = {"a": 0.80, "b": 0.74}  # range 0.06, margin 0.003: b cannot pass a by 0.06
    assert reorder_by_proximity(["a", "b"], scores, {"b": 0.0}) == ["a", "b"]


def test_no_distance_gives_the_incoming_order_and_the_incoming_scores() -> None:
    ids = ["x", "y", "z"]
    scores = {"x": 0.3, "y": 0.9, "z": 0.5}

    assert reorder_by_proximity(ids, scores, {}) == ids
    assert reorder_by_proximity(ids, scores, {"other": 1.0}) == ids
    assert adjust_scores(ids, scores, {}) == scores


def test_the_result_holds_exactly_the_incoming_ids() -> None:
    ids = ["a", "b", "c", "d"]
    out = reorder_by_proximity(ids, {"a": 0.4, "b": 0.41, "c": 0.42}, {"a": 0.0, "d": 1.0})

    assert sorted(out) == sorted(ids)
    assert len(out) == len(ids)


def test_equal_scores_are_tied_by_proximity_then_by_incoming_order() -> None:
    scores = {"a": 0.5, "b": 0.5, "c": 0.5}

    assert reorder_by_proximity(["a", "b", "c"], scores, {"c": 0.0}) == ["c", "a", "b"]
    assert reorder_by_proximity(["a", "b", "c"], scores, {"a": 3.0, "b": 3.0, "c": 3.0}) == [
        "a",
        "b",
        "c",
    ]


def test_proximity_falls_with_distance_and_stays_positive() -> None:
    assert proximity(0.0) == 1.0
    assert proximity(10.0) > proximity(100.0) > proximity(1000.0) > 0.0
    assert proximity(-5.0) == 1.0
