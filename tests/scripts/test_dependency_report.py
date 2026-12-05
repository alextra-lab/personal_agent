# ruff: noqa: D103
"""FRE-1809 Stage B: the weekly report reads the inventory and writes one report, offline here."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from scripts.dependency_report import (
    ISSUE_MARKER,
    check_component,
    make_fetch,
    newest_tag,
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


def _workflow() -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))  # YAML reads the key `on` as True
    return doc


def test_workflow_has_least_permissions_and_a_schedule() -> None:
    doc = _workflow()
    assert doc["permissions"] == {"contents": "read", "issues": "write"}
    assert "schedule" in doc["on"] and "workflow_dispatch" in doc["on"]
    assert "pull_request" not in doc["on"]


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
