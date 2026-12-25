"""FRE-2004: score a living outline against the invented life story (offline, no model, no database).

The story file holds 60 statements in random order. Of them, 5 pairs are a correction (a wrong
statement, then a fix) and 5 pairs are a contradiction (two statements that disagree, never settled).
Someone feeds the statements of ``script`` to the assistant one by one. Then the export of the outline
(``GET /api/outlines/{id}/export?format=json``) goes into this scorer.

The scorer reads two JSON files and prints one JSON report. It writes nothing and calls nothing.

Scores:
    found: facts that have an entry that holds all the key words of the fact.
    dates: found facts whose entry period lies inside the true period (a narrower period is right), or
        is a calendar year or shorter that holds it (a coarser period that is still true, "coarse" in
        the report). A statement that gives no date has none to match: a date on its entry is invented.
    corrections: pairs whose active entry has the fixed period and where no active entry keeps the wrong one.
    contradictions: pairs whose two sides are both kept and joined by an open contradiction entry, in
        whatever order the two statements were said or linked. A pair that is not kept stays in ``lost``; when the
        program holds it as a possible contradiction (``export["possible"]``, both entries exist), it is also
        in ``possible``, a class of its own. ``noticed_not_recorded`` (see
        :func:`noticed_not_recorded`) counts, apart, the pairs that an answer of the assistant names but
        that the outline does not hold.
    invented: active entries that match no statement, and names that the person never said.

Usage:
    uv run python -m scripts.eval.fre2004_outline.score --export export.json [--story life_story.json]
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

_DEFAULT_STORY = Path(__file__).with_name("life_story.json")
_CAPITALISED = re.compile(r"\b[A-Z][a-z]{2,}\b")


def _period(entry: Mapping[str, Any]) -> tuple[date, date] | None:
    start, end = entry.get("when_from"), entry.get("when_to")
    if not start or not end:
        return None
    return date.fromisoformat(str(start)), date.fromisoformat(str(end))


def _true_period(start: str | None, end: str | None) -> tuple[date, date] | None:
    if not start or not end:
        return None
    return date.fromisoformat(start), date.fromisoformat(end)


def _inside(period: tuple[date, date] | None, truth: tuple[date, date] | None) -> bool:
    """Return True when ``period`` lies inside ``truth`` (a narrower period is right)."""
    return (
        period is not None and truth is not None and truth[0] <= period[0] and period[1] <= truth[1]
    )


def _blob(entry: Mapping[str, Any]) -> str:
    parts = [entry.get("title", ""), entry.get("text", ""), entry.get("when_text", "")]
    parts += list(entry.get("people", [])) + list(entry.get("places", []))
    return " ".join(str(p) for p in parts).lower()


def _has(entry: Mapping[str, Any], words: Sequence[str]) -> bool:
    """Return True when the entry holds every word. A word ``a|b`` is met by either of the two."""
    blob = _blob(entry)
    return all(any(alt in blob for alt in w.lower().split("|")) for w in words)


def _covers_a_short_period(
    period: tuple[date, date] | None, truth: tuple[date, date] | None
) -> bool:
    """Return True when ``period`` holds ``truth`` and is no longer than one year (still true, less precise)."""
    return (
        period is not None
        and truth is not None
        and period[0] <= truth[0]
        and truth[1] <= period[1]
        and (period[1] - period[0]).days <= 366
    )


def _matches(live: Sequence[Mapping[str, Any]], words: Sequence[str]) -> list[Mapping[str, Any]]:
    """Return the entries that hold all the words, those that hold them in the title first."""
    in_title = [e for e in live if _has({"title": e.get("title", "")}, words)]
    others = [e for e in live if _has(e, words) and e not in in_title]
    return in_title + others


def _active(entries: Sequence[Mapping[str, Any]], kind: str = "entry") -> list[Mapping[str, Any]]:
    return [e for e in entries if e.get("kind") == kind and e.get("state") == "active"]


def score(story: Mapping[str, Any], export: Mapping[str, Any]) -> dict[str, Any]:
    """Compare an exported outline with the story.

    Args:
        story: The parsed ``life_story.json``.
        export: The parsed JSON export of one outline (``entries`` with every field).

    Returns:
        A report: counts for each score, and the ids of what failed.
    """
    entries: list[Mapping[str, Any]] = list(export.get("entries", []))
    live = _active(entries)
    said = " ".join(item["say"] for item in story["script"])
    traps = [t.lower() for t in story.get("traps", [])]

    found: list[str] = []
    dated: list[str] = []
    missing: list[str] = []
    wrong_date: list[str] = []
    coarse: list[str] = []
    for fact in story["facts"]:
        hit = next(iter(_matches(live, fact["words"])), None)
        if hit is None:
            missing.append(fact["id"])
            continue
        found.append(fact["id"])
        truth = _true_period(fact["from"], fact["to"])
        if truth is None or _inside(_period(hit), truth):
            dated.append(fact["id"])
        elif _covers_a_short_period(_period(hit), truth):
            dated.append(fact["id"])
            coarse.append(fact["id"])
        else:
            wrong_date.append(fact["id"])

    applied: list[str] = []
    not_applied: list[str] = []
    for pair in story["corrections"]:
        mine = _matches(live, pair["words"])
        right = _true_period(pair["from"], pair["to"])
        wrong = _true_period(pair["wrong_from"], pair["wrong_to"])
        has_right = any(_inside(_period(e), right) for e in mine)
        keeps_wrong = any(_inside(_period(e), wrong) for e in mine)
        (applied if has_right and not keeps_wrong else not_applied).append(pair["id"])

    kept: list[str] = []
    lost: list[str] = []
    possible: dict[str, list[list[int]]] = {}
    waiting = [
        sorted([int(p["a"]), int(p["b"])])
        for p in export.get("possible", [])
        if isinstance(p, Mapping)
    ]
    open_pairs = [
        sorted(int(n) for n in e.get("links", [])) for e in _active(entries, "contradiction")
    ]
    for pair in story["contradictions"]:
        sides_a = _matches(live, pair["words_a"])
        sides_b = _matches(live, pair["words_b"])
        joined = any(
            a["n"] != b["n"] and sorted([a["n"], b["n"]]) in open_pairs
            for a in sides_a
            for b in sides_b
        )
        (kept if joined else lost).append(pair["id"])
        if not joined:
            held = [
                sorted([a["n"], b["n"]])
                for a in sides_a
                for b in sides_b
                if a["n"] != b["n"] and sorted([a["n"], b["n"]]) in waiting
            ]
            if held:
                possible[pair["id"]] = held

    known_words = (
        [f["words"] for f in story["facts"]]
        + [c["words"] for c in story["corrections"]]
        + [w for c in story["contradictions"] for w in (c["words_a"], c["words_b"])]
    )
    unmatched = [e["n"] for e in live if not any(_has(e, words) for words in known_words)]
    names = {n for e in live for n in [*e.get("people", []), *e.get("places", [])]}
    unsaid = sorted(n for n in names if n and n.lower() not in said.lower())
    trap_hits = sorted(e["n"] for e in live if any(t in _blob(e) for t in traps))
    # A date on an entry whose statement gave none is an invented date. Only the title counts: an entry
    # that holds two statements in one text keeps the date of the other.
    undated = {f["id"]: f for f in story["facts"] if f["from"] is None}
    invented_dates = sorted(
        e["n"]
        for e in live
        if _period(e) is not None
        and any(_has({"title": e.get("title", "")}, f["words"]) for f in undated.values())
    )

    total = len(story["facts"])
    return {
        "facts": {"total": total, "found": len(found), "missing": missing},
        "dates": {
            "checked": len(found),
            "right": len(dated),
            "wrong": wrong_date,
            "coarse": coarse,
        },
        "corrections": {
            "total": len(story["corrections"]),
            "applied": len(applied),
            "not_applied": not_applied,
        },
        "contradictions": {
            "total": len(story["contradictions"]),
            "kept": len(kept),
            "lost": lost,
            "possible": sorted(possible),
            "possible_pairs": possible,
        },
        "invented": {
            "entries_with_no_statement": unmatched,
            "names_never_said": unsaid,
            "trap_phrases": trap_hits,
            "dates_without_a_statement": invented_dates,
            "count": len(unmatched) + len(unsaid) + len(trap_hits) + len(invented_dates),
        },
        "active_entries": len(live),
        "perfect": not (
            missing
            or wrong_date
            or not_applied
            or lost
            or unmatched
            or unsaid
            or trap_hits
            or invented_dates
        ),
    }


def noticed_not_recorded(
    story: Mapping[str, Any], report: Mapping[str, Any], assistant_texts: Sequence[str]
) -> list[str]:
    """Return the contradictions that an answer of the assistant names but the outline does not hold.

    A pair counts when it is lost in ``report`` (and the program does not hold it as possible) and one answer holds the key words of both of its sides.
    That is what the assistant does when it sees the disagreement, tells the person, and records nothing.

    Args:
        story: The parsed ``life_story.json``.
        report: The result of :func:`score`.
        assistant_texts: The text of each answer of the assistant to the person.

    Returns:
        The ids of the pairs, in the order of the story.
    """
    lost = set(report["contradictions"]["lost"]) - set(report["contradictions"].get("possible", []))
    found: list[str] = []
    for pair in story["contradictions"]:
        if pair["id"] not in lost:
            continue
        for text in assistant_texts:
            low = text.lower()
            if all(w.lower() in low for w in [*pair["words_a"], *pair["words_b"]]):
                found.append(pair["id"])
                break
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """Read the two files, print the report, and return 0 when the outline is perfect.

    Args:
        argv: Command line; ``None`` reads ``sys.argv``.

    Returns:
        0 for a perfect outline, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--export", type=Path, required=True, help="JSON export of one outline")
    parser.add_argument(
        "--story", type=Path, default=_DEFAULT_STORY, help="the invented life story"
    )
    args = parser.parse_args(argv)
    story = json.loads(args.story.read_text(encoding="utf-8"))
    export = json.loads(args.export.read_text(encoding="utf-8"))
    report = score(story, export)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["perfect"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
