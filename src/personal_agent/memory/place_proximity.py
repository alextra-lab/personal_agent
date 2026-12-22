"""Place proximity as a bounded tie-breaker of the recall order (FRE-1884, ADR-0035 P2).

ADR-0035 P2 makes the place of a memory "a retrieval cue on par with recency and entity
matching". The cue must never outrank relevance. A memory that the reranker found relevant
must not fall below an irrelevant one only because the irrelevant one was formed nearby.

The rule, in one sentence: a nearby memory gains at most :data:`PROXIMITY_WEIGHT` of the score
range of the set. It can pass a memory whose score is within that margin. It cannot pass a
memory that is further ahead.

This module is pure. It reorders; it never admits and never drops. The relevance gate of
the consumers reads the reranker score, which this module does not change.

Why 5 percent: the reranker scores of one recall spread over most of the unit range, and the
fused-rank fallback spreads evenly over the set. At 5 percent a nearby memory passes the
neighbours within 5 percent of the range and no more. With the rank fallback and a set of
ten, that is at most one position. Measured on the real recall tests: see the pull request.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Final

#: The largest gain that proximity can give, as a share of the score range of the set.
PROXIMITY_WEIGHT: Final = 0.05

#: Distance, in km, at which proximity is 1/e (about 0.37). A memory formed in the same town
#: counts fully. A memory formed in the next region counts for a third. Another country
#: counts for nothing.
PROXIMITY_SCALE_KM: Final = 50.0


def proximity(distance_km: float) -> float:
    """Return how near a memory is, from 1.0 (same spot) towards 0.0 (far).

    Args:
        distance_km: Distance between the place of the turn and the place of the memory.

    Returns:
        A value in ``(0, 1]``.
    """
    return math.exp(-max(distance_km, 0.0) / PROXIMITY_SCALE_KM)


def adjust_scores(
    ids: Sequence[str],
    scores: Mapping[str, float],
    distances_km: Mapping[str, float],
    *,
    weight: float = PROXIMITY_WEIGHT,
) -> dict[str, float]:
    """Return the score of each id plus its bounded proximity gain.

    The gain of one id is ``weight * range * proximity(distance)``, where ``range`` is the
    spread of the scores of ``ids``. An id with no distance gets no gain. With no distance at
    all the scores come back unchanged.

    Args:
        ids: The ids of the set.
        scores: Relevance of each id. An id without a score takes the lowest score of the set.
        distances_km: Distance of each id that has a place.
        weight: Largest gain as a share of the score range of the set.

    Returns:
        The adjusted score of each id of ``ids``.
    """
    present = [scores[i] for i in ids if i in scores]
    if not present:
        return {i: scores.get(i, 0.0) for i in ids}
    floor = min(present)
    span = max(present) - floor
    # A set with one score has no range. Then relevance is a tie, and proximity may break it.
    margin = weight * (span if span > 0 else 1.0)
    return {
        i: scores.get(i, floor)
        + (margin * proximity(distances_km[i]) if i in distances_km else 0.0)
        for i in ids
    }


def reorder_by_proximity(
    ids: Sequence[str],
    scores: Mapping[str, float],
    distances_km: Mapping[str, float],
    *,
    weight: float = PROXIMITY_WEIGHT,
) -> list[str]:
    """Reorder ``ids`` by relevance plus a bounded proximity gain.

    The result holds exactly the ids that came in. Nothing is added and nothing is dropped.
    The sort is stable: items with an equal adjusted score keep their incoming order.

    With no distance at all (the turn has no place, or no memory has one) the incoming order
    is returned unchanged.

    Args:
        ids: The ids in the current order, best first.
        scores: Relevance of each id. An id without a score takes the lowest score of the set.
        distances_km: Distance of each id that has a place. An id without one gets no gain.
        weight: Largest gain as a share of the score range of the set.

    Returns:
        The ids in the new order.
    """
    if not any(i in distances_km for i in ids):
        return list(ids)
    adjusted = adjust_scores(ids, scores, distances_km, weight=weight)
    return sorted(ids, key=lambda i: adjusted[i], reverse=True)
