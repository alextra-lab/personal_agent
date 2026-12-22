"""The Google Calendar API client of the calendar tools (FRE-1747).

One service account, one calendar. The calendar id comes from the settings. No method takes a
calendar id, and every URL is built here from fixed parts, so no tool argument can reach another
calendar (AC-2). Google adds a second wall: the service account holds access to this calendar
only.

Auth is a signed RS256 JWT exchanged at Google's token URL for a one-hour access token (the
two-legged service account flow), with ``httpx`` and ``pyjwt``. No Google library. The token URL
is fixed here and not read from the key file. The token is cached in memory per process.

Privacy rules, each tested:

* The key, the signed assertion and the access token never reach a log, a span, an error text
  or a tool result.
* The request URL holds the calendar id, so it is never logged or returned.
* Every write sends ``sendUpdates=none`` and no attendees, so nothing emails anyone.
* Every request asks for named fields only, so the service account address (in ``creator`` and
  ``organizer``) and the calendar link are not downloaded.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Final, Literal
from urllib.parse import quote

import httpx
import jwt

from personal_agent.config._google_calendar_key import ServiceAccountKey, valid_calendar_id
from personal_agent.security import (
    LOG_HOST_ONLY_EXTENSION,
    EgressBlockedError,
    create_guarded_http_client,
)
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

CalendarCode = Literal[
    "not_configured",
    "invalid_arguments",
    "invalid_time",
    "nonexistent_time",
    "invalid_event_id",
    "event_not_found",
    "event_changed",
    "event_exists",
    "recurring_series",
    "create_limit",
    "zone_unavailable",
    "approval_required",
    "not_authorized",
    "rejected",
    "http_error",
    "connect_failed",
    "upstream_timeout",
    "blocked_by_domain_guard",
    "calendar_failed",
]


class CalendarFailure(Exception):
    """A calendar failure with its model-facing parts. ``calendar_tools`` turns it into the typed error."""

    def __init__(
        self, code: CalendarCode, message: str, *, retryable: bool, next_action: str
    ) -> None:
        """Build the failure.

        Args:
            code: The stable failure code.
            message: What failed. It holds no key, token, calendar id or URL.
            retryable: Whether the same call can succeed on a second try.
            next_action: What the model does next.
        """
        super().__init__(message)
        self.code: CalendarCode = code
        self.message = message
        self.retryable = retryable
        self.next_action = next_action


TOKEN_URL: Final = "https://oauth2.googleapis.com/token"
API_BASE: Final = "https://www.googleapis.com/calendar/v3"
#: Events only: read, create, change and delete events. No calendar-level or ACL access.
SCOPE: Final = "https://www.googleapis.com/auth/calendar.events"
_REQUEST_TIMEOUT_SECONDS: Final = 10
_TOKEN_LIFETIME_SECONDS: Final = 3600
_TOKEN_EARLY_REFRESH_SECONDS: Final = 120

#: Google's event ids use base32hex characters. An instance of a repeating event adds
#: ``_`` and a UTC stamp with ``T`` and ``Z``. Nothing else is an id: no ``/``, ``.``, ``%``.
_EVENT_ID: Final = re.compile(r"[A-Za-z0-9_]{1,1024}")
_REASON: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,60}$")

#: The event fields that the tools read. ``creator`` and ``organizer`` are left out on purpose.
#: ``recurrence`` (a series' master has it) and ``recurringEventId`` (an occurrence has it) tell the
#: tools whether an id acts on one event or on a whole series.
EVENT_FIELDS: Final = (
    "id,status,summary,description,location,start,end,reminders,recurrence,recurringEventId"
)

#: Every request carries it, so a refused request logs its host and never the calendar id in its URL.
_HOST_ONLY: Final = {LOG_HOST_ONLY_EXTENSION: True}

#: Access tokens by service account address: (token, expiry as epoch seconds).
_TOKENS: dict[str, tuple[str, float]] = {}


def check_event_id(event_id: object) -> str:
    """Return the event id when it is plain, else refuse it.

    Args:
        event_id: The model's value.

    Returns:
        The id.

    Raises:
        CalendarFailure: ``invalid_event_id`` for anything but letters, digits and underscore,
            so a slash, a dot, a percent sign or a query character never reaches a URL.
    """
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        raise CalendarFailure(
            "invalid_event_id",
            "event_id must be an id that calendar_list returned: letters, digits and "
            "underscores only.",
            retryable=True,
            next_action="Call calendar_list and use the id of the event from its result.",
        )
    return event_id


def _reason(response: httpx.Response) -> str:
    """Return Google's short error reason, or an empty string. It never returns free text."""
    try:
        body = response.json()
        error = body.get("error") if isinstance(body, Mapping) else None
        if isinstance(error, Mapping):
            errors = error.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], Mapping):
                reason = errors[0].get("reason")
                if isinstance(reason, str) and _REASON.match(reason):
                    return reason
        if isinstance(error, str) and _REASON.match(error):
            return error
    except ValueError:
        pass
    return ""


class GoogleCalendarClient:
    """Reads and writes the events of the one configured calendar."""

    def __init__(self, key: ServiceAccountKey, calendar_id: str) -> None:
        """Build the client.

        Args:
            key: The service account key.
            calendar_id: The one calendar. It must be a plain id (checked here again).

        Raises:
            CalendarFailure: ``not_configured`` when the calendar id is not a plain id.
        """
        if not valid_calendar_id(calendar_id):
            raise CalendarFailure(
                "not_configured",
                "The calendar is not configured correctly.",
                retryable=False,
                next_action="Tell the user that the calendar setting is invalid.",
            )
        self._key = key
        self._events = f"{API_BASE}/calendars/{quote(calendar_id, safe='')}/events"

    def _event_url(self, event_id: str) -> str:
        """Build the URL of one event of the configured calendar."""
        return f"{self._events}/{quote(check_event_id(event_id), safe='')}"

    async def _access_token(self, http: httpx.AsyncClient, trace_id: str) -> str:
        """Return a cached access token, or sign an assertion and exchange it."""
        email = self._key.client_email
        cached = _TOKENS.get(email)
        now = time.time()
        if cached is not None and cached[1] - _TOKEN_EARLY_REFRESH_SECONDS > now:
            return cached[0]
        claims = {
            "iss": email,
            "scope": SCOPE,
            "aud": TOKEN_URL,
            "iat": int(now),
            "exp": int(now) + _TOKEN_LIFETIME_SECONDS,
        }
        try:
            assertion = jwt.encode(claims, self._key.private_key_pem, algorithm="RS256")
        except Exception:  # noqa: BLE001 — the error text could name key material; say nothing
            log.error("calendar_assertion_failed", trace_id=trace_id)
            raise CalendarFailure(
                "not_authorized",
                "The calendar key could not sign a token.",
                retryable=False,
                next_action="Tell the user that the calendar key is invalid.",
            ) from None
        response = await http.post(
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            extensions=_HOST_ONLY,
        )
        token: object = None
        lifetime: object = None
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, Mapping):
                token = body.get("access_token")
                lifetime = body.get("expires_in")
        if not isinstance(token, str) or not token:
            log.error(
                "calendar_token_refused",
                trace_id=trace_id,
                status=response.status_code,
                reason=_reason(response),
            )
            raise CalendarFailure(
                "not_authorized",
                "Google refused the calendar credential.",
                retryable=response.status_code >= 500,
                next_action="Tell the user that the calendar credential was refused.",
            )
        seconds = lifetime if isinstance(lifetime, int | float) else _TOKEN_LIFETIME_SECONDS
        _TOKENS[email] = (token, now + float(seconds))
        return token

    async def _call(
        self,
        operation: str,
        method: str,
        url: str,
        *,
        trace_id: str,
        params: Mapping[str, str | int] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Send one authorised request and return its JSON object.

        Args:
            operation: A short name for the log (``list``, ``get``, ``insert``, ...).
            method: The HTTP method.
            url: The URL, built by this class.
            trace_id: Trace id for the log.
            params: Query parameters.
            body: The JSON body.

        Returns:
            The parsed response, or an empty mapping for a 204.

        Raises:
            CalendarFailure: On any HTTP, network, guard or credential failure.
        """
        try:
            async with create_guarded_http_client(timeout=_REQUEST_TIMEOUT_SECONDS) as http:
                token = await self._access_token(http, trace_id)
                response = await http.request(
                    method,
                    url,
                    params=params,
                    json=body,
                    headers={"Authorization": f"Bearer {token}"},
                    extensions=_HOST_ONLY,
                )
        except CalendarFailure:
            raise
        except EgressBlockedError:
            log.warning("calendar_blocked", operation=operation, trace_id=trace_id)
            raise CalendarFailure(
                "blocked_by_domain_guard",
                "Google Calendar is blocked by the domain guard.",
                retryable=False,
                next_action="Do not retry. Tell the user that the calendar is blocked.",
            ) from None
        except httpx.ConnectError:
            log.error("calendar_connect_failed", operation=operation, trace_id=trace_id)
            raise CalendarFailure(
                "connect_failed",
                "Cannot connect to Google Calendar.",
                retryable=True,
                next_action="Call once more. If it fails again, tell the user the calendar is unavailable.",
            ) from None
        except httpx.TimeoutException:
            log.error("calendar_timeout", operation=operation, trace_id=trace_id)
            raise CalendarFailure(
                "upstream_timeout",
                "Google Calendar did not answer in time.",
                retryable=True,
                next_action="Call once more. If it fails again, tell the user the calendar is unavailable.",
            ) from None
        except Exception as exc:  # noqa: BLE001 — a failed call must not leak the request
            log.error(
                "calendar_failed",
                operation=operation,
                trace_id=trace_id,
                error_type=type(exc).__name__,
            )
            raise CalendarFailure(
                "calendar_failed",
                "The calendar request failed.",
                retryable=False,
                next_action="Tell the user that the calendar is unavailable.",
            ) from None
        return self._read(operation, response, trace_id)

    @staticmethod
    def _read(operation: str, response: httpx.Response, trace_id: str) -> Mapping[str, object]:
        """Turn a response into its JSON object, or the matching failure."""
        status = response.status_code
        if status < 400:
            if status == 204 or not response.content:
                return {}
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, Mapping):
                return body
            raise CalendarFailure(
                "calendar_failed",
                "Google Calendar returned a body that is not a JSON object.",
                retryable=True,
                next_action="Call once more. If it fails again, tell the user the calendar is unavailable.",
            )
        reason = _reason(response)
        log.error(
            "calendar_http_error",
            operation=operation,
            trace_id=trace_id,
            status=status,
            reason=reason,
        )
        limited = status == 429 or reason in ("rateLimitExceeded", "userRateLimitExceeded")
        if status in (404, 410):
            raise CalendarFailure(
                "event_not_found",
                "Google Calendar has no such event, or it was deleted.",
                retryable=False,
                next_action="Call calendar_list for the right event id.",
            )
        if status == 409:
            raise CalendarFailure(
                "event_exists",
                "Google Calendar already has an event with this id.",
                retryable=False,
                next_action="Call calendar_list to see the event.",
            )
        if status in (401, 403) and not limited:
            raise CalendarFailure(
                "not_authorized",
                "Google Calendar refused the request.",
                retryable=False,
                next_action="Tell the user that the calendar credential has no access.",
            )
        if limited or status >= 500:
            raise CalendarFailure(
                "http_error",
                f"Google Calendar returned HTTP {status}.",
                retryable=True,
                next_action="Call once more. If it fails again, tell the user the calendar is unavailable.",
            )
        raise CalendarFailure(
            "rejected",
            f"Google Calendar rejected the request (HTTP {status}"
            + (f", {reason}" if reason else "")
            + ").",
            retryable=False,
            next_action="Check the arguments. Do not retry the same call.",
        )

    async def zone_name(self, trace_id: str) -> str | None:
        """Return the calendar's own time zone name, or ``None`` when Google gives none.

        Args:
            trace_id: Trace id for the log.

        Returns:
            The IANA name from the ``timeZone`` field of an events list.

        Raises:
            CalendarFailure: On a request failure.
        """
        body = await self._call(
            "zone",
            "GET",
            self._events,
            trace_id=trace_id,
            params={"maxResults": 1, "fields": "timeZone"},
        )
        zone = body.get("timeZone")
        return zone if isinstance(zone, str) else None

    async def list_events(
        self, time_min: str, time_max: str, max_results: int, trace_id: str
    ) -> Mapping[str, object]:
        """List single events in a range, ordered by start time.

        Args:
            time_min: Range start, RFC 3339 with an offset.
            time_max: Range end, RFC 3339 with an offset.
            max_results: The most events to return.
            trace_id: Trace id for the log.

        Returns:
            The response with ``timeZone`` and ``items``.

        Raises:
            CalendarFailure: On a request failure.
        """
        return await self._call(
            "list",
            "GET",
            self._events,
            trace_id=trace_id,
            params={
                "timeMin": time_min,
                "timeMax": time_max,
                "maxResults": max_results,
                "singleEvents": "true",
                "orderBy": "startTime",
                "fields": f"timeZone,items({EVENT_FIELDS})",
            },
        )

    async def get_event(self, event_id: str, trace_id: str) -> Mapping[str, object]:
        """Read one event.

        Args:
            event_id: The event id (checked).
            trace_id: Trace id for the log.

        Returns:
            The event with the whitelisted fields.

        Raises:
            CalendarFailure: ``invalid_event_id``, ``event_not_found`` or a request failure.
        """
        return await self._call(
            "get",
            "GET",
            self._event_url(event_id),
            trace_id=trace_id,
            params={"fields": EVENT_FIELDS},
        )

    async def insert_event(self, body: Mapping[str, object], trace_id: str) -> Mapping[str, object]:
        """Create one event. No attendee and no email.

        Args:
            body: The event body, built by the tool from its whitelist.
            trace_id: Trace id for the log.

        Returns:
            The created event with the whitelisted fields.

        Raises:
            CalendarFailure: On a request failure.
        """
        return await self._call(
            "insert",
            "POST",
            self._events,
            trace_id=trace_id,
            params={"sendUpdates": "none", "fields": EVENT_FIELDS},
            body=body,
        )

    async def patch_event(
        self, event_id: str, body: Mapping[str, object], trace_id: str
    ) -> Mapping[str, object]:
        """Change fields of one event. No email.

        Args:
            event_id: The event id (checked).
            body: Only the fields to change.
            trace_id: Trace id for the log.

        Returns:
            The changed event with the whitelisted fields.

        Raises:
            CalendarFailure: ``invalid_event_id``, ``event_not_found`` or a request failure.
        """
        return await self._call(
            "patch",
            "PATCH",
            self._event_url(event_id),
            trace_id=trace_id,
            params={"sendUpdates": "none", "fields": EVENT_FIELDS},
            body=body,
        )

    async def delete_event(self, event_id: str, trace_id: str) -> None:
        """Delete one event. No email.

        Args:
            event_id: The event id (checked).
            trace_id: Trace id for the log.

        Raises:
            CalendarFailure: ``invalid_event_id``, ``event_not_found`` or a request failure.
        """
        await self._call(
            "delete",
            "DELETE",
            self._event_url(event_id),
            trace_id=trace_id,
            params={"sendUpdates": "none"},
        )


def clear_token_cache() -> None:
    """Forget every cached access token. For tests."""
    _TOKENS.clear()
