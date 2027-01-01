"""The pattern score of the lab, with its self-check (FRE-2040).

A script scores, never a model. A key fact is a set of patterns, and the answer has the fact
when one pattern matches. Each key carries good and bad samples. ``self_check`` runs them, so
that a pattern that is too loose or too strict shows up before a run.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict


class Pattern(BaseModel):
    """One fact that an answer must hold, as regular expressions.

    Attributes:
        id: A short name.
        any_of: The answer has the fact when one of these matches (case folded).
        good: Samples that must match.
        bad: Samples that must not match.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    any_of: tuple[str, ...]
    good: tuple[str, ...] = ()
    bad: tuple[str, ...] = ()


def squash(text: str) -> str:
    """Collapse white space and fold case, so that a line break cannot hide a match."""
    return re.sub(r"\s+", " ", text).strip().casefold()


def has_fact(answer: str, pattern: Pattern) -> bool:
    """Return whether the answer holds the fact."""
    flat = squash(answer)
    return any(re.search(p, flat, re.IGNORECASE) for p in pattern.any_of)


def share_of_facts(answer: str, patterns: Sequence[Pattern]) -> float:
    """Return the share of the facts that the answer holds, 0.0 for an empty key."""
    if not patterns:
        return 0.0
    return sum(has_fact(answer, p) for p in patterns) / len(patterns)


def self_check(patterns: Iterable[Pattern]) -> list[str]:
    """Run the samples of each pattern.

    Returns:
        One line for each sample that the pattern gets wrong. An empty list means it passes.
    """
    problems: list[str] = []
    for pattern in patterns:
        problems += [
            f"{pattern.id}: a good sample is refused: {s[:60]!r}"
            for s in pattern.good
            if not has_fact(s, pattern)
        ]
        problems += [
            f"{pattern.id}: a bad sample passes: {s[:60]!r}"
            for s in pattern.bad
            if has_fact(s, pattern)
        ]
        if not pattern.good:
            problems.append(f"{pattern.id}: no good sample")
    return problems


def contains_squashed(text: str, piece: str) -> bool:
    """Return whether ``piece`` stands in ``text`` when both are squashed."""
    return squash(piece) in squash(text)
