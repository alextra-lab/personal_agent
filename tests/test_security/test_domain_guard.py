"""Unit tests for DomainGuard — FRE-225.

All tests run without network access or a running agent.
The five acceptance-criteria cases:
1. Allowed URL (not in blocklist)
2. Blocklisted domain (exact match)
3. Blocklisted subdomain (parent-domain match)
4. Allowlist mode (only listed domains pass)
5. Feed-unavailable fallback (URLhaus down → bundled list)
"""

from __future__ import annotations

import csv
import io
import json
import os
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import structlog

import personal_agent.security as security_module
from personal_agent.config import settings
from personal_agent.security import (
    _BUNDLED_BLOCKLIST,
    DomainGuard,
    GuardMode,
    GuardResult,
    UrlhausFeedError,
    get_domain_guard,
)

# A fake Auth-Key (FRE-1718). The real key is never read or used by a test.
_FAKE_KEY = "test-key-not-real"


@pytest.fixture(autouse=True)
def _fake_auth_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test a fake abuse.ch Auth-Key so ``_fetch_urlhaus`` reaches the (mocked) network."""
    monkeypatch.setattr(settings, "abuse_ch_auth_key", _FAKE_KEY)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _guard(
    tmp_path: Path,
    *,
    mode: GuardMode = GuardMode.BLOCKLIST,
    blocklist: frozenset[str] = frozenset({"evil.com", "phish.net"}),
    allowlist: frozenset[str] = frozenset(),
    ttl_seconds: float = 3600.0,
) -> DomainGuard:
    """Return a DomainGuard pre-loaded with a synthetic blocklist."""
    g = DomainGuard(
        cache_path=tmp_path / "blocklist.json",
        ttl_seconds=ttl_seconds,
        mode=mode,
        allowlist=allowlist,
    )
    g._blocklist = blocklist
    g._last_loaded = datetime.now(timezone.utc)
    return g


# ---------------------------------------------------------------------------
# 1. Allowed URL
# ---------------------------------------------------------------------------


class TestAllowedUrl:
    def test_safe_url_passes_blocklist_mode(self, tmp_path: Path) -> None:
        """A URL whose domain is not in the blocklist is allowed."""
        g = _guard(tmp_path)
        result = g.check_url("https://safe-domain.com/page")
        assert result.allowed is True
        assert result.reason == "not_blocked"
        assert result.matched_entry is None

    def test_guard_off_allows_everything(self, tmp_path: Path) -> None:
        """GuardMode.OFF passes all URLs unconditionally."""
        g = _guard(tmp_path, mode=GuardMode.OFF)
        result = g.check_url("https://evil.com/malware")
        assert result.allowed is True
        assert result.reason == "guard_off"


# ---------------------------------------------------------------------------
# 2. Blocklisted domain (exact match)
# ---------------------------------------------------------------------------


class TestBlocklistedDomain:
    def test_exact_domain_match_is_blocked(self, tmp_path: Path) -> None:
        """A URL whose hostname exactly matches a blocklist entry is blocked."""
        g = _guard(tmp_path)
        result = g.check_url("https://evil.com/download")
        assert result.allowed is False
        assert result.reason == "blocklist_match"
        assert result.matched_entry == "evil.com"

    def test_http_scheme_also_blocked(self, tmp_path: Path) -> None:
        """HTTP (not just HTTPS) URLs are checked."""
        g = _guard(tmp_path)
        result = g.check_url("http://phish.net/login")
        assert result.allowed is False
        assert result.matched_entry == "phish.net"

    def test_url_with_port_is_blocked(self, tmp_path: Path) -> None:
        """Port numbers don't bypass the guard."""
        g = _guard(tmp_path)
        result = g.check_url("https://evil.com:8443/payload")
        assert result.allowed is False
        assert result.matched_entry == "evil.com"


# ---------------------------------------------------------------------------
# 3. Blocklisted subdomain (parent-domain match)
# ---------------------------------------------------------------------------


class TestBlocklistedSubdomain:
    def test_subdomain_blocked_by_parent_entry(self, tmp_path: Path) -> None:
        """sub.evil.com is blocked because evil.com is in the blocklist."""
        g = _guard(tmp_path)
        result = g.check_url("https://cdn.evil.com/script.js")
        assert result.allowed is False
        assert result.reason == "blocklist_match"
        assert result.matched_entry == "evil.com"

    def test_deep_subdomain_blocked(self, tmp_path: Path) -> None:
        """a.b.evil.com is also blocked by the evil.com entry."""
        g = _guard(tmp_path)
        result = g.check_url("https://a.b.evil.com/path")
        assert result.allowed is False
        assert result.matched_entry == "evil.com"

    def test_similar_domain_not_blocked(self, tmp_path: Path) -> None:
        """notevil.com is NOT blocked just because evil.com is."""
        g = _guard(tmp_path)
        result = g.check_url("https://notevil.com/page")
        assert result.allowed is True


# ---------------------------------------------------------------------------
# 4. Allowlist mode
# ---------------------------------------------------------------------------


class TestAllowlistMode:
    def test_listed_domain_allowed(self, tmp_path: Path) -> None:
        """In allowlist mode, a domain in the allowlist passes."""
        g = _guard(
            tmp_path,
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset({"trusted.org", "api.example.com"}),
        )
        result = g.check_url("https://trusted.org/data")
        assert result.allowed is True
        assert result.reason == "allowlist_match"

    def test_subdomain_of_allowlisted_domain_passes(self, tmp_path: Path) -> None:
        """sub.trusted.org passes when trusted.org is in the allowlist."""
        g = _guard(
            tmp_path,
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset({"trusted.org"}),
        )
        result = g.check_url("https://api.trusted.org/v1/endpoint")
        assert result.allowed is True

    def test_unlisted_domain_blocked_in_allowlist_mode(self, tmp_path: Path) -> None:
        """In allowlist mode, a domain NOT in the allowlist is blocked."""
        g = _guard(
            tmp_path,
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset({"trusted.org"}),
        )
        result = g.check_url("https://untrusted-site.com/page")
        assert result.allowed is False
        assert result.reason == "not_in_allowlist"

    def test_empty_allowlist_blocks_all(self, tmp_path: Path) -> None:
        """An empty allowlist in allowlist mode blocks every URL."""
        g = _guard(tmp_path, mode=GuardMode.ALLOWLIST, allowlist=frozenset())
        result = g.check_url("https://anywhere.com")
        assert result.allowed is False


# ---------------------------------------------------------------------------
# 5. Feed-unavailable fallback
# ---------------------------------------------------------------------------


class TestFeedUnavailableFallback:
    @pytest.mark.asyncio
    async def test_uses_bundled_list_when_urlhaus_fails(self, tmp_path: Path) -> None:
        """When URLhaus is unreachable, the guard loads the bundled fallback list."""
        g = DomainGuard(
            cache_path=tmp_path / "blocklist.json",
            ttl_seconds=3600.0,
            mode=GuardMode.BLOCKLIST,
        )
        # Simulate network failure on URLhaus fetch
        with patch.object(
            g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("timeout"))
        ):
            await g._refresh()

        assert g._blocklist == _BUNDLED_BLOCKLIST
        assert g._last_loaded is not None

    @pytest.mark.asyncio
    async def test_bundled_list_blocks_known_test_domain(self, tmp_path: Path) -> None:
        """After fallback load, the bundled malware test domain is blocked."""
        g = DomainGuard(
            cache_path=tmp_path / "blocklist.json",
            ttl_seconds=3600.0,
            mode=GuardMode.BLOCKLIST,
        )
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("err"))):
            await g._refresh()

        result = g.check_url("https://malware.wicar.org/test")
        assert result.allowed is False
        assert result.reason == "blocklist_match"

    @pytest.mark.asyncio
    async def test_valid_cache_skips_network(self, tmp_path: Path) -> None:
        """A fresh disk cache is used without hitting the network."""
        cache_path = tmp_path / "blocklist.json"
        cached_domains = ["evil.com", "phish.net"]
        cache_path.write_text(
            json.dumps(
                {
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                    "domain_count": 2,
                    "domains": cached_domains,
                }
            )
        )

        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        fetch_mock = AsyncMock()
        with patch.object(g, "_fetch_urlhaus", new=fetch_mock):
            await g._refresh()

        fetch_mock.assert_not_called()
        # Superset (not equality) — _refresh()'s disk-cache branch unions the cached
        # domains with _BUNDLED_BLOCKLIST (FRE-1330), same as the network-fetch branch.
        assert g._blocklist >= frozenset(cached_domains)

    @pytest.mark.asyncio
    async def test_stale_cache_triggers_refresh(self, tmp_path: Path) -> None:
        """An expired cache triggers a fresh URLhaus fetch."""
        cache_path = tmp_path / "blocklist.json"
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        cache_path.write_text(
            json.dumps({"cached_at": stale_time, "domain_count": 1, "domains": ["old.com"]})
        )

        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        fresh_domains = {"freshly-fetched-evil.net"}
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value=fresh_domains)):
            await g._refresh()

        # Superset (not equality) — _refresh() merges fetched domains with _BUNDLED_BLOCKLIST.
        assert g._blocklist >= frozenset(fresh_domains)


# ---------------------------------------------------------------------------
# ensure_loaded integration
# ---------------------------------------------------------------------------


class TestEnsureLoaded:
    @pytest.mark.asyncio
    async def test_ensure_loaded_triggers_refresh_when_stale(self, tmp_path: Path) -> None:
        """ensure_loaded() triggers _refresh() when _last_loaded is None."""
        g = DomainGuard(cache_path=tmp_path / "bl.json", ttl_seconds=3600.0)
        assert g._last_loaded is None

        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"new.evil"})):
            await g.ensure_loaded()

        assert g._last_loaded is not None
        # Superset (not equality) — _refresh() merges fetched domains with _BUNDLED_BLOCKLIST.
        assert g._blocklist >= frozenset({"new.evil"})

    @pytest.mark.asyncio
    async def test_ensure_loaded_skips_when_fresh(self, tmp_path: Path) -> None:
        """ensure_loaded() does nothing when the list was just refreshed."""
        g = _guard(tmp_path, blocklist=frozenset({"cached.evil"}))
        fetch_mock = AsyncMock()
        with patch.object(g, "_fetch_urlhaus", new=fetch_mock):
            await g.ensure_loaded()

        fetch_mock.assert_not_called()


# ---------------------------------------------------------------------------
# note_staleness (FRE-1162) — the request-path freshness signal that never fetches
# ---------------------------------------------------------------------------


class TestNoteStaleness:
    def test_logs_once_when_stale_and_blocklist_mode(self, tmp_path: Path) -> None:
        """A never-loaded guard is stale; note_staleness() logs a warning."""
        g = DomainGuard(cache_path=tmp_path / "bl.json", mode=GuardMode.BLOCKLIST)
        assert g._last_loaded is None

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()

        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0] == "domain_guard_stale_on_request_path"

    def test_noop_when_off_mode(self, tmp_path: Path) -> None:
        """GuardMode.OFF never logs staleness — it never consults the blocklist at all."""
        g = DomainGuard(cache_path=tmp_path / "bl.json", mode=GuardMode.OFF)
        assert g._last_loaded is None

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()

        mock_log.warning.assert_not_called()

    def test_noop_when_allowlist_mode(self, tmp_path: Path) -> None:
        """GuardMode.ALLOWLIST never reads the blocklist either, so it is never stale (FRE-1683).

        The dev-agent broker builds an allowlist guard for each relayed request; a warning here
        would fire on every one of them.
        """
        g = DomainGuard(
            cache_path=tmp_path / "bl.json",
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset({"172.19.0.7"}),
        )

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()

        mock_log.warning.assert_not_called()

    def test_silent_when_fresh(self, tmp_path: Path) -> None:
        """A recently-loaded guard is not stale — note_staleness() logs nothing."""
        g = _guard(tmp_path)  # _guard() sets _last_loaded = now()

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()

        mock_log.warning.assert_not_called()

    def test_does_not_log_twice_for_same_staleness_episode(self, tmp_path: Path) -> None:
        """Repeated calls during one staleness episode log only once — no per-request flood."""
        g = DomainGuard(cache_path=tmp_path / "bl.json", mode=GuardMode.BLOCKLIST)

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()
            g.note_staleness()
            g.note_staleness()

        mock_log.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_resets_after_refresh(self, tmp_path: Path) -> None:
        """A fresh staleness episode after a successful refresh logs again.

        Proves the ``_logged_stale`` throttle actually resets on reload, not just
        that a freshly-loaded guard stays quiet (that's test_silent_when_fresh).
        """
        g = DomainGuard(
            cache_path=tmp_path / "bl.json", mode=GuardMode.BLOCKLIST, ttl_seconds=3600.0
        )

        with patch("personal_agent.security.log") as mock_log:
            g.note_staleness()  # 1st staleness episode
        assert mock_log.warning.call_count == 1

        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"new.evil"})):
            await g._refresh()

        # Force a second staleness episode by pushing _last_loaded back past the TTL.
        g._last_loaded = datetime.now(timezone.utc) - timedelta(seconds=g._ttl + 1)

        with patch("personal_agent.security.log") as mock_log2:
            g.note_staleness()

        mock_log2.warning.assert_called_once()


# ---------------------------------------------------------------------------
# GuardResult structure
# ---------------------------------------------------------------------------


class TestGuardResult:
    def test_is_frozen(self) -> None:
        """GuardResult is immutable."""
        r = GuardResult(allowed=True, reason="not_blocked")
        with pytest.raises(Exception):
            r.allowed = False  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 6. FRE-1330: the named Alibaba bucket is in the bundled blocklist, and the
#    bundled list survives a disk-cache load (not just a fresh __init__ default)
# ---------------------------------------------------------------------------


class TestFre1330NamedBucketBlock:
    def test_ticket_url_is_blocked_by_a_fresh_guard(self) -> None:
        """A freshly-constructed guard (no ensure_loaded() call) already blocks this —
        _blocklist starts as _BUNDLED_BLOCKLIST in __init__.
        """
        g = DomainGuard()
        result = g.check_url(
            "https://routify-file-proxy-sg.oss-ap-southeast-1.aliyuncs.com/proxy_temp_file/"
            "production/2026-08-30/trace_x/requestId_y/hash?Expires=1818630439"
        )
        assert result.allowed is False
        assert result.reason == "blocklist_match"
        assert result.matched_entry == "routify-file-proxy-sg.oss-ap-southeast-1.aliyuncs.com"

    @pytest.mark.asyncio
    async def test_bundled_entry_survives_a_stale_predating_disk_cache(
        self, tmp_path: Path
    ) -> None:
        """A disk cache written before this bundled entry existed (e.g. a prior deploy's
        URLhaus fetch) must not silently drop the new block on the next warm-reload.

        Regression for the pre-existing _refresh() bug this ticket's AC-3 exposed: the
        disk-cache branch replaced _blocklist with the cached set alone, without
        unioning _BUNDLED_BLOCKLIST the way the network-fetch branch already did.
        """
        cache_path = tmp_path / "blocklist.json"
        cache_path.write_text(
            json.dumps(
                {
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                    "domain_count": 1,
                    # Deliberately does NOT include the FRE-1330 bundled entry.
                    "domains": ["some-old-urlhaus-domain.example"],
                }
            )
        )

        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        await g._refresh()

        result = g.check_url("https://routify-file-proxy-sg.oss-ap-southeast-1.aliyuncs.com/x")
        assert result.allowed is False
        assert result.reason == "blocklist_match"


# ---------------------------------------------------------------------------
# 7. FRE-1552: a shared platform is blocked per malicious URL, not per hostname
# ---------------------------------------------------------------------------

_FEED_SAMPLE = "\n".join(
    [
        "################ URLhaus ################",
        "# url",
        "https://github.com/badactor/repo/releases/download/x/payload.exe",
        "https://raw.githubusercontent.com/badactor/repo/main/dropper.sh",
        "http://203.0.113.9:8080/bin.sh",
        "http://dedicated-malware.example/a.exe",
        "http://dedicated-malware.example/other/b.exe",
        "",
    ]
)


def _as_urlhaus_csv(feed_text: str) -> str:
    """Wrap each URL line of *feed_text* in a ``recent.csv`` row; comment and blank lines stay."""
    out: list[str] = []
    for n, line in enumerate(feed_text.splitlines()):
        if not line.strip() or line.startswith("#"):
            out.append(line)
            continue
        buf = io.StringIO()
        csv.writer(buf, quoting=csv.QUOTE_ALL).writerow(
            [
                n,
                "2026-10-30 08:00:00",
                line,
                "online",
                "",
                "malware_download",
                "elf,mirai",
                f"https://urlhaus.abuse.ch/url/{n}/",
                "reporter",
            ]
        )
        out.append(buf.getvalue().strip("\r\n"))
    return "\n".join(out)


async def _guard_loaded_from_feed(tmp_path: Path, feed_text: str = _FEED_SAMPLE) -> DomainGuard:
    """Return a guard whose blocklist came from parsing *feed_text* via ``_fetch_urlhaus``."""
    g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
    response = httpx.Response(
        200, text=_as_urlhaus_csv(feed_text), request=httpx.Request("GET", "http://feed")
    )
    with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=response)):
        await g._refresh()
    return g


class TestFre1552SharedPlatformUrlLevelBlock:
    @pytest.mark.asyncio
    async def test_ac1_listed_url_blocked_and_platform_page_allowed(self, tmp_path: Path) -> None:
        """AC-1: the exact listed github.com URL is blocked; a releases page is not."""
        g = await _guard_loaded_from_feed(tmp_path)

        listed = g.check_url("https://github.com/badactor/repo/releases/download/x/payload.exe")
        assert listed.allowed is False

        page = g.check_url("https://github.com/vllm-project/vllm/releases")
        assert page.allowed is True

    @pytest.mark.asyncio
    async def test_other_github_hosts_stay_reachable(self, tmp_path: Path) -> None:
        """api.github.com and a different raw.githubusercontent.com path are allowed."""
        g = await _guard_loaded_from_feed(tmp_path)

        assert g.check_url("https://api.github.com/repos/ggml-org/llama.cpp/releases").allowed
        assert g.check_url(
            "https://raw.githubusercontent.com/ggml-org/llama.cpp/master/R.md"
        ).allowed
        listed = g.check_url("https://raw.githubusercontent.com/badactor/repo/main/dropper.sh")
        assert listed.allowed is False

    @pytest.mark.asyncio
    async def test_listed_url_blocked_across_scheme_fragment_and_default_port(
        self, tmp_path: Path
    ) -> None:
        """The same resource over http, with a fragment, or on port 443 is still blocked."""
        g = await _guard_loaded_from_feed(tmp_path)

        for variant in (
            "http://github.com/badactor/repo/releases/download/x/payload.exe",
            "https://GitHub.com/badactor/repo/releases/download/x/payload.exe#frag",
            "https://github.com:443/badactor/repo/releases/download/x/payload.exe",
        ):
            assert g.check_url(variant).allowed is False, variant

    @pytest.mark.asyncio
    async def test_ac2_dedicated_hosts_stay_blocked_for_every_path(self, tmp_path: Path) -> None:
        """AC-2: a dedicated hostname and a bare IP are blocked on paths the feed never listed."""
        g = await _guard_loaded_from_feed(tmp_path)

        assert g.check_url("http://dedicated-malware.example/never/listed.txt").allowed is False
        assert g.check_url("http://dedicated-malware.example/").allowed is False
        assert g.check_url("http://203.0.113.9:8080/other-path").allowed is False

    @pytest.mark.asyncio
    async def test_fresh_legacy_cache_loses_the_platform_host_but_keeps_dedicated_hosts(
        self, tmp_path: Path
    ) -> None:
        """A fresh cache written before FRE-1552 holds the bare host ``github.com``.

        Only that platform entry is dropped. The dedicated hosts stay blocked, and the
        guard does not depend on a feed fetch to keep them: a fresh cache never fetches.
        """
        cache_path = tmp_path / "blocklist.json"
        cache_path.write_text(
            json.dumps(
                {
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                    "domain_count": 3,
                    "domains": ["github.com", "dedicated-malware.example", "203.0.113.9"],
                }
            )
        )
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        fetch_mock = AsyncMock(side_effect=ConnectionError("feed down"))
        with patch.object(g, "_fetch_urlhaus", new=fetch_mock):
            await g._refresh()

        fetch_mock.assert_not_awaited()
        assert g.check_url("https://github.com/vllm-project/vllm/releases").allowed is True
        assert g.check_url("http://dedicated-malware.example/any/path").allowed is False
        assert g.check_url("http://203.0.113.9/x").allowed is False

    @pytest.mark.asyncio
    async def test_cache_round_trip_keeps_url_entries(self, tmp_path: Path) -> None:
        """A second guard that loads the saved cache blocks the same URL and allows the page."""
        await _guard_loaded_from_feed(tmp_path)

        g2 = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        with patch.object(g2, "_fetch_urlhaus", new=AsyncMock()) as fetch_mock:
            await g2._refresh()

        fetch_mock.assert_not_called()
        listed = g2.check_url("https://github.com/badactor/repo/releases/download/x/payload.exe")
        assert listed.allowed is False
        assert g2.check_url("https://github.com/vllm-project/vllm/releases").allowed is True


class TestFre1552FeedKeyMatchesWhatHttpxSends:
    @pytest.mark.asyncio
    async def test_feed_line_httpx_would_rewrite_is_still_blocked(self, tmp_path: Path) -> None:
        """The request hook sees httpx's normalised URL; the feed key must match that form.

        A feed line with a space or a dot segment is sent as ``a%20b.exe`` / without the
        ``..`` segment. If the key keeps the raw spelling, the listed URL stops being blocked.
        """
        feed = "\n".join(
            [
                "https://github.com/bad/repo/a b.exe",
                "https://github.com/bad/x/../repo/c.exe",
            ]
        )
        g = await _guard_loaded_from_feed(tmp_path, feed)

        for listed in ("https://github.com/bad/repo/a b.exe", "https://github.com/bad/repo/c.exe"):
            sent = str(httpx.Request("GET", listed).url)
            assert g.check_url(sent).allowed is False, sent
            assert g.check_url(listed).allowed is False, listed


class TestFre1552EquivalentSpellings:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "variant",
        [
            "https://github.com/bad/a%2fb/x.exe",  # lowercase escape of a reserved character
            "https://github.com/bad/%61/x.exe",  # escaped unreserved character
            "https://github.com/bad/a/x.exe?",  # empty query
            "https://github.com./bad/a/x.exe",  # fully qualified host
            "https://GITHUB.com/bad/a/x.exe",
        ],
    )
    async def test_equivalent_spellings_of_a_listed_url_stay_blocked(
        self, tmp_path: Path, variant: str
    ) -> None:
        """Spellings that name the same octets or the same host as a listed URL are blocked."""
        feed = "https://github.com/bad/a%2Fb/x.exe\nhttps://github.com/bad/a/x.exe\n"
        g = await _guard_loaded_from_feed(tmp_path, feed)

        assert g.check_url(variant).allowed is False, variant
        assert g.check_url(str(httpx.Request("GET", variant).url)).allowed is False, variant

    @pytest.mark.asyncio
    async def test_unicode_dot_in_a_feed_host_still_names_the_platform(
        self, tmp_path: Path
    ) -> None:
        """A feed line spelling the host with a fullwidth dot is the same URL once httpx sends it."""
        g = await _guard_loaded_from_feed(tmp_path, "https://github\u3002com/bad/x.exe\n")

        assert g.check_url("https://github.com/bad/x.exe").allowed is False
        assert g.check_url("https://github.com/vllm-project/vllm/releases").allowed is True

    @pytest.mark.asyncio
    async def test_idn_dedicated_host_is_blocked_as_httpx_sends_it(self, tmp_path: Path) -> None:
        """An IDN host from the feed matches the punycode host the request hook sees."""
        g = await _guard_loaded_from_feed(tmp_path, "http://b\u00fccher.example/x\n")

        sent = str(httpx.Request("GET", "http://b\u00fccher.example/other").url)
        assert g.check_url(sent).allowed is False


# ---------------------------------------------------------------------------
# FRE-1560 — a failed refresh keeps the best list available
# ---------------------------------------------------------------------------


def _write_cache(path: Path, domains: list[str], age: timedelta) -> None:
    """Write a disk cache that was cached *age* ago."""
    cached_at = (datetime.now(timezone.utc) - age).isoformat()
    path.write_text(
        json.dumps({"cached_at": cached_at, "domain_count": len(domains), "domains": domains})
    )


def _event(logs: list[dict[str, object]], name: str) -> dict[str, object]:
    """Return the single captured log entry named *name*; fail if there is not exactly one."""
    matches = [entry for entry in logs if entry["event"] == name]
    assert len(matches) == 1, [entry["event"] for entry in logs]
    return matches[0]


class TestFre1560FailedRefreshKeepsBestList:
    @pytest.mark.asyncio
    async def test_ac1_failed_fetch_keeps_the_in_memory_list(self, tmp_path: Path) -> None:
        """A list loaded from the feed survives a later fetch that raises."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})):
            await g._refresh()
        assert g.check_url("https://feed-evil.net/x").allowed is False

        # Expire the TTL and the disk cache, so only the in-memory list can answer.
        g._last_loaded = datetime.now(timezone.utc) - timedelta(hours=2)
        _write_cache(tmp_path / "blocklist.json", ["other.net"], timedelta(hours=2))
        failing = AsyncMock(side_effect=ConnectionError("down"))
        with (
            patch.object(g, "_fetch_urlhaus", new=failing),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        assert g.check_url("https://feed-evil.net/x").allowed is False
        assert g._blocklist >= _BUNDLED_BLOCKLIST
        event = _event(logs, "domain_guard_using_fallback")
        assert event["source"] == "memory"
        assert isinstance(event["age_seconds"], float)
        assert event["age_seconds"] == pytest.approx(0, abs=60)  # the list is seconds old

    @pytest.mark.asyncio
    async def test_a_second_failed_refresh_still_reports_the_age_of_the_list(
        self, tmp_path: Path
    ) -> None:
        """The age counts from when the list was produced, not from the last failed attempt."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})):
            await g._refresh()
        g._blocklist_as_of = datetime.now(timezone.utc) - timedelta(hours=5)
        _write_cache(tmp_path / "blocklist.json", ["other.net"], timedelta(hours=5))

        failing = AsyncMock(side_effect=ConnectionError("down"))
        for _ in range(2):
            with (
                patch.object(g, "_fetch_urlhaus", new=failing),
                structlog.testing.capture_logs() as logs,
            ):
                await g._refresh()
            event = _event(logs, "domain_guard_using_fallback")
            assert event["source"] == "memory"
            assert event["age_seconds"] == pytest.approx(5 * 3600, abs=60)

    @pytest.mark.asyncio
    async def test_ac2_cold_start_uses_the_stale_disk_cache(self, tmp_path: Path) -> None:
        """With nothing in memory, a cache older than the TTL still feeds the guard."""
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["old-evil.net"], timedelta(hours=2))
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with (
            patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        assert g.check_url("https://old-evil.net/x").allowed is False
        assert g._blocklist >= _BUNDLED_BLOCKLIST
        event = _event(logs, "domain_guard_using_fallback")
        assert event["source"] == "stale_cache"
        assert event["age_seconds"] == pytest.approx(2 * 3600, abs=60)

    @pytest.mark.asyncio
    async def test_stale_cache_fallback_drops_a_pre_fre1552_platform_host(
        self, tmp_path: Path
    ) -> None:
        """The stale cache keeps dedicated hosts but not a whole shared platform."""
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["github.com", "old-evil.net"], timedelta(hours=2))
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))):
            await g._refresh()

        assert g.check_url("https://old-evil.net/x").allowed is False
        assert g.check_url("https://github.com/vllm-project/vllm").allowed is True

    @pytest.mark.asyncio
    async def test_no_memory_and_no_cache_falls_back_to_bundled(self, tmp_path: Path) -> None:
        """With no feed list and no cache file, the bundled list is the last resort."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with (
            patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        assert g._blocklist == _BUNDLED_BLOCKLIST
        event = _event(logs, "domain_guard_using_fallback")
        assert event["source"] == "bundled"
        assert event["age_seconds"] is None

    @pytest.mark.asyncio
    async def test_unreadable_stale_cache_falls_back_to_bundled(self, tmp_path: Path) -> None:
        """A corrupt cache file is not a source: the bundled list answers."""
        cache_path = tmp_path / "blocklist.json"
        cache_path.write_text("{not json")
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with (
            patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        assert g._blocklist == _BUNDLED_BLOCKLIST
        assert _event(logs, "domain_guard_using_fallback")["source"] == "bundled"

    @pytest.mark.asyncio
    async def test_ac3_failed_cache_write_keeps_the_fetched_list(self, tmp_path: Path) -> None:
        """A write error after a good fetch must not replace the list with the bundled one."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with (
            patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})),
            patch.object(g, "_save_to_disk_cache", side_effect=OSError("disk full")),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        assert g.check_url("https://feed-evil.net/x").allowed is False
        assert g._blocklist >= _BUNDLED_BLOCKLIST
        event = _event(logs, "domain_guard_cache_write_failed")
        assert "disk full" in str(event["error"])
        assert not [e for e in logs if e["event"] == "domain_guard_using_fallback"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feed_text", ["", "# only a comment\n\n"])
    async def test_an_empty_feed_response_keeps_the_list_and_the_cache(
        self, tmp_path: Path, feed_text: str
    ) -> None:
        """A 200 response with no entries is a failed fetch, not an empty blocklist."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})):
            await g._refresh()
        domains_before = json.loads((tmp_path / "blocklist.json").read_text())["domains"]
        g._last_loaded = datetime.now(timezone.utc) - timedelta(hours=2)
        (tmp_path / "blocklist.json").unlink()

        response = httpx.Response(200, text=feed_text, request=httpx.Request("GET", "http://feed"))
        get_mock = AsyncMock(return_value=response)
        with (
            patch("httpx.AsyncClient.get", new=get_mock),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        # The parser ran (not the missing-key path) and found nothing.
        get_mock.assert_awaited_once()
        assert "no entries" in str(_event(logs, "domain_guard_feed_unavailable")["error"])
        assert g.check_url("https://feed-evil.net/x").allowed is False
        assert _event(logs, "domain_guard_using_fallback")["source"] == "memory"
        assert not (tmp_path / "blocklist.json").exists(), "an empty feed must not write the cache"
        assert set(domains_before) >= {"feed-evil.net"}  # the first load did write the cache

    @pytest.mark.asyncio
    async def test_a_cache_timestamp_without_a_timezone_is_unreadable_not_a_crash(
        self, tmp_path: Path
    ) -> None:
        """A naive ``cached_at`` makes the cache unusable instead of raising TypeError."""
        cache_path = tmp_path / "blocklist.json"
        cache_path.write_text(
            json.dumps(
                {"cached_at": "2026-10-09T10:00:00", "domain_count": 1, "domains": ["x.net"]}
            )
        )
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))):
            await g._refresh()

        assert g._blocklist == _BUNDLED_BLOCKLIST

    @pytest.mark.asyncio
    async def test_an_as_of_time_in_the_future_reports_an_age_of_zero(self, tmp_path: Path) -> None:
        """Clock skew never yields a negative age in the fallback log."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})):
            await g._refresh()
        g._blocklist_as_of = datetime.now(timezone.utc) + timedelta(hours=3)
        (tmp_path / "blocklist.json").unlink()  # a fresh cache would answer before the fetch

        with (
            patch.object(g, "_fetch_urlhaus", new=AsyncMock(side_effect=ConnectionError("down"))),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()
        event = _event(logs, "domain_guard_using_fallback")
        assert event["source"] == "memory"
        assert event["age_seconds"] == 0.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content",
        [
            '["not", "a", "mapping"]',
            '{"cached_at": null, "domains": []}',
            '{"cached_at": "2026-10-09T10:00:00+00:00", "domains": null}',
        ],
    )
    async def test_a_cache_file_of_the_wrong_shape_is_unreadable_not_a_crash(
        self, tmp_path: Path, content: str
    ) -> None:
        """A cache that parses but has the wrong shape lets the refresh reach the feed."""
        cache_path = tmp_path / "blocklist.json"
        cache_path.write_text(content)
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with patch.object(g, "_fetch_urlhaus", new=AsyncMock(return_value={"feed-evil.net"})):
            await g._refresh()

        assert g.check_url("https://feed-evil.net/x").allowed is False


# ---------------------------------------------------------------------------
# FRE-1718 — the keyed URLhaus export replaces the retired text feed
# ---------------------------------------------------------------------------

_CSV_HEADER = "\n".join(
    [
        "################################################################",
        "# abuse.ch URLhaus Database Dump (CSV - recent URLs only)",
        "# id,dateadded,url,url_status,last_online,threat,tags,urlhaus_link,reporter",
        "################################################################",
    ]
)


def _mock_feed(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    """Route the guard's feed client to *handler*; return the list of requests it received."""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return real_client(*args, transport=httpx.MockTransport(_record), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("personal_agent.security.httpx.AsyncClient", _factory)
    return seen


def _raise_connect_error(request: httpx.Request) -> httpx.Response:
    # The message carries the URL, as a real httpx error text can.
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


def _raise_read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"timed out on {request.url}", request=request)


def _urlhaus_zip(
    records: dict[str, list[dict[str, object]]], member: str = "urlhaus_full.json"
) -> bytes:
    """Return a ``full.json.zip`` body: one JSON member, a dict of id → list of records."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, json.dumps(records))
    return buf.getvalue()


def _corrupt_deflate_zip() -> bytes:
    """Return a zip whose member has a valid header but a corrupt deflate stream."""
    good = bytearray(_urlhaus_zip({"1": [_record("http://x.example/")]}))
    start = good.index(b"urlhaus_full.json") + len(b"urlhaus_full.json")
    for i in range(start, start + 12):
        good[i] ^= 0xFF
    return bytes(good)


def _record(url: str, status: str = "online") -> dict[str, object]:
    """Return one full-dump record, with the fields abuse.ch lists."""
    return {
        "dateadded": "2026-10-30 08:00:00 UTC",
        "url": url,
        "url_status": status,
        "last_online": "2026-10-31 08:00:00 UTC",
        "threat": "malware_download",
        "tags": ["elf", "mirai"],
        "urlhaus_link": "https://urlhaus.abuse.ch/url/1/",
        "reporter": "reporter",
    }


class TestFre1718KeyedUrlhausExport:
    """FRE-1718: the keyed full.json.zip export replaces the retired keyless text feed."""

    @pytest.mark.asyncio
    async def test_fetch_requests_the_keyed_export_and_reads_the_url_column(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-1 mechanics: the key is in the path, and column 3 of each row is the URL."""
        body = "\n".join(
            [
                _CSV_HEADER,
                "id,dateadded,url,url_status,last_online,threat,tags,urlhaus_link,reporter",
                _as_urlhaus_csv(_FEED_SAMPLE),
            ]
        )
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(200, text=body))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        entries = await g._fetch_urlhaus()

        assert [r.url.host for r in seen] == ["urlhaus-api.abuse.ch"]
        assert seen[0].url.path == f"/v2/files/exports/{_FAKE_KEY}/full.json.zip"
        assert entries == {
            "203.0.113.9",
            "dedicated-malware.example",
            "github.com/badactor/repo/releases/download/x/payload.exe",
            "raw.githubusercontent.com/badactor/repo/main/dropper.sh",
        }

    @pytest.mark.asyncio
    async def test_fetch_reads_the_full_json_archive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-1 mechanics: the zip member is read by name and every record gives one entry."""
        body = _urlhaus_zip(
            {
                "101": [_record("http://dedicated-malware.example/a.exe")],
                "102": [
                    _record("http://203.0.113.9:8080/bin.sh", "offline"),
                    _record("https://github.com/badactor/repo/releases/download/x/payload.exe"),
                ],
                "103": [_record("http://dedicated-malware.example/other/b.exe")],
            }
        )
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=body))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        entries = await g._fetch_urlhaus()

        assert [r.url.path for r in seen] == [f"/v2/files/exports/{_FAKE_KEY}/full.json.zip"]
        assert entries == {
            "dedicated-malware.example",
            "203.0.113.9",  # an offline URL still counts: the host is listed as malicious
            "github.com/badactor/repo/releases/download/x/payload.exe",
        }

    @pytest.mark.asyncio
    async def test_the_archive_loads_the_guard_and_blocks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole path: fetch the zip, install the list, block a listed host."""
        body = _urlhaus_zip({"1": [_record("http://dedicated-malware.example/a.exe")]})
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=body))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with structlog.testing.capture_logs() as logs:
            await g.ensure_loaded()

        assert g.check_url("https://dedicated-malware.example/x").allowed is False
        refreshed = _event(logs, "domain_guard_refreshed")
        assert refreshed["export"] == "full.json.zip"
        assert refreshed["count"] == 1 + len(_BUNDLED_BLOCKLIST)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "message"),
        [
            (b"PK\x03\x04 this is not a zip", "BadZipFile"),
            (_corrupt_deflate_zip(), "error"),  # zlib.error: not a ValueError or a BadZipFile
            (_urlhaus_zip({"1": [_record("http://x.example/")]}, member="other.json"), "KeyError"),
            (b"", "no entries"),
        ],
        ids=["truncated_zip", "corrupt_deflate", "member_missing", "empty_body"],
    )
    async def test_an_unreadable_archive_keeps_the_old_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes, message: str
    ) -> None:
        """A bad body is a failed fetch: the guard keeps its list, and the text has no key."""
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=body))
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["old-evil.net"], timedelta(hours=2))
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with structlog.testing.capture_logs() as logs:
            await g._refresh()

        assert message in str(_event(logs, "domain_guard_feed_unavailable")["error"])
        assert _event(logs, "domain_guard_using_fallback")["source"] == "stale_cache"
        assert g.check_url("https://old-evil.net/x").allowed is False
        assert _FAKE_KEY not in repr(logs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "member_text",
        ["{not json", '["a", "b"]', "[" * 100_000],
        ids=["bad_json", "list_not_dict", "deep_nesting"],
    )
    async def test_a_json_member_in_the_wrong_shape_is_a_failed_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member_text: str
    ) -> None:
        """Bad JSON, or JSON that is not id → list of records, never replaces the list."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("urlhaus_full.json", member_text)
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=buf.getvalue()))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with pytest.raises(UrlhausFeedError):
            await g._fetch_urlhaus()

    @pytest.mark.asyncio
    async def test_an_archive_member_over_the_size_limit_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bad archive cannot use up the memory: the unpacked size has a fixed limit."""
        body = _urlhaus_zip({"1": [_record("http://dedicated-malware.example/a.exe")]})
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=body))
        monkeypatch.setattr(security_module, "_MAX_UNPACKED_BYTES", 100)
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with pytest.raises(UrlhausFeedError, match="over the limit"):
            await g._fetch_urlhaus()

    @pytest.mark.asyncio
    async def test_fetch_reads_the_plain_text_url_list_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The plain-text export (one URL per line) gives the same entries as the CSV dump."""
        body = _FEED_SAMPLE + "http://comma-host.example/a,b,c.exe\n"
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(200, text=body))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        entries = await g._fetch_urlhaus()

        assert [r.url.path for r in seen] == [f"/v2/files/exports/{_FAKE_KEY}/full.json.zip"]
        assert entries == {
            "203.0.113.9",
            "dedicated-malware.example",
            "comma-host.example",  # a comma in the URL must not split it as a CSV row
            "github.com/badactor/repo/releases/download/x/payload.exe",
            "raw.githubusercontent.com/badactor/repo/main/dropper.sh",
        }

    @pytest.mark.asyncio
    async def test_ac2_a_410_keeps_the_stale_cache_and_logs_its_age(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-2: 410 Gone → the guard keeps the old list, logs its age, and does not hammer the feed."""
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["old-evil.net"], timedelta(days=9))
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(410, text="Gone"))

        with structlog.testing.capture_logs() as logs:
            await g.ensure_loaded()

        # A forced refresh right after the failure reaches the throttle: no second request.
        with structlog.testing.capture_logs() as forced_logs:
            await g.refresh()

        assert len(seen) == 1
        assert "throttled" in str(_event(forced_logs, "domain_guard_feed_unavailable")["error"])
        assert _event(forced_logs, "domain_guard_using_fallback")["source"] == "memory"
        assert g.check_url("https://old-evil.net/x").allowed is False
        assert "410" in str(_event(logs, "domain_guard_feed_unavailable")["error"])
        fallback = _event(logs, "domain_guard_using_fallback")
        assert fallback["source"] == "stale_cache"
        assert fallback["age_seconds"] == pytest.approx(9 * 86400, abs=60)
        assert _FAKE_KEY not in repr(logs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handler",
        [
            lambda r: httpx.Response(410, text="Gone"),
            lambda r: httpx.Response(500, text="boom"),
            _raise_connect_error,
            _raise_read_timeout,
        ],
        ids=["410", "500", "connect_error", "read_timeout"],
    )
    async def test_the_key_never_appears_in_an_error_or_a_log_line(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        handler: Callable[[httpx.Request], httpx.Response],
    ) -> None:
        """The key sits in the URL path, and httpx error texts carry the URL: none may leak."""
        _mock_feed(monkeypatch, handler)
        # Two guards: each one makes its own first request (the throttle is per cache path).
        direct = DomainGuard(cache_path=tmp_path / "a" / "blocklist.json", ttl_seconds=3600.0)
        via_refresh = DomainGuard(cache_path=tmp_path / "b" / "blocklist.json", ttl_seconds=3600.0)

        with pytest.raises(UrlhausFeedError) as excinfo:
            await direct._fetch_urlhaus()
        assert _FAKE_KEY not in str(excinfo.value)
        assert _FAKE_KEY not in repr(excinfo.value)
        assert excinfo.value.__suppress_context__ is True

        with structlog.testing.capture_logs() as logs:
            await via_refresh._refresh()
        assert _event(logs, "domain_guard_feed_unavailable")  # the request failed, not throttled
        assert _FAKE_KEY not in repr(logs)

    @pytest.mark.asyncio
    async def test_a_second_request_inside_five_minutes_is_refused_even_after_a_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """abuse.ch limit: forced refreshes, failures and a restart share one 5-minute window."""
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(410, text="Gone"))
        cache_path = tmp_path / "blocklist.json"
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)

        with pytest.raises(UrlhausFeedError, match="410"):
            await g._fetch_urlhaus()
        with pytest.raises(UrlhausFeedError, match="throttled"):  # a forced refresh()
            await g._fetch_urlhaus()
        restarted = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)  # new process
        with pytest.raises(UrlhausFeedError, match="throttled"):
            await restarted._fetch_urlhaus()
        assert len(seen) == 1

        # Six minutes later the window is open again, for the old process and the new one.
        later = datetime.now(timezone.utc) - timedelta(minutes=6)
        os.utime(cache_path.with_suffix(".attempt"), (later.timestamp(), later.timestamp()))
        g._last_fetch_attempt = later
        with pytest.raises(UrlhausFeedError, match="410"):
            await g._fetch_urlhaus()
        assert len(seen) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", [None, ""])
    async def test_no_key_means_no_request_and_a_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str | None
    ) -> None:
        """Without the key the guard makes no request, names the setting, and keeps its list."""
        monkeypatch.setattr(settings, "abuse_ch_auth_key", missing)
        seen = _mock_feed(monkeypatch, lambda r: httpx.Response(200, text="unused"))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with structlog.testing.capture_logs() as logs:
            await g._refresh()

        assert seen == []
        assert "AGENT_ABUSE_CH_AUTH_KEY" in str(
            _event(logs, "domain_guard_feed_unavailable")["error"]
        )
        assert _event(logs, "domain_guard_using_fallback")["source"] == "bundled"

    @pytest.mark.asyncio
    async def test_a_200_with_only_a_header_is_a_failed_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 200 body with no data row (an error page, a bare header) keeps the old list (FRE-1560)."""
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, text=_CSV_HEADER))
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)

        with structlog.testing.capture_logs() as logs:
            await g._refresh()

        assert _event(logs, "domain_guard_using_fallback")["source"] == "bundled"
        assert not (tmp_path / "blocklist.json").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("age", "expect_event"),
        [(timedelta(hours=30), True), (timedelta(hours=2), False)],
        ids=["30h-stale", "2h-fresh"],
    )
    async def test_ac3_a_list_older_than_a_day_emits_the_stale_event(
        self, tmp_path: Path, age: timedelta, expect_event: bool
    ) -> None:
        """AC-3: an alert-able event carries the age of the list the guard falls back to."""
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["old-evil.net"], age)
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        failing = AsyncMock(side_effect=ConnectionError("down"))

        with (
            patch.object(g, "_fetch_urlhaus", new=failing),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        events = [e for e in logs if e["event"] == "domain_guard_blocklist_stale"]
        if not expect_event:
            assert events == []
            return
        event = _event(logs, "domain_guard_blocklist_stale")
        assert event["source"] == "stale_cache"
        assert event["age_seconds"] == pytest.approx(age.total_seconds(), abs=60)
        assert event["max_age_seconds"] == 86400.0
        assert event["log_level"] == "warning"

    @pytest.mark.asyncio
    async def test_ac3_the_bundled_only_list_emits_the_stale_event(self, tmp_path: Path) -> None:
        """With no cache and no memory the guard holds four entries: that is the worst stale case."""
        g = DomainGuard(cache_path=tmp_path / "blocklist.json", ttl_seconds=3600.0)
        failing = AsyncMock(side_effect=ConnectionError("down"))

        with (
            patch.object(g, "_fetch_urlhaus", new=failing),
            structlog.testing.capture_logs() as logs,
        ):
            await g._refresh()

        event = _event(logs, "domain_guard_blocklist_stale")
        assert event["source"] == "bundled"
        assert event["age_seconds"] is None

    def test_the_guard_ttl_never_drops_below_the_five_minute_fetch_interval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """abuse.ch asks for one dump fetch per 5 minutes: a TTL setting of 60 s must not beat it."""
        monkeypatch.setattr(security_module, "_guard", None)
        monkeypatch.setattr(settings, "url_guard_cache_ttl_seconds", 60)

        assert get_domain_guard()._ttl == 300.0


# ---------------------------------------------------------------------------
# FRE-1787: jsdelivr is a shared platform, blocked per listed URL, not per host
# ---------------------------------------------------------------------------

_KATEX_CSS = "https://cdn.jsdelivr.net/npm/katex@0.18.2/dist/katex.min.css"
_JSDELIVR_MALWARE = "https://cdn.jsdelivr.net/gh/badactor/repo@main/dropper.js"
_FASTLY_JSDELIVR_MALWARE = "https://fastly.jsdelivr.net/npm/evil-pkg@1.0.0/payload.js"
_JSDELIVR_FEED = "\n".join(
    [
        "# url",
        _JSDELIVR_MALWARE,
        _FASTLY_JSDELIVR_MALWARE,
        "http://dedicated-malware.example/a.exe",
        "",
    ]
)


class TestFre1787JsdelivrIsASharedPlatform:
    """jsdelivr hosts are blocked per listed URL, never as a whole host."""

    def test_ac1_text_export_gives_url_entries_not_the_jsdelivr_hosts(self) -> None:
        """AC-1: a listed jsdelivr file becomes a URL entry; neither jsdelivr host is listed whole."""
        entries = DomainGuard._parse_urlhaus_export(_JSDELIVR_FEED.encode())

        assert "cdn.jsdelivr.net" not in entries
        assert "fastly.jsdelivr.net" not in entries
        assert DomainGuard._url_entry(_JSDELIVR_MALWARE) in entries
        assert DomainGuard._url_entry(_FASTLY_JSDELIVR_MALWARE) in entries
        assert "dedicated-malware.example" in entries

    @pytest.mark.asyncio
    async def test_ac1_listed_jsdelivr_url_blocked_and_katex_stylesheet_allowed(
        self, tmp_path: Path
    ) -> None:
        """AC-1: the listed jsdelivr files are blocked; the KaTeX stylesheet is allowed."""
        g = await _guard_loaded_from_feed(tmp_path, _JSDELIVR_FEED)

        assert g.check_url(_JSDELIVR_MALWARE).allowed is False
        assert g.check_url(_FASTLY_JSDELIVR_MALWARE).allowed is False
        assert g.check_url(_KATEX_CSS).allowed is True
        assert g.check_url("http://dedicated-malware.example/never/listed").allowed is False

    @pytest.mark.asyncio
    async def test_ac2_cache_with_bare_jsdelivr_hosts_allows_katex_stylesheet(
        self, tmp_path: Path
    ) -> None:
        """AC-2: a cache written before FRE-1787 names jsdelivr by host; that entry is dropped.

        Listed jsdelivr URL entries in the same cache stay blocked, as do dedicated hosts.
        """
        cache_path = tmp_path / "blocklist.json"
        _write_cache(
            cache_path,
            [
                "cdn.jsdelivr.net",
                "fastly.jsdelivr.net",
                DomainGuard._url_entry(_JSDELIVR_MALWARE),
                "dedicated-malware.example",
            ],
            timedelta(minutes=5),
        )
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        fetch_mock = AsyncMock(side_effect=ConnectionError("feed down"))
        with patch.object(g, "_fetch_urlhaus", new=fetch_mock):
            await g._refresh()

        fetch_mock.assert_not_awaited()
        assert g.check_url(_KATEX_CSS).allowed is True
        fastly_katex = "https://fastly.jsdelivr.net/npm/katex@0.18.2/dist/katex.min.css"
        assert g.check_url(fastly_katex).allowed is True
        assert g.check_url(_JSDELIVR_MALWARE).allowed is False
        assert g.check_url("http://dedicated-malware.example/x").allowed is False


def _legacy_urls_from_archive(body: bytes) -> list[str]:
    """The record parser before FRE-2032: the whole member in memory, one ``json.loads``."""
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        raw = archive.read(archive.getinfo("urlhaus_full.json"))

    def _record_url(record: dict[str, object]) -> object:
        url = record.get("url")
        return url if isinstance(url, str) else record

    parsed = json.loads(raw, object_hook=_record_url)
    return [
        item
        for records in parsed.values()
        if isinstance(records, list)
        for item in records
        if isinstance(item, str)
    ]


def _zip_text(text: str, *, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as archive:
        archive.writestr("urlhaus_full.json", text)
    return buf.getvalue()


_MIXED_ARCHIVE: dict[str, object] = {
    "1": [_record("http://one.example/a.exe"), _record("http://two.example/b.sh")],
    "2": [_record("https://github.com/bad/repo/x.exe"), "http://bare-string.example/"],
    "3": [
        {"no_url": True},
        {"url": 5},
        {"url": None},
        {"url": ["x"]},
        [{"url": "http://deep.example/"}],
    ],
    "4": {"url": "http://dict-not-list.example/"},
    "5": "http://scalar.example/",
    "6": [_record("http://ünicode.example/中"), _record("http://emoji.example/\U0001f600")],
    "7": [{"outer": {"url": "http://nested.example/"}, "url": "http://outer.example/"}],
    "8": [],
    "9": 12345,
    "10": [{"tags": None, "url": "http://after-null.example/"}],
}


class TestFre2032StreamedArchive:
    """FRE-2032: the full dump is read as a stream; memory does not grow with the file."""

    @pytest.mark.parametrize("chunk", [1, 7, 4096, 1 << 20])
    def test_the_stream_gives_the_same_urls_as_the_old_parser(
        self, monkeypatch: pytest.MonkeyPatch, chunk: int
    ) -> None:
        """One synthetic archive with every odd shape; a tiny chunk puts a boundary inside each token."""
        monkeypatch.setattr(security_module, "_ARCHIVE_CHUNK_BYTES", chunk)
        body = _zip_text(json.dumps(_MIXED_ARCHIVE))
        legacy = _legacy_urls_from_archive(body)
        assert "http://one.example/a.exe" in legacy and "http://bare-string.example/" in legacy
        assert DomainGuard._urls_from_archive(body) == legacy
        assert DomainGuard._parse_urlhaus_export(body) == {
            e for u in legacy if (e := DomainGuard._blocklist_entry(u))
        }

    @pytest.mark.parametrize("chunk", [1, 5, 4096])
    def test_an_escaped_quote_in_another_value_makes_no_false_url(
        self, monkeypatch: pytest.MonkeyPatch, chunk: int
    ) -> None:
        monkeypatch.setattr(security_module, "_ARCHIVE_CHUNK_BYTES", chunk)
        trick = 'x", "url": "http://false.example/", "y": "\\'
        records = {"1": [{"note": trick, "url": "http://real.example/"}, {"note": trick}]}
        body = _zip_text(json.dumps(records))
        assert DomainGuard._urls_from_archive(body) == ["http://real.example/"]
        assert _legacy_urls_from_archive(body) == ["http://real.example/"]

    def test_a_bad_checksum_gives_no_partial_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """zipfile checks the CRC at the end of the stream, after every URL was parsed."""
        records = {str(i): [_record(f"http://host{i}.example/p")] for i in range(50)}
        good = bytearray(_zip_text(json.dumps(records), method=zipfile.ZIP_STORED))
        at = good.index(b"host49.example")
        good[at + 4] ^= 0x01  # the text stays valid JSON; only the CRC is wrong
        body = bytes(good)
        monkeypatch.setattr(security_module, "_ARCHIVE_CHUNK_BYTES", 256)
        with pytest.raises(UrlhausFeedError, match="BadZipFile"):
            DomainGuard._urls_from_archive(body)
        with pytest.raises(UrlhausFeedError, match="BadZipFile"):
            DomainGuard._parse_urlhaus_export(body)
        # The generator did hand out URLs before the check; the callers above never keep them.
        seen: list[str] = []
        with pytest.raises(UrlhausFeedError):
            for url in DomainGuard._iter_archive_urls(body):
                seen.append(url)
        assert 0 < len(seen) <= 50

    @pytest.mark.asyncio
    async def test_a_bad_checksum_keeps_the_old_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = bytearray(
            _zip_text(
                json.dumps({"1": [_record("http://fresh-evil.example/p")]}),
                method=zipfile.ZIP_STORED,
            )
        )
        good[good.index(b"fresh-evil") + 2] ^= 0x01
        _mock_feed(monkeypatch, lambda r: httpx.Response(200, content=bytes(good)))
        cache_path = tmp_path / "blocklist.json"
        _write_cache(cache_path, ["old-evil.net"], timedelta(hours=2))
        g = DomainGuard(cache_path=cache_path, ttl_seconds=3600.0)
        with structlog.testing.capture_logs() as logs:
            await g._refresh()
        assert "BadZipFile" in str(_event(logs, "domain_guard_feed_unavailable")["error"])
        assert g.check_url("https://old-evil.net/x").allowed is False
        assert g.check_url("https://fresh-evil.example/p").allowed is True

    @pytest.mark.parametrize(
        "text",
        [
            "{}",
            '{"1": []}',
            '{"1": [{"x": 1}, {"url": 3}]}',
            '{"1": [{"url": "http://a.example/"}]} trailing',
            '{"1": [{"url": "http://a.example/"}]',
            '{"1": [{"url": "http://a.example/"}], }',
            '{"1": [{"url": "http://a.example/"}]}{}',
            '{"1" [{"url": "http://a.example/"}]}',
            '{"url": "http://top.example/"}',
            "{1: []}",
            "",
            "   ",
        ],
        ids=[
            "empty_dict",
            "empty_list",
            "no_url_string",
            "trailing_text",
            "unclosed",
            "trailing_comma",
            "second_document",
            "missing_colon",
            "top_level_url_key",
            "bare_key",
            "empty_member",
            "blank_member",
        ],
    )
    def test_an_archive_with_no_url_or_a_bad_shape_is_an_error(self, text: str) -> None:
        with pytest.raises(UrlhausFeedError):
            DomainGuard._urls_from_archive(_zip_text(text))

    def test_the_size_limit_holds_the_member_that_failed_on_2026_12_29(self) -> None:
        assert security_module._MAX_UNPACKED_BYTES > 264_129_309

    def test_a_member_over_the_limit_is_refused_before_it_is_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(security_module, "_MAX_UNPACKED_BYTES", 100)
        with pytest.raises(UrlhausFeedError, match="over the limit"):
            DomainGuard._urls_from_archive(
                _zip_text(json.dumps({"1": [_record("http://a.example/")]}))
            )

    def test_one_value_over_the_entry_limit_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A single value that never ends cannot grow the buffer without a bound."""
        monkeypatch.setattr(security_module, "_MAX_ENTRY_CHARS", 1000)
        text = '{"1": [' + ",".join(['{"url": "http://a.example/"}'] * 200) + "]}"
        with pytest.raises(UrlhausFeedError):
            DomainGuard._urls_from_archive(_zip_text(text))

    def test_the_peak_memory_does_not_grow_with_the_member(self) -> None:
        """A 17 MB member (about 1% of the 2 GiB gateway) needs far less than its own size."""
        import tracemalloc  # noqa: PLC0415

        # 600 ids of 100 records each: about 17 MB of JSON, 500 distinct hosts.
        per_id = [
            json.dumps(
                [
                    _record(f"http://host{(i * 100 + j) % 500}.example/p/{i}/{j}.exe")
                    for j in range(100)
                ]
            )
            for i in range(600)
        ]
        text = "{" + ",".join(f'"{i}": {value}' for i, value in enumerate(per_id)) + "}"
        assert len(text) > 15_000_000
        body = _zip_text(text)
        del text, per_id
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            entries = DomainGuard._parse_urlhaus_export(body)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(entries) == 500
        assert peak < 6_000_000, peak
