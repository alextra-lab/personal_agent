r"""FRE-2002: write the study's facts and turns into the TEST Neo4j, search every question, save the text.

Usage (the test stack must be up: ``make test-infra-up HOLD=60``; take the pytest lock)::

    flock /tmp/seshat-pytest.lock uv run python -m scripts.eval.fre2002_facts.run \\
        --study /path/to/study --out /path/to/study/stage5

``--study`` holds the material of the study of FRE-1986: ``stage3/material/{claude,codex}/conv{1,2,3}.json``
and ``questions{1,2,3}.json`` with ``stage3/out/build.F.<author><n>.<turn>.json`` (the facts that the
local model wrote), and for the novel ``stage2-mac/run2/results/parts.json``,
``stage2-mac/writer/build.F.<chapter>.<part>.json`` and ``story/raw.json`` (the questions, key ``q``).
Nothing of it is copied into the repository.

What it does, for the 48 questions of the talks and the 39 questions of the novel:

1. Loads the turns as ``:Turn`` nodes of a test owner, and writes the facts through the real
   normalizer (``_normalize_facts``) and the real store (``MemoryService.write_facts``).
2. Searches each question with the real search: ``fact_candidates``, ``message_pieces`` and
   ``fill_result``, shaped as ``search_memory`` shapes its keys. Three ways: passages only,
   facts and passages with the default split, facts only.
3. Writes the shown text of each question and way to ``<out>/talks.json`` and ``<out>/novel.json``
   (rows with ``way``, ``n``, ``question``, ``memory``), and the sizes to ``<out>/report.json``.
   A model reads the files later: this script calls no model and no paid API.
4. Removes every node that it wrote (ids and names start with ``fre2002-``), also after a failure.
"""

from __future__ import annotations

import os

# The same redirect as tests/conftest.py, before any personal_agent import: this script writes
# nodes, so it must never resolve to the production graph.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("AGENT_NEO4J_URI", "bolt://localhost:7688")
os.environ.setdefault("AGENT_ELASTICSEARCH_URL", "http://localhost:9201")
os.environ.setdefault("AGENT_SUBSTRATE_PROFILE", "test")
os.environ.setdefault("AGENT_SLM_BASE_URL", "http://localhost:9099")
os.environ.setdefault(
    "AGENT_DATABASE_URL",
    "postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5433/personal_agent",
)
os.environ.setdefault(
    "AGENT_DATABASE_ADMIN_URL",
    "postgresql+asyncpg://agent:agent_dev_password@localhost:5433/personal_agent",
)
os.environ.setdefault(
    "AGENT_SYSGRAPH_DATABASE_URL",
    "postgresql+asyncpg://sysgraph_role:sysgraph_dev_password@localhost:5433/personal_agent",
)

import argparse  # noqa: E402
import asyncio  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import statistics  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import date, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from personal_agent.config import settings  # noqa: E402
from personal_agent.memory.facts import PASSAGE_CHARS, FactHit, fill_result  # noqa: E402
from personal_agent.memory.passages import Piece, _json_chars  # noqa: E402
from personal_agent.memory.service import (  # noqa: E402
    FACT_FULLTEXT_INDEX,
    MESSAGE_FULLTEXT_INDEX,
    MemoryService,
)
from personal_agent.second_brain.entity_extraction import _normalize_facts  # noqa: E402
from personal_agent.tools.contract import render_content, result_tokens  # noqa: E402
from personal_agent.tools.memory_search import (  # noqa: E402
    _FACTS_NOTE,
    _PASSAGES_NOTE,
    _fact_items,
    _passage_items,
    search_memory_tool,
)

PREFIX = "fre2002-"
OWNER = uuid.UUID("00000000-0000-4000-8000-000000002002")
NOW_SESSION = f"{PREFIX}session-now"
WAYS = ("passages_only", "facts_and_passages", "facts_only")


@dataclass(frozen=True)
class StudyTurn:
    """One turn of the study, with the facts that the model wrote for it."""

    turn_id: str
    session_id: str
    timestamp: str
    label: str
    user: str
    assistant: str
    raw_facts: list[Any]


@dataclass(frozen=True)
class StudyQuestion:
    """One question."""

    n: int
    text: str


def _opaque(kind: str, name: str) -> str:
    """Return an id that says nothing about the turn: the text for a model must not tell."""
    return PREFIX + hashlib.sha1(f"{kind}:{name}".encode()).hexdigest()[:12]


def _driver(svc: MemoryService) -> Any:
    if svc.driver is None:
        raise SystemExit("the memory service is not connected")
    return svc.driver


def _guard_test_graph() -> None:
    """Refuse to run unless every substrate address is the test stack."""
    if settings.environment.value != "test" or ":7688" not in settings.neo4j_uri:
        raise SystemExit(
            "refused: this script writes nodes and runs only on the test Neo4j (:7688)"
        )


def _facts_of(path: Path) -> list[Any]:
    """Return the ``facts`` list of one writer output, or an empty list when it has none."""
    if not path.exists():
        return []
    facts = json.loads(path.read_text()).get("d", {}).get("facts")
    return facts if isinstance(facts, list) else []


def load_talks(study: Path) -> tuple[list[StudyTurn], list[StudyQuestion]]:
    """Read the six conversations, the facts of the model and the 48 questions."""
    turns: list[StudyTurn] = []
    questions: list[StudyQuestion] = []
    for author in ("claude", "codex"):
        for c in (1, 2, 3):
            base = study / "stage3" / "material" / author
            conv = json.loads((base / f"conv{c}.json").read_text())
            session = _opaque("session", f"{author}{c}")
            for i, t in enumerate(conv["turns"], 1):
                facts = _facts_of(study / "stage3" / "out" / f"build.F.{author}{c}.{i}.json")
                turns.append(
                    StudyTurn(
                        _opaque("turn", f"{author}{c}-{i}"),
                        session,
                        f"{t['date']}T10:{i:02}:00+00:00",
                        f"turn {i}",
                        t["user"],
                        t["assistant"],
                        facts,
                    )
                )
            for x in json.loads((base / f"questions{c}.json").read_text())["questions"]:
                questions.append(StudyQuestion(len(questions), x["q"]))
    return turns, questions


def load_novel(study: Path) -> tuple[list[StudyTurn], list[StudyQuestion]]:
    """Read the novel as 65 turns (chapter parts), the facts of the model and the 39 questions."""
    parts = json.loads((study / "stage2-mac/run2/results/parts.json").read_text())
    turns: list[StudyTurn] = []
    session = _opaque("session", "novel")
    for chapter, chapter_parts in parts.items():
        c = int(chapter)
        day = date(2026, 2, 1) + timedelta(days=c)
        for i, text in enumerate(chapter_parts, 1):
            user = (
                f"Chapter {c} of a novel that I am reading, part {i} of {len(chapter_parts)}. "
                f"Please remember the story, I will ask you about it later. Answer only: read.\n\n{text}"
            )
            facts = _facts_of(study / "stage2-mac/writer" / f"build.F.{c:02}.{i}.json")
            turns.append(
                StudyTurn(
                    _opaque("turn", f"novel-{c}-{i}"),
                    session,
                    f"{day.isoformat()}T10:{i:02}:00+00:00",
                    f"chapter {c}, part {i}",
                    user,
                    "read",
                    facts,
                )
            )
    raw = json.loads((study / "story/raw.json").read_text())
    questions = [StudyQuestion(n, row[0]) for n, row in enumerate(raw["q"])]
    return turns, questions


async def _write_turns(svc: MemoryService, turns: list[StudyTurn]) -> None:
    rows = [
        {
            "turn_id": t.turn_id,
            "session_id": t.session_id,
            "ts": t.timestamp,
            "user": t.user,
            "assistant": t.assistant,
        }
        for t in turns
    ]
    async with _driver(svc).session() as session:
        await session.run(
            """
            UNWIND $rows AS r
            MERGE (t:Turn {turn_id: r.turn_id})
            SET t.user_id = $owner, t.session_id = r.session_id, t.timestamp = r.ts,
                t.user_message = r.user, t.assistant_response = r.assistant,
                t.visibility = 'group', t.properties = '{}'
            """,
            rows=rows,
            owner=str(OWNER),
        )


async def _write_facts(svc: MemoryService, turns: list[StudyTurn]) -> tuple[int, int]:
    """Write the facts through the real normalizer and the real store. Returns (offered, stored)."""
    offered = stored = 0
    for t in turns:
        provenance = {"observed_at": t.timestamp, "session_id": t.session_id}
        facts = _normalize_facts(
            t.raw_facts,
            user_message=t.user,
            assistant_response=t.assistant,
            provenance=provenance,
            trace_id=t.turn_id,
            session_id=t.session_id,
        )
        offered += len(facts)
        stored += await svc.write_facts(
            facts,
            turn_id=t.turn_id,
            session_id=t.session_id,
            user_id=OWNER,
            visibility="group",
            extractor_model="study-local-model",
            trace_id=t.turn_id,
        )
    return offered, stored


async def _await_indexes(svc: MemoryService) -> None:
    async with _driver(svc).session() as session:
        for name in (MESSAGE_FULLTEXT_INDEX, FACT_FULLTEXT_INDEX):
            await session.run("CALL db.awaitIndex($name, 600)", name=name)


async def _remove(svc: MemoryService) -> dict[str, int]:
    removed: dict[str, int] = {}
    async with _driver(svc).session() as session:
        for label in ("Fact", "Turn"):
            result = await session.run(
                f"MATCH (n:{label}) WHERE n.turn_id STARTS WITH $p "
                "DETACH DELETE n RETURN count(n) AS n",
                p=PREFIX,
            )
            record = await result.single()
            removed[label] = int(record["n"]) if record else 0
    return removed


def _render(
    facts: list[FactHit], pieces: list[Piece], labels: dict[str, str]
) -> tuple[str, int, int]:
    """Show the result as ``search_memory`` shapes it: the facts first, then the passages.

    Each group is in time order, one line per item.
    """
    fact_lines: list[str] = []
    for hit, item in zip(facts, _fact_items(facts), strict=True):
        about = f" (about: {', '.join(item['about'])})" if item["about"] else ""
        flag = " [unconfirmed]" if item.get("unconfirmed") else ""
        fact_lines.append(
            f"({item['date']}, {labels[hit.turn_id]}) [fact, {item['stated_by']} said]"
            f"{flag} {item['text']}{about}"
        )
    passage_lines: list[str] = []
    for piece, item in zip(pieces, _passage_items(pieces), strict=True):
        who = "User" if item["said_by"] == "user" else "Assistant"
        passage_lines.append(f"({item['date']}, {labels[piece.turn_id]}) {who}: {item['text']}")
    return "\n...\n".join(fact_lines + passage_lines), len(facts), len(pieces)


def _tool_result_tokens(facts: list[FactHit], pieces: list[Piece]) -> tuple[int, bool]:
    """Return the tokens of the tool result as the harness counts them, and whether it is cut.

    It renders the same keys that ``search_memory`` returns, through the same ``render_content``
    that bounds every tool result (ADR-0156 D6), with the bound of the tool.
    """
    output: dict[str, Any] = {
        "facts": _fact_items(facts),
        "facts_note": _FACTS_NOTE,
        "passages": _passage_items(pieces),
        "passages_note": _PASSAGES_NOTE,
    }
    content = render_content(
        output=output,
        error_detail=None,
        max_result_tokens=search_memory_tool.max_result_tokens,
        truncation_next_action=search_memory_tool.truncation_next_action,
    )
    return result_tokens(content), '"truncated": true' in content[:200]


async def run_set(
    svc: MemoryService, name: str, turns: list[StudyTurn], questions: list[StudyQuestion], out: Path
) -> dict[str, Any]:
    """Search every question three ways and save the text. Returns the report of the set."""
    labels = {t.turn_id: t.label for t in turns}
    rows: list[dict[str, Any]] = []
    sizes: dict[str, list[int]] = {w: [] for w in WAYS}
    item_counts: dict[str, list[int]] = {w: [] for w in WAYS}
    tokens: dict[str, list[int]] = {w: [] for w in WAYS}
    cut: dict[str, int] = {w: 0 for w in WAYS}
    seconds: list[float] = []
    empty_facts = 0
    for q in questions:
        started = time.perf_counter()
        common: dict[str, Any] = {
            "exclude_session_id": NOW_SESSION,
            "user_id": OWNER,
            "authenticated": True,
        }
        facts = await svc.fact_candidates(q.text, **common)
        pieces = await svc.message_pieces(q.text, **common)
        seconds.append(time.perf_counter() - started)
        empty_facts += not facts
        chosen = {
            "passages_only": fill_result([], pieces, q.text),
            "facts_and_passages": fill_result(facts, pieces, q.text),
            "facts_only": fill_result(facts, [], q.text),
        }
        for way in WAYS:
            f_chosen, p_chosen = chosen[way]
            memory, n_facts, n_pieces = _render(f_chosen, p_chosen, labels)
            rows.append({"way": way, "n": q.n, "question": q.text, "memory": memory})
            sizes[way].append(len(memory))
            item_counts[way].append(n_facts + n_pieces)
            result_tokens_of_way, was_cut = _tool_result_tokens(f_chosen, p_chosen)
            tokens[way].append(result_tokens_of_way)
            cut[way] += was_cut
            assert sum(_json_chars(p.text) for p in p_chosen) <= PASSAGE_CHARS
    (out / f"{name}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    return {
        "questions": len(questions),
        "turns": len(turns),
        "questions_without_candidate_facts": empty_facts,
        "search_seconds_median": round(statistics.median(seconds), 3),
        "search_seconds_max": round(max(seconds), 3),
        "shown_characters": {
            w: {
                "median": int(statistics.median(v)),
                "max": max(v),
                "items_median": int(statistics.median(item_counts[w])),
            }
            for w, v in sizes.items()
        },
        # The tool result as the harness bounds it: tokens by `result_tokens`, and how many
        # results the bound of the tool (`max_result_tokens`) would cut.
        "tool_result_tokens": {
            w: {
                "median": int(statistics.median(v)),
                "max": max(v),
                "bound": search_memory_tool.max_result_tokens,
                "cut": cut[w],
            }
            for w, v in tokens.items()
        },
    }


async def main(study: Path, out: Path) -> None:
    """Run the whole measurement and clean up."""
    _guard_test_graph()
    out.mkdir(parents=True, exist_ok=True)
    svc = MemoryService()  # fre-375-allow: the guard above refuses any graph but the test stack
    if not await svc.connect():
        raise SystemExit("the test Neo4j is not reachable (make test-infra-up)")
    report: dict[str, Any] = {}
    try:
        assert await svc.ensure_message_fulltext_index()
        assert await svc.ensure_fact_indexes()
        for name, loader in (("talks", load_talks), ("novel", load_novel)):
            turns, questions = loader(study)
            await _write_turns(svc, turns)
            offered, stored = await _write_facts(svc, turns)
            await _await_indexes(svc)
            result = await run_set(svc, name, turns, questions, out)
            result["facts_offered"], result["facts_stored"] = offered, stored
            report[name] = result
            report[f"removed_after_{name}"] = await _remove(svc)
    finally:
        report["removed_at_the_end"] = await _remove(svc)
        await svc.disconnect()
    (out / "report.json").write_text(json.dumps(report, indent=1))
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.study, args.out))
