"""Download one picture from the web, with hard limits (FRE-2006).

The address comes from a search result, so any site can be named. The download:

* goes through ``create_guarded_http_client`` (the domain guard, on every redirect) and refuses private
  and internal targets on every hop, as ``fetch_url`` does;
* takes only ``http`` and ``https`` addresses on the ports 80 and 443, with no credentials;
* reads the body as a stream and stops at ``MAX_DOWNLOAD_BYTES``: the announced length is not trusted;
* never trusts the content type: the decode step looks at the bytes;
* sends no cookies and no credentials of Seshat.

Residual gap, as in ``fetch_url``: the checked DNS answer is not pinned for the connect, so a rebinding
answer between the check and the connect is not closed here.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from personal_agent.pictures.decode import MAX_DOWNLOAD_BYTES, PictureRefused
from personal_agent.security import EgressBlockedError, create_guarded_http_client
from personal_agent.tools.fetch import FetchError, _reject_private_targets

#: The longest address that is accepted.
MAX_URL_CHARS = 2000
_ALLOWED_PORTS = frozenset({None, 80, 443})
_USER_AGENT = "Mozilla/5.0 (compatible; SeshatPictureFetch/1.0)"


class PictureNotFetched(Exception):  # noqa: N818 — a refusal of one picture, not a program error
    """One picture could not be downloaded. Never carries the address or the body.

    Attributes:
        reason: A short code for the log: ``bad_url``, ``blocked``, ``http_error``, ``too_large``,
            ``timeout`` or ``network``.
    """

    def __init__(self, reason: str) -> None:
        """Keep the reason code."""
        super().__init__(reason)
        self.reason = reason


def is_fetchable_url(url: str) -> bool:
    """Whether ``url`` is an ``http`` or ``https`` address that the download may try.

    Args:
        url: The address from a search result.

    Returns:
        True for a plain web address on port 80 or 443 with no credentials.
    """
    if not url or len(url) > MAX_URL_CHARS or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and port in _ALLOWED_PORTS
    )


def make_picture_client(
    *, timeout_seconds: float, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """Build the guarded client for the downloads of one tool call.

    Args:
        timeout_seconds: The time limit of each phase of a request.
        transport: A transport for tests (a fake server). Production passes none.

    Returns:
        A client that follows at most 3 redirects, with the domain guard and the private-target
        check on every hop.
    """
    return create_guarded_http_client(
        timeout=timeout_seconds,
        follow_redirects=True,
        max_redirects=3,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "image/webp,image/jpeg,image/png,image/*;q=0.8",
        },
        event_hooks={"request": [_reject_private_targets]},
        transport=transport,
    )


async def download_picture(client: httpx.AsyncClient, url: str) -> bytes:
    """Download the bytes of one picture, at most ``MAX_DOWNLOAD_BYTES``.

    Args:
        client: The client of :func:`make_picture_client`.
        url: The address of the picture file.

    Returns:
        The body bytes, which are not yet checked: pass them to ``normalise_picture``.

    Raises:
        PictureNotFetched: The address is not allowed, the target is blocked, the site answered with
            an error, the body is too large, or the network failed.
        PictureRefused: The announced or the real length is above the limit.
    """
    if not is_fetchable_url(url):
        raise PictureNotFetched("bad_url")
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise PictureNotFetched("http_error")
            announced = response.headers.get("content-length", "")
            if announced.isdigit() and int(announced) > MAX_DOWNLOAD_BYTES:
                raise PictureRefused("too_large")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise PictureRefused("too_large")
            return bytes(body)
    except PictureNotFetched, PictureRefused:
        raise
    except (EgressBlockedError, FetchError) as exc:
        raise PictureNotFetched("blocked") from exc
    except httpx.TimeoutException as exc:
        raise PictureNotFetched("timeout") from exc
    except httpx.HTTPError as exc:
        raise PictureNotFetched("network") from exc
