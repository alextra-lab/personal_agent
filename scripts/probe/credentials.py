"""Credentials of the probe client and redaction of secrets (FRE-1888).

The probe runner reads the Cloudflare Access service token of the probe user from one file on the
host. The file must be mode 0600 or narrower. This module checks the mode, parses the file and
builds the headers. It also holds the redaction that every log line and every error message
passes through.

The file holds ``KEY=VALUE`` lines. A line that starts with ``#`` is a comment.

* ``PROBE_BASE_URL`` — the public origin of the gateway, for example ``https://seshat.example.invalid``.
* ``CF_PROBE_CLIENT_ID`` — client id of the service token.
* ``CF_PROBE_CLIENT_SECRET`` — client secret of the service token.
* ``PROBE_WS_ORIGIN`` — optional. The ``Origin`` of the WebSocket upgrade. It defaults to the
  origin of ``PROBE_BASE_URL`` and must be in the gateway's ``allowed_ws_origins``.
* ``PROBE_PWA_URL`` — optional. The public origin of the PWA, for the browser probe (FRE-1919).
  It defaults to ``PROBE_BASE_URL``, because the PWA and the gateway share one host.

Error messages name the keys. They never print a value.
"""

from __future__ import annotations

import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_CREDENTIALS_PATH: Path = Path.home() / ".config" / "seshat-probe" / "credentials"

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_REQUIRED_KEYS: tuple[str, ...] = ("PROBE_BASE_URL", "CF_PROBE_CLIENT_ID", "CF_PROBE_CLIENT_SECRET")
_TICKET_IN_URL = re.compile(r"(ticket=)[^&\s'\"]+")

REDACTED = "***"


class ProbeConfigError(Exception):
    """The credentials file is missing, too open or incomplete. The message holds no value."""


@dataclass(frozen=True)
class ProbeCredentials:
    """The probe client's identity and the gateway it talks to.

    Attributes:
        base_url: Public origin of the gateway, without a path.
        client_id: Cloudflare Access client id of the probe token.
        client_secret: Cloudflare Access client secret of the probe token.
        ws_origin: ``Origin`` header of the WebSocket upgrade.
        pwa_url: Public origin of the PWA. Empty means the PWA shares the host of ``base_url``.
    """

    base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    ws_origin: str
    pwa_url: str = ""

    @property
    def pwa_origin(self) -> str:
        """Return the origin of the PWA that the browser probe opens.

        Returns:
            ``pwa_url`` when the file sets it, else ``base_url``.
        """
        return self.pwa_url or self.base_url

    def headers(self) -> dict[str, str]:
        """Return the Cloudflare Access headers. Cloudflare turns them into a signed JWT.

        Returns:
            The two service-token headers.
        """
        return {
            "CF-Access-Client-Id": self.client_id,
            "CF-Access-Client-Secret": self.client_secret,
        }

    def secret_values(self) -> tuple[str, ...]:
        """Return every value that must never reach a log or an error message.

        Returns:
            The client id and the client secret.
        """
        return (self.client_id, self.client_secret)


class Redactor:
    """Replace known secret values, and any ``ticket=`` query value, in text."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Create a redactor.

        Args:
            secrets: Values to hide. Empty strings are ignored.
        """
        self._secrets: set[str] = {s for s in secrets if s}

    def add(self, secret: str) -> None:
        """Add one more secret value, for example a WebSocket ticket.

        Args:
            secret: The value to hide. An empty string is ignored.
        """
        if secret:
            self._secrets.add(secret)

    def __call__(self, text: str) -> str:
        """Return ``text`` with every secret replaced.

        Args:
            text: Any text, such as an exception message or a response body.

        Returns:
            The text without the secrets.
        """
        # Longest first: a secret that contains another one must go first.
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, REDACTED)
        return _TICKET_IN_URL.sub(rf"\1{REDACTED}", text)


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _validate_base_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.username or parts.password:
        raise ProbeConfigError("PROBE_BASE_URL must not hold a user or a password")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProbeConfigError("PROBE_BASE_URL must be an origin: scheme and host only")
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return
    if parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return
    raise ProbeConfigError("PROBE_BASE_URL must use https (http only for a loopback host)")


def _parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_credentials(path: Path) -> ProbeCredentials:
    """Read the credentials file. Refuse a file that is wider than mode 0600.

    Args:
        path: The credentials file.

    Returns:
        The parsed credentials.

    Raises:
        ProbeConfigError: The file is missing, is not a regular file, has a mode wider than
            0600, lacks a key, or holds an unsafe base URL. The message names keys only.
    """
    try:
        info = path.stat()
    except OSError as exc:
        raise ProbeConfigError(f"credentials file not readable: {type(exc).__name__}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ProbeConfigError("credentials path is not a regular file")
    mode = stat.S_IMODE(info.st_mode)
    if mode & ~0o600:
        raise ProbeConfigError(
            f"credentials file mode is {mode:04o}; refusing to read it (needs 0600 or narrower)"
        )
    values = _parse(path.read_text(encoding="utf-8"))
    missing = [key for key in _REQUIRED_KEYS if not values.get(key)]
    if missing:
        raise ProbeConfigError("credentials file lacks: " + ", ".join(missing))
    base_url = values["PROBE_BASE_URL"].rstrip("/")
    _validate_base_url(base_url)
    ws_origin = values.get("PROBE_WS_ORIGIN") or _origin_of(base_url)
    pwa_url = values.get("PROBE_PWA_URL", "").rstrip("/")
    if pwa_url:
        try:
            _validate_base_url(pwa_url)
        except ProbeConfigError as exc:
            raise ProbeConfigError(str(exc).replace("PROBE_BASE_URL", "PROBE_PWA_URL")) from exc
    return ProbeCredentials(
        base_url=base_url,
        client_id=values["CF_PROBE_CLIENT_ID"],
        client_secret=values["CF_PROBE_CLIENT_SECRET"],
        ws_origin=ws_origin,
        pwa_url=pwa_url,
    )
