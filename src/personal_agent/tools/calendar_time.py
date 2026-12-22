"""Local-time rules of the calendar tools (FRE-1747).

The model passes a local date or a local date and time with no offset. The tool attaches the
time zone and computes the offset itself, so the model does no offset or daylight-saving
arithmetic. Pure functions: no I/O, no clock.

* A local time that does not exist (the hour skipped when clocks go forward) is refused.
* A local time that happens twice (the hour repeated when clocks go back) takes its first
  occurrence, and the result says so.
* A date with no time is an all-day event. Google's end date of an all-day event is
  exclusive: the model gives the last day, and the tool adds one day.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

TimeCode = Literal["invalid_time", "nonexistent_time"]


class CalendarTimeError(ValueError):
    """A time argument that the tool refuses.

    Attributes:
        code: ``invalid_time`` or ``nonexistent_time``.
    """

    def __init__(self, code: TimeCode, message: str) -> None:
        """Build the error.

        Args:
            code: The failure code.
            message: What is wrong, for the model.
        """
        super().__init__(message)
        self.code: TimeCode = code
        self.message = message


_LOCAL_FORMS: Final = "YYYY-MM-DD or YYYY-MM-DDTHH:MM, local time, with no offset and no Z"
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WEEKDAYS: Final = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass(frozen=True)
class LocalMoment:
    """One moment, resolved in a zone.

    Attributes:
        aware: The moment with its offset for this zone.
        ambiguous: True when the local time happened twice and the first occurrence was taken.
    """

    aware: datetime
    ambiguous: bool


def parse_local(text: str) -> date | datetime:
    """Parse a local date or a local date and time.

    Args:
        text: ``YYYY-MM-DD`` (a date) or ``YYYY-MM-DDTHH:MM[:SS]`` (a date and time).

    Returns:
        A ``date``, or a naive ``datetime``.

    Raises:
        CalendarTimeError: ``invalid_time`` for any other form, and for a time that carries an
            offset or ``Z``. The time zone is the tool's to attach.
    """
    candidate = text.strip().replace(" ", "T", 1) if isinstance(text, str) else ""
    try:
        if _DATE_ONLY.match(candidate):
            return date.fromisoformat(candidate)
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is not None or "T" not in candidate:
        raise CalendarTimeError(
            "invalid_time",
            f"'{str(text)[:40]}' is not a local time. Use {_LOCAL_FORMS}.",
        )
    return parsed.replace(microsecond=0)


def resolve_local(naive: datetime, zone: ZoneInfo) -> LocalMoment:
    """Attach a zone to a local date and time.

    Args:
        naive: The local date and time, with no zone.
        zone: The time zone.

    Returns:
        The moment with its offset. ``ambiguous`` is true for a repeated local time.

    Raises:
        CalendarTimeError: ``nonexistent_time`` when the local time falls in the hour that the
            spring clock change skips.
    """
    first = naive.replace(tzinfo=zone, fold=0)
    round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != naive:
        raise CalendarTimeError(
            "nonexistent_time",
            f"{naive:%Y-%m-%d %H:%M} does not exist in {zone.key}: clocks go forward and skip "
            "that hour.",
        )
    ambiguous = first.utcoffset() != naive.replace(tzinfo=zone, fold=1).utcoffset()
    return LocalMoment(aware=first, ambiguous=ambiguous)


def at_start_of_day(day: date, zone: ZoneInfo) -> datetime:
    """Return the first moment of a local day, also when a clock change skips midnight.

    Args:
        day: The local date.
        zone: The time zone.

    Returns:
        The aware moment, converted through UTC so a skipped midnight maps to the real start.
    """
    naive = datetime(day.year, day.month, day.day)
    return naive.replace(tzinfo=zone, fold=0).astimezone(UTC).astimezone(zone)


def exclusive_end(last_day: date) -> date:
    """Return the end date that Google expects for an all-day event.

    Args:
        last_day: The last day of the event, as the user means it.

    Returns:
        The day after, because Google's end date of an all-day event is exclusive.
    """
    return last_day + timedelta(days=1)


def inclusive_end(google_end: date) -> date:
    """Return the last day of an all-day event from Google's exclusive end date.

    Args:
        google_end: The ``end.date`` that Google returned.

    Returns:
        The day before it.
    """
    return google_end - timedelta(days=1)


def rfc3339(moment: datetime) -> str:
    """Format an aware moment for Google, with its offset.

    Args:
        moment: An aware datetime.

    Returns:
        ``2026-03-29T09:00:00+02:00`` style text.
    """
    return moment.isoformat(timespec="seconds")


def describe_moment(moment: datetime, zone: ZoneInfo) -> str:
    """Write a moment as local text with its weekday, so the answer can state it.

    Args:
        moment: An aware datetime.
        zone: The zone to show it in.

    Returns:
        ``Friday 2026-12-25 09:00`` style text.
    """
    local = moment.astimezone(zone)
    return f"{_WEEKDAYS[local.weekday()]} {local:%Y-%m-%d %H:%M}"


def describe_day(day: date) -> str:
    """Write a date with its weekday.

    Args:
        day: The date.

    Returns:
        ``Friday 2026-12-25`` style text.
    """
    return f"{_WEEKDAYS[day.weekday()]} {day:%Y-%m-%d}"
