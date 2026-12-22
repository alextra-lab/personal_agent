"""Parse the Google service account key of the calendar tools (FRE-1747).

The key reaches the process as one environment value: the JSON key file, base64-encoded on one
line. This module decodes it and checks its shape. It is a leaf module (no ``personal_agent``
imports), so the settings can call it while they load.

Every message here is fixed text. None of them holds a byte of the value, so a failure cannot
echo the key.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass, field

_PEM_HEADERS = ("-----BEGIN PRIVATE KEY-----", "-----BEGIN RSA PRIVATE KEY-----")


class GoogleCalendarKeyError(ValueError):
    """The key value is not a base64 service account key file. The message never holds the value."""


@dataclass(frozen=True)
class ServiceAccountKey:
    """The two fields of a service account key file that the tools use.

    Attributes:
        client_email: The service account address. Private: it is not logged or returned.
        private_key_pem: The PEM private key. Private: it is not logged or returned.
    """

    client_email: str = field(repr=False)
    private_key_pem: str = field(repr=False)


def parse_service_account_key(value: str) -> ServiceAccountKey:
    """Decode and check a base64 service account key file.

    Args:
        value: The key file, base64-encoded on one line (standard or URL-safe alphabet).

    Returns:
        The key.

    Raises:
        GoogleCalendarKeyError: The value is not base64, not a JSON object, not a service
            account key, or has no usable address or PEM private key.
    """
    text = value.strip()
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except binascii.Error, ValueError:
        raw = b""
    try:
        data = json.loads(raw.decode("utf-8")) if raw else None
    except UnicodeDecodeError, ValueError:
        data = None
    if not isinstance(data, dict):
        raise GoogleCalendarKeyError(
            "the calendar key must be the service account JSON key file, base64-encoded on one line"
        )
    email = data.get("client_email")
    pem = data.get("private_key")
    if data.get("type") != "service_account":
        raise GoogleCalendarKeyError("the calendar key file is not a service account key")
    if not isinstance(email, str) or "@" not in email:
        raise GoogleCalendarKeyError("the calendar key file has no service account address")
    if not isinstance(pem, str) or not pem.strip().startswith(_PEM_HEADERS):
        raise GoogleCalendarKeyError("the calendar key file has no PEM private key")
    return ServiceAccountKey(client_email=email, private_key_pem=pem)


def valid_calendar_id(value: str) -> bool:
    """Return True when ``value`` can be one calendar id in a URL path segment.

    Args:
        value: The configured calendar id.

    Returns:
        False for an empty value, a path separator, whitespace, a ``..`` sequence or any
        character outside the set that Google calendar ids use.
    """
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._@#+-")
    return 0 < len(value) <= 256 and ".." not in value and set(value) <= allowed
