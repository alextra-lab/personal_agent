"""Read a period from the words of the person, and build the whole range of an entry (FRE-2004). No database.

The model writes the time in the words of the person (``when``). The program reads the range from them, so
that the model does not need to send ``from`` and ``to``, and so that a correction never leaves half of the
old range (study of the third run: "when 1989 -> 1990, but to 1989-12-31" and "when 2012, but from 2011").

* :func:`read_when` reads one date or one range: a year, a month, a day, a season, a decade, or two of them
  with a word between ("2003-2007", "from March 2003 to June 2005"), in English, French and German. It
  returns ``None`` when it is not sure: two dates with nothing between them, a month with no year, a
  length ("two months").
* :func:`resolve_period` builds the complete range from ``when``, ``from`` and ``to`` of one operation.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date
from typing import Final

Period = tuple[date, date]

_MONTHS: Final = {
    **{
        name: number
        for number, names in enumerate(
            (
                ("january", "jan", "janvier", "januar"),
                ("february", "feb", "fevrier", "februar"),
                ("march", "mar", "mars", "marz", "maerz"),
                ("april", "apr", "avril"),
                ("may", "mai"),
                ("june", "jun", "juin", "juni"),
                ("july", "jul", "juillet", "juli"),
                ("august", "aug", "aout"),
                ("september", "sep", "sept", "septembre"),
                ("october", "oct", "octobre", "oktober"),
                ("november", "nov", "novembre"),
                ("december", "dec", "decembre", "dezember"),
            ),
            start=1,
        )
        for name in names
    }
}

# (first month, last month, the last month is in the next year)
_SEASONS: Final = {
    "spring": (3, 5, False),
    "printemps": (3, 5, False),
    "fruhling": (3, 5, False),
    "fruhjahr": (3, 5, False),
    "summer": (6, 8, False),
    "ete": (6, 8, False),
    "sommer": (6, 8, False),
    "autumn": (9, 11, False),
    "fall": (9, 11, False),
    "automne": (9, 11, False),
    "herbst": (9, 11, False),
    "winter": (12, 2, True),
    "hiver": (12, 2, True),
}

_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_SEASON_NAMES = "|".join(sorted(_SEASONS, key=len, reverse=True))
_YEAR = r"(?:1[0-9]{3}|20[0-9]{2})"

_MENTION: Final = re.compile(
    rf"""
    (?P<iso_day>(?<![0-9])(?P<iy>{_YEAR})-(?P<im>[01][0-9])-(?P<id>[0-3][0-9])(?![0-9]))
  | (?P<iso_month>(?<![0-9])(?P<jy>{_YEAR})-(?P<jm>[01][0-9])(?![0-9-]))
  | (?P<day_month>(?<![0-9])(?P<dd>[0-3]?[0-9])(?:st|nd|rd|th|er|\.)?\s+(?:of\s+|de\s+|d')?
        (?P<dmn>{_MONTH_NAMES})\b\.?,?\s*(?P<dmy>{_YEAR})(?![0-9]))
  | (?P<month_day>\b(?P<mdn>{_MONTH_NAMES})\b\.?\s+(?P<md>[0-3]?[0-9])(?:st|nd|rd|th)?,?\s+(?P<mdy>{_YEAR})(?![0-9]))
  | (?P<month_year>\b(?P<mn>{_MONTH_NAMES})\b\.?,?\s*(?:of\s+|de\s+|d')?(?P<my>{_YEAR})(?![0-9]))
  | (?P<season_year>\b(?P<sn>{_SEASON_NAMES})\b\s*(?:of\s+|de\s+|d'|in\s+|im\s+)?(?P<sy>{_YEAR})(?![0-9]))
  | (?P<decade>(?<![0-9])(?P<dc>1[0-9]{{2}}|20[0-9])0'?s\b)
  | (?P<year>(?<![0-9])(?P<yy>{_YEAR})(?![0-9]))
    """,
    re.VERBOSE,
)

_JOINER: Final = re.compile(
    r"^\W*(?:-|to|until|till|through|thru|bis|a|au|jusqu\W*a|jusqu\W*au|et|and|und)?\W*$"
)
_PLAIN_JOINER: Final = re.compile(
    r"^\W*(?:-|to|until|till|through|thru|bis|a|au|jusqu\W*a|jusqu\W*au)\W*$"
)
_BETWEEN: Final = re.compile(r"(?:between|entre|zwischen)\W*$")


def _fold(text: str) -> str:
    """Lower case, without accents, with straight apostrophes and dashes."""
    text = text.casefold().replace("ß", "ss").replace("’", "'")
    text = text.replace("–", "-").replace("—", "-").replace("‐", "-")
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _month(year: int, month: int) -> Period:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _point(match: re.Match[str]) -> Period | None:
    """The period of one mention, or ``None`` when it is not a real date."""
    groups = match.groupdict()
    try:
        if groups["iso_day"]:
            day = date(int(groups["iy"]), int(groups["im"]), int(groups["id"]))
            return day, day
        if groups["iso_month"]:
            return _month(int(groups["jy"]), int(groups["jm"]))
        if groups["day_month"]:
            day = date(int(groups["dmy"]), _MONTHS[groups["dmn"]], int(groups["dd"]))
            return day, day
        if groups["month_day"]:
            day = date(int(groups["mdy"]), _MONTHS[groups["mdn"]], int(groups["md"]))
            return day, day
        if groups["month_year"]:
            return _month(int(groups["my"]), _MONTHS[groups["mn"]])
        if groups["season_year"]:
            first, last, next_year = _SEASONS[groups["sn"]]
            year = int(groups["sy"])
            end_year = year + 1 if next_year else year
            return date(year, first, 1), _month(end_year, last)[1]
        if groups["decade"]:
            start = int(groups["dc"]) * 10
            return date(start, 1, 1), date(start + 9, 12, 31)
        if groups["year"]:
            year = int(groups["yy"])
            return date(year, 1, 1), date(year, 12, 31)
    except ValueError, KeyError:
        return None
    return None


def read_when(words: str) -> Period | None:
    """Read the period that the words of the person name.

    Args:
        words: The time in the words of the person, for example ``"summer 1988"``, ``"juin 2008"``,
            ``"2003-2007"``, ``"about 1987"`` or ``"in 2012"``.

    Returns:
        The first and the last day, or ``None`` when the words name no period, name a month with no
        year, name two dates that nothing joins, or only give a length.
    """
    text = _fold(words)
    mentions = list(_MENTION.finditer(text))
    points: list[Period] = []
    for match in mentions:
        point = _point(match)
        if point is None:
            return None
        points.append(point)
    if not points:
        return None
    if len(points) == 1:
        return points[0]
    if len(points) == 2:
        between = text[mentions[0].end() : mentions[1].start()]
        before = text[: mentions[0].start()]
        joined = _PLAIN_JOINER.match(between) or (
            _BETWEEN.search(before) is not None and _JOINER.match(between) is not None
        )
        if joined and points[0][0] <= points[1][1]:
            return points[0][0], points[1][1]
        if points[0] == points[1]:
            return points[0]
    if all(p == points[0] for p in points):
        return points[0]
    return None


def resolve_period(
    when: str,
    start: tuple[date, date] | None,
    end: tuple[date, date] | None,
) -> tuple[date | None, date | None] | None:
    """Build the complete range of one operation from its ``when``, ``from`` and ``to``.

    The result replaces the whole old range, so no half of the old one stays. An explicit ``from`` or ``to``
    wins over what the words say. A lone ``from`` stands for the whole unit that it names, unless the words
    give a later end.

    Args:
        when: The words of the person, or an empty string.
        start: The unit that ``from`` names (first and last day), or ``None`` when it is not sent.
        end: The unit that ``to`` names (first and last day), or ``None`` when it is not sent.

    Returns:
        ``(first day, last day)``, each may be ``None``: the range is empty when nothing can be read. ``None``
        when the operation sends none of the three, so that it does not touch the range.
    """
    if not when.strip() and start is None and end is None:
        return None
    read = read_when(when) if when.strip() else None
    first = start[0] if start else (read[0] if read else None)
    last = end[1] if end else None
    if last is None:
        if start is not None:
            last = read[1] if read is not None and read[1] >= start[0] else start[1]
        elif read is not None:
            last = read[1]
    if end is not None and start is None and read is not None and read[0] <= end[1]:
        first = read[0]
    elif end is not None and start is None:
        first = None
    return first, last
