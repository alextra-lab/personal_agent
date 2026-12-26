"""Brave Image Search: one request for each subject, safe search strict (FRE-2006).

Endpoint: ``GET https://api.search.brave.com/res/v1/images/search`` with the header
``X-Subscription-Token``. The Search plan of Brave covers it ($5 per 1,000 requests, the same as the
web endpoints; docs read 2026-12-26). Parameters used: ``q``, ``safesearch=strict`` (set on every call,
though it is the default of the endpoint), ``count`` and ``spellcheck``. ``might_be_offensive`` results
are dropped.

The response names for each result the page (``url``), the site (``source``), the title, and the
original file (``properties.url``). The proxied ``thumbnail`` of Brave is used only when the original
address is missing, and then the stored bytes come from Brave, not from the site (see the PR note on
the licence).

Licence note, stated rather than hidden: the terms of Brave allow transient storage of search results
only. The stored titles and links are as much a part of the answer as those of ``web_search``; the
picture bytes come from the original site, not from Brave, and stay subject to the rights of their
owners. The owner decides whether a plan with storage rights is needed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx

from personal_agent.config import settings
from personal_agent.pictures.download import is_fetchable_url
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

BRAVE_IMAGES_URL = "https://api.search.brave.com/res/v1/images/search"
#: ``api_costs.model`` of this endpoint.
COST_MODEL = "brave/images"
#: ``api_costs.purpose`` of the rows of this tool.
COST_PURPOSE = "picture_search"
#: The results that one request asks for. A few more than the 2 that are shown: some downloads fail.
RESULTS_PER_REQUEST = 10
_MAX_TITLE_CHARS = 300
_MAX_SITE_CHARS = 120
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩]")

SearchFailure = Literal["no_key", "not_in_plan", "rate_limited", "unavailable"]


class PictureSearchError(Exception):  # noqa: N818 — the failure of one request, mapped by the tool
    """The image search did not serve a request.

    Attributes:
        kind: ``no_key``, ``not_in_plan`` (HTTP 400 ``OPTION_NOT_IN_PLAN`` or 403
            ``API_KEY_NOT_GRANTED``: the plan or the key has no Images endpoint), ``rate_limited`` or
            ``unavailable``.
        billed: True when the vendor answered 2xx, so the request cost money.
    """

    def __init__(self, kind: SearchFailure, *, billed: bool = False) -> None:
        """Keep the kind and the billing flag."""
        super().__init__(kind)
        self.kind: SearchFailure = kind
        self.billed = billed


@dataclass(frozen=True)
class Candidate:
    """One image result, cleaned.

    Attributes:
        title: The title, with control characters removed.
        site: The site name (a domain), may be empty.
        page_url: The page that holds the picture: an ``http`` or ``https`` address.
        image_url: The address of the picture file to download.
        from_proxy: True when ``image_url`` is the thumbnail that Brave proxies.
    """

    title: str
    site: str
    page_url: str
    image_url: str
    from_proxy: bool


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_CONTROL.sub(" ", value).split())[:limit]


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def build_params(subject: str) -> dict[str, str | int]:
    """Build the query parameters of one image search.

    Args:
        subject: What the person wants to see, as one short phrase.

    Returns:
        The parameters, with ``safesearch`` always ``strict``.
    """
    return {
        "q": subject,
        "safesearch": "strict",
        "count": RESULTS_PER_REQUEST,
        "spellcheck": "true",
    }


def parse_candidates(data: object) -> list[Candidate]:
    """Read the usable results of an image search response, in Brave's order.

    A result is dropped when it is marked ``might_be_offensive``, has no page address or no picture
    address that the download may try. The page address is shown to the person as a link, so it must
    be an ``http`` or ``https`` address too.

    Args:
        data: The decoded JSON body.

    Returns:
        The candidates. May be empty.

    Raises:
        ValueError: The body has no ``results`` list.
    """
    results = _mapping(data).get("results")
    if not isinstance(results, list):
        raise ValueError("Brave image response has no results list")
    out: list[Candidate] = []
    for item in results:
        row = _mapping(item)
        if _mapping(row.get("extra")).get("might_be_offensive") is True:
            continue
        page_url = row.get("url")
        if not isinstance(page_url, str) or not is_fetchable_url(page_url):
            continue
        original = _mapping(row.get("properties")).get("url")
        thumbnail = _mapping(row.get("thumbnail")).get("src")
        from_proxy = False
        image_url = original if isinstance(original, str) and is_fetchable_url(original) else None
        if image_url is None and isinstance(thumbnail, str) and is_fetchable_url(thumbnail):
            image_url, from_proxy = thumbnail, True
        if image_url is None:
            continue
        site = _clean_text(row.get("source"), _MAX_SITE_CHARS) or (
            urlsplit(page_url).hostname or ""
        )
        out.append(
            Candidate(
                title=_clean_text(row.get("title"), _MAX_TITLE_CHARS) or site,
                site=site,
                page_url=page_url,
                image_url=image_url,
                from_proxy=from_proxy,
            )
        )
    return out


async def search_images(client: httpx.AsyncClient, subject: str) -> list[Candidate]:
    """Run one Brave Image Search request.

    Args:
        client: A guarded client (its timeout bounds the request).
        subject: The phrase to search.

    Returns:
        The candidates, in Brave's order.

    Raises:
        PictureSearchError: No key, the plan has no Images endpoint, a rate limit, or any other
            failure. ``billed`` is True when the vendor answered 2xx but the body was unreadable.
    """
    key = settings.brave_api_key.get_secret_value().strip() if settings.brave_api_key else ""
    if not key:
        raise PictureSearchError("no_key")
    try:
        response = await client.get(
            BRAVE_IMAGES_URL,
            headers={"x-subscription-token": key, "Accept": "application/json"},
            params=build_params(subject),
        )
    except httpx.HTTPError as exc:
        raise PictureSearchError("unavailable") from exc
    status = response.status_code
    if status == 403 or (status == 400 and b"OPTION_NOT_IN_PLAN" in response.content):
        raise PictureSearchError("not_in_plan")
    if status == 429:
        raise PictureSearchError("rate_limited")
    if not 200 <= status < 300:
        raise PictureSearchError("unavailable")
    try:
        return parse_candidates(response.json())
    except ValueError as exc:
        raise PictureSearchError("unavailable", billed=True) from exc
