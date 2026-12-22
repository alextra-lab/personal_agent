# ruff: noqa: D103
"""FRE-1809 Stage B: the weekly report reads the inventory and writes one report, offline here."""

from __future__ import annotations

import http.client
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import scripts.dependency_report as dr
import yaml  # type: ignore[import-untyped]
from scripts.dependency_report import (
    DEFAULT_WINDOW_DAYS,
    ISSUE_MARKER,
    check_component,
    latest_from_github,
    make_fetch,
    new_finding_ids,
    newest_tag,
    parse_previous_ids,
    recent_advisories,
    render,
)
from scripts.third_party_inventory import REPO_ROOT, load_inventory

NOW = datetime(2026, 12, 7, tzinfo=UTC)
SINCE = NOW - timedelta(days=14)
WORKFLOW = REPO_ROOT / ".github/workflows/dependency-report.yml"


def _entry(**upstream: str) -> dict[str, object]:
    return {
        "id": "demo",
        "version": "1.2.3",
        "status": "pinned",
        "pinned_in": ["docker-compose.yml"],
        "last_checked": "2026-12-05",
        "upstream": upstream,
    }


def test_newest_tag_ignores_prereleases_and_other_lines() -> None:
    names = ["v2.10.1", "v2.11.0-rc1", "v2.10.9", "v3.0.0", "nightly"]
    assert newest_tag(names, "v2.10.") == "v2.10.9"
    assert newest_tag(names, "v9.") is None


def test_an_update_and_a_new_advisory_are_reported() -> None:
    def fetch(url: str) -> object:
        if "/releases" in url:
            return [
                {"tag_name": "v1.3.0"},
                {"tag_name": "v1.2.3"},
                {"tag_name": "v2.0.0-rc1", "prerelease": True},
            ]
        return [
            {
                "ghsa_id": "GHSA-new",
                "severity": "high",
                "summary": "a seeded advisory",
                "html_url": "https://example.test/a",
                "published_at": "2026-12-01T00:00:00Z",
            },
            {
                "ghsa_id": "GHSA-old",
                "severity": "high",
                "summary": "an old advisory",
                "html_url": "https://example.test/b",
                "published_at": "2026-01-01T00:00:00Z",
            },
        ]

    entry = _entry(github="o/r", track="v1.")
    row = check_component(entry, fetch, SINCE)
    assert row.latest == "v1.3.0"
    assert row.update is True
    assert [a[0] for a in row.advisories] == ["GHSA-new"]
    report, findings = render([entry], [row], [], NOW, 14)
    assert findings == 2
    assert "GHSA-new" in report and "GHSA-old" not in report
    assert report.startswith(ISSUE_MARKER)


def test_a_current_component_gives_no_finding() -> None:
    entry = _entry(npm="demo-pkg")
    row = check_component(entry, lambda url: {"version": "1.2.3"}, SINCE)
    assert row.update is False
    assert render([entry], [row], [], NOW, 14)[1] == 0


def test_a_failed_check_shows_in_the_report_and_is_not_a_finding() -> None:
    def boom(url: str) -> object:
        raise TimeoutError("slow")

    entry = _entry(pypi="demo")
    row = check_component(entry, boom, SINCE)
    assert row.error and "TimeoutError" in row.error
    report, findings = render([entry], [row], [], NOW, 14)
    assert findings == 0
    assert "Checks that failed" in report and "demo" in report


def test_the_report_lists_the_ignore_list_and_the_components_outside_the_repo() -> None:
    entries = [
        {**_entry(), "id": "ext", "status": "not_in_repo", "pinned_in": []},
    ]
    ignore = [{"id": "GHSA-x", "package": "p", "added": "2026-12-05", "decision": "pending"}]
    report, _ = render(entries, [check_component(entries[0], lambda u: {}, SINCE)], ignore, NOW, 14)
    assert "GHSA-x" in report
    assert "Outside the repository" in report and "ext" in report


def test_the_token_goes_to_the_github_api_only(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, dict[str, str]] = {}

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"{}"

    def fake_urlopen(request: object, timeout: int) -> _Response:
        seen[request.full_url] = dict(request.header_items())  # type: ignore[attr-defined]
        return _Response()

    monkeypatch.setattr("scripts.dependency_report.urllib.request.urlopen", fake_urlopen)
    fetch = make_fetch("secret-token")
    fetch("https://api.github.com/repos/o/r/releases")
    fetch("https://registry.npmjs.org/pkg/latest")
    assert (
        seen["https://api.github.com/repos/o/r/releases"]["Authorization"] == "Bearer secret-token"
    )
    assert "Authorization" not in seen["https://registry.npmjs.org/pkg/latest"]


def test_every_component_with_an_upstream_names_a_known_source() -> None:
    for entry in load_inventory():
        upstream = entry.get("upstream")
        if upstream is not None:
            assert isinstance(upstream, dict)
            assert set(upstream) & {"github", "npm", "pypi"}, entry["id"]
            assert set(upstream) <= {"github", "source", "track", "npm", "pypi"}, entry["id"]


# ── The workflow: least permission, one issue, no file change ──────────────────


def _workflow() -> dict[str, object]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    doc["on"] = doc.pop(True, doc.get("on"))  # YAML reads the key `on` as True
    return {str(k): v for k, v in doc.items()}


def test_workflow_has_least_permissions_and_a_schedule() -> None:
    doc = _workflow()
    assert doc["permissions"] == {"contents": "read", "issues": "write"}
    triggers = doc["on"]
    assert isinstance(triggers, dict)
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert "pull_request" not in triggers


def test_workflow_uses_only_the_default_token_and_pinned_actions() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in text.replace("secrets.GITHUB_TOKEN", "")
    for line in text.splitlines():
        if "uses:" in line:
            ref = line.split("uses:")[1].split("#")[0].strip()
            assert len(ref.partition("@")[2]) == 40, line


def test_workflow_creates_or_updates_one_issue_and_changes_no_file() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "gh issue create" in text and "gh issue edit" in text
    for forbidden in ("git commit", "git push", "gh pr create", "gh label"):
        assert forbidden not in text


# ── Review fixes (FRE-1809, /code-review high) ─────────────────────────────────


def _advisory(ghsa: str, published: str = "2026-12-05T00:00:00Z") -> dict[str, str]:
    return {
        "ghsa_id": ghsa,
        "severity": "high",
        "summary": "seeded",
        "html_url": "https://example.test/" + ghsa,
        "published_at": published,
    }


def test_a_failed_advisory_lookup_keeps_the_newer_release_finding() -> None:
    def fetch(url: str) -> object:
        if "/releases" in url:
            return [{"tag_name": "v1.3.0"}]
        raise TimeoutError("advisories are slow")

    row = check_component(_entry(github="o/r", track="v1."), fetch, SINCE)
    assert row.latest == "v1.3.0"
    assert row.update is True
    assert row.error and "TimeoutError" in row.error


def test_a_failed_release_lookup_still_reads_the_advisories() -> None:
    def fetch(url: str) -> object:
        if "/releases" in url:
            raise OSError("down")
        return [_advisory("GHSA-x")]

    row = check_component(_entry(github="o/r", track="v1."), fetch, SINCE)
    assert [a[0] for a in row.advisories] == ["GHSA-x"]
    assert row.error and "OSError" in row.error


@pytest.mark.parametrize("exc", [OSError("x"), http.client.IncompleteRead(b"ab"), ValueError("j")])
def test_any_transport_error_becomes_a_row_error(exc: Exception) -> None:
    def boom(url: str) -> object:
        raise exc

    row = check_component(_entry(npm="demo"), boom, SINCE)
    assert row.error
    assert render([_entry(npm="demo")], [row], [], NOW, 14)[0]


def test_a_non_dict_advisory_is_skipped() -> None:
    found = recent_advisories(lambda u: ["junk", None, _advisory("GHSA-ok")], "o/r", SINCE)
    assert [f[0] for f in found] == ["GHSA-ok"]


def test_a_track_uses_the_matching_refs_api_and_reads_every_page() -> None:
    # cpython has 100+ tags on each old line, and the plain /tags API lists them in reverse lexical
    # order ("v3.9.x" before "v3.14.x"), so the first 100 never reach "v3.14.". The matching-refs
    # API returns only the tags of the track, in pages. The newest tag sits on page 2 here.
    names = [f"v3.14.{n}" for n in range(0, 105)]
    urls: list[str] = []

    def fetch(url: str) -> object:
        urls.append(url)
        assert "/git/matching-refs/tags/v3.14." in url
        page = int(url.rsplit("page=", 1)[1])
        return [{"ref": f"refs/tags/{n}"} for n in names[(page - 1) * 100 : page * 100]]

    assert names.index("v3.14.104") >= 100
    assert latest_from_github(fetch, {"github": "o/r", "source": "tags", "track": "v3.14."}) == (
        "v3.14.104"
    )
    assert len(urls) == 2  # it pages until a short page


def test_no_release_on_the_track_is_an_error_not_up_to_date() -> None:
    row = check_component(_entry(github="o/r", source="tags", track="v9."), lambda u: [], SINCE)
    assert row.error and "no release on the track" in row.error
    assert row.update is False


def test_ids_of_findings_and_new_ones_since_the_last_report() -> None:
    entry = _entry(github="o/r", track="v1.")

    def fetch(url: str) -> object:
        return [{"tag_name": "v1.3.0"}] if "/releases" in url else [_advisory("GHSA-a")]

    row = check_component(entry, fetch, SINCE)
    report, total = render([entry], [row], [], NOW, 14)
    ids = new_finding_ids([row], set())
    assert ids == ["advisory:demo:GHSA-a", "update:demo:v1.3.0"]
    assert total == 2
    # The ids are stored in the body, and read back.
    assert parse_previous_ids(report) == set(ids)
    # The same findings on the next report: nothing is new.
    assert new_finding_ids([row], parse_previous_ids(report)) == []
    # A newer release is a new finding. A pin that stays behind is not.

    def fetch2(url: str) -> object:
        return [{"tag_name": "v1.4.0"}] if "/releases" in url else [_advisory("GHSA-a")]

    row2 = check_component(entry, fetch2, SINCE)
    assert new_finding_ids([row2], parse_previous_ids(report)) == ["update:demo:v1.4.0"]
    # The component that stays behind stays listed in the body.
    assert "| demo | 1.2.3 | v1.3.0 |" in render([entry], [row], [], NOW, 14, set(ids))[0]


def test_the_report_says_how_many_findings_are_new() -> None:
    entry = _entry(npm="demo")
    row = check_component(entry, lambda u: {"version": "2.0.0"}, SINCE)
    first = render([entry], [row], [], NOW, 14, set())[0]
    assert "1 new since the last report" in first
    second = render([entry], [row], [], NOW, 14, parse_previous_ids(first))[0]
    assert "0 new since the last report" in second


def test_workflow_notifies_on_new_findings_only() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--previous-body-file" in text
    # Reopen and comment depend on the number of NEW findings, not on the total.
    assert '"$new" -gt 0' in text
    assert "gh issue comment" in text
    assert '"$findings" -gt 0' not in text


def test_the_advisory_window_matches_the_weekly_schedule() -> None:
    triggers = _workflow()["on"]
    assert isinstance(triggers, dict)
    cron = triggers["schedule"][0]["cron"]
    assert cron.split()[2:] == ["*", "*", "1"]  # once a week
    assert DEFAULT_WINDOW_DAYS == 7


def test_releases_are_read_from_one_page_of_fifty() -> None:
    urls: list[str] = []

    def fetch(url: str) -> object:
        urls.append(url)
        return [{"tag_name": "v1.3.0"}]

    assert latest_from_github(fetch, {"github": "o/r", "track": "v1."}) == "v1.3.0"
    assert len(urls) == 1 and "per_page=50" in urls[0]


# ── FRE-1939: version ranges, git tags, repository advisories of the lock-file packages ─────────

# Recorded from the repository advisory API on 2026-12-22 and cut to the fields that the script reads.
HERMES_ADVISORIES = [
    {
        "ghsa_id": "GHSA-jhq9-2fj9-wjvq",
        "severity": "high",
        "summary": "Hermes flaw that affects 1.0.0 and earlier",
        "html_url": "https://github.com/NousResearch/hermes-agent/security/advisories/GHSA-jhq9-2fj9-wjvq",
        "published_at": "2026-12-16T19:22:09Z",
        "withdrawn_at": None,
        "vulnerabilities": [
            {
                "package": {"ecosystem": "pip", "name": "hermes-agent"},
                "vulnerable_version_range": "<= 1.0.0",
                "patched_versions": "1.0.1",
            }
        ],
    }
]
MARKDOWN_IT_ADVISORIES = [
    {
        "ghsa_id": "GHSA-jhpg-x5vq-g93g",
        "severity": "high",
        "summary": "Output amplification in render()",
        "html_url": "https://github.com/markdown-it/markdown-it/security/advisories/GHSA-jhpg-x5vq-g93g",
        "published_at": "2026-12-15T01:02:34Z",
        "withdrawn_at": None,
        "vulnerabilities": [
            {
                "package": {"ecosystem": "npm", "name": "markdown-it"},
                "vulnerable_version_range": ">= 15.0.0, < 15.1.0",
                "patched_versions": "5.1.0",  # a typo in the upstream advisory, kept as recorded
            },
            {
                "package": {"ecosystem": "npm", "name": "markdown-it"},
                "vulnerable_version_range": "< 14.3.4",
                "patched_versions": "14.3.4",
            },
        ],
    }
]
LONG_AGO = datetime(2027, 1, 1, tzinfo=UTC)  # a window that holds no advisory


def _vuln(spec: str | None, name: str = "pkg", fixed: str = "9.9.9") -> dict[str, object]:
    return {
        "package": {"ecosystem": "pip", "name": name},
        "vulnerable_version_range": spec,
        "patched_versions": fixed,
    }


def _adv(ghsa: str, *vulns: dict[str, object], **extra: object) -> dict[str, object]:
    return {**_advisory(ghsa, "2020-01-01T00:00:00Z"), "vulnerabilities": list(vulns), **extra}


def _ids(advisories: list[dr.Advisory]) -> list[str]:
    return [a.ident for a in advisories]


@pytest.mark.parametrize(
    ("spec", "version", "expected"),
    [
        ("<= 1.0.0", "1.0.3", False),  # the hermes-agent case of report #1510
        ("<= 1.0.0", "1.0.0", True),
        ("< 1.0.3", "1.0.3", False),  # equal to the fixed version: not affected
        ("< 1.0.3", "1.0.2", True),
        (">= 1.0.0, < 1.2.3", "1.0.0", True),  # equal to the lower bound
        (">= 1.0.0, < 1.2.3", "0.9.9", False),
        (">= 1.0.0, < 1.2.3", "1.2.3", False),
        ("> 1.0.0", "1.0.0", False),
        ("15.0.0", "15.0.0", True),  # a bare version means equality
        ("15.0.0", "15.0.1", False),
        ("= 1.0", "1.0.0", True),  # trailing zeros do not matter
        ("< 1.0.0", "1.0.0rc1", True),  # a pre-release sorts below its release
        ("< 1.0.0", "1.0.0-rc.1", True),
        (">= 1.0.0", "1.0.0-beta.2", False),
        ("< 1.0.0-rc2", "1.0.0-rc1", True),
        ("< 1.0.0-rc2", "1.0.0-rc2", False),
        ("< 1.10.0", "1.9.9", True),  # numbers, not text
        ("< v2.0", "v1.9", True),
        ("<= 1.0.0", "v1.0.3", False),
        (
            ">=13.0.0 <= 15.5.27",
            "15.5.31",
            False,
        ),  # a space between the parts, as next.js writes it
        (">=13.0.0 <= 15.5.27", "15.5.27", True),
        (">=1.0,<2.0", "1.5", True),
        ("5.0.0 - 8.3.1", "8.3.1", True),  # a hyphen range includes both ends
        ("5.0.0 - 8.3.1", "13.1.10", False),
        ("6.3.0-beta1 - 9.3.1", "7.0.0", True),
        ("≤ 12.2.0", "12.3.0", False),
        ("=< 5.8.1", "5.8.1", True),
        ("All", "7.4.12", True),
        ("All versions", "7.4.12", True),
        ("7.0 and newer", "7.4.12", True),
        ("2.6 or newer", "1.0.0", False),
        (">= 1.0, < 1.2.3", "1.2.3", False),
    ],
)
def test_a_range_covers_or_excludes_the_pin(spec: str, version: str, expected: bool) -> None:
    assert dr.range_covers(spec, version) is expected


@pytest.mark.parametrize(
    ("spec", "version"),
    [
        ("", "1.0.0"),
        (">= 1.0.0,, < 2", "1.0.0"),
        ("1.0 2.0", "1.0.0"),
        ("< 6.24.0; 7.0.0 < 7.24.0", "7.1.0"),
        ("<9.x", "13.1.0"),
        ("Grafana Enterprise 8.1.0-beta1 - 8.4.5", "8.2.0"),
        ("16.3.?", "16.3.1"),
        (">= 1.0 banana", "1.0.0"),
        ("~1.2", "1.2.3"),
        ("< 1.2.3 || >= 2.0", "1.0.0"),
        ("< banana", "1.0.0"),
        ("< 1.2.3-x.y.z", "1.0.0"),
        ("< 2.0.0", "1.3.0-slim"),
        ("< 2.0.0", "2026.11.11-248b8ffc0"),
        ("< 2.0.0", ""),
    ],
)
def test_an_unreadable_range_or_pin_gives_none_and_not_false(spec: str, version: str) -> None:
    assert dr.range_covers(spec, version) is None


def test_the_report_drops_an_advisory_whose_range_excludes_the_pin_and_keeps_one_that_covers_it() -> (
    None
):
    # AC 1. hermes-agent is pinned at 1.0.3 and the flaw affects 1.0.0 and earlier.
    dropped = recent_advisories(lambda u: HERMES_ADVISORIES, "o/r", SINCE, "1.0.3")
    assert dropped == []
    kept = recent_advisories(lambda u: HERMES_ADVISORIES, "o/r", SINCE, "1.0.0")
    assert _ids(kept) == ["GHSA-jhq9-2fj9-wjvq"]
    assert "covers the pin" in kept[0].note and "1.0.1" in kept[0].note
    # The same through the component check, with the pin of the inventory.
    entry = {**_entry(github="o/r", track="v1."), "version": "1.0.3"}
    row = check_component(entry, lambda u: [] if "/releases" in u else HERMES_ADVISORIES, NOW)
    assert row.advisories == []


def test_an_advisory_that_covers_the_pin_is_kept_at_any_age_with_several_ranges() -> None:
    # Two entries in one advisory: the second one covers 14.3.0, the first one covers 15.0.3.
    old = _adv("GHSA-old", _vuln(">= 15.0.0, < 15.1.0"), _vuln("< 14.3.4"))
    assert _ids(recent_advisories(lambda u: [old], "o/r", LONG_AGO, "15.0.3")) == ["GHSA-old"]
    assert _ids(recent_advisories(lambda u: [old], "o/r", LONG_AGO, "14.3.0")) == ["GHSA-old"]
    assert recent_advisories(lambda u: [old], "o/r", LONG_AGO, "15.1.0") == []
    assert recent_advisories(lambda u: [old], "o/r", LONG_AGO, "14.4.0") == []


def test_an_unreadable_range_is_listed_for_a_check_by_hand_and_not_dropped() -> None:
    odd = _adv("GHSA-odd", _vuln("~1.2 || banana"))
    found = recent_advisories(lambda u: [odd], "o/r", LONG_AGO, "1.2.3")
    assert _ids(found) == ["GHSA-odd"]
    assert "check by hand" in found[0].note
    # A readable range that covers wins over an unreadable one in the same advisory.
    mixed = _adv("GHSA-mix", _vuln("banana"), _vuln("< 2.0"))
    assert "covers the pin" in recent_advisories(lambda u: [mixed], "o/r", LONG_AGO, "1.0")[0].note
    # A null range is unreadable too.
    nothing = _adv("GHSA-null", _vuln(None))
    assert _ids(recent_advisories(lambda u: [nothing], "o/r", LONG_AGO, "1.0")) == ["GHSA-null"]


def test_an_advisory_that_cannot_be_compared_is_listed_only_inside_the_window() -> None:
    # No affected range at all, or a pin that is not a version number: the old rule applies.
    bare = {**_advisory("GHSA-bare"), "vulnerabilities": []}
    assert _ids(recent_advisories(lambda u: [bare], "o/r", SINCE, "1.0")) == ["GHSA-bare"]
    assert recent_advisories(lambda u: [bare], "o/r", LONG_AGO, "1.0") == []
    ranged = _adv("GHSA-r", _vuln("< 2.0"))
    in_window = recent_advisories(
        lambda u: [{**ranged, "published_at": "2026-12-05T00:00:00Z"}],
        "o/r",
        SINCE,
        "not a version",
    )
    assert _ids(in_window) == ["GHSA-r"] and "check by hand" in in_window[0].note
    assert recent_advisories(lambda u: [ranged], "o/r", SINCE, "not a version") == []


def test_a_withdrawn_advisory_and_another_package_of_the_repository_are_dropped() -> None:
    withdrawn = _adv("GHSA-w", _vuln("< 2.0"), withdrawn_at="2026-12-01T00:00:00Z")
    sibling = _adv("GHSA-s", _vuln("< 2.0", name="other-pkg"))
    mine = _adv("GHSA-m", _vuln("< 2.0", name="My_Pkg"))
    found = recent_advisories(
        lambda u: [withdrawn, sibling, mine], "o/r", LONG_AGO, "1.0", "my-pkg"
    )
    assert _ids(found) == ["GHSA-m"]


def test_a_list_that_is_not_a_list_is_an_error_and_not_nothing_found() -> None:
    with pytest.raises(ValueError, match="not a list"):
        recent_advisories(lambda u: {"message": "rate limit"}, "o/r", SINCE, "1.0")
    row = check_component(_entry(github="o/r", track="v1."), lambda u: {"message": "x"}, SINCE)
    assert row.error and "advisories" in row.error


def test_the_report_finds_the_newest_markdown_it_version_from_tags() -> None:
    # AC 2. markdown-it has no GitHub release. It has git tags, and the newest one is 15.2.0.
    urls: list[str] = []

    def fetch(url: str) -> object:
        urls.append(url)
        if "/releases" in url:
            return []
        return [{"name": n} for n in ("15.2.0", "15.1.1", "15.1.0", "15.0.3", "14.3.4")]

    entry = {**_entry(github="markdown-it/markdown-it"), "version": "15.0.3"}
    row = check_component(entry, fetch, SINCE)
    assert row.latest == "15.2.0" and row.update is True and row.error is None
    assert len(urls) == 3  # releases, tags, advisories
    report, findings = render([entry], [row], [], NOW, 14)
    assert "| demo | 15.0.3 | 15.2.0 |" in report and findings == 1


def test_the_tag_fallback_follows_the_track_and_ignores_prereleases() -> None:
    def fetch(url: str) -> object:
        if "/releases" in url:
            return [{"tag_name": "v2.0.0-rc1", "prerelease": True}]
        assert "/git/matching-refs/tags/v2." in url
        return [{"ref": "refs/tags/v2.1.0"}, {"ref": "refs/tags/v2.2.0-beta.1"}]

    assert latest_from_github(fetch, {"github": "o/r", "track": "v2."}) == "v2.1.0"


def test_the_repository_of_a_package_comes_from_the_registry() -> None:
    npm = {"repository": {"type": "git", "url": "git+https://github.com/vercel/next.js.git"}}
    pypi = {
        "info": {
            "project_urls": {
                "Documentation": "https://docs.test/",
                "Repository": "https://github.com/fastapi/fastapi",
            },
            "home_page": None,
        }
    }
    seen: list[str] = []

    def fetch(url: str) -> object:
        seen.append(url)
        return npm if url.startswith("https://registry.npmjs.org/") else pypi

    assert dr.repository_of(fetch, "npm", "next", "15.5.31") == "vercel/next.js"
    assert dr.repository_of(fetch, "pip", "fastapi", "0.168.4") == "fastapi/fastapi"
    assert seen == [
        "https://registry.npmjs.org/next/15.5.31",
        "https://pypi.org/pypi/fastapi/0.168.4/json",
    ]
    scoped = dr.repository_of(lambda u: {"repository": "github:o/r"}, "npm", "@a/b", "1.0.0")
    assert scoped == "o/r"
    gitlab = {"info": {"project_urls": {"Source": "https://gitlab.test/o/r"}, "home_page": ""}}
    assert dr.repository_of(lambda u: gitlab, "pip", "x", "1.0") is None
    sponsors = {"info": {"project_urls": {"Funding": "https://github.com/sponsors/o"}}}
    assert dr.repository_of(lambda u: sponsors, "pip", "x", "1.0") is None


def test_a_recorded_repository_advisory_that_the_audit_database_lacks_is_listed() -> None:
    # AC 3. fastapi 0.168.4 is not an example: the pin is set to a version that the advisory covers.
    # The answer below is a recorded, shortened answer of the repository advisory API.
    advisory = {
        "ghsa_id": "GHSA-f56c-v883-vx8r",
        "severity": "high",
        "summary": "Denial of Service via quadratic processing of request parameters",
        "html_url": "https://github.com/fastapi/fastapi/security/advisories/GHSA-f56c-v883-vx8r",
        "published_at": "2026-11-17T20:24:47Z",
        "withdrawn_at": None,
        "vulnerabilities": [
            _vuln(">= 0.123.2, < 0.157.0", "fastapi", "0.163.2"),
            _vuln(">= 0.157.0, < 0.163.2", "fastapi", "0.163.2"),
        ],
    }

    def fetch(url: str) -> object:
        if url.startswith("https://pypi.org/"):
            return {"info": {"project_urls": {"Source": "https://github.com/fastapi/fastapi"}}}
        assert "/repos/fastapi/fastapi/security-advisories" in url
        return [advisory]

    row = dr.check_lock_package("pip", "fastapi", "0.160.0", fetch, LONG_AGO)
    assert row.error is None
    assert _ids(row.advisories) == ["GHSA-f56c-v883-vx8r"]
    assert "fixed in `0.163.2`" in row.advisories[0].note
    report, findings = render([], [row], [], NOW, 14, lock_packages=1)
    assert findings == 1
    assert (
        "| pip:fastapi | 0.160.0 | [GHSA-f56c-v883-vx8r](https://github.com/fastapi/fastapi/"
        in report
    )
    assert "advisory:pip:fastapi:GHSA-f56c-v883-vx8r" in report
    # Once the pin passes the fix, the advisory is gone.
    assert dr.check_lock_package("pip", "fastapi", "0.163.2", fetch, LONG_AGO).advisories == []


def test_a_failed_read_of_a_lock_package_is_not_read_and_never_nothing_found() -> None:
    def down(url: str) -> object:
        raise TimeoutError("slow")

    registry_down = dr.check_lock_package("npm", "next", "15.5.31", down, SINCE)
    assert registry_down.error and "registry" in registry_down.error

    def advisories_down(url: str) -> object:
        if url.startswith("https://registry.npmjs.org/"):
            return {"repository": "https://github.com/vercel/next.js"}
        raise OSError("403")

    no_list = dr.check_lock_package("npm", "next", "15.5.31", advisories_down, SINCE)
    assert no_list.error and "vercel/next.js" in no_list.error
    no_repo = dr.check_lock_package(
        "npm", "next", "15.5.31", lambda u: {"homepage": "https://next.test"}, SINCE
    )
    assert no_repo.error and "no GitHub repository" in no_repo.error
    not_locked = dr.check_lock_package("pip", "ghost", None, down, SINCE)
    assert not_locked.error and "no version" in not_locked.error
    report, findings = render(
        [], [registry_down, no_list, no_repo, not_locked], [], NOW, 14, lock_packages=4
    )
    assert findings == 0
    assert report.count(": not read. ") == 4
    assert "4 checks not read" in report


def test_the_lock_files_of_this_repository_give_the_direct_dependencies() -> None:
    python = dict(dr.python_pins(dr.PYPROJECT_PATH, dr.UV_LOCK_PATH))
    npm = dict(dr.npm_pins(dr.PWA_DIR))
    for name in ("fastapi", "starlette", "sqlalchemy", "python-multipart", "uvicorn"):
        assert name in python or name == "starlette", name  # starlette is not direct
    assert all(v for v in python.values()), [n for n, v in python.items() if not v]
    assert all(v for v in npm.values()), [n for n, v in npm.items() if not v]
    assert {"next", "undici", "react"} <= set(npm)
    assert "uvicorn" in python and "uvicorn[standard]" not in python


def test_python_pins_strip_extras_and_normalise_names(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["Uvicorn[standard]>=0.27", "python_multipart>=0.0.36", "ghost>=1"]\n'
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "uvicorn"\nversion = "0.40.0"\n'
        '[[package]]\nname = "python-multipart"\nversion = "0.0.36"\n'
    )
    assert dr.python_pins(tmp_path / "pyproject.toml", tmp_path / "uv.lock") == [
        ("uvicorn", "0.40.0"),
        ("python-multipart", "0.0.36"),
        ("ghost", None),
    ]


def test_the_packages_of_one_repository_read_its_advisories_once() -> None:
    calls: list[str] = []

    def fetch(url: str) -> object:
        calls.append(url)
        if url.startswith("https://registry.npmjs.org/"):
            return {"repository": "https://github.com/facebook/react"}
        return []

    cached = dr._cached(fetch)
    for name in ("react", "react-dom"):
        dr.check_lock_package("npm", name, "18.3.1", cached, SINCE)
    assert sum("security-advisories" in c for c in calls) == 1
    assert sum(c.startswith("https://registry.npmjs.org/") for c in calls) == 2


def test_text_from_outside_cannot_notify_link_or_break_the_report() -> None:
    hostile = {
        **_adv("GHSA-bad", _vuln("< 2.0")),
        "ghsa_id": "GHSA-bad|@evil\n# x",
        "severity": "high|@evil",
        "summary": "ping @octocat [click](https://evil.test) | cell\n## heading <!-- x --> `code` org/repo#12",
        "html_url": "https://evil.test/phish",
    }

    def fetch(url: str) -> object:
        if "/releases" in url:
            return [{"tag_name": "v1.9.0@octocat-->"}]
        return [hostile]

    entry = _entry(github="o/r", track="v1.")
    row = check_component(entry, fetch, SINCE)
    report, _ = render([entry], [row], [], NOW, 14)
    hidden = parse_previous_ids(report)
    assert all(re.fullmatch(r"[A-Za-z0-9._:+-]+", i) for i in hidden), hidden
    assert not any("@" in i for i in hidden)
    new_line = next(ln for ln in report.splitlines() if ln.startswith("New since the last report:"))
    assert "@" not in new_line
    row_line = next(ln for ln in report.splitlines() if "ping" in ln)
    assert "[" not in row_line.split("`")[0]  # the id cell holds no link markup
    # The text sits in one code span: no mention, no link, no extra table cell, no comment.
    summary_cell = row_line.split("|")[-2].strip()
    assert summary_cell.startswith("`") and summary_cell.endswith("`")
    assert row_line.count("|") == 7  # 6 cells, and no pipe from the text
    assert "\n" not in summary_cell and "<!--" not in summary_cell
    assert "https://evil.test/phish" not in report  # a link outside github.com is not rendered
    assert report.count("<!--") == 2  # the marker and the finding ids


def test_an_error_text_from_outside_is_shown_as_code() -> None:
    def boom(url: str) -> object:
        raise ValueError("@octocat look [here](https://evil.test)")

    row = check_component(_entry(npm="demo"), boom, SINCE)
    line = next(
        ln
        for ln in render([_entry(npm="demo")], [row], [], NOW, 14)[0].splitlines()
        if "octocat" in ln
    )
    assert "`" in line and line.index("`") < line.index("@")


def test_the_request_header_carries_no_project_name() -> None:
    assert "seshat" not in dr.USER_AGENT.lower()


def test_a_pin_above_the_listed_fix_is_marked_but_never_dropped() -> None:
    # The upstream range ">= 44.0.0" has no upper bound, but the fix is 50.0.0 and the pin is 51.0.1.
    wide = _adv("GHSA-wide", _vuln(">= 44.0.0", name="pkg", fixed="50.0.0"))
    found = recent_advisories(lambda u: [wide], "o/r", LONG_AGO, "51.0.1")
    assert _ids(found) == ["GHSA-wide"]
    assert "may be too wide" in found[0].note and found[0].kind == "hand"
    # A typo in the fix text (15.1.0 written as 5.1.0) does not drop the row either.
    typo = _adv("GHSA-typo", _vuln(">= 15.0.0, < 15.1.0", fixed="5.1.0"))
    assert _ids(recent_advisories(lambda u: [typo], "o/r", LONG_AGO, "15.0.3")) == ["GHSA-typo"]
    # A pin below the fix has no mark.
    low = recent_advisories(lambda u: [wide], "o/r", LONG_AGO, "45.0.0")
    assert "may be too wide" not in low[0].note


def test_the_report_stays_under_the_issue_body_limit_with_many_advisories() -> None:
    # The workflow cuts the issue body at 60000 bytes. The list to check by hand comes last, and
    # a row that does not fit is counted in the text. Its id stays in the hidden list.
    entry = {**_entry(npm="demo"), "id": "grafana", "version": "13.1.10"}
    advisories = [
        {
            **_adv(f"GHSA-{n:04d}-aaaa-bbbb", _vuln("<9.x, <8.x", name="grafana")),
            "html_url": f"https://github.com/grafana/grafana/security/advisories/GHSA-{n:04d}-aaaa-bbbb",
        }
        for n in range(400)
    ]
    row = dr.Row("grafana", "13.1.10")
    row.advisories = recent_advisories(lambda u: advisories, "o/r", LONG_AGO, "13.1.10", "grafana")
    assert len(row.advisories) == 400 and all(a.kind == "hand" for a in row.advisories)
    report, findings = render([entry], [row], [], NOW, 14)
    assert findings == 400
    assert len(report.encode()) < 60000
    shown = sum(1 for ln in report.splitlines() if ln.startswith("- grafana 13.1.10: [GHSA-"))
    omitted = re.search(r"- (\d+) more are not shown", report)
    assert omitted and shown + int(omitted.group(1)) == 400
    assert len(parse_previous_ids(report)) == 400  # every id is in the hidden list
    assert report.index("## Lock-file audit") < report.index("## Advisories to check by hand")
    assert "## Upstream advisories that cover" not in report


# ── FRE-1939 follow-up: probably old advisories, platforms, the notification line ───────────────

# Recorded from the repository advisory API of redis on 2026-12-22 and cut to the fields that the
# script reads. The pin is 7.4.12, and its tag has the commit date 2026-10-26.
RELEASED = datetime(2026, 10, 26, 11, 24, 15, tzinfo=UTC)


def _redis(
    ghsa: str, published: str, spec: str, fixed: str, severity: str = "high"
) -> dict[str, object]:
    return {
        "ghsa_id": ghsa,
        "severity": severity,
        "summary": "Recorded redis advisory " + ghsa,
        "html_url": f"https://github.com/redis/redis/security/advisories/{ghsa}",
        "published_at": published,
        "withdrawn_at": None,
        "vulnerabilities": [
            {
                "package": {"ecosystem": "other", "name": "redis"},
                "vulnerable_version_range": spec,
                "patched_versions": fixed,
            }
        ],
    }


REDIS = [
    _redis("GHSA-c8h9-259x-jff4", "2026-05-05T00:00:00Z", "All", "TBD"),
    _redis("GHSA-8ghh-qpmp-7826", "2026-05-05T00:00:00Z", ">= 7.0.0", "TBD", "medium"),
    _redis("GHSA-39h2-x6c4-6w4c", "2025-01-06T00:00:00Z", "All", "6.2.X, 7.2.X, 7.4.X"),
    _redis("GHSA-2r7g-8hpc-rpq9", "2025-07-06T00:00:00Z", "<= 8.0", ""),
    _redis(
        "GHSA-4789-qfc9-5f9q",
        "2025-10-03T00:00:00Z",
        "All",
        "6.2.20, 7.2.11, 7.4.6, 8.0.4, 8.2.2",
        "critical",
    ),
    _redis("GHSA-jhjx-x4cf-4vm8", "2025-11-02T00:00:00Z", ">= 8.2.0", "8.2.3"),
    _redis("GHSA-whxg-wx83-85p5", "2024-10-06T00:00:00Z", ">= 2.8.18", "7.4.1"),
]


def _redis_run(
    advisories: list[dict[str, object]],
    pin: str = "7.4.12",
    when: datetime | None = RELEASED,
) -> dict[str, str]:
    found = recent_advisories(
        lambda u: advisories, "redis/redis", LONG_AGO, pin, released=lambda: when
    )
    return {a.ident: a.kind for a in found}


def test_old_advisories_without_a_usable_fix_are_counted_and_the_exact_ones_are_dropped() -> None:
    # Published before the release; no readable upper bound, or no fix version, or a fix on our line.
    assert _redis_run(REDIS) == {
        "GHSA-c8h9-259x-jff4": "old",  # All, fix TBD
        "GHSA-8ghh-qpmp-7826": "old",  # no upper bound, fix TBD
        "GHSA-39h2-x6c4-6w4c": "old",  # the fix "6.2.X, 7.2.X, 7.4.X" is not a version
        "GHSA-2r7g-8hpc-rpq9": "old",  # no fix at all
        "GHSA-whxg-wx83-85p5": "old",  # one fix, on our line (7.4.1), below the pin
    }
    # Not in the result: GHSA-4789 (several fix lines, 7.4.6 is on our line and below the pin: exact)
    # and GHSA-jhjx (its range starts at 8.2.0, so it excludes the pin).


def test_several_fix_lines_with_a_fix_on_our_line_at_or_below_the_pin_is_exact_and_needs_no_date() -> (
    None
):
    four = [REDIS[4]]
    assert _redis_run(four, when=None) == {}  # the pin 7.4.12 is above 7.4.6: dropped, exact
    assert _redis_run(four, pin="7.4.5", when=None) == {"GHSA-4789-qfc9-5f9q": "hand"}
    assert _redis_run(four, pin="7.4.6", when=None) == {}  # equal to the fix on our line


def test_an_advisory_published_after_the_pinned_release_stays_a_row_also_with_an_unreadable_range() -> (
    None
):
    later = _redis("GHSA-late", "2026-11-01T00:00:00Z", "6.2.x and 7.x", "TBD")
    same = _redis("GHSA-same", "2026-10-26T11:24:15Z", "All", "TBD")
    before = _redis("GHSA-early", "2026-10-26T11:24:14Z", "All", "TBD")
    assert _redis_run([later, same, before]) == {
        "GHSA-late": "hand",
        "GHSA-same": "range",  # not before the release: a row
        "GHSA-early": "old",
    }


def test_a_bounded_range_that_covers_the_pin_with_a_real_fix_is_never_old() -> None:
    real = _redis("GHSA-real", "2026-10-01T00:00:00Z", ">= 7.4.0, < 7.4.20", "7.4.20")
    assert _redis_run([real]) == {"GHSA-real": "range"}


def test_a_release_date_that_is_not_known_makes_nothing_old() -> None:
    assert set(_redis_run(REDIS, when=None).values()) <= {"hand", "range"}


def test_the_release_date_is_read_once_and_only_when_an_advisory_needs_it() -> None:
    calls: list[int] = []

    def released() -> datetime:
        calls.append(1)
        return RELEASED

    recent_advisories(lambda u: REDIS, "o/r", LONG_AGO, "7.4.12", released=released)
    assert len(calls) == 1
    clear = [_redis("GHSA-clear", "2020-01-01T00:00:00Z", "< 7.0.0", "7.0.0")]
    recent_advisories(lambda u: clear, "o/r", LONG_AGO, "7.4.12", released=released)
    assert len(calls) == 1  # no advisory needed the date


def test_a_platform_in_the_title_goes_in_the_note_and_the_row_stays() -> None:
    win = {
        **_adv("GHSA-win", _vuln("< 2.0")),
        "summary": "Path traversal in file_server on Windows",
    }
    mac = {**_adv("GHSA-mac", _vuln("< 2.0")), "summary": "Keychain leak on macOS and WINDOWS"}
    plain = {**_adv("GHSA-plain", _vuln("< 2.0")), "summary": "Nothing about a platform"}
    found = {
        a.ident: a for a in recent_advisories(lambda u: [win, mac, plain], "o/r", LONG_AGO, "1.0")
    }
    assert found["GHSA-win"].note.endswith("platform: Windows")
    assert found["GHSA-mac"].note.endswith("platform: Windows, macOS")
    assert "platform" not in found["GHSA-plain"].note


def test_the_tag_date_tries_the_tag_names_in_order_and_gives_none_when_no_tag_exists() -> None:
    seen: list[str] = []

    def fetch(url: str) -> object:
        seen.append(url)
        if url.endswith("/commits/7.4.12"):
            return {"commit": {"committer": {"date": "2026-10-26T11:24:15Z"}}}
        raise OSError("404")

    assert dr.tag_date(fetch, "redis/redis", ["v7.4.12", "7.4.12"]) == RELEASED
    assert [u.rsplit("/", 1)[1] for u in seen] == ["v7.4.12", "7.4.12"]
    assert dr.tag_date(fetch, "redis/redis", ["v9.9.9"]) is None
    assert dr.tag_date(lambda u: {"commit": "x"}, "o/r", ["v1"]) is None


def test_the_upload_date_of_a_pypi_release_is_the_earliest_file() -> None:
    data = {
        "urls": [
            {"upload_time_iso_8601": "2026-05-02T10:00:00.000000Z"},
            {"upload_time_iso_8601": "2026-05-01T09:00:00.000000Z"},
        ]
    }
    assert dr.pypi_release_date(lambda u: data, "pillow", "13.0.0") == datetime(
        2026, 5, 1, 9, tzinfo=UTC
    )
    assert dr.pypi_release_date(lambda u: {"urls": []}, "pillow", "13.0.0") is None


def test_a_component_reads_the_release_date_from_the_tag_of_its_pin() -> None:
    entry = {**_entry(github="redis/redis", track="7."), "id": "redis", "version": "7.4.12"}

    def fetch(url: str) -> object:
        if "/releases" in url:
            return [{"tag_name": "7.4.12"}]
        if "/security-advisories" in url:
            return REDIS
        if url.endswith("/commits/v7.4.12"):
            raise OSError("404")
        assert url.endswith("/commits/7.4.12"), url
        return {"commit": {"committer": {"date": "2026-10-26T11:24:15Z"}}}

    row = check_component(entry, fetch, SINCE)
    assert row.error is None
    assert [a.ident for a in row.advisories if a.kind == "old"] == [
        "GHSA-c8h9-259x-jff4",
        "GHSA-8ghh-qpmp-7826",
        "GHSA-39h2-x6c4-6w4c",
        "GHSA-2r7g-8hpc-rpq9",
        "GHSA-whxg-wx83-85p5",
    ]


def test_old_advisories_print_one_count_for_each_component_and_keep_their_ids() -> None:
    entry = {**_entry(github="redis/redis"), "id": "redis", "version": "7.4.12"}
    row = dr.Row("redis", "7.4.12")
    row.advisories = recent_advisories(
        lambda u: REDIS, "redis/redis", LONG_AGO, "7.4.12", released=lambda: RELEASED
    )
    report, findings = render([entry], [row], [], NOW, 14)
    assert "## Probably old advisories" in report
    assert (
        "- redis 7.4.12 (released 2026-10-26): 5 advisories, 4 of them high or critical." in report
    )
    assert "GHSA-c8h9" not in report.split("-->", 2)[2]  # no row for an old advisory
    assert "old:redis:GHSA-c8h9-259x-jff4" in parse_previous_ids(report)
    assert "5 are probably old" in report
    assert findings == 0  # an old advisory is not a finding
    assert dr.new_finding_ids([row], set()) == []  # and it is never new: it notifies nobody
    assert "New since the last report" not in report


def test_the_notification_line_names_few_rows_and_counts_the_rest() -> None:
    # 14 new high advisories and 3 medium in the main table, 2 to check by hand, 4 newer releases.
    rows: list[dr.Row] = []
    for n in range(14):
        row = dr.Row(f"pkg{n}", "1.0.0")
        row.advisories = [dr.Advisory(f"GHSA-h{n}", "high", "`t`", "", "covers the pin", "range")]
        rows.append(row)
    medium = dr.Row("mid", "1.0.0")
    medium.advisories = [
        dr.Advisory(f"GHSA-m{n}", "medium", "`t`", "", "covers the pin", "range") for n in range(3)
    ]
    hand = dr.Row("hand", "1.0.0")
    hand.advisories = [
        dr.Advisory(f"GHSA-x{n}", "critical", "`t`", "", "check by hand", "hand") for n in range(2)
    ]
    rows += [medium, hand]
    rows += [dr.Row(f"upd{n}", "1.0.0", latest="2.0.0", update=True) for n in range(4)]
    components = [{**_entry(), "id": r.ident, "pinned_in": []} for r in rows]
    report, _ = render(components, rows, [], NOW, 14, set())
    line = next(ln for ln in report.splitlines() if ln.startswith("New since the last report:"))
    assert line.count("(high)") == 10  # at most ten named
    assert "critical" not in line  # a row to check by hand is counted and never named
    assert "7 more new advisories" in line  # 4 high + 3 medium
    assert "4 newer releases" in line and "2 to check by hand" in line
    assert len(line) < 600


def test_the_run_after_the_first_names_only_what_is_new() -> None:
    row = dr.Row("pkg", "1.0.0")
    row.advisories = [dr.Advisory("GHSA-a", "high", "`t`", "", "covers the pin", "range")]
    components = [{**_entry(), "id": "pkg", "pinned_in": []}]
    first, _ = render(components, [row], [], NOW, 14, set())
    assert "New since the last report: pkg GHSA-a (high)." in first
    again, _ = render(components, [row], [], NOW, 14, parse_previous_ids(first))
    assert "New since the last report" not in again and "0 new since the last report" in again
    row.advisories.append(dr.Advisory("GHSA-b", "critical", "`t`", "", "covers the pin", "range"))
    third, _ = render(components, [row], [], NOW, 14, parse_previous_ids(first))
    assert "New since the last report: pkg GHSA-b (critical)." in third
    assert "pkg GHSA-a (high)" not in third


def _next_entry(spec: str, fixed: str, name: str = "next") -> dict[str, object]:
    return {
        "package": {"ecosystem": "npm", "name": name},
        "vulnerable_version_range": spec,
        "patched_versions": fixed,
    }


# Recorded shape of GHSA-2xp9-vwfh-vxw4 (next.js, critical): one entry for the 15.5 line, one for 16.
NEXT_ADVISORY = {
    **_advisory("GHSA-2xp9-vwfh-vxw4", "2026-08-25T16:16:28Z"),
    "severity": "critical",
    "withdrawn_at": None,
    "vulnerabilities": [
        _next_entry(">= 10.0.0 < 15.5.24", "15.5.24"),
        _next_entry("< 16.3.3", "16.3.3"),
    ],
}


def test_the_fix_of_our_line_in_another_entry_of_the_same_advisory_excludes_the_pin() -> None:
    def run(pin: str, advisory: Mapping[str, object] = NEXT_ADVISORY) -> list[str]:
        found = recent_advisories(lambda u: [advisory], "vercel/next.js", LONG_AGO, pin, "next")
        return [a.ident for a in found]

    assert run("15.5.31") == []  # 15.5.24 is on our line 15.5 and below the pin: exact
    assert run("15.5.24") == []  # equal to the fix of our line
    assert run("15.5.20") == ["GHSA-2xp9-vwfh-vxw4"]  # our own line has a fix above the pin: a row
    assert run("15.4.0") == ["GHSA-2xp9-vwfh-vxw4"]
    assert run("16.3.3") == []  # the range "< 16.3.3" excludes it by itself
    # The same without a package name (an inventory component).
    found = recent_advisories(lambda u: [NEXT_ADVISORY], "o/r", LONG_AGO, "15.5.31")
    assert found == []


def test_a_fix_of_another_package_in_the_advisory_does_not_count() -> None:
    mixed = {
        **NEXT_ADVISORY,
        "vulnerabilities": [
            _next_entry("< 16.3.3", "16.3.3"),
            _next_entry("< 2.0.0", "15.5.1", name="other-package"),
        ],
    }
    # For the package next the only fix is 16.3.3, so the pin 15.5.31 stays covered by the range.
    found = recent_advisories(lambda u: [mixed], "o/r", LONG_AGO, "15.5.31", "next")
    assert [a.ident for a in found] == ["GHSA-2xp9-vwfh-vxw4"]
    # Without a package name, each package is judged with its own fixes: next stays a row.
    found = recent_advisories(lambda u: [mixed], "o/r", LONG_AGO, "15.5.31")
    assert [a.ident for a in found] == ["GHSA-2xp9-vwfh-vxw4"]
