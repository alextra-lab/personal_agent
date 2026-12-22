"""Unit tests of the local-time rules of the calendar tools (FRE-1747). No I/O, no clock."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from personal_agent.tools import calendar_time as ct

PARIS = ZoneInfo("Europe/Paris")
NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2027-06-04", date(2027, 6, 4)),
        ("2027-06-04T09:00", datetime(2027, 6, 4, 9, 0)),
        ("2027-06-04 09:00", datetime(2027, 6, 4, 9, 0)),
        ("2027-06-04T09:00:30", datetime(2027, 6, 4, 9, 0, 30)),
        ("  2027-06-04T09:00  ", datetime(2027, 6, 4, 9, 0)),
    ],
)
def test_a_local_form_parses(text: str, expected: date | datetime) -> None:
    """A date, or a date and time with no offset, parses."""
    assert ct.parse_local(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Friday",
        "2027-06-04T09:00Z",
        "2027-06-04T09:00+02:00",
        "2027-02-30",
        "09:00",
        "tomorrow",
    ],
)
def test_anything_else_is_invalid(text: str) -> None:
    """An offset, a Z, a word or an impossible date is refused with invalid_time."""
    with pytest.raises(ct.CalendarTimeError) as caught:
        ct.parse_local(text)
    assert caught.value.code == "invalid_time"


def test_a_time_before_the_skipped_hour_and_after_it_resolve() -> None:
    """The spring change of 2027-03-28 in Paris skips 02:00 to 03:00."""
    before = ct.resolve_local(datetime(2027, 3, 28, 1, 59), PARIS)
    after = ct.resolve_local(datetime(2027, 3, 28, 3, 0), PARIS)
    assert before.aware.utcoffset().total_seconds() == 3600  # type: ignore[union-attr]
    assert after.aware.utcoffset().total_seconds() == 7200  # type: ignore[union-attr]
    assert not before.ambiguous and not after.ambiguous


@pytest.mark.parametrize("hour_minute", [(2, 0), (2, 30), (2, 59)])
def test_a_skipped_local_time_does_not_exist(hour_minute: tuple[int, int]) -> None:
    """Every minute of the skipped hour is refused."""
    with pytest.raises(ct.CalendarTimeError) as caught:
        ct.resolve_local(datetime(2027, 3, 28, *hour_minute), PARIS)
    assert caught.value.code == "nonexistent_time"


def test_a_repeated_local_time_takes_the_first_occurrence() -> None:
    """The autumn change of 2027-10-31 repeats 02:00 to 03:00. The first occurrence is +02:00."""
    moment = ct.resolve_local(datetime(2027, 10, 31, 2, 30), PARIS)
    assert moment.ambiguous is True
    assert ct.rfc3339(moment.aware) == "2027-10-31T02:30:00+02:00"
    outside = ct.resolve_local(datetime(2027, 10, 31, 3, 30), PARIS)
    assert outside.ambiguous is False
    assert ct.rfc3339(outside.aware) == "2027-10-31T03:30:00+01:00"


def test_the_same_local_time_is_unambiguous_in_a_zone_without_that_change() -> None:
    """The ambiguity belongs to the zone, not to the clock text."""
    assert ct.resolve_local(datetime(2027, 10, 31, 2, 30), NEW_YORK).ambiguous is False


def test_the_all_day_end_conversion_is_its_own_inverse() -> None:
    """Google's exclusive end date and the user's last day convert both ways, across a month end."""
    last = date(2027, 8, 31)
    assert ct.exclusive_end(last) == date(2027, 9, 1)
    assert ct.inclusive_end(ct.exclusive_end(last)) == last


def test_the_start_of_a_day_is_the_real_start_when_a_change_skips_midnight() -> None:
    """In Sao Paulo (before 2019) midnight could be skipped. The helper never returns a missing time."""
    sao_paulo = ZoneInfo("America/Sao_Paulo")
    start = ct.at_start_of_day(date(2018, 11, 4), sao_paulo)
    assert start.astimezone(sao_paulo).date() == date(2018, 11, 4)
    assert start.hour == 1


def test_a_moment_is_described_with_its_weekday() -> None:
    """The text that the model repeats to the user names the weekday and the local time."""
    moment = datetime(2027, 6, 4, 9, 0, tzinfo=PARIS)
    assert ct.describe_moment(moment, PARIS) == "Friday 2027-06-04 09:00"
    assert ct.describe_moment(moment, NEW_YORK) == "Friday 2027-06-04 03:00"
    assert ct.describe_day(date(2027, 6, 6)) == "Sunday 2027-06-06"
