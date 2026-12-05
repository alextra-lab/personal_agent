"""Weekly report on the third-party components of the inventory (FRE-1809, Stage B).

The script reads ``config/third_party_inventory.yaml``. For each component with an ``upstream`` it
asks the upstream for the newest release on the tracked line, and for security advisories that the
upstream published in the last days. It writes one Markdown report. It changes no file in the
repository, and it needs no secret: with ``--token-env`` it reads a GitHub token only to raise the
rate limit of the public GitHub API, and it sends that token to ``api.github.com`` only.

Usage::

    uv run python -m scripts.dependency_report                 # dry run: print the report
    uv run python -m scripts.dependency_report --out report.md --findings-file findings.txt

The workflow ``.github/workflows/dependency-report.yml`` runs it each week.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from scripts.check_lock_advisories import IGNORE_PATH
from scripts.third_party_inventory import INVENTORY_PATH, load_inventory

GITHUB_API = "https://api.github.com"
NPM_REGISTRY = "https://registry.npmjs.org"
PYPI = "https://pypi.org/pypi"
USER_AGENT = "seshat-dependency-report"
STALE_AFTER_DAYS = 60
ISSUE_MARKER = "<!-- dependency-report -->"
IDS_COMMENT = re.compile(r"<!-- findings: ([^>]*?) -->")
MAX_PAGES = 5
# The schedule is weekly, so an advisory older than a week was in an earlier report.
DEFAULT_WINDOW_DAYS = 7
# One failed read must become a row error and not stop the report.
FETCH_ERRORS = (OSError, http.client.HTTPException, KeyError, ValueError, TypeError)

Fetch = Callable[[str], object]


@dataclass
class Row:
    """The check of one component.

    Attributes:
        ident: The inventory id.
        pinned: The version that the inventory records.
        latest: The newest version on the tracked line, or None.
        update: True when ``latest`` is newer than ``pinned``.
        advisories: New advisories as ``(id, severity, title, url)``.
        error: The reason that a check failed, or None.
    """

    ident: str
    pinned: str
    latest: str | None = None
    update: bool = False
    advisories: list[tuple[str, str, str, str]] = field(default_factory=list)
    error: str | None = None


def make_fetch(token: str | None) -> Fetch:
    """Build a JSON fetcher.

    Args:
        token: A GitHub token, or None. It goes to ``api.github.com`` only.

    Returns:
        A function from URL to parsed JSON.
    """

    def fetch(url: str) -> object:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if token and urllib.parse.urlparse(url).hostname == "api.github.com":
            headers["Authorization"] = f"Bearer {token}"
            headers["Accept"] = "application/vnd.github+json"
        request = urllib.request.Request(url, headers=headers)  # noqa: S310 - fixed https hosts
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            return json.loads(response.read())

    return fetch


def _numbers(text: str) -> tuple[int, ...]:
    match = re.search(r"\d+(?:\.\d+)*", text)
    return tuple(int(p) for p in match.group(0).split(".")) if match else ()


def _is_prerelease(tag: str) -> bool:
    return bool(re.search(r"(?i)(alpha|beta|rc|dev|pre|preview|nightly)", tag))


def newest_tag(names: Sequence[str], track: str) -> str | None:
    """Pick the highest stable tag that starts with ``track``.

    Args:
        names: Tag names.
        track: The prefix of the tracked line. May be empty.

    Returns:
        The tag, or None when no tag fits.
    """
    candidates = [n for n in names if n.startswith(track) and _numbers(n) and not _is_prerelease(n)]
    return max(candidates, key=_numbers, default=None)


def _pages(fetch: Fetch, url: str, per_page: int = 100, max_pages: int = MAX_PAGES) -> list[object]:
    """Read the pages of a GitHub list until a short page (at most ``max_pages``)."""
    items: list[object] = []
    separator = "&" if "?" in url else "?"
    for page in range(1, max_pages + 1):
        data = fetch(f"{url}{separator}per_page={per_page}&page={page}")
        batch = data if isinstance(data, list) else []
        items.extend(batch)
        if len(batch) < per_page:
            break
    return items


def latest_from_github(fetch: Fetch, upstream: Mapping[str, str]) -> str | None:
    """Find the newest release or tag of a GitHub repository.

    With a ``track``, tags come from the matching-refs API (all tags that start with the track,
    paged). The plain tags API returns reverse lexical order, so 100 tags can cut a track off.

    Args:
        fetch: The JSON fetcher.
        upstream: The ``upstream`` map of an inventory entry.

    Returns:
        The tag name, or None.
    """
    repo = upstream["github"]
    track = upstream.get("track", "")
    if upstream.get("source", "releases") == "tags":
        if track:
            refs = _pages(fetch, f"{GITHUB_API}/repos/{repo}/git/matching-refs/tags/{track}")
            names = [
                str(r["ref"]).removeprefix("refs/tags/")
                for r in refs
                if isinstance(r, dict) and "ref" in r
            ]
        else:
            tags = _pages(fetch, f"{GITHUB_API}/repos/{repo}/tags")
            names = [str(t["name"]) for t in tags if isinstance(t, dict) and "name" in t]
    else:
        # Releases come newest first, so one page holds the newest stable release.
        releases = _pages(fetch, f"{GITHUB_API}/repos/{repo}/releases", per_page=50, max_pages=1)
        names = [
            str(r["tag_name"])
            for r in releases
            if isinstance(r, dict)
            and "tag_name" in r
            and not r.get("prerelease")
            and not r.get("draft")
        ]
    return newest_tag(names, track)


def recent_advisories(fetch: Fetch, repo: str, since: datetime) -> list[tuple[str, str, str, str]]:
    """List the advisories that a GitHub repository published since a date.

    Args:
        fetch: The JSON fetcher.
        repo: ``owner/name``.
        since: The start of the window.

    Returns:
        ``(id, severity, title, url)`` for each advisory.
    """
    data = fetch(f"{GITHUB_API}/repos/{repo}/security-advisories?per_page=20&state=published")
    found: list[tuple[str, str, str, str]] = []
    if not isinstance(data, list):
        return found
    for adv in data:
        if not isinstance(adv, dict):
            continue
        published = str(adv.get("published_at") or "")
        if not published:
            continue
        when = datetime.fromisoformat(published.replace("Z", "+00:00"))
        if when >= since:
            found.append(
                (
                    str(adv.get("ghsa_id", "")),
                    str(adv.get("severity", "")),
                    str(adv.get("summary", ""))[:100],
                    str(adv.get("html_url", "")),
                )
            )
    return found


def check_component(entry: Mapping[str, object], fetch: Fetch, since: datetime) -> Row:
    """Check one inventory entry against its upstream.

    Args:
        entry: The inventory entry.
        fetch: The JSON fetcher.
        since: The start of the advisory window.

    Returns:
        The row for the report.
    """
    upstream = entry.get("upstream")
    row = Row(ident=str(entry["id"]), pinned=str(entry.get("version", "")))
    if not isinstance(upstream, dict):
        return row
    errors: list[str] = []

    def fail(exc: Exception) -> None:
        errors.append(f"{type(exc).__name__}: {exc}"[:120])

    # Each upstream call has its own try, so that one failure keeps the other finding.
    if "github" in upstream:
        try:
            row.latest = latest_from_github(fetch, upstream)
            if row.latest is None:
                errors.append("no release on the track")
        except FETCH_ERRORS as exc:
            fail(exc)
        try:
            row.advisories = recent_advisories(fetch, str(upstream["github"]), since)
        except FETCH_ERRORS as exc:
            fail(exc)
    elif "npm" in upstream:
        try:
            package = urllib.parse.quote(str(upstream["npm"]), safe="@").replace("/", "%2F")
            data = fetch(f"{NPM_REGISTRY}/{package}/latest")
            row.latest = str(data["version"]) if isinstance(data, dict) else None
        except FETCH_ERRORS as exc:
            fail(exc)
    elif "pypi" in upstream:
        try:
            data = fetch(f"{PYPI}/{upstream['pypi']}/json")
            info = data.get("info") if isinstance(data, dict) else None
            row.latest = str(info["version"]) if isinstance(info, dict) else None
        except FETCH_ERRORS as exc:
            fail(exc)
    pinned = _numbers(row.pinned)
    latest = _numbers(row.latest or "")
    row.update = bool(pinned and latest and latest > pinned)
    row.error = "; ".join(errors)[:160] or None
    return row


def new_finding_ids(rows: Sequence[Row], previous: set[str]) -> list[str]:
    """List the findings of the rows that the last report did not list.

    A finding is a newer release (``update:<component>:<tag>``) or an upstream advisory
    (``advisory:<component>:<id>``). A component that stays behind keeps the same id.

    Args:
        rows: The checks.
        previous: The ids of the last report.

    Returns:
        The ids that are not in ``previous``, sorted.
    """
    return sorted(set(_finding_ids(rows)) - previous)


def _finding_ids(rows: Sequence[Row]) -> list[str]:
    ids = [f"update:{r.ident}:{r.latest}" for r in rows if r.update]
    ids += [f"advisory:{r.ident}:{a[0]}" for r in rows for a in r.advisories]
    return sorted(ids)


def parse_previous_ids(body: str) -> set[str]:
    """Read the finding ids that a report body stores in a hidden comment.

    Args:
        body: The text of the last report (the issue body). May be empty.

    Returns:
        The ids. Empty when the body has none.
    """
    match = IDS_COMMENT.search(body)
    return set(match.group(1).split()) if match else set()


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def load_ignore_entries(path: Path = IGNORE_PATH) -> list[dict[str, str]]:
    """Read the entries of the lock-audit ignore list.

    Args:
        path: The YAML file.

    Returns:
        The entries, or an empty list when the file is missing.
    """
    if not path.is_file():
        return []
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [{k: str(v) for k, v in e.items()} for e in doc.get("ignored", [])]


def render(
    components: Sequence[Mapping[str, object]],
    rows: Sequence[Row],
    ignore_entries: Sequence[Mapping[str, str]],
    now: datetime,
    window_days: int,
    previous_ids: set[str] | None = None,
) -> tuple[str, int]:
    """Write the report.

    Args:
        components: The inventory entries.
        rows: The checks.
        ignore_entries: The lock-audit ignore list.
        now: The time of the report.
        window_days: The advisory window.
        previous_ids: The finding ids of the last report, to count the new ones.

    Returns:
        The Markdown text and the number of findings (updates plus advisories). The text
        stores the finding ids in a hidden comment.
    """
    updates = [r for r in rows if r.update]
    advisories = [(r, a) for r in rows for a in r.advisories]
    errors = [r for r in rows if r.error]
    by_id = {str(c["id"]): c for c in components}
    findings = len(updates) + len(advisories)
    ids = _finding_ids(rows)
    new_ids = new_finding_ids(rows, previous_ids or set())

    lines = [
        ISSUE_MARKER,
        f"<!-- findings: {' '.join(ids)} -->",
        f"# Library watch, {now.date().isoformat()}",
        "",
        f"{len(components)} components in the inventory. {len(updates)} with a newer release on "
        f"the tracked line. {len(advisories)} new upstream advisories in the last {window_days} days. "
        f"{len(errors)} checks failed. {len(new_ids)} new since the last report.",
        "",
        "This report changes no file. To move a version, read the release notes between the old "
        "and the new version, and record breaking changes and security fixes on the ticket.",
        "",
    ]
    if new_ids:
        lines += ["New since the last report: " + ", ".join(new_ids), ""]
    if updates:
        lines += [
            "## Newer releases",
            "",
            "| Component | Pinned | Newest on the line | Pinned in |",
            "|---|---|---|---|",
        ]
        for r in updates:
            files = (
                ", ".join(str(f) for f in _as_list(by_id[r.ident].get("pinned_in")))
                or "not in the repo"
            )
            lines.append(f"| {r.ident} | {r.pinned} | {r.latest} | {files} |")
        lines.append("")
    if advisories:
        lines += [
            "## New upstream advisories",
            "",
            "Check each one against the pinned version.",
            "",
            "| Component | Pinned | Advisory | Severity | Title |",
            "|---|---|---|---|---|",
        ]
        for r, (ghsa, severity, title, url) in advisories:
            lines.append(f"| {r.ident} | {r.pinned} | [{ghsa}]({url}) | {severity} | {title} |")
        lines.append("")
    if errors:
        lines += ["## Checks that failed", ""]
        lines += [f"- {r.ident}: {r.error}" for r in errors]
        lines.append("")

    stale = [
        str(c["id"])
        for c in components
        if (
            datetime.fromisoformat(str(c["last_checked"])).replace(tzinfo=UTC)
            < now - timedelta(days=STALE_AFTER_DAYS)
        )
    ]
    unpinned = [str(c["id"]) for c in components if c.get("status") == "unpinned"]
    outside = [str(c["id"]) for c in components if c.get("status") == "not_in_repo"]
    lines += ["## Inventory health", ""]
    lines.append(
        f"- Not checked by a person for over {STALE_AFTER_DAYS} days: {', '.join(stale) or 'none'}"
    )
    lines.append(f"- Unpinned (float by design or by gap): {', '.join(unpinned) or 'none'}")
    lines.append(
        f"- Outside the repository (no automatic check of the running version): {', '.join(outside) or 'none'}"
    )
    lines.append("")
    lines += ["## Lock-file audit: ignored advisories", ""]
    if ignore_entries:
        for e in ignore_entries:
            lines.append(
                f"- {e['id']} ({e['package']}), added {e['added']}. Decision: {e['decision']}"
            )
    else:
        lines.append("None.")
    lines.append("")
    return "\n".join(lines), findings


def main(argv: Sequence[str] | None = None) -> int:
    """Build the report.

    Args:
        argv: Command line arguments.

    Returns:
        0. A failed check shows in the report and does not fail the run.
    """
    parser = argparse.ArgumentParser(description="Weekly report on the third-party inventory.")
    parser.add_argument("--inventory", type=Path, default=INVENTORY_PATH)
    parser.add_argument("--out", type=Path, help="write the report to this file")
    parser.add_argument("--findings-file", type=Path, help="write the number of NEW findings here")
    parser.add_argument(
        "--previous-body-file",
        type=Path,
        help="the last report (the issue body); only findings that it does not list are new",
    )
    parser.add_argument(
        "--token-env", default="GITHUB_TOKEN", help="name of the env var with a GitHub token"
    )
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    args = parser.parse_args(argv)

    components = load_inventory(args.inventory)
    token = os.environ.get(args.token_env) or None
    fetch = make_fetch(token)
    now = datetime.now(UTC)
    since = now - timedelta(days=args.window_days)
    rows = [check_component(c, fetch, since) for c in components]
    previous = set()
    if args.previous_body_file and args.previous_body_file.is_file():
        previous = parse_previous_ids(args.previous_body_file.read_text(encoding="utf-8"))
    report, _total = render(
        components, rows, load_ignore_entries(), now, args.window_days, previous
    )
    new_count = len(new_finding_ids(rows, previous))

    print(report)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
    if args.findings_file:
        args.findings_file.write_text(str(new_count), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
