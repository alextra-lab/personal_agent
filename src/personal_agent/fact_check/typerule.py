"""The type rule: a statement with a quantity that has a tolerance never turns red (FRE-2011).

Ported from the study of FRE-2009 (``referee/typerule.py``). A statement is tolerant when it holds
a) a number after "about", "roughly", "environ" and the like, b) a range of numbers (not of years), or
c) a habit word ("typically", "should", "general rule") with a number and a unit. For such a statement
the sources may differ without one of them being wrong, so the result is ``values_differ``: "sources
give different values".

The rule was written after the data of the study had been seen. Its score on the old rounds is a fit,
not a test. It hides some real errors (for example a wrong amount after "environ").
"""

from __future__ import annotations

import re

NUM = r"[$€£~]?\d[\d.,]*(?:\s?\d{3})*"
YEAR = r"(?:1[0-9]{3}|20[0-9]{2})"
ABOUT = re.compile(
    rf"(?:\b(?:about|around|approximately|roughly|nearly|almost|some|circa|estimated|environ|près de|presque|approximativement|autour de|à peu près)\b(?:\s+\w+){{0,2}}?\s+|~\s?)(?!{YEAR}\b(?!\s*\w*(?:m|km|kg|hours|heures|people|mm|wires)\b))(?:{NUM}|half|one|two|three|une?|deux|trois)",
    re.I,
)
RANGE = re.compile(
    rf"(?<![\w/.-])({NUM})\s*(?:%|°?[CF]|[a-zA-Z€$]{{1,8}})?\s*(?:–|-|—|\bto\b|\bà\b|\bet\b|\band\b)\s*({NUM})",
    re.I,
)
HABIT = re.compile(
    r"\b(typical(?:ly)?|usual(?:ly)?|general(?:ly)?|commonly|normally|on average|should|recommended|rule|most|often|standard|en général|généralement|habituellement|il faut|demande|recommandé|courant)\b",
    re.I,
)
UNIT = re.compile(
    r"\d\s*(?:°|%|h\d|(?:mm|cm|m|km|metres?|meters?|mètres?|feet|inch(?:es)?|kg|g|grams?|grammes?|tonnes?|tons?|ml|cl|l|lit(?:re|er)s?|cups?|tea|table|psi|bar|kwh|wh|mah|watts?|w|volts?|v|hours?|heures?|h|minutes?|min|seconds?|secondes?|days?|jours?|weeks?|semaines?|months?|mois|mg|knots?|km/h|mph|mhz|ghz)\b)",
    re.I,
)


def year_range(m: re.Match[str]) -> bool:
    """Return whether both ends of a matched range are years."""
    a, b = (re.sub(r"\D", "", x) for x in m.groups())
    return all(len(x) == 4 and 1000 <= int(x) <= 2099 for x in (a, b))


def num(x: str) -> float:
    """Read a number in the English or the French form; 0.0 when there is none."""
    x = re.sub(r"[^\d.,]", "", x).strip(".,")
    x = re.sub(r"[.,](?=\d{3}(?!\d))", "", x).replace(",", ".")
    try:
        return float(x)
    except ValueError:
        return 0.0


def lower(m: re.Match[str]) -> bool:
    """Return whether the first end of a matched range is below the second."""
    return num(m[1]) < num(m[2])  # a range goes up; a score 2.5-2.5 or 2-1 does not


def tolerant(s: str) -> bool:
    """Return whether the statement gives a quantity with a tolerance.

    Args:
        s: The statement.

    Returns:
        ``True`` when the statement may never turn red.
    """
    if ABOUT.search(s):
        return True
    for m in RANGE.finditer(s):
        joined = re.search(r"\b(and|et)\b", m[0])
        between = re.search(r"\b(between|entre)\b", s[: m.start()], re.I)
        if (
            not year_range(m)
            and lower(m)
            and (not joined or between)
            and not re.search(r"\b(from|de|du)\s*$", s[: m.start()], re.I)
        ):
            return True
    return bool(HABIT.search(s) and UNIT.search(s))
