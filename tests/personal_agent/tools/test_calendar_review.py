"""Review round of the calendar tools (FRE-1747).

It covers series ids, duplicate creates, the create cap, the time zone fallback, the event id
check and the host-only egress log.

Google is the fake of ``tests/_helpers/fake_google_calendar.py``. Every value is made up.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import structlog
from tests._helpers.fake_google_calendar import (
    CALENDAR_ID,
    SA_EMAIL,
    FakeGoogle,
    install,
)

from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.security import (
    LOG_HOST_ONLY_EXTENSION,
    DomainGuard,
    EgressBlockedError,
    GuardMode,
    create_guarded_http_client,
)
from personal_agent.telemetry import TraceContext
from personal_agent.tools import calendar_tools as ctools
from personal_agent.tools import google_calendar_client as client_module
from personal_agent.tools.calendar_tools import (
    CalendarError,
    calendar_create_executor,
    calendar_delete_executor,
    calendar_delete_pre_card_check,
    calendar_list_executor,
    calendar_update_executor,
    calendar_update_pre_card_check,
)
from personal_agent.tools.executor import ApprovalGrant
from personal_agent.tools.google_calendar_client import GoogleCalendarClient, check_event_id

_START = {"dateTime": "2027-06-04T09:00:00+02:00"}
_END = {"dateTime": "2027-06-04T10:00:00+02:00"}


def _ctx() -> TraceContext:
    """A trace context of its own, so that one test's creates never count in another's turn."""
    return TraceContext.new_trace()


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGoogle]:
    """A fake Google, and a turn that carries the Europe/Paris zone from its request."""
    fake = install(monkeypatch)
    token = current_turn_place.set(TurnPlace(timezone="Europe/Paris", timezone_source="request"))
    try:
        yield fake
    finally:
        current_turn_place.reset(token)


def _approval(**card: object) -> ApprovalGrant:
    """An approved card with the given card fields."""
    return ApprovalGrant(
        request_id="req-1", tool_call_id="call-1", args_hash="hash", args=dict(card)
    )


# ── 1. A series id acts on every occurrence ──────────────────────────────────────────────


def _series(google: FakeGoogle) -> tuple[str, str]:
    """Add the master of a daily series and one of its occurrences."""
    master = google.add_event("Standup", _START, _END, recurrence=["RRULE:FREQ=DAILY;COUNT=5"])
    occurrence = google.add_event("Standup", _START, _END, recurringEventId=master)
    return master, occurrence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pre_card", [calendar_update_pre_card_check, calendar_delete_pre_card_check]
)
async def test_the_master_of_a_series_is_refused_before_the_card(
    google: FakeGoogle, pre_card: Any
) -> None:
    """The pre-card check refuses a master id, so no card is shown for it."""
    master, _ = _series(google)
    with pytest.raises(CalendarError) as caught:
        await pre_card({"event_id": master, "title": "x"}, _ctx())
    assert caught.value.code == "recurring_series"
    assert "calendar_list" in caught.value.next_action
    assert "Google Calendar" in caught.value.next_action
    assert google.writes() == []


@pytest.mark.asyncio
async def test_the_executor_refuses_a_master_id_even_with_an_approved_card(
    google: FakeGoogle,
) -> None:
    """If a card was approved for a master id anyway, the executor still refuses it."""
    master, _ = _series(google)
    card = _approval(current_title="Standup", current_start="x", current_end="y")
    for call in (
        calendar_delete_executor(master, ctx=_ctx(), approval=card),
        calendar_update_executor(master, title="x", ctx=_ctx(), approval=card),
    ):
        with pytest.raises(CalendarError) as caught:
            await call
        assert caught.value.code == "recurring_series"
    assert google.writes() == []
    assert master in google.events


@pytest.mark.asyncio
async def test_one_occurrence_can_be_deleted_and_the_card_says_what_it_is(
    google: FakeGoogle,
) -> None:
    """An occurrence id works, on that id only, and its card says that it is one occurrence."""
    master, occurrence = _series(google)
    fields = await calendar_delete_pre_card_check({"event_id": occurrence}, _ctx())
    assert (
        "one occurrence of a repeating event"
        in str(fields["occurrence_of_repeating_event"]).lower()
    )
    result = await calendar_delete_executor(occurrence, ctx=_ctx(), approval=_approval(**fields))
    assert result["deleted"] is True
    (write,) = google.writes()
    assert write.method == "DELETE" and write.url.path.endswith(f"/events/{occurrence}")
    assert master in google.events and occurrence not in google.events


@pytest.mark.asyncio
async def test_one_occurrence_can_be_changed_on_its_own_id(google: FakeGoogle) -> None:
    """A change of an occurrence is one PATCH of that id."""
    master, occurrence = _series(google)
    fields = await calendar_update_pre_card_check(
        {"event_id": occurrence, "title": "Moved"}, _ctx()
    )
    assert "occurrence_of_repeating_event" in fields
    await calendar_update_executor(
        occurrence, title="Moved", ctx=_ctx(), approval=_approval(**fields)
    )
    (write,) = google.writes()
    assert write.method == "PATCH" and write.url.path.endswith(f"/events/{occurrence}")
    assert google.events[master]["summary"] == "Standup"


@pytest.mark.asyncio
async def test_a_plain_event_card_has_no_occurrence_line(google: FakeGoogle) -> None:
    """Seeded negative: an event that is not part of a series shows no such line."""
    event_id = google.add_event("Dentist", _START, _END)
    fields = await calendar_delete_pre_card_check({"event_id": event_id}, _ctx())
    assert "occurrence_of_repeating_event" not in fields


@pytest.mark.asyncio
async def test_a_card_without_the_occurrence_line_does_not_approve_an_occurrence(
    google: FakeGoogle,
) -> None:
    """If the event turned out to be an occurrence after the card, the call is refused."""
    event_id = google.add_event("Standup", _START, _END)
    fields = await calendar_delete_pre_card_check({"event_id": event_id}, _ctx())
    google.events[event_id]["recurringEventId"] = "somemaster"
    with pytest.raises(CalendarError) as caught:
        await calendar_delete_executor(event_id, ctx=_ctx(), approval=_approval(**fields))
    assert caught.value.code == "event_changed"
    assert google.writes() == []


@pytest.mark.asyncio
async def test_list_marks_an_occurrence_and_asks_google_for_the_series_fields(
    google: FakeGoogle,
) -> None:
    """List shows `repeating` on an occurrence, and every read asks for the two series fields."""
    _, occurrence = _series(google)
    result = await calendar_list_executor(start="2027-06-04", end="2027-06-04", ctx=_ctx())
    events = {e["event_id"]: e for e in result["events"]}  # type: ignore[attr-defined]
    assert "repeating" in events[occurrence]
    for request in google.api_requests():
        if request.method == "GET" and "fields" in request.url.params:
            fields = request.url.params["fields"]
            if fields != "timeZone":
                assert "recurrence" in fields and "recurringEventId" in fields


# ── The event id check uses fullmatch ────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["abc12345\n", "abc12345\r\n", "\nabc12345", "abc 12345", ""])
def test_a_trailing_newline_is_not_part_of_an_event_id(bad: str) -> None:
    """`$` accepts a trailing newline. The check does not."""
    with pytest.raises(client_module.CalendarFailure) as caught:
        check_event_id(bad)
    assert caught.value.code == "invalid_event_id"


@pytest.mark.asyncio
async def test_an_id_with_a_trailing_newline_reaches_no_url(google: FakeGoogle) -> None:
    """The pre-card check refuses it, with no request."""
    with pytest.raises(CalendarError) as caught:
        await calendar_delete_pre_card_check({"event_id": "abc12345\n"}, _ctx())
    assert caught.value.code == "invalid_event_id"
    assert google.requests == []


# ── 2. A create is never made twice ──────────────────────────────────────────────────────

_BODY = {"summary": "Dentist", "start": {"dateTime": "2027-06-04T09:00:00+02:00"}}


def test_a_derived_id_is_base32hex_and_stable() -> None:
    """The id holds lowercase a to v and digits, 32 characters, and depends on all its inputs."""
    first = ctools._create_id("trace-a", _BODY)
    assert re.fullmatch(r"[a-v0-9]{32}", first)
    assert first == ctools._create_id("trace-a", dict(reversed(list(_BODY.items()))))
    assert first != ctools._create_id("trace-b", _BODY)
    assert first != ctools._create_id("trace-a", {**_BODY, "summary": "Other"})
    assert first != ctools._create_id("trace-a", _BODY, 1)


@pytest.mark.asyncio
async def test_the_same_create_twice_in_one_turn_gives_one_event(google: FakeGoogle) -> None:
    """The second call finds the first event and returns it, with a note."""
    ctx = _ctx()
    first = await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    second = await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    assert len(google.events) == 1
    assert second["event_id"] == first["event_id"]
    assert "already_created" in second and "already_created" not in first
    posted = [json.loads(r.content) for r in google.writes()]
    assert posted[0]["id"] == posted[1]["id"]
    assert re.fullmatch(r"[a-v0-9]{32}", posted[0]["id"])


@pytest.mark.asyncio
async def test_a_timeout_on_insert_then_a_retry_gives_one_event(google: FakeGoogle) -> None:
    """Google made the event and the answer never came. The retry does not make a second one."""
    ctx = _ctx()
    google.drop_next_insert_response = True
    with pytest.raises(CalendarError) as caught:
        await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    assert (caught.value.code, caught.value.retryable) == ("upstream_timeout", True)
    assert len(google.events) == 1
    retry = await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    assert len(google.events) == 1
    assert retry["event_id"] in google.events
    assert "already_created" in retry


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted_read", ["gone", "cancelled"])
async def test_a_cancelled_event_under_the_id_is_replaced_under_a_fresh_id(
    google: FakeGoogle, deleted_read: str
) -> None:
    """Google keeps a deleted event's id. The retry creates under a fresh id."""
    google.deleted_read = deleted_read
    ctx = _ctx()
    first = await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    gone = google.events.pop(str(first["event_id"]))
    google.tombstones[str(first["event_id"])] = {**gone, "status": "cancelled"}
    second = await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    assert second["event_id"] != first["event_id"]
    assert list(google.events) == [second["event_id"]]
    assert "already_created" not in second


@pytest.mark.asyncio
async def test_other_arguments_or_another_turn_make_another_event(google: FakeGoogle) -> None:
    """Seeded negative: a different title, or the same event in a later turn, is a new event."""
    ctx = _ctx()
    await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=ctx)
    await calendar_create_executor(title="Doctor", start="2027-06-04T09:00", ctx=ctx)
    await calendar_create_executor(title="Dentist", start="2027-06-04T09:00", ctx=_ctx())
    assert len(google.events) == 3


# ── 3. A cap on the creates of one turn ──────────────────────────────────────────────────


async def _create(n: int, ctx: TraceContext) -> dict[str, object]:
    """Create the n-th distinct event of a turn."""
    return await calendar_create_executor(title=f"Event {n}", start="2027-06-04T09:00", ctx=ctx)


@pytest.mark.asyncio
async def test_a_turn_creates_five_events_and_the_sixth_is_refused(google: FakeGoogle) -> None:
    """The cap is 5 per turn, and the error tells the model to ask the user."""
    ctx = _ctx()
    for n in range(5):
        await _create(n, ctx)
    posts = len(google.writes())
    with pytest.raises(CalendarError) as caught:
        await _create(5, ctx)
    assert caught.value.code == "create_limit"
    assert "ask the user" in caught.value.next_action.lower()
    assert caught.value.retryable is False
    assert len(google.writes()) == posts
    assert len(google.events) == 5


@pytest.mark.asyncio
async def test_the_cap_belongs_to_the_turn(google: FakeGoogle) -> None:
    """The next turn creates again."""
    ctx = _ctx()
    for n in range(5):
        await _create(n, ctx)
    result = await _create(6, _ctx())
    assert result["event_id"] in google.events


@pytest.mark.asyncio
async def test_a_retry_of_a_create_is_not_a_second_create(google: FakeGoogle) -> None:
    """The same create again, at the cap, returns its event instead of the limit error."""
    ctx = _ctx()
    first = await _create(0, ctx)
    for n in range(1, 5):
        await _create(n, ctx)
    again = await _create(0, ctx)
    assert again["event_id"] == first["event_id"]


@pytest.mark.asyncio
async def test_a_call_that_fails_its_checks_uses_no_create(google: FakeGoogle) -> None:
    """A bad time is refused before the count, so ten bad calls leave the cap whole."""
    ctx = _ctx()
    for _ in range(10):
        with pytest.raises(CalendarError):
            await calendar_create_executor(title="x", start="tomorrow", ctx=ctx)
    for n in range(5):
        await _create(n, ctx)
    assert len(google.events) == 5


@pytest.mark.asyncio
async def test_parallel_creates_of_one_turn_stop_at_the_cap(google: FakeGoogle) -> None:
    """Eight creates in one parallel batch make five events and refuse three."""
    ctx = _ctx()
    results = await asyncio.gather(*(_create(n, ctx) for n in range(8)), return_exceptions=True)
    refused = [r for r in results if isinstance(r, CalendarError)]
    assert len(refused) == 3
    assert {r.code for r in refused} == {"create_limit"}
    assert len(google.events) == 5


# ── 5. The zone fallback ─────────────────────────────────────────────────────────────────


@pytest.fixture
def no_zone(google: FakeGoogle) -> Iterator[FakeGoogle]:
    """A turn with no time zone of its own."""
    token = current_turn_place.set(None)
    try:
        yield google
    finally:
        current_turn_place.reset(token)


@pytest.mark.asyncio
async def test_a_failed_zone_read_fails_a_create_with_a_retryable_error(
    no_zone: FakeGoogle,
) -> None:
    """The zone of the calendar could not be read: the create does not guess one."""
    no_zone.api_status = 500
    with pytest.raises(CalendarError) as caught:
        await calendar_create_executor(title="x", start="2027-06-04T09:00", ctx=_ctx())
    assert (caught.value.code, caught.value.retryable) == ("zone_unavailable", True)
    assert no_zone.writes() == []


@pytest.mark.asyncio
async def test_a_failed_zone_read_fails_a_change_and_a_card(no_zone: FakeGoogle) -> None:
    """Update and delete need the zone for the card and for the new times."""
    event_id = no_zone.add_event("Dentist", _START, _END)
    no_zone.api_status = 500
    for call in (
        calendar_update_pre_card_check({"event_id": event_id, "title": "x"}, _ctx()),
        calendar_delete_pre_card_check({"event_id": event_id}, _ctx()),
        calendar_update_executor(event_id, title="x", ctx=_ctx(), approval=_approval()),
        calendar_delete_executor(event_id, ctx=_ctx(), approval=_approval()),
    ):
        with pytest.raises(CalendarError) as caught:
            await call
        assert caught.value.code == "zone_unavailable"
    assert no_zone.writes() == []


@pytest.mark.asyncio
async def test_a_zone_read_that_is_refused_keeps_its_own_code(no_zone: FakeGoogle) -> None:
    """No second call cures a refused credential, so the model does not read 'retry'."""
    no_zone.token_status = 400
    with pytest.raises(CalendarError) as caught:
        await calendar_create_executor(title="x", start="2027-06-04T09:00", ctx=_ctx())
    assert (caught.value.code, caught.value.retryable) == ("not_authorized", False)


@pytest.mark.asyncio
async def test_list_goes_on_with_the_default_zone_and_says_so_truthfully(
    no_zone: FakeGoogle,
) -> None:
    """A read-only call may use the default zone. The note says the default, not the calendar's."""

    async def unreadable(self: GoogleCalendarClient, trace_id: str) -> str | None:
        raise client_module.CalendarFailure(
            "http_error", "down", retryable=True, next_action="retry"
        )

    with patch.object(GoogleCalendarClient, "zone_name", unreadable):
        result = await calendar_list_executor(start="2027-06-04", end="2027-06-04", ctx=_ctx())
    assert result["timezone"] == "Europe/Paris"
    note = str(result["timezone_note"])
    assert "default zone" in note and "Europe/Paris" in note
    assert "The calendar's zone, Europe/Paris" not in note


@pytest.mark.asyncio
async def test_the_note_of_a_calendar_zone_still_names_the_calendar(no_zone: FakeGoogle) -> None:
    """Seeded negative: when Google did give the zone, the note says that."""
    no_zone.zone = "Asia/Tokyo"
    result = await calendar_list_executor(start="2027-06-04", end="2027-06-04", ctx=_ctx())
    assert "The calendar's zone, Asia/Tokyo" in str(result["timezone_note"])


# ── 6. The calendar id stays out of the egress log ───────────────────────────────────────

_BLOCKED_URL = f"https://www.googleapis.com/calendar/v3/calendars/{CALENDAR_ID}/events/abc12345"


def _blocking_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a guard that allows the token host and blocks the Calendar API host."""
    guard = DomainGuard(
        cache_path=Path("unused-in-test.json"),
        mode=GuardMode.ALLOWLIST,
        allowlist=frozenset({"oauth2.googleapis.com"}),
    )
    guard._blocklist = frozenset()
    guard._last_loaded = datetime.now().astimezone()
    monkeypatch.setattr("personal_agent.security.get_domain_guard", lambda: guard)


@pytest.mark.asyncio
async def test_a_blocked_calendar_request_logs_its_host_and_not_the_calendar_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the real guarded client: the log of a refused call names the host only."""
    fake = install(monkeypatch)
    # The real factory, not the fake: this is the code path that production runs.
    monkeypatch.setattr(client_module, "create_guarded_http_client", create_guarded_http_client)
    _blocking_guard(monkeypatch)
    client_module._TOKENS[SA_EMAIL] = ("made-up-token", time.time() + 3000)
    client = ctools._client()
    with (
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            AsyncMock(side_effect=AssertionError("transport reached")),
        ),
        structlog.testing.capture_logs() as logs,
        pytest.raises(client_module.CalendarFailure) as caught,
    ):
        await client.get_event("abc12345", "trace-1")
    assert caught.value.code == "blocked_by_domain_guard"
    blocked = [entry for entry in logs if entry["event"] == "egress_blocked"]
    assert [entry["url"] for entry in blocked] == ["www.googleapis.com"]
    everything = json.dumps(logs, default=str)
    assert CALENDAR_ID not in everything
    assert "calendars" not in everything.replace("calendar_blocked", "")
    assert fake.requests == []


@pytest.mark.asyncio
async def test_a_request_without_the_extension_still_logs_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seeded negative: the instrument sees the id when the extension is not set."""
    _blocking_guard(monkeypatch)
    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(EgressBlockedError) as caught,
    ):
        async with create_guarded_http_client() as http:
            await http.get(_BLOCKED_URL)
    assert any(CALENDAR_ID in str(entry.get("url")) for entry in logs)
    assert CALENDAR_ID in str(caught.value)


@pytest.mark.asyncio
async def test_the_extension_also_keeps_the_id_out_of_the_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error of a host-only request names the host, so a log of the error holds no id."""
    _blocking_guard(monkeypatch)
    with pytest.raises(EgressBlockedError) as caught:
        async with create_guarded_http_client() as http:
            await http.get(_BLOCKED_URL, extensions={LOG_HOST_ONLY_EXTENSION: True})
    assert CALENDAR_ID not in str(caught.value)
    assert str(caught.value) == (
        f"egress blocked by DomainGuard: www.googleapis.com ({caught.value.reason})"
    )


@pytest.mark.asyncio
async def test_an_unreadable_host_does_not_log_the_url_as_the_matched_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`check_url` puts the whole URL in `matched_entry` for an invalid host. Host-only drops it."""
    guard = DomainGuard(cache_path=Path("unused-in-test.json"), mode=GuardMode.BLOCKLIST)
    guard._blocklist = frozenset()
    guard._last_loaded = datetime.now().astimezone()
    monkeypatch.setattr("personal_agent.security.get_domain_guard", lambda: guard)
    request = httpx.Request(
        "GET", "https://www.googleapis.com/calendar/v3/calendars/x/events", extensions={}
    )
    with patch.object(
        DomainGuard,
        "check_url",
        lambda self, url: type(
            "R", (), {"allowed": False, "reason": "invalid_hostname", "matched_entry": url}
        )(),
    ):
        request.extensions[LOG_HOST_ONLY_EXTENSION] = True
        with structlog.testing.capture_logs() as logs, pytest.raises(EgressBlockedError):
            from personal_agent.security import _guard_request_hook  # noqa: PLC0415

            await _guard_request_hook(request, guard=guard)
    (entry,) = [e for e in logs if e["event"] == "egress_blocked"]
    assert entry["matched_entry"] is None
    assert "calendars" not in json.dumps(logs, default=str)
