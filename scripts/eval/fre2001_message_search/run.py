r"""FRE-2001: measure the message passage search against the TEST Neo4j, with and without foreign text.

Usage (the test stack must be up: ``make test-infra-up HOLD=60``; take the pytest lock)::

    flock /tmp/seshat-pytest.lock uv run python -m scripts.eval.fre2001_message_search.run \\
        --study /path/to/study --passages /path/to/passages.json --report /path/to/report.json

``--study`` holds ``stage3/material/{claude,codex}/conv{1,2,3}.json`` and ``questions{1,2,3}.json``
(the invented conversations and their questions), and the foreign text (``final-proof``,
``material``, ``story/raw.json``). Nothing of it is copied into the repository.

What it does:

1. Loads the six conversations into the test Neo4j, searches the 48 questions with the real
   ``MemoryService.search_message_passages`` (arm ``without foreign text``).
2. Loads foreign text as turns of a realistic size (about 1.6 thousand characters each) and
   searches again (arm ``with foreign text``).
3. For each arm, runs the plain word ranking of the study over every piece of the same store
   (``baseline``), and counts the questions of which all needed turns are in the result.
4. Times the build of a full-text index over the whole test graph, in a second index that it drops
   (it adds ``summary`` to the properties: Neo4j refuses two equal indexes).
5. Removes every turn that it wrote (ids start with ``fre2001-``), also after a failure.

It writes no data to production and calls no model and no paid API.
"""

from __future__ import annotations

import os

# The same redirect as tests/conftest.py, before any personal_agent import: this script writes
# turns, so it must never resolve to the production graph.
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
import glob  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import random  # noqa: E402
import statistics  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from scripts.eval.fre2001_message_search import baseline  # noqa: E402

from personal_agent.config import settings  # noqa: E402
from personal_agent.memory.service import MESSAGE_FULLTEXT_INDEX, MemoryService  # noqa: E402
from personal_agent.tools.memory_search import _passages_for  # noqa: E402

PREFIX = "fre2001-"
OWNER = uuid.UUID("00000000-0000-4000-8000-000000002001")
NOW_SESSION = f"{PREFIX}session-now"
FOREIGN_TURN_CHARS = 1_600
FOREIGN_USER_CHARS = 280
TIMING_INDEX = "fre2001_timing_fulltext"


@dataclass(frozen=True)
class OwnTurn:
    """One turn of an invented conversation."""

    turn_id: str
    session_id: str
    timestamp: str
    user: str
    assistant: str
    number: int


@dataclass(frozen=True)
class Question:
    """One question, with the turns that its answer needs."""

    n: int
    text: str
    kind: str
    needed: frozenset[str]


def _opaque(kind: str, name: str) -> str:
    """Return an id that says nothing: the file for the model must not show which turns are foreign."""
    return PREFIX + hashlib.sha1(f"{kind}:{name}".encode()).hexdigest()[:12]


def _driver(svc: MemoryService) -> Any:
    """Return the connected Neo4j driver of the service."""
    if svc.driver is None:
        raise SystemExit("the memory service is not connected")
    return svc.driver


def _guard_test_graph() -> None:
    """Refuse to run unless every substrate address is the test stack."""
    if settings.environment.value != "test" or ":7688" not in settings.neo4j_uri:
        raise SystemExit(
            "refused: this script writes turns and runs only on the test Neo4j (:7688)"
        )


def load_own(study: Path) -> tuple[list[OwnTurn], list[Question]]:
    """Read the six conversations and their 48 questions, in the order of the study."""
    turns: list[OwnTurn] = []
    questions: list[Question] = []
    for author in ("claude", "codex"):
        for c in (1, 2, 3):
            base = study / "stage3" / "material" / author
            conv = json.loads((base / f"conv{c}.json").read_text())
            session = _opaque("session", f"{author}{c}")
            for i, t in enumerate(conv["turns"], 1):
                stamp = f"{t['date']}T10:{i:02}:00+00:00"
                turn_id = _opaque("turn", f"{author}{c}-{i}")
                turns.append(OwnTurn(turn_id, session, stamp, t["user"], t["assistant"], i))
            for x in json.loads((base / f"questions{c}.json").read_text())["questions"]:
                questions.append(
                    Question(
                        len(questions),
                        x["q"],
                        x["kind"],
                        frozenset(_opaque("turn", f"{author}{c}-{n}") for n in x["turns"]),
                    )
                )
    return turns, questions


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return " ".join(x.get("text", "") for x in content or [] if isinstance(x, dict))


def load_foreign(study: Path) -> list[OwnTurn]:
    """Cut foreign text into turns of a realistic size (the real store: 1.6 thousand characters)."""
    texts: list[str] = []
    paths = sorted(glob.glob(str(study / "final-proof/proof-*.json")))
    paths += sorted(glob.glob(str(study / "material/**/*.json"), recursive=True))
    for path in paths:
        data = json.loads(Path(path).read_text())
        for m in (data.get("messages") or []) if isinstance(data, dict) else []:
            text = _text_of(m.get("content"))
            if text:
                texts.append(text)
    texts.append(json.loads((study / "story/raw.json").read_text())["text"])
    rnd = random.Random(5)
    turns: list[OwnTurn] = []
    for k, text in enumerate(texts):
        session = _opaque("session", f"foreign-{k}")
        pos = 0
        while pos < len(text):
            end = min(pos + FOREIGN_TURN_CHARS, len(text))
            if end < len(text):
                space = text.rfind(" ", pos + FOREIGN_TURN_CHARS // 2, end)
                end = space if space > 0 else end
            chunk = text[pos:end].strip()
            pos = end
            if len(chunk) < 40:
                continue
            cut = chunk.rfind(" ", 0, FOREIGN_USER_CHARS)
            cut = cut if cut > 0 else min(FOREIGN_USER_CHARS, len(chunk))
            stamp = f"2026-{rnd.randint(1, 11):02}-{rnd.randint(1, 28):02}T12:00:00+00:00"
            # A turn number from 1 to 12, as in a real conversation: the number must not tell.
            turns.append(
                OwnTurn(
                    _opaque("turn", f"foreign-{len(turns)}"),
                    session,
                    stamp,
                    chunk[:cut],
                    chunk[cut:],
                    rnd.randint(1, 12),
                )
            )
    return turns


async def _write(svc: MemoryService, turns: list[OwnTurn]) -> None:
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
        for i in range(0, len(rows), 200):
            await session.run(
                """
                UNWIND $rows AS r
                MERGE (t:Turn {turn_id: r.turn_id})
                SET t.user_id = $owner, t.session_id = r.session_id, t.timestamp = r.ts,
                    t.user_message = r.user, t.assistant_response = r.assistant,
                    t.visibility = 'group', t.properties = '{}'
                """,
                rows=rows[i : i + 200],
                owner=str(OWNER),
            )


async def _await_index(svc: MemoryService, name: str) -> float:
    started = time.perf_counter()
    async with _driver(svc).session() as session:
        await session.run("CALL db.awaitIndex($name, 600)", name=name)
    return time.perf_counter() - started


async def _remove(svc: MemoryService) -> int:
    async with _driver(svc).session() as session:
        result = await session.run(
            "MATCH (t:Turn) WHERE t.turn_id STARTS WITH $p DETACH DELETE t RETURN count(t) AS n",
            p=PREFIX,
        )
        record = await result.single()
    return int(record["n"]) if record else 0


def _piece_table(turns: list[OwnTurn]) -> tuple[list[str], list[str]]:
    """Cut every message of the store into the pieces of the baseline; keep the turn of each."""
    texts: list[str] = []
    owners: list[str] = []
    for t in turns:
        for message in (t.user, t.assistant):
            for piece in baseline.pieces(message, 1_100):
                texts.append(piece.strip())
                owners.append(t.turn_id)
    return texts, owners


@dataclass
class ArmResult:
    """The counts of one arm."""

    answerable: int = 0
    all_in_candidates: int = 0
    all_in_passages: int = 0
    baseline_all: int = 0
    own_share: float = 0.0
    baseline_own_share: float = 0.0
    seconds: list[float] | None = None
    baseline_seconds: list[float] | None = None
    candidate_turn_counts: list[int] | None = None


def _render(passages: list[dict[str, Any]], numbers: dict[str, int]) -> str:
    """Show the passages as the study showed its pieces: date, turn, speaker, text."""
    lines = []
    for p in passages:
        who = "User" if p["said_by"] == "user" else "Assistant"
        lines.append(f"({p['date']}, turn {numbers[p['turn_id']]}) {who}: {p['text']}")
    return "\n...\n".join(lines)


async def run_arm(
    svc: MemoryService,
    questions: list[Question],
    store: list[OwnTurn],
    own_ids: set[str],
) -> tuple[ArmResult, list[dict[str, Any]]]:
    """Search every question with the real function and with the baseline, and count."""
    texts, owners = _piece_table(store)
    index = baseline.Index(texts)
    arm = ArmResult(seconds=[], baseline_seconds=[], candidate_turn_counts=[])
    shown: list[dict[str, Any]] = []
    shares: list[float] = []
    base_shares: list[float] = []
    for q in questions:
        candidates = await svc.message_candidate_turns(
            q.text, exclude_session_id=NOW_SESSION, user_id=OWNER, authenticated=True
        )
        candidate_ids = {c["turn_id"] for c in candidates}
        started = time.perf_counter()
        keys = await _passages_for(
            svc, q.text, window_days=None, ctx=_Ctx(), trace_id="fre2001-eval"
        )
        elapsed = time.perf_counter() - started
        passages = keys["passages"]
        ids = {p["turn_id"] for p in passages}
        started = time.perf_counter()
        best = index.find(q.text)
        base_elapsed = time.perf_counter() - started
        base_ids = {owners[k] for k in best}
        base_shares.append(sum(owners[k] in own_ids for k in best) / max(1, len(best)))
        assert arm.seconds is not None
        assert arm.baseline_seconds is not None
        assert arm.candidate_turn_counts is not None
        arm.seconds.append(elapsed)
        arm.baseline_seconds.append(base_elapsed)
        arm.candidate_turn_counts.append(len(candidates))
        if q.needed:
            arm.answerable += 1
            arm.all_in_candidates += q.needed <= candidate_ids
            arm.all_in_passages += q.needed <= ids
            arm.baseline_all += q.needed <= base_ids
        if passages:
            shares.append(sum(p["turn_id"] in own_ids for p in passages) / len(passages))
        shown.append(
            {
                "n": q.n,
                "kind": q.kind,
                "turns_in_passages": sorted(ids & q.needed),
                "all_needed_turns_in_passages": bool(q.needed) and q.needed <= ids,
                "passages": passages,
                "memory": _render(passages, {t.turn_id: t.number for t in store}),
            }
        )
    arm.own_share = statistics.mean(shares) if shares else 0.0
    arm.baseline_own_share = statistics.mean(base_shares)
    return arm, shown


class _Ctx:
    """The part of a tool context that the passage search reads."""

    session_id = NOW_SESSION
    user_id = OWNER
    authenticated = True
    trace_id = "fre2001-eval"


def _summary(name: str, arm: ArmResult) -> dict[str, Any]:
    assert arm.seconds and arm.baseline_seconds and arm.candidate_turn_counts
    ordered = sorted(arm.seconds)
    return {
        "arm": name,
        "answerable_questions": arm.answerable,
        "all_needed_turns_in_the_top_turns": arm.all_in_candidates,
        "all_needed_turns_in_the_passages": arm.all_in_passages,
        "baseline_word_ranking_over_everything": arm.baseline_all,
        "share_of_own_passages_in_result": round(arm.own_share, 2),
        "baseline_share_of_own_pieces_in_result": round(arm.baseline_own_share, 2),
        "search_seconds_mean": round(statistics.mean(arm.seconds), 3),
        "search_seconds_p95": round(ordered[int(len(ordered) * 0.95) - 1], 3),
        "search_seconds_max": round(max(arm.seconds), 3),
        "baseline_seconds_mean": round(statistics.mean(arm.baseline_seconds), 3),
        "mean_candidate_turns": round(statistics.mean(arm.candidate_turn_counts), 1),
    }


async def main(study: Path, passages_path: Path, report_path: Path) -> None:
    """Run both arms, time an index build, and clean up."""
    _guard_test_graph()
    own, questions = load_own(study)
    foreign = load_foreign(study)
    svc = MemoryService()  # fre-375-allow: eval script on the test stack, guarded above
    if not await svc.connect():
        raise SystemExit("the test Neo4j is not reachable (make test-infra-up)")
    own_ids = {t.turn_id for t in own}
    report: dict[str, Any] = {
        "own_turns": len(own),
        "foreign_turns": len(foreign),
        "foreign_characters": sum(len(t.user) + len(t.assistant) for t in foreign),
    }
    try:
        await _remove(svc)
        await svc.ensure_message_fulltext_index()
        await _await_index(svc, MESSAGE_FULLTEXT_INDEX)
        async with _driver(svc).session() as session:
            result = await session.run("MATCH (t:Turn) RETURN count(t) AS n")
            record = await result.single()
            report["other_turns_in_the_test_graph"] = int(record["n"]) if record else 0

        await _write(svc, own)
        await _await_index(svc, MESSAGE_FULLTEXT_INDEX)
        small, shown_small = await run_arm(svc, questions, own, own_ids)

        await _write(svc, foreign)
        report["index_wait_seconds_after_foreign_load"] = round(
            await _await_index(svc, MESSAGE_FULLTEXT_INDEX), 2
        )
        large, shown_large = await run_arm(svc, questions, [*own, *foreign], own_ids)
        report["arms"] = [
            _summary("without foreign text", small),
            _summary("with foreign text", large),
        ]

        async with _driver(svc).session() as session:
            result = await session.run("MATCH (t:Turn) RETURN count(t) AS n")
            record = await result.single()
            report["turns_when_the_index_was_timed"] = int(record["n"]) if record else 0
            await session.run(
                f"CREATE FULLTEXT INDEX {TIMING_INDEX} IF NOT EXISTS FOR (n:Turn) "
                "ON EACH [n.user_message, n.assistant_response, n.summary] "
                "OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}"
            )
        try:
            report["index_build_seconds_on_the_whole_test_graph"] = round(
                await _await_index(svc, TIMING_INDEX), 2
            )
        finally:
            async with _driver(svc).session() as session:
                await session.run(f"DROP INDEX {TIMING_INDEX} IF EXISTS")

        passages_path.write_text(
            json.dumps(
                [
                    {
                        "n": a["n"],
                        "question": q.text,
                        "memory": a["memory"],
                        "passages": a["passages"],
                        "memory_small_store": b["memory"],
                    }
                    for q, a, b in zip(questions, shown_large, shown_small, strict=True)
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        report["per_question"] = [
            {
                "n": a["n"],
                "kind": a["kind"],
                "with_foreign": a["all_needed_turns_in_passages"],
                "without_foreign": b["all_needed_turns_in_passages"],
            }
            for a, b in zip(shown_large, shown_small, strict=True)
        ]
    finally:
        report["turns_removed_at_the_end"] = await _remove(svc)
        await svc.disconnect()
        report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report_path.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "per_question"}, indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--passages", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.study, args.passages, args.report))
