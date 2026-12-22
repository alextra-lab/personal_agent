"""A fake Google token endpoint and Calendar API for the calendar tests (FRE-1747).

Every value is made up. The RSA key pair is generated here, so no real key is in the repository.
The fake checks what a real Google would check and the tools must get right:

* the token request carries a JWT that verifies against the generated public key, with the fixed
  audience and the narrow scope;
* every call to the Calendar API carries the bearer token and addresses the configured
  calendar only. A request for any other path is recorded in ``violations`` and answered 404.

The fake returns a larger event than the tools ask for (it adds ``creator``, ``organizer`` and
``htmlLink``, which hold the made-up service account address and calendar id), so a test can
show that the tools do not pass those fields on.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, quote

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from personal_agent.config import settings
from personal_agent.tools import google_calendar_client as client_module

CALENDAR_ID = "seshat-test-0001@group.example.invalid"
SA_EMAIL = "calendar-test@example.invalid"
ACCESS_TOKEN = "ya29.made-up-access-token-for-tests"
CALENDAR_PATH = f"/calendar/v3/calendars/{quote(CALENDAR_ID, safe='')}/events"


def make_key() -> tuple[str, str, str]:
    """Generate a key pair for one test run.

    Returns:
        The base64 key file (the value of the setting), the PEM private key and the PEM
        public key.
    """
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    key_file = {"type": "service_account", "client_email": SA_EMAIL, "private_key": private_pem}
    return base64.b64encode(json.dumps(key_file).encode()).decode(), private_pem, public_pem


class FakeGoogle:
    """In-memory Google. Use ``handler`` as the transport of the tools' HTTP client."""

    def __init__(self, public_pem: str) -> None:
        self.public_pem = public_pem
        self.zone = "Europe/Paris"
        self.events: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.violations: list[str] = []
        self.assertions: list[str] = []
        self.token_status = 200
        self.api_status: int | None = None
        self._counter = 0

    # ── seeding and reading ──────────────────────────────────────────────────────────

    def add_event(
        self, summary: str, start: dict[str, str], end: dict[str, str], **fields: Any
    ) -> str:
        """Add an event as Google stores it, and return its id."""
        self._counter += 1
        event_id = f"ev{self._counter:024d}"
        self.events[event_id] = self._full(event_id, summary, start, end, **fields)
        return event_id

    def _full(
        self, event_id: str, summary: str, start: dict[str, str], end: dict[str, str], **fields: Any
    ) -> dict[str, Any]:
        return {
            "id": event_id,
            "status": "confirmed",
            "summary": summary,
            "start": start,
            "end": end,
            "htmlLink": f"https://calendar.example.invalid/event?eid={event_id}&cid={CALENDAR_ID}",
            "creator": {"email": SA_EMAIL},
            "organizer": {"email": CALENDAR_ID},
            **fields,
        }

    def api_requests(self) -> list[httpx.Request]:
        """Return the requests that went to the Calendar API host."""
        return [r for r in self.requests if r.url.host == "www.googleapis.com"]

    def writes(self) -> list[httpx.Request]:
        """Return the Calendar API requests that change something."""
        return [r for r in self.api_requests() if r.method in ("POST", "PATCH", "DELETE")]

    # ── the transport ────────────────────────────────────────────────────────────────

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Answer one request."""
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return self._token(request)
        if request.url.host != "www.googleapis.com":
            self.violations.append(f"unexpected host {request.url.host}")
            return httpx.Response(404, json={})
        if request.headers.get("authorization") != f"Bearer {ACCESS_TOKEN}":
            return httpx.Response(401, json={"error": {"errors": [{"reason": "authError"}]}})
        if self.api_status is not None:
            return httpx.Response(
                self.api_status, json={"error": {"errors": [{"reason": "backendError"}]}}
            )
        raw = request.url.raw_path.decode().split("?")[0]
        if raw != CALENDAR_PATH and not raw.startswith(CALENDAR_PATH + "/"):
            self.violations.append(raw)
            return httpx.Response(404, json={})
        tail = raw[len(CALENDAR_PATH) :].lstrip("/")
        return self._events(request, tail)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        assertion = form["assertion"][0]
        self.assertions.append(assertion)
        claims = jwt.decode(
            assertion, self.public_pem, algorithms=["RS256"], audience=client_module.TOKEN_URL
        )
        assert claims["iss"] == SA_EMAIL
        assert claims["scope"] == client_module.SCOPE
        assert "sub" not in claims
        if self.token_status != 200:
            return httpx.Response(self.token_status, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 3600})

    def _events(self, request: httpx.Request, tail: str) -> httpx.Response:
        params = request.url.params
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET" and not tail:
            if params.get("fields") == "timeZone":
                return httpx.Response(200, json={"timeZone": self.zone})
            return self._list(params)
        if request.method == "POST" and not tail:
            self._counter += 1
            event_id = f"ev{self._counter:024d}"
            created = self._full(
                event_id,
                body.get("summary", ""),
                body["start"],
                body["end"],
                **{k: v for k, v in body.items() if k not in ("summary", "start", "end")},
            )
            self.events[event_id] = created
            return httpx.Response(200, json=created)
        event = self.events.get(tail)
        if event is None:
            return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
        if request.method == "GET":
            return httpx.Response(200, json=event)
        if request.method == "PATCH":
            event.update(body)
            return httpx.Response(200, json=event)
        if request.method == "DELETE":
            del self.events[tail]
            return httpx.Response(204)
        return httpx.Response(405, json={})

    def _list(self, params: httpx.QueryParams) -> httpx.Response:
        low = datetime.fromisoformat(params["timeMin"])
        high = datetime.fromisoformat(params["timeMax"])
        items = []
        for event in self.events.values():
            start = _instant(event["start"])
            end = _instant(event["end"])
            if end > low and start < high:
                items.append((start, event))
        items.sort(key=lambda pair: pair[0])
        limit = int(params.get("maxResults", "250"))
        return httpx.Response(
            200, json={"timeZone": self.zone, "items": [e for _, e in items][:limit]}
        )


def _instant(block: dict[str, str]) -> datetime:
    if "dateTime" in block:
        return datetime.fromisoformat(block["dateTime"])
    return datetime.fromisoformat(block["date"]).replace(tzinfo=UTC)


def install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> FakeGoogle:
    """Set the settings and route the client's HTTP through a fake Google.

    Args:
        monkeypatch: The test's monkeypatch.
        handler: A replacement transport handler, or ``None`` for the fake itself.

    Returns:
        The fake.
    """
    key_b64, _, public_pem = make_key()
    fake = FakeGoogle(public_pem)
    monkeypatch.setattr(settings, "google_calendar_sa_key_b64", SecretStr(key_b64))
    monkeypatch.setattr(settings, "google_calendar_id", SecretStr(CALENDAR_ID))
    client_module.clear_token_cache()

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler or fake.handler), **kwargs)

    monkeypatch.setattr(client_module, "create_guarded_http_client", factory)
    return fake
