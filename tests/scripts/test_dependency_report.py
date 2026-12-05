# ruff: noqa: D103
"""FRE-1809 Stage B: the weekly report reads the inventory and writes one report, offline here."""

from __future__ import annotations

import http.client
from datetime import UTC, datetime, timedelta

import pytest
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
