"""Share snapshots of pages that load an old or an unknown toolkit file (FRE-1790).

Artifacts made before FRE-580 and FRE-1720 load ``katex@0.16.11`` and ``katex@0.16.47`` from
``/lib/``. The committed substitution map still pins both, so a share link and an HTML export work.
New artifacts use only the version of the manifest.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace

import httpx
import pytest
from fastapi import HTTPException

from personal_agent.config import settings
from personal_agent.dev_agent.toolkit import load_toolkit_assets
from personal_agent.observability.artifact_envelope.spec import load_lib_manifest
from personal_agent.service import share_links_router
from personal_agent.storage.artifact_export import (
    AssetFetcher,
    SubstitutionMap,
    compute_sri,
    load_substitution_map,
    verify_sri,
)

_ORIGIN = "https://artifacts.example.com"
_SHARE = "https://share.example.com"
_OLD_VERSIONS = ("0.16.11", "0.16.47")
_CDN = "https://cdn.jsdelivr.net/npm/katex@{version}/dist/{name}"

# The SHA-384 of the jsdelivr bytes, computed on 2026-12-02. They equal the pins that the map held
# when each version was current (commits 6b586268 and 61c7c00c).
_OLD_PINS = {
    "lib/katex@0.16.11/katex.min.js": (
        "sha384-7zkQWkzuo3B5mTepMUcHkMB5jZaolc2xDwL6VFqjFALcbeS9Ggm/Yr2r3Dy4lfFg"
    ),
    "lib/katex@0.16.11/katex.min.css": (
        "sha384-nB0miv6/jRmo5UMMR1wu3Gz6NLsoTkbqJghGIsx//Rlm+ZU03BU6SQNC66uf4l5+"
    ),
    "lib/katex@0.16.47/katex.min.js": (
        "sha384-CwjPRVHTvLiMBFjEoij+QZViMV5rhTOIp7CJzl24JEqpRDA1sJFHVXXLURktbYYp"
    ),
    "lib/katex@0.16.47/katex.min.css": (
        "sha384-nH0MfJ44wi1dd7w6jinlyBgljjS8EJAh2JBoRad8a3VDw2K69vfaaqm4WnR+gXtA"
    ),
}


class _Store:
    """Returns one page for every key."""

    def __init__(self, html: str) -> None:
        self._html = html

    async def get(self, r2_key: str, *, trace_id: str | None = None) -> bytes:
        """Return the page bytes."""
        return self._html.encode()


class _DictFetcher:
    """Serves bytes by URL. An unexpected URL is a test failure."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files

    async def fetch(self, url: str) -> bytes:
        """Return the bytes of ``url``."""
        return self._files[url]


def _page(*versions: str) -> str:
    tags = "".join(
        f'<link rel="stylesheet" href="{_ORIGIN}/lib/katex@{v}/katex.min.css">'
        f'<script src="{_ORIGIN}/lib/katex@{v}/katex.min.js"></script>'
        for v in versions
    )
    return f"<html><head>{tags}</head><body><span id=m></span></body></html>"


async def _snapshot(
    monkeypatch: pytest.MonkeyPatch, html: str, sub_map: SubstitutionMap, fetcher: AssetFetcher
) -> str:
    monkeypatch.setattr(share_links_router, "get_artifact_store", lambda: _Store(html))
    monkeypatch.setattr(share_links_router, "load_substitution_map", lambda: sub_map)
    monkeypatch.setattr(share_links_router, "_build_asset_fetcher", lambda _m: fetcher)
    return await share_links_router._html_snapshot(
        r2_key="artifact/x.html", share_base_url=_SHARE, trace_id="t"
    )


@pytest.fixture
def committed_map(monkeypatch: pytest.MonkeyPatch) -> SubstitutionMap:
    """The committed map with its own placeholder origin."""
    monkeypatch.setattr(settings, "artifacts_public_base_url", None)
    return load_substitution_map()


def test_the_map_pins_the_old_versions(committed_map: SubstitutionMap) -> None:
    """Each pin has a CORS-verified twin, so the lean export works too."""
    for path, sri in _OLD_PINS.items():
        asset = committed_map.by_lib_path[path]
        assert asset.sri == sri
        assert asset.substitutable


def test_new_work_gets_only_the_current_katex() -> None:
    """The prompt, its reference files and the dev-agent toolkit take assets from the manifest."""
    _, manifest = load_lib_manifest()
    current = {"katex@0.18.2/katex.min.js", "katex@0.18.2/katex.min.css"}
    assert {a.path for a in manifest if a.name == "katex"} == current
    assert {a.path for a in load_toolkit_assets() if "katex" in a.path} == current


@pytest.mark.asyncio
async def test_a_snapshot_inlines_both_old_versions(
    monkeypatch: pytest.MonkeyPatch, committed_map: SubstitutionMap
) -> None:
    """The committed paths and twins, with short stand-in bytes and their SRI."""
    font = b"woff2 bytes"
    files: dict[str, bytes] = {}
    entries = dict(committed_map.by_lib_path)
    for version in _OLD_VERSIONS:
        js = f"window.katex={{v:'{version}'}};".encode()
        css = f".katex-{version}{{src:url(fonts/KaTeX_Main-Regular.woff2)}}".encode()
        files[f"{_ORIGIN}/lib/katex@{version}/katex.min.js"] = js
        files[_CDN.format(version=version, name="katex.min.css")] = css
        files[_CDN.format(version=version, name="fonts/KaTeX_Main-Regular.woff2")] = font
        for name, data in (("katex.min.js", js), ("katex.min.css", css)):
            path = f"lib/katex@{version}/{name}"
            entries[path] = replace(entries[path], sri=compute_sri(data))
    sub_map = SubstitutionMap(origin=_ORIGIN, by_lib_path=entries)

    out = await _snapshot(monkeypatch, _page(*_OLD_VERSIONS), sub_map, _DictFetcher(files))

    for version in _OLD_VERSIONS:
        assert f"<script>window.katex={{v:'{version}'}};</script>" in out
        assert f"<style>.katex-{version}" in out
    assert out.count(f"url(data:font/woff2;base64,{base64.b64encode(font).decode()})") == 2
    assert _ORIGIN not in out
    assert "/lib/" not in out


@pytest.mark.asyncio
async def test_an_unmapped_toolkit_file_is_refused_and_named(
    monkeypatch: pytest.MonkeyPatch, committed_map: SubstitutionMap
) -> None:
    """The text must reach the owner, so the status is not a 502: the edge replaces its body."""
    with pytest.raises(HTTPException) as err:
        await _snapshot(monkeypatch, _page("0.15.0"), committed_map, _DictFetcher({}))
    assert err.value.status_code == 422
    assert "'lib/katex@0.15.0/katex.min" in err.value.detail
    assert "not in the pinned toolkit" in err.value.detail


class _CdnFetcher:
    """Fetches real bytes. A ``/lib/`` URL is read from its public twin, since R2 is not reachable."""

    def __init__(self, sub_map: SubstitutionMap) -> None:
        self._sub_map = sub_map
        self.fetched: dict[str, bytes] = {}

    async def fetch(self, url: str) -> bytes:
        """Return the bytes of ``url`` from jsdelivr, with up to four attempts."""
        target: str | None = url
        if url.startswith(f"{_ORIGIN}/"):
            path = url.removeprefix(f"{_ORIGIN}/")
            target = self._sub_map.by_lib_path[path].public_cdn_url
        assert target is not None
        for attempt in range(4):
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    response = await client.get(target)
                break
            except httpx.TransportError:
                if attempt == 3:
                    raise
                await asyncio.sleep(1 + attempt)
        assert response.status_code == 200, target
        self.fetched[target] = response.content
        return response.content


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_real_old_bytes_match_their_pins_and_are_inlined(
    monkeypatch: pytest.MonkeyPatch, committed_map: SubstitutionMap
) -> None:
    """Needs the network: the jsdelivr bytes of both versions, against the committed map."""
    fetcher = _CdnFetcher(committed_map)

    out = await _snapshot(monkeypatch, _page(*_OLD_VERSIONS), committed_map, fetcher)

    for version in _OLD_VERSIONS:
        js = fetcher.fetched[_CDN.format(version=version, name="katex.min.js")]
        assert verify_sri(js, _OLD_PINS[f"lib/katex@{version}/katex.min.js"])
        assert js.decode() in out
    assert out.count("data:font/woff2;base64,") == 40  # 20 faces per version
    assert "url(fonts/" not in out
    assert _ORIGIN not in out
