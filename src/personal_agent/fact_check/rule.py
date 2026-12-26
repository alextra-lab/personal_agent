"""The thresholds and the verdict of one statement (FRE-2011).

Ported from ``candidate/rule.py`` of the study of FRE-2009. The judge gives, for one passage and one
statement, a probability for ``supported``, ``contradicted`` and ``not_settled``. A passage counts as a
vote only at a threshold: ``against`` for ``contradicted`` and ``support`` for ``supported``. The defaults are
0.5 and 0.9 (FRE-2011); the study of FRE-2009 used 0.9 for both and found the two settings alike on round 1.
Both are settings (``fact_check_against``, ``fact_check_for``), so another judge needs no code change. The
passages come from different sites.

* about to turn red: at least two of the first three passages have ``contradicted`` >= ``against``, and none
  has ``supported`` >= ``support``.
* the type rule: a tolerant statement never turns red. It gets ``values_differ``.
* the safe loop: for a statement that is still about to turn red, three more passages of other sites. One of
  them with ``supported`` >= ``support`` removes the red. They can never create a red.
* ``confirmed``: one of the first three passages has ``supported`` >= ``support`` and none has
  ``contradicted`` >= ``against``.
* ``no_source``: nothing was found. Everything else is ``unclear``.

The thresholds were chosen after round 1 of the study had been seen, and the whole chain was never run on new
answers. It is an aid, not a verdict.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from personal_agent.fact_check.typerule import tolerant

Verdict = Literal["confirmed", "wrong", "unclear", "values_differ", "no_source"]
VERDICTS: tuple[Verdict, ...] = ("confirmed", "wrong", "unclear", "values_differ", "no_source")


@dataclass(frozen=True)
class Limits:
    """The two thresholds of the judge.

    Attributes:
        against: A passage with ``contradicted`` at this value or more votes against the statement.
        support: A passage with ``supported`` at this value or more votes for it.
    """

    against: float = 0.5
    support: float = 0.9


@dataclass(frozen=True)
class Reading:
    """The probabilities of the judge for one passage.

    Attributes:
        supported: The passage says that the statement is true.
        contradicted: The passage shows that the statement is false.
        not_settled: The passage does not decide.
    """

    supported: float
    contradicted: float
    not_settled: float


def against(readings: Sequence[Reading], limits: Limits) -> int:
    """Count the passages that vote against the statement."""
    return sum(r.contradicted >= limits.against for r in readings)


def supports(readings: Sequence[Reading], limits: Limits) -> int:
    """Count the passages that vote for the statement."""
    return sum(r.supported >= limits.support for r in readings)


def raw_red(first: Sequence[Reading], limits: Limits) -> bool:
    """Return whether the first passages make the statement about to turn red."""
    return against(first, limits) >= 2 and not supports(first, limits)


def needs_loop(statement: str, first: Sequence[Reading], limits: Limits) -> bool:
    """Return whether the safe loop must read passages 4 to 6 (a red that the type rule lets through)."""
    return raw_red(first, limits) and not tolerant(statement)


def verdict(
    statement: str,
    first: Sequence[Reading],
    more: Sequence[Reading] = (),
    limits: Limits = Limits(),  # noqa: B008 - frozen, so a shared default is safe
) -> Verdict:
    """Decide the verdict of one statement.

    Args:
        statement: The statement.
        first: The readings of the first three passages, one for each site, in order. Empty when no
            passage was found.
        more: The readings of passages 4 to 6. Needed only when :func:`needs_loop` is true.
        limits: The thresholds of the judge.

    Returns:
        The verdict. ``no_source`` only when ``first`` is empty.
    """
    if not first:
        return "no_source"
    if raw_red(first, limits):
        if tolerant(statement):
            return "values_differ"
        return "unclear" if supports(more, limits) else "wrong"
    if supports(first, limits) >= 1 and not against(first, limits):
        return "confirmed"
    return "unclear"
