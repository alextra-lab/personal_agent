"""Choose the passages that the judge reads (FRE-2011).

Ported from the study of FRE-2009 (``chain/passages.py`` and ``round2/sources.py``):

1. Pages of an archive host are removed, and so is every link that is not http or https.
2. Lone surrogates (half of a broken character) are replaced, in titles and text.
3. The best window of about 250 words of each result is chosen by the number of different words that it shares
   with the statement and the query.
4. The passages are ranked by that number, and one passage is taken for each site.
5. FRE-2011: among passages with the same number, a page with a date of the last year comes first, then a page
   without a date, then an old page. Nothing else changes the order. An old page can confirm an old value.

The text of a page is data. It goes into the ``passage`` field of the judge and nowhere else.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

#: The size of a window, in words.
WINDOW_WORDS = 250
#: The most characters of a title and of a link that are kept.
TITLE_CHARS = 200
URL_CHARS = 500
#: A page dated within this many days is "new".
RECENT_DAYS = 365

_STOP = frozenset(
    "the and was were for with that this from who what which when where how did does into only have has "
    "had his her its their than about les des une est dans pour par sur avec que qui aux son ses date "
    "number".split()
)
_ARCHIVE = re.compile(
    r"(^|\.)(archive\.(org|ph|today|is|li|vn|md|fo)|webcitation\.org|webcache\.googleusercontent\.com|"
    r"cachedview\.nl|arquivo\.pt|webarchive\.[\w.]+)$",
    re.IGNORECASE,
)
_LONE = re.compile("[\ud800-\udfff]")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SECOND_LEVEL = frozenset({"co", "com", "org", "gov", "ac"})


@dataclass(frozen=True)
class Passage:
    """One passage for the judge.

    Attributes:
        url: The page link (http or https).
        title: The page title, cleaned and cut.
        site: The site of the page (two labels, three for ``co.uk`` and the like).
        text: What the judge reads: the title, a line break and the window.
        rank: The place of the result in the search (0 is the first).
    """

    url: str
    title: str
    site: str
    text: str
    rank: int


def clean(text: str) -> str:
    """Replace lone surrogates, so that a passage is valid text for a JSON body."""
    return _LONE.sub("�", text.encode("utf-16", "surrogatepass").decode("utf-16", "replace"))


def _norm(text: str) -> str:
    spaced = re.sub(r"(?<=\d)[ ,  ](?=\d{3}\b)", "", text.lower())
    return "".join(c for c in unicodedata.normalize("NFD", spaced) if not unicodedata.combining(c))


def words(text: str) -> set[str]:
    """Return the different words of a text, without stop words and short words."""
    return {
        w for w in re.findall(r"\w+", _norm(text)) if (len(w) > 2 or w.isdigit()) and w not in _STOP
    }


def host(url: str) -> str:
    """Return the lower-case host name of a link, or an empty string."""
    return (urlsplit(url).hostname or "").lower()


def site(url: str) -> str:
    """Return the site of a link: the last two labels of the host, three for ``co.uk`` and the like."""
    labels = host(url).split(".")
    keep = labels[-3:] if len(labels) > 2 and labels[-2] in _SECOND_LEVEL else labels[-2:]
    return ".".join(keep)


def is_archive(url: str) -> bool:
    """Return whether a link points to an archive or cache host."""
    return bool(_ARCHIVE.search(host(url)))


def is_web_link(url: str) -> bool:
    """Return whether a link is http or https with a host (the only links that are stored or shown)."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and len(url) <= URL_CHARS


def _window(text: str, want: set[str]) -> tuple[int, str]:
    spans = [m.span() for m in re.finditer(r"\S+", text)]
    best: tuple[int, str] = (-1, "")
    for a in range(0, max(1, len(spans) - WINDOW_WORDS + 25), 25):
        part = spans[a : a + WINDOW_WORDS]
        if part:
            chunk = text[part[0][0] : part[-1][1]]
            score = len(want & words(chunk))
            if score > best[0]:
                best = (score, chunk)
    return best


def _published(value: str | None) -> date | None:
    match = _ISO_DATE.search(value or "")
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(0))
    except ValueError:
        return None


def _tier(published: date | None, today: date) -> int:
    """0 for a page of the last year, 1 for a page without a date, 2 for an old page."""
    if published is None:
        return 1
    return 0 if published >= today - timedelta(days=RECENT_DAYS) else 2


def pick(
    results: Sequence[Mapping[str, str | None]],
    statement: str,
    query: str,
    *,
    limit: int = 6,
    today: date | None = None,
) -> list[Passage]:
    """Choose up to ``limit`` passages from the results of one search.

    Args:
        results: The hits: ``title``, ``url``, ``content`` and optional ``published_date``.
        statement: The statement to check.
        query: The search query that found the hits.
        limit: The most passages (6: three for the judge, three for the safe loop).
        today: The date of today, for the date tier. Defaults to the UTC date.

    Returns:
        The passages, best first, one for each site.
    """
    now = today or datetime.now(UTC).date()
    want = words(f"{statement} {query}")
    scored: list[tuple[int, int, int, Passage]] = []
    for rank, hit in enumerate(results):
        url = str(hit.get("url") or "")
        content = clean(str(hit.get("content") or ""))
        if not is_web_link(url) or is_archive(url) or not content.strip():
            continue
        title = clean(str(hit.get("title") or ""))[:TITLE_CHARS]
        score, chunk = _window(content, want)
        passage = Passage(url, title, site(url), f"{title}\n{chunk}", rank)
        tier = _tier(_published(hit.get("published_date")), now)
        scored.append((score, tier, rank, passage))
    scored.sort(key=lambda row: (-row[0], row[1], row[2]))
    chosen: list[Passage] = []
    seen: set[str] = set()
    for _, _, _, passage in scored:
        if passage.site not in seen and len(chosen) < limit:
            seen.add(passage.site)
            chosen.append(passage)
    return chosen
