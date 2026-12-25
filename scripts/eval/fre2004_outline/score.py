"""FRE-2004: score a living outline against the invented life story (offline, no model, no database).

The story file holds 60 statements in random order. Of them, 5 pairs are a correction (a wrong
statement, then a fix) and 5 pairs are a contradiction (two statements that disagree, never settled).
Someone feeds the statements of ``script`` to the assistant one by one. Then the export of the outline
(``GET /api/outlines/{id}/export?format=json``) goes into this scorer.

The scorer reads two JSON files and prints one JSON report. It writes nothing and calls nothing.

Scores:
    found: facts that have an entry that holds all the key words of the fact.
    dates: found facts whose entry period lies inside the true period (a narrower period is right).
    corrections: pairs whose active entry has the fixed period and where no active entry keeps the wrong one.
    contradictions: pairs whose two sides are both kept and joined by an open contradiction entry.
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
    blob = _blob(entry)
    return all(w.lower() in blob for w in words)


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
    for fact in story["facts"]:
        hit = next((e for e in live if _has(e, fact["words"])), None)
        if hit is None:
            missing.append(fact["id"])
            continue
        found.append(fact["id"])
        truth = _true_period(fact["from"], fact["to"])
        if truth is None or _inside(_period(hit), truth):
            dated.append(fact["id"])
        else:
            wrong_date.append(fact["id"])

    applied: list[str] = []
    not_applied: list[str] = []
    for pair in story["corrections"]:
        mine = [e for e in live if _has(e, pair["words"])]
        right = _true_period(pair["from"], pair["to"])
        wrong = _true_period(pair["wrong_from"], pair["wrong_to"])
        has_right = any(_inside(_period(e), right) for e in mine)
        keeps_wrong = any(_inside(_period(e), wrong) for e in mine)
        (applied if has_right and not keeps_wrong else not_applied).append(pair["id"])

    kept: list[str] = []
    lost: list[str] = []
    open_pairs = [
        sorted(int(n) for n in e.get("links", [])) for e in _active(entries, "contradiction")
    ]
    for pair in story["contradictions"]:
        side_a = next((e for e in live if _has(e, pair["words_a"])), None)
        side_b = next((e for e in live if _has(e, pair["words_b"])), None)
        both = side_a is not None and side_b is not None and side_a["n"] != side_b["n"]
        joined = both and sorted([side_a["n"], side_b["n"]]) in open_pairs  # type: ignore[index]
        (kept if joined else lost).append(pair["id"])

    known_words = (
        [f["words"] for f in story["facts"]]
        + [c["words"] for c in story["corrections"]]
        + [w for c in story["contradictions"] for w in (c["words_a"], c["words_b"])]
    )
    unmatched = [e["n"] for e in live if not any(_has(e, words) for words in known_words)]
    names = {n for e in live for n in [*e.get("people", []), *e.get("places", [])]}
    unsaid = sorted(n for n in names if n and n.lower() not in said.lower())
    trap_hits = sorted(e["n"] for e in live if any(t in _blob(e) for t in traps))
    # A date on an entry whose statement gave none is an invented date.
    undated = {f["id"]: f for f in story["facts"] if f["from"] is None}
    invented_dates = sorted(
        e["n"]
        for e in live
        if _period(e) is not None and any(_has(e, f["words"]) for f in undated.values())
    )

    total = len(story["facts"])
    return {
        "facts": {"total": total, "found": len(found), "missing": missing},
        "dates": {"checked": len(found), "right": len(dated), "wrong": wrong_date},
        "corrections": {
            "total": len(story["corrections"]),
            "applied": len(applied),
            "not_applied": not_applied,
        },
        "contradictions": {
            "total": len(story["contradictions"]),
            "kept": len(kept),
            "lost": lost,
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
