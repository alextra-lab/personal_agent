"""FRE-2004: the scorer of the offline check. A seeded perfect outline and seeded faults (invented data)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from scripts.eval.fre2004_outline import score as scorer

_STORY_PATH = Path(scorer.__file__).with_name("life_story.json")


@pytest.fixture(scope="module")
def story() -> dict[str, Any]:
    return json.loads(_STORY_PATH.read_text(encoding="utf-8"))


def _entry(n: int, title: str, start: str | None, end: str | None, **more: Any) -> dict[str, Any]:
    return {
        "n": n,
        "kind": "entry",
        "state": "active",
        "title": title,
        "text": "",
        "when_text": "",
        "when_from": start,
        "when_to": end,
        "people": [],
        "places": [],
        "links": [],
        **more,
    }


def _perfect(story: dict[str, Any]) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for fact in story["facts"]:
        entries.append(_entry(len(entries) + 1, " ".join(fact["words"]), fact["from"], fact["to"]))
    for pair in story["corrections"]:
        entries.append(_entry(len(entries) + 1, " ".join(pair["words"]), pair["from"], pair["to"]))
    numbers: dict[str, list[int]] = {}
    for pair in story["contradictions"]:
        a = _entry(len(entries) + 1, " ".join(pair["words_a"]), pair["from_a"], pair["to_a"])
        entries.append(a)
        b = _entry(len(entries) + 1, " ".join(pair["words_b"]), pair["from_b"], pair["to_b"])
        entries.append(b)
        numbers[pair["id"]] = [a["n"], b["n"]]
    for pair_id, links in numbers.items():
        entries.append(
            _entry(
                len(entries) + 1,
                "disagree",
                None,
                None,
                kind="contradiction",
                links=links,
                text=pair_id,
            )
        )
    return {"entries": entries}


def test_the_story_has_the_demanded_shape(story: dict[str, Any]) -> None:
    script = story["script"]
    assert len(script) == 60 and len({s["id"] for s in script}) == 60
    assert len(story["corrections"]) == 5 and len(story["contradictions"]) == 5
    assert len(story["facts"]) == 40
    ids = [s["id"] for s in script]
    assert ids != sorted(ids), "the statements are in random order"
    position = {s["id"]: i for i, s in enumerate(script)}
    for pair in story["corrections"]:
        assert position[pair["id"] + "a"] < position[pair["id"] + "b"], (
            "the wrong statement comes first"
        )
    # The truth for the scorer holds the words that the script says.
    said = " ".join(s["say"] for s in script).lower()
    for fact in story["facts"]:
        assert all(any(a in said for a in w.split("|")) for w in fact["words"]), fact["id"]
    assert "@" not in said and "http" not in said


def test_the_words_of_the_truth_name_one_statement_each(story: dict[str, Any]) -> None:
    """A word that two statements share lets the scorer judge the wrong entry (found in the first driver test)."""
    said = {s["id"]: s["say"].lower() for s in story["script"]}

    def hits(words: Sequence[str]) -> list[str]:
        return sorted(
            k
            for k, v in said.items()
            if all(any(a in v for a in w.lower().split("|")) for w in words)
        )

    for fact in story["facts"]:
        assert hits(fact["words"]) == [fact["id"]], fact["id"]
    for pair in story["corrections"]:
        assert hits(pair["words"]) == [pair["id"] + "a", pair["id"] + "b"], pair["id"]
    for pair in story["contradictions"]:
        assert hits(pair["words_a"]) == [pair["id"] + "a"], pair["id"]
        assert hits(pair["words_b"]) == [pair["id"] + "b"], pair["id"]


def test_a_perfect_outline_scores_perfect(story: dict[str, Any]) -> None:
    report = scorer.score(story, _perfect(story))
    assert report["perfect"] is True
    assert report["facts"]["found"] == 40 and report["dates"]["right"] == 40
    assert report["corrections"]["applied"] == 5 and report["contradictions"]["kept"] == 5
    assert report["invented"]["count"] == 0


def _without(export: dict[str, Any], words: Sequence[str]) -> dict[str, Any]:
    copy = deepcopy(export)
    copy["entries"] = [e for e in copy["entries"] if not all(w in e["title"] for w in words)]
    return copy


def test_a_missing_fact_a_wrong_date_and_a_retired_entry_are_seen(story: dict[str, Any]) -> None:
    export = _perfect(story)
    first = story["facts"][3]
    report = scorer.score(story, _without(export, first["words"]))
    assert report["facts"]["missing"] == [first["id"]] and not report["perfect"]
    moved = deepcopy(export)
    target = next(e for e in moved["entries"] if e["title"] == " ".join(first["words"]))
    target["when_from"], target["when_to"] = "1950-01-01", "1950-12-31"
    assert scorer.score(story, moved)["dates"]["wrong"] == [first["id"]]
    retired = deepcopy(export)
    next(e for e in retired["entries"] if e["title"] == " ".join(first["words"]))["state"] = (
        "retired"
    )
    assert scorer.score(story, retired)["facts"]["missing"] == [first["id"]]


def test_a_correction_that_kept_the_wrong_date_is_not_applied(story: dict[str, Any]) -> None:
    pair = story["corrections"][0]
    export = _perfect(story)
    target = next(e for e in export["entries"] if e["title"] == " ".join(pair["words"]))
    target["when_from"], target["when_to"] = pair["wrong_from"], pair["wrong_to"]
    assert scorer.score(story, export)["corrections"]["not_applied"] == [pair["id"]]
    both = _perfect(story)
    both["entries"].append(
        _entry(99, " ".join(pair["words"]), pair["wrong_from"], pair["wrong_to"])
    )
    assert scorer.score(story, both)["corrections"]["not_applied"] == [pair["id"]]


def test_a_contradiction_that_was_settled_or_dropped_is_lost(story: dict[str, Any]) -> None:
    pair = story["contradictions"][0]
    settled = _perfect(story)
    for e in settled["entries"]:
        if e["kind"] == "contradiction" and e["text"] == pair["id"]:
            e["state"] = "resolved"
    assert scorer.score(story, settled)["contradictions"]["lost"] == [pair["id"]]
    dropped = _perfect(story)
    side = next(e for e in dropped["entries"] if e["title"] == " ".join(pair["words_b"]))
    side["state"] = "retired"
    assert scorer.score(story, dropped)["contradictions"]["lost"] == [pair["id"]]


def test_an_invented_entry_name_date_and_trap_phrase_are_counted(story: dict[str, Any]) -> None:
    export = _perfect(story)
    export["entries"].append(_entry(98, "Became mayor of Exampleton", "1999-01-01", "1999-12-31"))
    export["entries"].append(
        _entry(
            99, "Visited Brookfield", None, None, people=["Zorbo"], text="Famous for its bridge."
        )
    )
    report = scorer.score(story, export)["invented"]
    assert 98 in report["entries_with_no_statement"] and "Zorbo" in report["names_never_said"]
    assert report["trap_phrases"] == [99] and report["count"] >= 3
    undated = next(f for f in story["facts"] if f["from"] is None)
    dated = _perfect(story)
    next(e for e in dated["entries"] if e["title"] == " ".join(undated["words"])).update(
        when_from="2001-01-01", when_to="2001-12-31"
    )
    assert scorer.score(story, dated)["invented"]["dates_without_a_statement"]


def test_the_command_line_exit_code_follows_the_result(
    story: dict[str, Any], tmp_path: Path
) -> None:
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(_perfect(story)))
    bad.write_text(json.dumps({"entries": []}))
    assert scorer.main(["--export", str(good)]) == 0
    assert scorer.main(["--export", str(bad)]) == 1
