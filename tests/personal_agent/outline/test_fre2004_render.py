"""FRE-2004: the pages of a read and the exports, with no database. Invented data only.

A read stays under the tool result limit with 500 entries, in pages, and never cuts silently: it says
how many entries it did not show and which call shows the next page.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from uuid import uuid4

from personal_agent.outline import render
from personal_agent.outline.model import Entry
from personal_agent.tools.types import RESULT_TOKEN_CEILING

_OUTLINE = uuid4()
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _entry(
    n: int,
    *,
    kind: str = "entry",
    section: str = "S",
    state: str = "active",
    title: str | None = None,
    text: str = "",
    links: tuple[int, ...] = (),
) -> Entry:
    return Entry(
        id=uuid4(),
        outline_id=_OUTLINE,
        n=n,
        kind=kind,  # type: ignore[arg-type]
        section=section,
        position=float(n),
        title=title or f"Entry number {n} with a title of ordinary length",
        text=text,
        when_text="about 1987" if kind == "entry" else "",
        when_from=date(1987, 1, 1) if kind == "entry" else None,
        when_to=date(1987, 12, 31) if kind == "entry" else None,
        people=("Aunt Ada",) if n % 7 == 0 else (),
        places=("Exampleton",) if n % 5 == 0 else (),
        certainty="to_check" if n % 11 == 0 else "sure",  # type: ignore[arg-type]
        state=state,  # type: ignore[arg-type]
        links=links,
        version=1,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _big(count: int = 500) -> list[Entry]:
    return [
        _entry(n, section=f"Section {n % 9}", text="A sentence. " * 30) for n in range(1, count + 1)
    ]


def _tokens(result: object) -> int:
    return len(json.dumps(result, ensure_ascii=False)) // render.CHARS_PER_TOKEN


def test_the_overview_of_500_entries_is_in_pages_and_each_page_fits_the_tool_limit() -> None:
    entries = _big()
    first = render.overview("A life", entries, 1)
    pages = first["page"]["of"]
    assert pages > 1
    seen: list[int] = []
    for number in range(1, pages + 1):
        page = render.overview("A life", entries, number)
        assert _tokens(page) < RESULT_TOKEN_CEILING // 2
        seen += [e["n"] for s in page["sections"] for e in s["entries"]]
    assert sorted(seen) == list(range(1, 501)), "every entry is on exactly one page"


def test_the_overview_says_what_it_did_not_show_and_how_to_get_it() -> None:
    first = render.overview("A life", _big(), 1)
    assert first["page"]["shown"] < first["page"]["total"] == 500
    joined = " ".join(first["notes"])
    assert "not shown" in joined and "outline_read(page=2)" in joined
    last = render.overview("A life", _big(), first["page"]["of"])
    assert "page=" not in " ".join(n for n in last["notes"] if "not shown" in n)


def test_a_page_after_the_last_says_so() -> None:
    result = render.overview("A life", _big(30), 9)
    assert result["sections"] == []
    assert any("only" in note for note in result["notes"])


def test_the_overview_lists_titles_and_dates_but_no_text() -> None:
    page = render.overview("A life", _big(20), 1)
    line = page["sections"][0]["entries"][0]
    assert set(line) <= {"n", "v", "title", "when", "certainty", "state"}
    assert "text" not in json.dumps(page["sections"])


def test_open_questions_and_contradictions_are_in_the_overview_and_a_long_list_says_so() -> None:
    entries = [_entry(n) for n in range(1, 4)]
    entries += [
        _entry(10 + n, kind="question", section="", text=f"Question {n}?") for n in range(20)
    ]
    entries += [_entry(50, kind="contradiction", section="", title="They differ.", links=(1, 2))]
    entries += [_entry(60, kind="question", section="", state="resolved", text="Done?")]
    page = render.overview("A life", entries, 1)
    assert page["counts"]["open_questions"] == 20
    assert len(page["open_questions"]) == render.OVERVIEW_OPEN_CAP
    assert any('kind="question"' in n for n in page["notes"])
    assert page["open_contradictions"] == [
        {"n": 50, "v": 1, "text": "They differ.", "links": [1, 2]}
    ]
    assert all(q["n"] != 60 for q in page["open_questions"])


def test_retired_entries_leave_the_overview_but_stay_in_the_count_and_in_a_listing() -> None:
    entries = [_entry(1), _entry(2, state="retired")]
    page = render.overview("A life", entries, 1)
    assert [e["n"] for s in page["sections"] for e in s["entries"]] == [1]
    assert page["counts"]["retired"] == 1
    listing = render.listing(entries, page=1, args='section="S"')
    assert {e["n"] for e in listing["entries"]} == {1, 2}


def test_a_listing_of_full_entries_is_paged_by_size_and_never_cut() -> None:
    entries = [_entry(n, text="Long text. " * 150) for n in range(1, 61)]
    page_one = render.listing(entries, page=1, args='section="S"')
    assert page_one["page"]["of"] > 1
    assert _tokens(page_one) < RESULT_TOKEN_CEILING // 2
    assert "not shown" in page_one["next"] and 'section="S", page=2' in page_one["next"]
    collected: list[int] = []
    for number in range(1, page_one["page"]["of"] + 1):
        collected += [e["n"] for e in render.listing(entries, page=number, args="")["entries"]]
    assert collected == list(range(1, 61))
    assert all(e["text"] == "Long text. " * 150 for e in page_one["entries"])


def test_an_empty_listing_says_so() -> None:
    assert render.listing([], page=1, args="", empty="Nothing here.")["notes"] == ["Nothing here."]


def test_500_entries_render_fast() -> None:
    entries = _big()
    started = time.perf_counter()
    render.overview("A life", entries, 1)
    render.to_markdown("A life", entries)
    assert time.perf_counter() - started < 1.0


def test_the_markdown_export_holds_every_entry_once() -> None:
    entries = [
        _entry(1, section="Childhood", text="Moved house."),
        _entry(2, section="Childhood", state="retired"),
        _entry(3, kind="question", section="", text="Which year?", links=(1,)),
        _entry(4, kind="contradiction", section="", text="Years differ.", links=(1, 2)),
        _entry(5, section="School", title="Left school"),
    ]
    markdown = render.to_markdown("My life", entries)
    assert markdown.startswith("# My life")
    for entry in entries:
        assert markdown.count(f"- #{entry.n} ") == 1, entry.n
    assert "## Childhood" in markdown and "## School" in markdown
    assert "## Open questions" in markdown and "## Contradictions" in markdown
    assert "## Retired" in markdown
    assert "1987-01-01 to 1987-12-31" in markdown
    assert "(#1 vs #2)" in markdown


def test_the_json_export_of_an_entry_has_every_field() -> None:
    exported = render.entry_export(_entry(7, text="Words."))
    assert {
        "id",
        "n",
        "kind",
        "section",
        "position",
        "title",
        "text",
        "when_text",
        "when_from",
        "when_to",
        "people",
        "places",
        "certainty",
        "state",
        "links",
        "version",
        "created_at",
        "updated_at",
    } <= set(exported)
    json.dumps(exported)
