"""Pages of a read, and the exports of an outline (FRE-2004). No database.

A read never returns more than a page that fits the result limit of the tool, and it never cuts a page
silently: it says how many entries it did not show and which call shows the next page. The size
is counted in characters, with a safe ratio, because the exact token count of the local model is not
known here and the tokenizer of the repository downloads its table at first use.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from personal_agent.outline.model import Entry, short
from personal_agent.outline.near import period_label, possible_pairs

#: A safe estimate for English text in JSON: one token for each three characters or more.
CHARS_PER_TOKEN: Final = 3
#: The size of one page of entries in characters (about 6,000 tokens).
PAGE_BUDGET_CHARS: Final = 18_000
#: The most entries on one page of an overview.
OVERVIEW_MAX_ENTRIES: Final = 150
#: The most full entries on one page of a section, a list or a search.
LIST_MAX_ENTRIES: Final = 40
#: The most open questions and open contradictions that the overview names each.
OVERVIEW_OPEN_CAP: Final = 15
#: A part of the page budget that the overview keeps for the questions, the contradictions and the head.
_OVERVIEW_HEAD_CHARS: Final = 4_000


@dataclass(frozen=True)
class Page:
    """One page of a list.

    Attributes:
        items: The items on this page.
        page: This page, from 1.
        pages: The number of pages (at least 1).
        total: The number of items in all pages.
        start: The number of items on the pages before this one.
    """

    items: tuple[Any, ...]
    page: int
    pages: int
    total: int
    start: int = 0

    def info(self) -> dict[str, int]:
        """Return the page numbers for the result.

        Returns:
            ``page``, ``of``, ``shown`` and ``total``.
        """
        return {"page": self.page, "of": self.pages, "shown": len(self.items), "total": self.total}


def size_of(item: object) -> int:
    """Return the size of an item as JSON, in characters.

    Args:
        item: A JSON-ready value.

    Returns:
        The number of characters.
    """
    return len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))


def paginate(
    items: Sequence[Any], *, budget: int, max_items: int, page: int, overhead: int = 8
) -> Page:
    """Cut a list into pages that each fit a budget, and return one.

    A page is as full as the budget and ``max_items`` allow. An item larger than the budget has a page of its own.

    Args:
        items: JSON-ready items, in order.
        budget: The most characters on a page.
        max_items: The most items on a page.
        page: The page to return, from 1. A page after the last one is empty.
        overhead: Characters that each item costs besides its own JSON (separators and the like).

    Returns:
        The page.
    """
    pages: list[list[Any]] = [[]]
    used = 0
    for item in items:
        cost = size_of(item) + overhead
        current = pages[-1]
        if current and (used + cost > budget or len(current) >= max_items):
            pages.append([])
            used = 0
            current = pages[-1]
        current.append(item)
        used += cost
    wanted = max(page, 1)
    chosen = pages[wanted - 1] if wanted <= len(pages) else []
    start = sum(len(p) for p in pages[: wanted - 1])
    return Page(tuple(chosen), wanted, len(pages), len(items), start)


def next_call(args: str, page: int) -> str:
    """Name the call that reads another page.

    Args:
        args: The arguments of the call that made the list, for example ``section="Childhood"``.
        page: The page to read.

    Returns:
        The call as text, for example ``outline_read(section="Childhood", page=2)``.
    """
    return f"outline_read({args}, page={page})" if args else f"outline_read(page={page})"


def _says(entry: Entry) -> str:
    """The title of an entry with its time, in a few words, for a pair that may disagree."""
    when = entry.when_text or period_label(entry)
    return short(f"{entry.title} ({when})" if when else entry.title, 90)


def possible_export(entries: Sequence[Entry]) -> list[dict[str, int]]:
    """List the pairs that may disagree and that nobody answered, for the JSON export.

    Args:
        entries: Every entry of the outline.

    Returns:
        ``[{"a": n, "b": n}]``, in the order of the numbers.
    """
    return [{"a": a.n, "b": b.n} for a, b in possible_pairs(entries)]


def _ordered_sections(entries: Sequence[Entry]) -> list[str]:
    order: dict[str, int] = {}
    for entry in sorted(entries, key=lambda e: e.n):
        if entry.kind == "entry" and entry.section:
            order.setdefault(entry.section, entry.n)
    return sorted(order, key=lambda name: order[name])


def overview(title: str, entries: Sequence[Entry], page: int = 1) -> dict[str, Any]:
    """Build the overview of an outline: sections with entry titles and dates, open questions, open contradictions.

    Args:
        title: The title of the outline.
        entries: Every entry of the outline, in every state.
        page: The page of the section listing, from 1. The questions and contradictions are on every page.

    Returns:
        A JSON-ready dict that fits the result limit. It says what it did not show.
    """
    active = [e for e in entries if e.kind == "entry" and e.state == "active"]
    retired = sum(1 for e in entries if e.kind == "entry" and e.state == "retired")
    questions = sorted(
        (e for e in entries if e.kind == "question" and e.state == "active"), key=lambda e: e.n
    )
    contradictions = sorted(
        (e for e in entries if e.kind == "contradiction" and e.state == "active"), key=lambda e: e.n
    )
    possible = possible_pairs(entries)
    sections = _ordered_sections(entries)
    flat: list[tuple[str, dict[str, Any]]] = []
    for name in sections:
        members = sorted((e for e in active if e.section == name), key=lambda e: (e.position, e.n))
        flat.extend((name, e.line_view()) for e in members)
    chosen = paginate(
        [item for _, item in flat],
        budget=PAGE_BUDGET_CHARS - _OVERVIEW_HEAD_CHARS,
        max_items=OVERVIEW_MAX_ENTRIES,
        page=page,
    )
    start = chosen.start
    shown = flat[start : start + len(chosen.items)]
    grouped: list[dict[str, Any]] = []
    for name, item in shown:
        if not grouped or grouped[-1]["section"] != name:
            grouped.append({"section": name, "entries": []})
        grouped[-1]["entries"].append(item)
    for group in grouped:
        group["in_section"] = sum(1 for e in active if e.section == group["section"])
    result: dict[str, Any] = {
        "outline": title,
        "counts": {
            "entries": len(active),
            "retired": retired,
            "open_questions": len(questions),
            "open_contradictions": len(contradictions),
            "possible_contradictions": len(possible),
        },
        "open_questions": [_open_item(e) for e in questions[:OVERVIEW_OPEN_CAP]],
        "open_contradictions": [_open_item(e) for e in contradictions[:OVERVIEW_OPEN_CAP]],
        "possible_contradictions": [
            {"a": a.n, "b": b.n, "a_says": _says(a), "b_says": _says(b)}
            for a, b in possible[:OVERVIEW_OPEN_CAP]
        ],
        "sections": grouped,
        "page": chosen.info(),
    }
    hidden = (len(questions) - OVERVIEW_OPEN_CAP, len(contradictions) - OVERVIEW_OPEN_CAP)
    notes: list[str] = []
    if hidden[0] > 0:
        notes.append(
            f'{hidden[0]} more open questions are not shown: outline_read(kind="question").'
        )
    if hidden[1] > 0:
        notes.append(
            f"{hidden[1]} more open contradictions are not shown: "
            'outline_read(kind="contradiction").'
        )
    if possible:
        notes.append(
            "possible_contradictions are pairs that look as if they cannot both be true. Nobody has "
            "answered them, and the person has not been asked: ask about the first one in this "
            "conversation (a_says, b_says). If they disagree: contradict with a and b and text. If "
            "both can be true: contradict with a, b, text and note, basis said."
        )
    if chosen.page < chosen.pages:
        left = chosen.total - start - len(chosen.items)
        notes.append(
            f"{left} entries are not shown on this page. Next: {next_call('', chosen.page + 1)}."
        )
    if chosen.page > chosen.pages:
        notes.append(f"There are only {chosen.pages} pages.")
    notes.append(
        "Titles that end with … are cut. outline_read(ids=[n]) gives the whole entry. "
        "Retired entries are not listed: outline_read(retired=true, section=...) shows them."
    )
    result["notes"] = notes
    return result


def _open_item(entry: Entry) -> dict[str, Any]:
    item: dict[str, Any] = {"n": entry.n, "v": entry.version, "text": entry.title}
    if entry.links:
        item["links"] = list(entry.links)
    return item


def listing(
    entries: Sequence[Entry], *, page: int, args: str, empty: str = "Nothing matches."
) -> dict[str, Any]:
    """Build a page of full entries, for a section, a kind, some ids or a search.

    Args:
        entries: The entries, in the order to show them.
        page: The page, from 1.
        args: The arguments of the call that made this list (for example ``section="Childhood"``),
            for the hint to the next page.
        empty: The note when the list is empty.

    Returns:
        A JSON-ready dict with the full entries, the page numbers and a hint for the next page.
    """
    chosen = paginate(
        [e.full_view() for e in entries],
        budget=PAGE_BUDGET_CHARS,
        max_items=LIST_MAX_ENTRIES,
        page=page,
    )
    result: dict[str, Any] = {"entries": list(chosen.items), "page": chosen.info()}
    if chosen.page < chosen.pages:
        left = chosen.total - chosen.start - len(chosen.items)
        result["next"] = (
            f"{left} entries are not shown on this page. "
            f"Next page: {next_call(args, chosen.page + 1)}"
        )
    if not entries:
        result["notes"] = [empty]
    elif chosen.page > chosen.pages:
        result["notes"] = [f"There are only {chosen.pages} pages."]
    return result


def _when(entry: Entry) -> str:
    parts: list[str] = []
    if entry.when_text:
        parts.append(entry.when_text)
    if entry.when_from or entry.when_to:
        start = entry.when_from.isoformat() if entry.when_from else "?"
        end = entry.when_to.isoformat() if entry.when_to else "?"
        parts.append(f"{start} to {end}")
    return "; ".join(parts)


_MD_SPECIAL = re.compile(r"([\\`*_\[\]~|])")


def md(value: str) -> str:
    """Return a text that a Markdown reader shows as text and never as structure (FRE-2004).

    A title or a text is the words of a person or of the assistant. A line break, a ``#``, a
    ``<img onerror=...>`` or a ``[x](javascript:...)`` in it must not make a heading, a list, an
    element or a link in the file. Each run of white space (a line break too) becomes one space, the
    HTML characters become entities, and the Markdown characters get a backslash.

    Args:
        value: One stored text.

    Returns:
        The text for one line of the Markdown export.
    """
    flat = " ".join(value.split())
    flat = flat.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL.sub(r"\\\1", flat)


def _md_line(entry: Entry) -> str:
    bits = [f"**{md(entry.title) or '(no title)'}**"]
    when = _when(entry)
    if when:
        bits.append(f"({md(when)})")
    line = " ".join(bits)
    if entry.text:
        line += f" - {md(entry.text)}"
    extra: list[str] = []
    if entry.people:
        extra.append("People: " + ", ".join(md(n) for n in entry.people))
    if entry.places:
        extra.append("Places: " + ", ".join(md(n) for n in entry.places))
    if entry.certainty == "to_check":
        extra.append("to check")
    if extra:
        line += " [" + "; ".join(extra) + "]"
    return f"- #{entry.n} {line}"


def to_markdown(title: str, entries: Sequence[Entry]) -> str:
    """Render the outline as one Markdown document: sections, open questions, contradictions, retired.

    Args:
        title: The title of the outline.
        entries: Every entry of the outline, in every state.

    Returns:
        The Markdown text. Every entry is in it once.
    """
    out = [f"# {md(title)}", ""]
    active = [e for e in entries if e.kind == "entry" and e.state == "active"]
    for name in _ordered_sections(entries):
        members = sorted((e for e in active if e.section == name), key=lambda e: (e.position, e.n))
        if members:
            out += [f"## {md(name)}", ""] + [_md_line(e) for e in members] + [""]
    questions = [e for e in entries if e.kind == "question"]
    if questions:
        out += ["## Open questions", ""]
        for e in sorted(questions, key=lambda e: e.n):
            mark = "" if e.state == "active" else f" ({e.state})"
            about = f" (about #{e.links[0]})" if e.links else ""
            out.append(f"- #{e.n} {md(e.text)}{about}{mark}")
        out.append("")
    contradictions = [e for e in entries if e.kind == "contradiction"]
    if contradictions:
        out += ["## Contradictions", ""]
        for e in sorted(contradictions, key=lambda e: e.n):
            mark = "" if e.state == "active" else f" ({e.state})"
            pair = " vs ".join(f"#{n}" for n in e.links)
            out.append(f"- #{e.n} ({pair}) {md(e.text)}{mark}")
        out.append("")
    retired = [e for e in entries if e.kind == "entry" and e.state == "retired"]
    if retired:
        out += ["## Retired", ""]
        out += [
            _md_line(e) + f" (was in '{md(e.section)}')" for e in sorted(retired, key=lambda e: e.n)
        ]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def entry_export(entry: Entry) -> Mapping[str, Any]:
    """Return one entry for the JSON export: every field, with its id.

    Args:
        entry: The entry.

    Returns:
        A JSON-ready dict.
    """
    return {
        "id": str(entry.id),
        **entry.value(),
        "created_at": entry.created_at.isoformat(),
        "updated_at": entry.updated_at.isoformat(),
    }
