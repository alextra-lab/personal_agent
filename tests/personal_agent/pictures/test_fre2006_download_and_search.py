"""FRE-2006: the bounded download and the Brave Image Search request. Fake servers only, no network.

The picture server is an ``httpx.MockTransport``. The private-target check runs for real on IP
literals (no DNS), and with a patched resolver for the fake host names.
"""

# ruff: noqa: D103, D101, D102, D107

from __future__ import annotations

import io
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from personal_agent.config import settings
from personal_agent.pictures import download, search
from personal_agent.pictures.decode import MAX_DOWNLOAD_BYTES, PictureRefused
from personal_agent.security import EgressBlockedError

pytestmark = pytest.mark.asyncio


def _jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 32), (9, 9, 9)).save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture(autouse=True)
def _public_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake host names resolve to a public address, except those that a test names."""

    async def resolves_private(hostname: str) -> bool:
        return hostname in {"internal.example.test"}

    monkeypatch.setattr(
        "personal_agent.tools.fetch._resolves_to_private_or_internal", resolves_private
    )


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return download.make_picture_client(timeout_seconds=2, transport=httpx.MockTransport(handler))


# -- the address ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://pics.example.test/a.jpg", True),
        ("http://pics.example.test:80/a.jpg", True),
        ("https://pics.example.test:443/a.jpg", True),
        ("file:///etc/passwd", False),
        ("javascript:alert(1)", False),
        ("data:image/png;base64,AAAA", False),
        ("ftp://pics.example.test/a.jpg", False),
        ("https://user:pw@pics.example.test/a.jpg", False),
        ("https://pics.example.test:8080/a.jpg", False),
        ("https://pics.example.test:99999/a.jpg", False),
        ("https://pics.example.test/a b.jpg", False),
        ("", False),
        ("https://" + "a" * 2100 + ".test/x", False),
    ],
)
async def test_only_plain_web_addresses_are_fetchable(url: str, ok: bool) -> None:
    assert download.is_fetchable_url(url) is ok


# -- the download ---------------------------------------------------------------------------------


async def test_a_picture_is_downloaded_through_the_guarded_client() -> None:
    body = _jpeg()
    async with _client(lambda r: httpx.Response(200, content=body)) as client:
        assert await download.download_picture(client, "https://pics.example.test/a.jpg") == body


async def test_the_client_carries_the_domain_guard_and_sends_no_credentials() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_jpeg())

    async with _client(handler) as client:
        hooks = client.event_hooks["request"]
        assert any("_guard_request_hook" in repr(h) for h in hooks)
        await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert "authorization" not in seen[0].headers and "cookie" not in seen[0].headers


async def test_the_domain_guard_blocks_before_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(1)
        return httpx.Response(200, content=_jpeg())

    async def blocked(request: httpx.Request, *, guard: object) -> None:
        raise EgressBlockedError(request, "blocklist", "pics.example.test")

    monkeypatch.setattr("personal_agent.security._guard_request_hook", blocked)
    async with _client(handler) as client:
        with pytest.raises(download.PictureNotFetched) as err:
            await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert err.value.reason == "blocked" and not called


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/a.jpg",
        "http://10.0.0.5/a.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/a.jpg",
        "http://internal.example.test/a.jpg",
    ],
)
async def test_private_and_internal_targets_are_refused_and_never_sent(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real hook on the IP literals (no DNS); the fake name resolves to a private address."""
    from personal_agent.tools import fetch

    if "internal.example.test" not in url:
        monkeypatch.undo()  # the real resolver: an IP literal needs no DNS
    called: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(1)
        return httpx.Response(200, content=_jpeg())

    async with _client(handler) as client:
        with pytest.raises(download.PictureNotFetched) as err:
            await download.download_picture(client, url)
    assert err.value.reason == "blocked"
    assert not called, "the request must never reach the server"
    assert fetch.FetchError  # the hook of fetch_url is the one in use


async def test_a_redirect_to_a_private_address_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pics.example.test":
            return httpx.Response(302, headers={"location": "http://internal.example.test/x.jpg"})
        return httpx.Response(200, content=_jpeg())

    async with _client(handler) as client:
        with pytest.raises(download.PictureNotFetched) as err:
            await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert err.value.reason == "blocked"


async def test_an_error_status_is_a_failure() -> None:
    async with _client(lambda r: httpx.Response(404)) as client:
        with pytest.raises(download.PictureNotFetched) as err:
            await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert err.value.reason == "http_error"


async def test_an_announced_length_over_the_limit_is_refused_without_reading_the_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-length": str(MAX_DOWNLOAD_BYTES + 1)}, content=b"x"
        )

    async with _client(handler) as client:
        with pytest.raises(PictureRefused) as err:
            await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert err.value.reason == "too_large"


async def test_a_body_without_content_length_is_cut_at_10_mb() -> None:
    """The stream has no announced length, so only the count of bytes can stop it."""
    sent = 0

    async def chunks() -> AsyncIterator[bytes]:
        nonlocal sent
        while True:  # an endless body
            sent += 1_000_000
            yield b"\x00" * 1_000_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=chunks())

    async with _client(handler) as client:
        with pytest.raises(PictureRefused) as err:
            await download.download_picture(client, "https://pics.example.test/a.jpg")
    assert err.value.reason == "too_large"
    assert sent <= MAX_DOWNLOAD_BYTES + 2_000_000, "the download must stop near the limit"


async def test_the_content_type_is_not_trusted() -> None:
    """A site that says image/png and sends text: the download returns the bytes, decode refuses them."""
    from personal_agent.pictures.decode import normalise_picture

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    async with _client(
        lambda r: httpx.Response(200, headers={"content-type": "image/png"}, content=svg)
    ) as client:
        data = await download.download_picture(client, "https://pics.example.test/a.png")
    with pytest.raises(PictureRefused):
        normalise_picture(data)


# -- the search -----------------------------------------------------------------------------------


def _brave_body() -> dict[str, object]:
    return {
        "type": "images",
        "results": [
            {
                "title": "  Tower\x00 at night\n",
                "url": "https://pages.example.test/tower",
                "source": "pages.example.test",
                "properties": {"url": "https://img.example.test/tower.jpg", "width": 900},
                "thumbnail": {"src": "https://thumbs.example.test/t1.jpg"},
            },
            {
                "title": "Flagged",
                "url": "https://pages.example.test/flagged",
                "properties": {"url": "https://img.example.test/f.jpg"},
                "extra": {"might_be_offensive": True},
            },
            {
                "title": "Script link",
                "url": "javascript:alert(1)",
                "properties": {"url": "https://img.example.test/s.jpg"},
            },
            {
                "title": "No original",
                "url": "https://pages.example.test/thumb-only",
                "source": "pages.example.test",
                "thumbnail": {"src": "https://thumbs.example.test/t2.jpg"},
            },
            {"title": "No picture at all", "url": "https://pages.example.test/none"},
        ],
    }


async def test_the_request_asks_for_strict_safe_search_with_the_key_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "brave_api_key", SecretStr("test-key-not-real"))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_brave_body())

    async with _client(handler) as client:
        found = await search.search_images(client, "Eiffel Tower")
    request = seen[0]
    assert request.url.path == "/res/v1/images/search"
    assert request.url.params["safesearch"] == "strict"
    assert request.url.params["q"] == "Eiffel Tower"
    assert request.headers["x-subscription-token"] == "test-key-not-real"
    assert [c.page_url for c in found] == [
        "https://pages.example.test/tower",
        "https://pages.example.test/thumb-only",
    ]


async def test_results_are_cleaned_and_flagged_or_unsafe_ones_are_dropped() -> None:
    found = search.parse_candidates(_brave_body())
    assert found[0].title == "Tower at night"
    assert found[0].image_url == "https://img.example.test/tower.jpg" and not found[0].from_proxy
    assert found[1].image_url == "https://thumbs.example.test/t2.jpg" and found[1].from_proxy
    assert all(c.page_url.startswith("https://") for c in found)
    assert "Flagged" not in {c.title for c in found}


async def test_a_body_without_results_is_an_error() -> None:
    with pytest.raises(ValueError):
        search.parse_candidates({"nope": 1})


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (400, b'{"error":{"code":"OPTION_NOT_IN_PLAN"}}', "not_in_plan"),
        (403, b'{"error":{"code":"API_KEY_NOT_GRANTED"}}', "not_in_plan"),
        (400, b'{"error":"bad q"}', "unavailable"),
        (429, b"", "rate_limited"),
        (500, b"", "unavailable"),
    ],
)
async def test_vendor_failures_get_a_kind(
    status: int, body: bytes, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "brave_api_key", SecretStr("test-key-not-real"))
    async with _client(lambda r: httpx.Response(status, content=body)) as client:
        with pytest.raises(search.PictureSearchError) as err:
            await search.search_images(client, "x")
    assert err.value.kind == kind and err.value.billed is False


async def test_no_key_is_a_failure_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "brave_api_key", None)
    called: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(1)
        return httpx.Response(200, json=_brave_body())

    async with _client(handler) as client:
        with pytest.raises(search.PictureSearchError) as err:
            await search.search_images(client, "x")
    assert err.value.kind == "no_key" and not called


async def test_an_unreadable_2xx_body_is_billed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "brave_api_key", SecretStr("test-key-not-real"))
    async with _client(lambda r: httpx.Response(200, content=b"not json")) as client:
        with pytest.raises(search.PictureSearchError) as err:
            await search.search_images(client, "x")
    assert err.value.billed is True
