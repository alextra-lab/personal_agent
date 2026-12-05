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


def latest_from_github(fetch: Fetch, upstream: Mapping[str, str]) -> str | None:
    """Find the newest release or tag of a GitHub repository.

    Args:
        fetch: The JSON fetcher.
        upstream: The ``upstream`` map of an inventory entry.

    Returns:
        The tag name, or None.
    """
    repo = upstream["github"]
    track = upstream.get("track", "")
    if upstream.get("source", "releases") == "tags":
        data = fetch(f"{GITHUB_API}/repos/{repo}/tags?per_page=100")
        names = (
            [str(t["name"]) for t in data if isinstance(t, dict)] if isinstance(data, list) else []
        )
    else:
        data = fetch(f"{GITHUB_API}/repos/{repo}/releases?per_page=50")
        names = (
            [
                str(r["tag_name"])
                for r in data
                if isinstance(r, dict) and not r.get("prerelease") and not r.get("draft")
            ]
            if isinstance(data, list)
            else []
        )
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
    try:
        if "github" in upstream:
            row.latest = latest_from_github(fetch, upstream)
            row.advisories = recent_advisories(fetch, str(upstream["github"]), since)
        elif "npm" in upstream:
            package = urllib.parse.quote(str(upstream["npm"]), safe="@").replace("/", "%2F")
            data = fetch(f"{NPM_REGISTRY}/{package}/latest")
            row.latest = str(data["version"]) if isinstance(data, dict) else None
        elif "pypi" in upstream:
            data = fetch(f"{PYPI}/{upstream['pypi']}/json")
            info = data.get("info") if isinstance(data, dict) else None
            row.latest = str(info["version"]) if isinstance(info, dict) else None
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, TypeError) as exc:
        row.error = f"{type(exc).__name__}: {exc}"[:120]
        return row
    pinned = _numbers(row.pinned)
    latest = _numbers(row.latest or "")
    row.update = bool(pinned and latest and latest > pinned)
    return row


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
) -> tuple[str, int]:
    """Write the report.

    Args:
        components: The inventory entries.
        rows: The checks.
        ignore_entries: The lock-audit ignore list.
        now: The time of the report.
        window_days: The advisory window.

    Returns:
        The Markdown text and the number of findings (updates plus advisories).
    """
    updates = [r for r in rows if r.update]
    advisories = [(r, a) for r in rows for a in r.advisories]
    errors = [r for r in rows if r.error]
    by_id = {str(c["id"]): c for c in components}
    findings = len(updates) + len(advisories)

    lines = [
        ISSUE_MARKER,
        f"# Library watch, {now.date().isoformat()}",
        "",
        f"{len(components)} components in the inventory. {len(updates)} with a newer release on "
        f"the tracked line. {len(advisories)} new upstream advisories in the last {window_days} days. "
        f"{len(errors)} checks failed.",
        "",
        "This report changes no file. To move a version, read the release notes between the old "
        "and the new version, and record breaking changes and security fixes on the ticket.",
        "",
    ]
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
    parser.add_argument("--findings-file", type=Path, help="write the number of findings here")
    parser.add_argument(
        "--token-env", default="GITHUB_TOKEN", help="name of the env var with a GitHub token"
    )
    parser.add_argument("--window-days", type=int, default=14)
    args = parser.parse_args(argv)

    components = load_inventory(args.inventory)
    token = os.environ.get(args.token_env) or None
    fetch = make_fetch(token)
    now = datetime.now(UTC)
    since = now - timedelta(days=args.window_days)
    rows = [check_component(c, fetch, since) for c in components]
    report, findings = render(components, rows, load_ignore_entries(), now, args.window_days)

    print(report)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
    if args.findings_file:
        args.findings_file.write_text(str(findings), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
