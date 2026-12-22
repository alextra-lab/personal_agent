"""Weekly report on the third-party components of the inventory (FRE-1809, Stage B).

The script reads ``config/third_party_inventory.yaml``. For each component with an ``upstream`` it
asks the upstream for the newest release (or, for a project without releases, the newest tag) on the
tracked line, and for the repository advisories whose version range covers the pinned version. It
does the same advisory check for the direct runtime dependencies of the gateway (``pyproject.toml``
and ``uv.lock``) and of the PWA (``seshat-pwa/package.json`` and its lock file). The audit databases
lag behind the repository advisories (FRE-1939), so the lock-file audit alone is not enough. It
writes one Markdown report. A read that failed shows in the report as "not read", and never as
"nothing found". It changes no file in the repository, and it needs no secret: with ``--token-env``
it reads a GitHub token only to raise the rate limit of the public GitHub API, and it sends that
token to ``api.github.com`` only.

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
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import yaml  # type: ignore[import-untyped]

from scripts.check_lock_advisories import IGNORE_PATH
from scripts.third_party_inventory import INVENTORY_PATH, REPO_ROOT, load_inventory

GITHUB_API = "https://api.github.com"
NPM_REGISTRY = "https://registry.npmjs.org"
PYPI = "https://pypi.org/pypi"
# A generic name: a request header carries no project data.
USER_AGENT = "dependency-report"
STALE_AFTER_DAYS = 60
ISSUE_MARKER = "<!-- dependency-report -->"
IDS_COMMENT = re.compile(r"<!-- findings: ([^>]*?) -->")
MAX_PAGES = 5
# The workflow cuts the issue body at 60000 bytes. The report keeps below this size.
MAX_REPORT_BYTES = 59000
MAX_HAND_BLOCK_OVERHEAD = 600
# The schedule is weekly, so an advisory older than a week was in an earlier report.
DEFAULT_WINDOW_DAYS = 7
# One failed read must become a row error and not stop the report.
FETCH_ERRORS = (OSError, http.client.HTTPException, KeyError, ValueError, TypeError)

# The direct runtime dependencies that the advisory check reads (FRE-1939).
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
UV_LOCK_PATH = REPO_ROOT / "uv.lock"
PWA_DIR = REPO_ROOT / "seshat-pwa"

Fetch = Callable[[str], object]


class Advisory(NamedTuple):
    """One advisory in the report.

    Attributes:
        ident: The advisory id (safe characters only).
        severity: ``high`` and so on.
        title: The shortened summary, as one inline code span (untrusted text).
        url: The advisory page on github.com, or an empty string.
        note: Why the advisory is in the report: it covers the pin, or a person must check it.
        kind: ``range`` (a range covers the pin: a row of the main table), ``hand`` (a person must
            read it: the range is not readable or looks wrong), or ``old`` (probably old: the report
            prints a count and not a row; ``note`` then holds the date of the pinned release).
    """

    ident: str
    severity: str
    title: str
    url: str
    note: str = ""
    kind: str = "range"


@dataclass
class Row:
    """The check of one component.

    Attributes:
        ident: The inventory id.
        pinned: The version that the inventory records.
        latest: The newest version on the tracked line, or None.
        update: True when ``latest`` is newer than ``pinned``.
        advisories: The advisories that cover the pin, or that a person must check.
        error: The reason that a check failed, or None.
    """

    ident: str
    pinned: str
    latest: str | None = None
    update: bool = False
    advisories: list[Advisory] = field(default_factory=list)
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


# Untrusted text (an advisory, a tag name, an error) goes into a GitHub issue. These helpers keep
# it from breaking the table, closing the hidden comment, opening a link or notifying a person.
_UNSAFE_TOKEN = re.compile(r"[^A-Za-z0-9._+-]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_SAFE_URL = re.compile(r"https://github\.com/[A-Za-z0-9._/-]+")


def _token(text: object, limit: int = 80) -> str:
    """Reduce a name from outside (a tag, an id) to safe characters."""
    return _UNSAFE_TOKEN.sub("_", str(text))[:limit]


def _text(text: object, limit: int = 100) -> str:
    """Put text from outside in one inline code span: one line, no pipe, no markup, no mention."""
    one_line = " ".join(_CONTROL.sub(" ", str(text)).split())[:limit]
    one_line = one_line.translate(str.maketrans({"`": "'", "|": "/"}))
    one_line = one_line.replace("<!--", "<!-").replace("-->", "->")  # no comment, no end of ours
    return f"`{one_line}`" if one_line else ""


# ── Version ranges ─────────────────────────────────────────────────────────────

_VERSION = re.compile(
    r"v?(\d+(?:\.\d+)*)(?:[-._]?(dev|alpha|a|beta|b|c|rc|pre|preview)[-._]?(\d+)?)?", re.IGNORECASE
)
_STAGE = {"dev": 0, "alpha": 1, "a": 1, "beta": 2, "b": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_STABLE = 4
_CONSTRAINT = re.compile(r"\s*(>=|<=|>|<|=)?\s*([^\s,<>=]+)\s*,?")
Version = tuple[tuple[int, ...], int, int]


def parse_version(text: str) -> Version | None:
    """Read a version as a sort key.

    It reads numbers with an optional pre-release (``1.2.3``, ``1.2.3-rc.1``, ``1.2.3rc1``). A pre-release
    sorts below its release. It reads nothing else (a build tag, a local part, a date with a hash).

    Args:
        text: The version text.

    Returns:
        A key that sorts like the version, or None when the text is not a version we can compare.
    """
    match = _VERSION.fullmatch(text.strip())
    if not match:
        return None
    numbers = [int(p) for p in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    stage = _STAGE[match.group(2).lower()] if match.group(2) else _STABLE
    return tuple(numbers), stage, int(match.group(3) or 0)


def _parse_range(spec: str) -> list[tuple[str, Version]] | None:
    """Read the parts of a range. An empty list means every version. None means unreadable."""
    text = spec.strip()
    for old, new in (("≤", "<="), ("≥", ">="), ("=<", "<="), ("=>", ">=")):
        text = text.replace(old, new)
    if not text:
        return None
    if re.fullmatch(r"(?i)all( versions)?|\*", text):
        return []
    newer = re.fullmatch(r"(?i)(\S+) (?:or|and) newer", text)  # "7.0 and newer"
    if newer:
        text = f">= {newer.group(1)}"
    span = re.fullmatch(r"(\S+) - (\S+)", text)  # "5.0.0 - 8.3.1", both ends included
    if span:
        text = f">= {span.group(1)}, <= {span.group(2)}"
    constraints: list[tuple[str, Version]] = []
    position = 0
    while position < len(text):
        match = _CONSTRAINT.match(text, position)
        bound = parse_version(match.group(2)) if match else None
        if match is None or bound is None:
            return None
        constraints.append((match.group(1) or "", bound))
        position = match.end()
    if any(not op for op, _ in constraints) and len(constraints) > 1:
        return None
    return constraints


def range_covers(spec: str, version: str) -> bool | None:
    """Tell whether a GitHub advisory range includes a version.

    A GitHub range is an AND of ``<``, ``<=``, ``>``, ``>=`` and ``=``. A comma usually separates
    the parts (``">= 1.0, < 1.2.3"``), but some advisories use a space (``">=13.0.0 <= 15.5.27"``).
    A bare version, alone, means equality. The advisory text lists one range for each affected
    line, and the caller combines them. It also reads ``all``, ``all versions``, ``A - B``,
    ``A or newer`` and the signs ``≤`` and ``=<``. Anything else (``<9.x``, ``7.0.0 < 7.24.0``, a
    sentence) is not readable.

    Args:
        spec: The range text.
        version: The pinned version.

    Returns:
        True when the range includes the version, False when it does not, and None when the range
        or the version is not readable. The caller must not drop a None.
    """
    pinned = parse_version(version)
    parts = _parse_range(spec)
    if pinned is None or parts is None:
        return None
    return all(
        {
            ">=": pinned >= bound,
            "<=": pinned <= bound,
            ">": pinned > bound,
            "<": pinned < bound,
            "": pinned == bound,
            "=": pinned == bound,
        }[op]
        for op, bound in parts
    )


def range_has_upper_bound(spec: str) -> bool:
    """Tell whether a range has a readable upper bound (``<``, ``<=`` or ``=``)."""
    parts = _parse_range(spec)
    return parts is not None and any(op in ("<", "<=", "=", "") for op, _ in parts)


def _cached(fetch: Fetch) -> Fetch:
    """Remember each answer, so that packages of one repository read its advisories once."""
    answers: dict[str, object] = {}

    def cached(url: str) -> object:
        if url not in answers:
            answers[url] = fetch(url)
        return answers[url]

    return cached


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


def _tag_names(fetch: Fetch, repo: str, track: str) -> list[str]:
    """List the tag names of a repository.

    With a ``track``, tags come from the matching-refs API (all tags that start with the track,
    paged). The plain tags API returns reverse lexical order, so 100 tags can cut a track off.
    """
    if track:
        refs = _pages(fetch, f"{GITHUB_API}/repos/{repo}/git/matching-refs/tags/{track}")
        return [
            str(r["ref"]).removeprefix("refs/tags/")
            for r in refs
            if isinstance(r, dict) and "ref" in r
        ]
    tags = _pages(fetch, f"{GITHUB_API}/repos/{repo}/tags")
    return [str(t["name"]) for t in tags if isinstance(t, dict) and "name" in t]


def latest_from_github(fetch: Fetch, upstream: Mapping[str, str]) -> str | None:
    """Find the newest release or tag of a GitHub repository.

    A project that publishes git tags and no GitHub releases has an empty release list. The read
    then falls back to the tags (FRE-1939, markdown-it), at the cost of one more call.

    Args:
        fetch: The JSON fetcher.
        upstream: The ``upstream`` map of an inventory entry.

    Returns:
        The tag name, or None.
    """
    repo = upstream["github"]
    track = upstream.get("track", "")
    if upstream.get("source", "releases") == "tags":
        return newest_tag(_tag_names(fetch, repo, track), track)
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
    found = newest_tag(names, track)
    return found if found is not None else newest_tag(_tag_names(fetch, repo, track), track)


def _same_package(left: object, right: str) -> bool:
    """Compare two package names the way PyPI does (case, ``-``, ``_`` and ``.`` are equal)."""
    return re.sub(r"[-_.]+", "-", str(left).lower()) == re.sub(r"[-_.]+", "-", right.lower())


def _above_fix(entries: Sequence[Mapping[str, object]], pinned: str) -> bool:
    """Tell whether the pin is above the lowest fix that the entries list: the range may be wrong.

    Some upstream ranges have no upper bound (``">= 44.0.0"`` with a fix in 50.0.0). The advisory
    stays in the report, in the list to check by hand. A fix text can be wrong too (an upstream
    typo), so this is a hint for the person who reads the row and never a reason to drop it.
    """
    fixes = [
        parse_version(part.strip().lstrip(">=").strip())
        for v in entries
        for part in str(v.get("patched_versions") or "").split(",")
        if part.strip()
    ]
    pin = parse_version(pinned)
    if pin is None or not fixes or None in fixes:
        return False
    return pin >= min(f for f in fixes if f is not None)


def _fix_parts(entry: Mapping[str, object]) -> list[str]:
    return [p.strip() for p in str(entry.get("patched_versions") or "").split(",") if p.strip()]


def _fix_versions(entry: Mapping[str, object]) -> list[Version]:
    keys = [parse_version(p.lstrip(">=").strip()) for p in _fix_parts(entry)]
    return [k for k in keys if k is not None]


def _line(key: Version) -> tuple[int, int]:
    """The release line of a version: its first two numbers (7.4.12 is on line 7.4)."""
    numbers = (*key[0], 0, 0)
    return numbers[0], numbers[1]


def _own_line_fixed(entry: Mapping[str, object], pin: Version) -> bool:
    """Tell whether a fix on the line of the pin is at or below the pin: the pin has the fix."""
    return any(_line(f) == _line(pin) and f <= pin for f in _fix_versions(entry))


def _exact_fixed(
    entry: Mapping[str, object], group: Sequence[Mapping[str, object]], pin: Version
) -> bool:
    """Tell whether the fixes of one package in one advisory show that the pin has the fix.

    ``group`` holds the entries of the same package in the advisory. When they list more than one
    fixed version in all (in one entry, or one in each entry), and one of them is on the line of the
    pin and at or below the pin, the pin has the fix. That is exact.
    """
    parts = sum(len(_fix_parts(e)) for e in group)
    return parts > 1 and any(_own_line_fixed(e, pin) for e in group)


def _entry_is_old(entry: Mapping[str, object], pin: Version) -> bool:
    """One of the three signs of a probably old advisory (the caller checks the dates)."""
    return (
        _own_line_fixed(entry, pin)
        or not range_has_upper_bound(str(entry.get("vulnerable_version_range") or ""))
        or not _fix_versions(entry)
    )


def _judge(
    adv: Mapping[str, object],
    pin: str,
    package: str | None,
    released: Callable[[], datetime | None],
) -> tuple[str, str]:
    """Compare the ranges of one advisory with the pinned version.

    The fixes of one package in one advisory, from all its entries, show that the pin has the fix
    when there is more than one and one of them is on the line of the pin and at or below it
    (``"6.2.20, 7.2.11, 7.4.6"`` and pin 7.4.12, or two entries with the fixes 15.5.24 and 16.3.3
    and pin 15.5.31). That is exact, so the entries count as excluded. An entry of another package
    does not count.

    Returns:
        ``(verdict, note)``. The verdict is ``covered`` (a range includes the pin), ``wide`` (a range
        includes the pin, but the pin is above the listed fix), ``unreadable`` (no
        range includes it, and a person must read at least one by hand), ``old`` (the advisory
        was published before the pinned release, and every entry that does not exclude the pin has
        no readable upper bound, no fix version, or a fix on the line of the pin at or below it;
        the note is the date of the release), ``unknown`` (the advisory or the pin gives nothing to
        compare), ``clear`` (every range excludes the pin) or ``other`` (the advisory is about
        another package of the repository).
    """
    entries = [v for v in _as_list(adv.get("vulnerabilities")) if isinstance(v, dict)]
    if package is not None:
        mine = [
            v for v in entries if _same_package(_as_dict(v.get("package")).get("name"), package)
        ]
        if entries and not mine:
            return "other", ""
        entries = mine
    if not entries:
        return "unknown", "check by hand: the advisory names no affected range"
    pinned = pin.split()[0] if pin.split() else ""
    pin_key = parse_version(pinned)
    if pin_key is None:
        return "unknown", "check by hand: the pinned version is not a version number"
    live = []
    for v in entries:
        covered = range_covers(str(v.get("vulnerable_version_range") or ""), pinned)
        name = str(_as_dict(v.get("package")).get("name") or "")
        group = [e for e in entries if _same_package(_as_dict(e.get("package")).get("name"), name)]
        if covered is not False and not _exact_fixed(v, group, pin_key):
            live.append((v, covered))
    if not live:
        return "clear", ""
    when = released()
    published = str(adv.get("published_at") or "")
    if (
        when is not None
        and published
        and datetime.fromisoformat(published.replace("Z", "+00:00")) < when
        and all(_entry_is_old(v, pin_key) for v, _ in live)
    ):
        return "old", when.date().isoformat()
    covering = [v for v, covered in live if covered]
    if covering:
        fixed = ", ".join(sorted({str(v.get("patched_versions") or "") for v in covering} - {""}))
        note = (
            f"covers the pin; fixed in {_text(fixed)}" if fixed else "covers the pin; no fix listed"
        )
        if _above_fix(covering, pinned):
            return (
                "wide",
                f"{note}; the pin is above the lowest listed fix, so the range may be too wide",
            )
        return "covered", note
    unreadable = [v for v, _ in live]
    ranges = ", ".join(str(v.get("vulnerable_version_range") or "none") for v in unreadable)
    note = f"check by hand: range not readable {_text(ranges, 60)}"
    if _above_fix(unreadable, pinned):
        note += "; the pin is above the lowest listed fix"
    return "unreadable", note


def _published_since(adv: Mapping[str, object], since: datetime) -> bool:
    published = str(adv.get("published_at") or "")
    return bool(published) and datetime.fromisoformat(published.replace("Z", "+00:00")) >= since


_PLATFORM = re.compile(r"(?i)\b(windows|macos)\b")
_PLATFORM_NAME = {"windows": "Windows", "macos": "macOS"}


def recent_advisories(
    fetch: Fetch,
    repo: str,
    since: datetime,
    pin: str = "",
    package: str | None = None,
    released: Callable[[], datetime | None] | None = None,
) -> list[Advisory]:
    """List the published advisories of a GitHub repository that matter for a pinned version.

    An advisory is listed when a range of it includes the pin, at any age: the flaw stays until
    the pin moves. An advisory whose ranges all exclude the pin is dropped. An advisory with a range
    that cannot be read is listed with the note "check by hand". An advisory that gives nothing
    to compare (no range, or a pin that is not a version number) is listed only when it was
    published since ``since``.

    An advisory that was published before the pinned release, and that no readable range or fix
    ties to the pin, comes back with the kind ``old``: the report prints one count for each
    component. An advisory that was published after the release is never old. A title that names
    Windows or macOS gets that word in the note.

    Args:
        fetch: The JSON fetcher.
        repo: ``owner/name``.
        since: The start of the window for the advisories that cannot be compared.
        pin: The pinned version. May be empty.
        package: The package name, when the repository holds several packages. None compares the
            ranges of every package in the advisory.
        released: Gives the date of the pinned release, or None when it is not known. The script
            calls it at most once, and only when an advisory needs the date.

    Returns:
        The advisories to report.

    Raises:
        ValueError: The answer is not a list. The caller shows the repository as not read.
    """
    data = fetch(
        f"{GITHUB_API}/repos/{repo}/security-advisories?per_page=100&state=published&sort=published"
    )
    if not isinstance(data, list):
        raise ValueError("the advisory list is not a list")
    date: list[datetime | None] = []

    def release_date() -> datetime | None:
        if not date:
            date.append(released() if released else None)
        return date[0]

    found: list[Advisory] = []
    for adv in data:
        if not isinstance(adv, dict) or adv.get("withdrawn_at"):
            continue
        verdict, note = _judge(adv, pin, package, release_date)
        if verdict in ("clear", "other") or (
            verdict == "unknown" and not _published_since(adv, since)
        ):
            continue
        summary = str(adv.get("summary", ""))
        platforms = sorted({_PLATFORM_NAME[m.lower()] for m in _PLATFORM.findall(summary)})
        if platforms and verdict != "old":
            note += f"; platform: {', '.join(platforms)}"
        url = str(adv.get("html_url", ""))
        found.append(
            Advisory(
                _token(adv.get("ghsa_id", "")),
                _token(adv.get("severity", "")),
                _text(summary),
                url if _SAFE_URL.fullmatch(url) else "",
                note,
                {"covered": "range", "old": "old"}.get(verdict, "hand"),
            )
        )
    return found


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _as_dict(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _parse_time(text: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def tag_date(fetch: Fetch, repo: str, names: Sequence[str]) -> datetime | None:
    """Read the commit date of the first tag that exists in a GitHub repository.

    The commits API takes a tag name, and it follows an annotated tag to its commit. The commit
    date is never later than the release date, so an advisory that is older than the commit is
    older than the release too.

    Args:
        fetch: The JSON fetcher.
        repo: ``owner/name``.
        names: The tag names to try, in order.

    Returns:
        The commit date, or None when no tag is found. A failed read is not an error here: the
        advisories then stay rows, and nothing is dropped.
    """
    for name in names:
        try:
            data = fetch(f"{GITHUB_API}/repos/{repo}/commits/{urllib.parse.quote(name, safe='@')}")
        except FETCH_ERRORS:
            continue
        commit = _as_dict(_as_dict(data).get("commit"))
        when = _parse_time(_as_dict(commit.get("committer")).get("date") or "")
        if when:
            return when
    return None


def _tag_names_of(name: str | None, version: str) -> list[str]:
    plain = version.removeprefix("v")
    return [f"v{plain}", plain, *([f"{name}@{plain}"] if name else [])]


def pypi_release_date(fetch: Fetch, name: str, version: str) -> datetime | None:
    """Read the upload date of a PyPI release (the earliest file). None when it is not known."""
    try:
        data = _as_dict(fetch(f"{PYPI}/{name}/{urllib.parse.quote(version)}/json"))
    except FETCH_ERRORS:
        return None
    times = [
        _parse_time(_as_dict(u).get("upload_time_iso_8601")) for u in _as_list(data.get("urls"))
    ]
    return min((t for t in times if t), default=None)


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

    def fail(exc: Exception, what: str) -> None:
        errors.append(f"{what}: {type(exc).__name__}: {exc}"[:120])

    # Each upstream call has its own try, so that one failure keeps the other finding.
    if "github" in upstream:
        try:
            row.latest = latest_from_github(fetch, upstream)
            if row.latest is None:
                errors.append("no release on the track")
        except FETCH_ERRORS as exc:
            fail(exc, "release")
        try:
            repo = str(upstream["github"])
            pin_token = row.pinned.split()[0] if row.pinned.split() else ""
            row.advisories = recent_advisories(
                fetch,
                repo,
                since,
                row.pinned,
                released=lambda: tag_date(fetch, repo, _tag_names_of(None, pin_token)),
            )
        except FETCH_ERRORS as exc:
            fail(exc, "advisories")
    elif "npm" in upstream:
        try:
            package = urllib.parse.quote(str(upstream["npm"]), safe="@").replace("/", "%2F")
            data = fetch(f"{NPM_REGISTRY}/{package}/latest")
            row.latest = str(data["version"]) if isinstance(data, dict) else None
        except FETCH_ERRORS as exc:
            fail(exc, "npm")
    elif "pypi" in upstream:
        try:
            data = fetch(f"{PYPI}/{upstream['pypi']}/json")
            info = data.get("info") if isinstance(data, dict) else None
            row.latest = str(info["version"]) if isinstance(info, dict) else None
        except FETCH_ERRORS as exc:
            fail(exc, "pypi")
    if row.latest is not None:
        row.latest = _token(row.latest)  # a tag name comes from outside
    pinned = _numbers(row.pinned)
    latest = _numbers(row.latest or "")
    row.update = bool(pinned and latest and latest > pinned)
    row.error = "; ".join(errors)[:160] or None
    return row


# ── Direct dependencies: the repository advisories (FRE-1939) ──────────────────

_GITHUB_REPO = re.compile(
    r"github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_][A-Za-z0-9_.-]*?)(?:\.git)?(?=[/#?]|$)"
)
_REPO_KEY = re.compile(r"(?i)source|repo|code|github")


def _github_repo(candidates: Sequence[object]) -> str | None:
    """Pick the first ``owner/name`` of a GitHub repository in a list of URLs."""
    for candidate in candidates:
        text = str(candidate or "")
        short = re.fullmatch(r"github:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", text)
        if short:
            return short.group(1)
        match = _GITHUB_REPO.search(text)
        if match and match.group(1) != "sponsors":
            return f"{match.group(1)}/{match.group(2)}"
    return None


def repository_of(fetch: Fetch, ecosystem: str, name: str, version: str) -> str | None:
    """Find the GitHub repository of a package from the registry data of its pinned version.

    The registry read goes to npm or PyPI and costs no GitHub quota.

    Args:
        fetch: The JSON fetcher.
        ecosystem: ``npm`` or ``pip``.
        name: The package name.
        version: The pinned version.

    Returns:
        ``owner/name``, or None when the registry names no GitHub repository.
    """
    if ecosystem == "npm":
        package = urllib.parse.quote(name, safe="@").replace("/", "%2F")
        data = _as_dict(fetch(f"{NPM_REGISTRY}/{package}/{urllib.parse.quote(version)}"))
        repository = data.get("repository")
        url = _as_dict(repository).get("url") if isinstance(repository, dict) else repository
        return _github_repo([url, data.get("homepage")])
    info = _as_dict(
        _as_dict(fetch(f"{PYPI}/{name}/{urllib.parse.quote(version)}/json")).get("info")
    )
    urls = _as_dict(info.get("project_urls"))
    likely = [u for k, u in urls.items() if _REPO_KEY.search(str(k))]
    return _github_repo([*likely, *urls.values(), info.get("home_page")])


def check_lock_package(
    ecosystem: str, name: str, version: str | None, fetch: Fetch, since: datetime
) -> Row:
    """Check the repository advisories of one direct dependency against its locked version.

    Args:
        ecosystem: ``npm`` or ``pip``.
        name: The package name.
        version: The version in the lock file, or None when the lock file does not hold it.
        fetch: The JSON fetcher.
        since: The start of the window for advisories that cannot be compared.

    Returns:
        A row. A read that failed sets ``error``, and the report shows the package as not read.
    """
    row = Row(ident=f"{ecosystem}:{_token(name)}", pinned=version or "")
    if not version:
        row.error = "the lock file has no version"
        return row
    try:
        repo = repository_of(fetch, ecosystem, name, version)
    except FETCH_ERRORS as exc:
        row.error = f"registry: {type(exc).__name__}: {exc}"[:120]
        return row
    if repo is None:
        row.error = "the registry names no GitHub repository"
        return row
    try:
        row.advisories = recent_advisories(
            fetch,
            repo,
            since,
            version,
            name,
            released=lambda: (
                pypi_release_date(fetch, name, version)
                if ecosystem == "pip"
                else tag_date(fetch, repo, _tag_names_of(name, version))
            ),
        )
    except FETCH_ERRORS as exc:
        row.error = f"advisories of {repo}: {type(exc).__name__}: {exc}"[:120]
    return row


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def python_pins(pyproject: Path, lock: Path) -> list[tuple[str, str | None]]:
    """List the direct runtime dependencies of the gateway with their locked versions.

    Args:
        pyproject: ``pyproject.toml``. Its ``[project] dependencies`` are the direct ones.
        lock: ``uv.lock``.

    Returns:
        ``(name, version)``. The version is None when the lock file lacks the package.
    """
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    names = [
        _normal(m.group(0)) for d in declared if (m := re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", d))
    ]
    locked = {
        _normal(str(p["name"])): str(p["version"])
        for p in tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
        if "version" in p
    }
    return [(n, locked.get(n)) for n in names]


def npm_pins(directory: Path) -> list[tuple[str, str | None]]:
    """List the direct runtime dependencies of an npm project with their locked versions.

    Args:
        directory: The folder with ``package.json`` and ``package-lock.json``.

    Returns:
        ``(name, version)``. The version is None when the lock file lacks the package.
    """
    declared = json.loads((directory / "package.json").read_text(encoding="utf-8"))["dependencies"]
    packages = json.loads((directory / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    return [(n, packages.get(f"node_modules/{n}", {}).get("version")) for n in declared]


def check_lock_files(fetch: Fetch, since: datetime) -> list[Row]:
    """Check the repository advisories of the direct dependencies of the gateway and the PWA.

    Args:
        fetch: The JSON fetcher.
        since: The start of the window for advisories that cannot be compared.

    Returns:
        One row for each package. A lock file that cannot be read gives one row with an error.
    """
    try:
        pins = [("pip", n, v) for n, v in python_pins(PYPROJECT_PATH, UV_LOCK_PATH)]
        pins += [("npm", n, v) for n, v in npm_pins(PWA_DIR)]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        return [Row("lock-files", "", error=f"{type(exc).__name__}: {exc}"[:120])]
    return [check_lock_package(e, n, v, fetch, since) for e, n, v in pins]


def new_finding_ids(rows: Sequence[Row], previous: set[str]) -> list[str]:
    """List the findings of the rows that the last report did not list.

    A finding is a newer release (``update:<component>:<tag>``) or an upstream advisory
    (``advisory:<component>:<id>``). A component that stays behind keeps the same id. A probably
    old advisory (``old:<component>:<id>``) is kept in the list so that nothing is lost, but it is
    never new: it notifies nobody.

    Args:
        rows: The checks.
        previous: The ids of the last report.

    Returns:
        The ids that are not in ``previous``, sorted.
    """
    return sorted(i for i in set(_finding_ids(rows)) - previous if not i.startswith("old:"))


def _finding_ids(rows: Sequence[Row]) -> list[str]:
    ids = [f"update:{r.ident}:{r.latest}" for r in rows if r.update]
    ids += [
        f"{'old' if a.kind == 'old' else 'advisory'}:{r.ident}:{a.ident}"
        for r in rows
        for a in r.advisories
    ]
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


MAX_NAMED = 10


def _new_line(rows: Sequence[Row], new_ids: set[str]) -> str:
    """Write the line that the job posts as a comment: a few names and then counts.

    It names at most ``MAX_NAMED`` new advisories of the main table with the severity high or
    critical. It counts everything else. The run after that lists only what the last report did
    not list, so a pin that stays behind adds nothing.
    """
    named = [
        (r, a)
        for r in rows
        for a in r.advisories
        if a.kind == "range"
        and f"advisory:{r.ident}:{a.ident}" in new_ids
        and a.severity in ("high", "critical")
    ]
    new_range = sum(
        a.kind == "range" and f"advisory:{r.ident}:{a.ident}" in new_ids
        for r in rows
        for a in r.advisories
    )
    new_hand = sum(
        a.kind == "hand" and f"advisory:{r.ident}:{a.ident}" in new_ids
        for r in rows
        for a in r.advisories
    )
    new_updates = sum(1 for r in rows if r.update and f"update:{r.ident}:{r.latest}" in new_ids)
    parts = [", ".join(f"{r.ident} {a.ident} ({a.severity})" for r, a in named[:MAX_NAMED])]
    if new_range > min(len(named), MAX_NAMED):
        parts.append(f"{new_range - min(len(named), MAX_NAMED)} more new advisories")
    if new_updates:
        parts.append(f"{new_updates} newer releases")
    if new_hand:
        parts.append(f"{new_hand} to check by hand")
    return "New since the last report: " + "; ".join(p for p in parts if p) + "."


def _link(adv: Advisory) -> str:
    return f"[{adv.ident}]({adv.url})" if adv.url else adv.ident


def render(
    components: Sequence[Mapping[str, object]],
    rows: Sequence[Row],
    ignore_entries: Sequence[Mapping[str, str]],
    now: datetime,
    window_days: int,
    previous_ids: set[str] | None = None,
    lock_packages: int = 0,
) -> tuple[str, int]:
    """Write the report.

    Args:
        components: The inventory entries.
        rows: The checks.
        ignore_entries: The lock-audit ignore list.
        now: The time of the report.
        window_days: The advisory window.
        previous_ids: The finding ids of the last report, to count the new ones.
        lock_packages: The number of direct dependencies from the lock files that ``rows`` holds.

    Returns:
        The Markdown text and the number of findings (updates plus advisories). The text
        stores the finding ids in a hidden comment.
    """
    updates = [r for r in rows if r.update]
    advisories = [(r, a) for r in rows for a in r.advisories]
    by_range = [(r, a) for r, a in advisories if a.kind == "range"]
    by_hand = [(r, a) for r, a in advisories if a.kind == "hand"]
    old: dict[str, list[Advisory]] = {}
    for r, a in advisories:
        if a.kind == "old":
            old.setdefault(r.ident, []).append(a)
    errors = [r for r in rows if r.error]
    by_id = {str(c["id"]): c for c in components}
    findings = len(updates) + len(by_range) + len(by_hand)
    ids = _finding_ids(rows)
    new_ids = new_finding_ids(rows, previous_ids or set())

    lines = [
        ISSUE_MARKER,
        f"<!-- findings: {' '.join(ids)} -->",
        f"# Library watch, {now.date().isoformat()}",
        "",
        f"{len(components)} components in the inventory and {lock_packages} direct dependencies "
        f"from the lock files. {len(updates)} with a newer release on the tracked line. "
        f"{len(by_range)} upstream advisories that cover a pinned version, and {len(by_hand)} to "
        f"check by hand. {sum(len(v) for v in old.values())} are probably old and only counted. "
        f"{len(errors)} checks not read. {len(new_ids)} new since the last report.",
        "",
        "This report changes no file. To move a version, read the release notes between the old "
        "and the new version, and record breaking changes and security fixes on the ticket.",
        "",
    ]
    if new_ids:
        lines += [_new_line(rows, set(new_ids)), ""]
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
    if by_range:
        lines += [
            "## Upstream advisories that cover the pinned version",
            "",
            "The repository of the project published each one, and a range of it includes the "
            "pinned version. The audit databases can lag behind. The title is text from outside, "
            "shown as code.",
            "",
            "| Component | Pinned | Advisory | Severity | Status | Title |",
            "|---|---|---|---|---|---|",
        ]
        for r, adv in by_range:
            lines.append(
                f"| {r.ident} | {r.pinned} | {_link(adv)} | {adv.severity} | {adv.note} | {adv.title} |"
            )
        lines.append("")
    if errors:
        lines += [
            "## Checks that failed",
            "",
            "These were not read. A component in this list is not clean: nothing was checked.",
            "",
        ]
        lines += [f"- {r.ident}: not read. {_text(r.error, 160)}" for r in errors]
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
    if old:
        lines += [
            "## Probably old advisories",
            "",
            "Each one was published before the pinned release, and no readable range or fix ties "
            "it to the pin: the range has no readable upper bound, the fix is missing or not a "
            "version, or the fix on the line of the pin is at or below the pin. A count for each "
            "component. The ids are in the hidden list at the top of the body.",
            "",
        ]
        for ident, items in old.items():
            pinned = next(r.pinned for r in rows if r.ident == ident)
            serious = sum(a.severity in ("high", "critical") for a in items)
            lines.append(
                f"- {ident} {pinned} (released {items[0].note}): {len(items)} advisories, "
                f"{serious} of them high or critical."
            )
        lines.append("")
    if by_hand:
        # This list comes last and has a size budget: the workflow cuts the body at 60000 bytes.
        # A row that does not fit is counted in the text, and its id stays in the hidden list.
        used = len("\n".join(lines).encode()) + MAX_HAND_BLOCK_OVERHEAD
        shown: list[str] = []
        for r, adv in by_hand:
            row = f"- {r.ident} {r.pinned}: {_link(adv)} {adv.severity}. {adv.note}"
            used += len(row.encode()) + 1
            if used > MAX_REPORT_BYTES:
                break
            shown.append(row)
        lines += [
            "## Advisories to check by hand",
            "",
            "A person must read each one: the range is not readable, the version of the pin is not "
            "a number, or the range covers a pin that is above the listed fix.",
            "",
            *shown,
        ]
        if len(shown) < len(by_hand):
            lines.append(
                f"- {len(by_hand) - len(shown)} more are not shown, because the issue body has a "
                "size limit. Their ids are in the hidden list at the top of the body."
            )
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
    fetch = _cached(make_fetch(token))
    now = datetime.now(UTC)
    since = now - timedelta(days=args.window_days)
    rows = [check_component(c, fetch, since) for c in components]
    lock_rows = check_lock_files(fetch, since)
    rows += lock_rows
    previous = set()
    if args.previous_body_file and args.previous_body_file.is_file():
        previous = parse_previous_ids(args.previous_body_file.read_text(encoding="utf-8"))
    report, _total = render(
        components, rows, load_ignore_entries(), now, args.window_days, previous, len(lock_rows)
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
