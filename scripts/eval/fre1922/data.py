"""FRE-1922: the pair files, the read-only description fetch, and the leak statistics.

The pair file holds real names from the owner's graph. It is never in the repository: every
function here takes a directory as an argument. Three files, with different readers:

* ``pairs.jsonl``: pair id, the two names, the entity type, and (after ``fetch``) the two
  descriptions. This is all that the model may see.
* ``gold.jsonl``: pair id, class, similarity. Only the scorer reads it.

The ids are opaque. The pairs are shuffled with a seed, and for each pair a seeded coin decides
which name is stored first, so neither the file order nor the stored order follows the class.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from scripts.eval.fre1922.adjudicator import Label, Narrower, PairInput

DIAG = Path("/opt/seshat/scripts/diag/seshat-diag")
#: The graph cut: a description is read to this many characters.
READ_CHARS = 600


@dataclass(frozen=True)
class StoredPair:
    """One row of ``pairs.jsonl``: all that the model may see, and how the descriptions matched.

    Attributes:
        id: The opaque pair id.
        a: The name stored first.
        b: The name stored second.
        type: The entity type.
        desc_a: Description of ``a``, or None.
        desc_b: Description of ``b``, or None.
        match_a: How the graph node of ``a`` matched: exact, variant, ambiguous or none.
        match_b: The same for ``b``.
    """

    id: str
    a: str
    b: str
    type: str
    desc_a: str | None = None
    desc_b: str | None = None
    match_a: str = "none"
    match_b: str = "none"

    def to_input(self) -> PairInput:
        """Return the form that the model sees."""
        return PairInput(self.id, self.type, self.a, self.b, self.desc_a, self.desc_b)


@dataclass(frozen=True)
class CallRow:
    """One scored call, as the run file stores it."""

    run_id: str
    pair_id: str
    reversed: bool
    label: Label
    narrower: Narrower
    parsed: bool
    reason: str
    finish_reason: str | None
    fingerprint: str | None
    secs: float
    prompt_tokens: int | None
    completion_tokens: int | None
    waited_for_owner_s: float
    at: str


@dataclass(frozen=True)
class Frozen:
    """What ``freeze`` wrote before the first scored call."""

    frozen_at: str
    prompt_sha256: str
    commit: str
    deployment: str
    mode: str
    sampler: dict[str, object]
    max_tokens: int
    served_model: str


def _read_rows(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_jsonl(path: Path, rows: Iterable[Mapping[str, object]]) -> None:
    """Write a JSON-lines file readable by the owner only."""
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    path.chmod(0o600)


def load_pairs(out: Path) -> list[StoredPair]:
    """Load ``pairs.jsonl``."""
    return [StoredPair(**row) for row in _read_rows(out / "pairs.jsonl")]  # type: ignore[arg-type]


def load_frozen(out: Path) -> Frozen:
    """Load ``frozen.json``."""
    return Frozen(**json.loads((out / "frozen.json").read_text()))


def load_calls(path: Path) -> list[CallRow]:
    """Load the call rows of one run file."""
    return [CallRow(**row) for row in _read_rows(path)]  # type: ignore[arg-type]


def load_gold(out: Path) -> dict[str, str]:
    """Load pair id to class."""
    return {str(g["id"]): str(g["cls"]) for g in _read_rows(out / "gold.jsonl")}


def load_sims(out: Path) -> dict[str, float]:
    """Load pair id to the cosine of the log (never shown to the model)."""
    return {str(g["id"]): float(g["sim"]) for g in _read_rows(out / "gold.jsonl")}  # type: ignore[arg-type]


def prepare(raw: Path, out: Path, seed: int) -> int:
    """Turn the raw tab file into ``pairs.jsonl`` and ``gold.jsonl``.

    Args:
        raw: A tab file with columns class, similarity, proposed name, existing name, type.
        out: The private directory.
        seed: The shuffle seed.

    Returns:
        The number of pairs.
    """
    rows = [line.split("\t") for line in raw.read_text().splitlines() if line.strip()]
    rng = random.Random(seed)
    rng.shuffle(rows)
    pairs, gold = [], []
    for index, (cls, sim, proposed, existing, entity_type) in enumerate(rows, start=1):
        pair_id = f"p{index:03d}"
        a, b = (proposed, existing) if rng.random() < 0.5 else (existing, proposed)
        pairs.append({"id": pair_id, "a": a, "b": b, "type": entity_type})
        gold.append({"id": pair_id, "cls": cls, "sim": float(sim)})
    write_jsonl(out / "pairs.jsonl", pairs)
    write_jsonl(out / "gold.jsonl", gold)
    return len(pairs)


# ── the read-only fetch ───────────────────────────────────────────────────────


def _cypher_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def description_query(names: Sequence[str]) -> str:
    """Build the one query that reads every description.

    Args:
        names: The entity names to look up (case and spacing are matched loosely).

    Returns:
        One read-only Cypher statement. Each name comes back with every node whose lower-cased,
        trimmed name equals the lower-cased, trimmed query name.
    """
    listing = ", ".join(_cypher_string(n) for n in names)
    return (
        f"UNWIND [{listing}] AS n "
        "OPTIONAL MATCH (e:Entity) WHERE toLower(trim(e.name)) = toLower(trim(n)) "
        f"RETURN n AS q, e.name AS name, left(e.description, {READ_CHARS}) AS d"
    )


def parse_cypher_rows(text: str) -> list[list[str | None]]:
    """Read the table that ``cypher-shell`` prints (a header, then one row per result).

    The format: fields are separated by ``", "``, a string is in double quotes, a quote inside it is
    escaped with a backslash (a newline stays a newline), and a missing value is ``NULL``.

    Args:
        text: The output of ``seshat-diag neo4j``.

    Returns:
        The rows without the header. Each field is a string or None.

    Raises:
        ValueError: A row does not parse.
    """
    rows: list[list[str | None]] = []
    i, n = 0, len(text)
    header_end = text.index("\n") + 1
    i = header_end
    row: list[str | None] = []
    while i < n:
        if text[i] == '"':
            i += 1
            buf: list[str] = []
            while True:
                if i >= n:
                    raise ValueError("unterminated string in the query output")
                ch = text[i]
                if ch == "\\" and i + 1 < n and text[i + 1] == '"':
                    buf.append('"')
                    i += 2
                elif ch == '"':
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            row.append("".join(buf))
        else:
            match = re.match(r"NULL|[^,\n]+", text[i:])
            if not match:
                raise ValueError("unreadable field in the query output")
            token = match.group(0)
            row.append(None if token == "NULL" else token)
            i += len(token)
        if i < n and text[i] == ",":
            i += 2 if text[i : i + 2] == ", " else 1
        elif i >= n or text[i] == "\n":
            rows.append(row)
            row = []
            i += 1
        else:
            raise ValueError("unexpected character after a field in the query output")
    return rows


def run_diag(query: str, diag: Path = DIAG) -> str:
    """Run one query through the read-only wrapper (the only way that this run reads Neo4j)."""
    done = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        [str(diag), "neo4j", query], capture_output=True, text=True, check=True, timeout=300
    )
    return done.stdout


def resolve(rows: Sequence[Sequence[str | None]]) -> dict[str, tuple[str | None, str]]:
    """Choose the description of each queried name.

    Args:
        rows: Parsed rows ``(query name, node name, description)``.

    Returns:
        Query name to ``(description or None, status)``. The status is ``exact`` (one node has the
        same name), ``variant`` (one node differs in case or spacing only), ``ambiguous`` (more
        than one node and none exact: no description is used), or ``none`` (no node). A node with
        no description or an empty one gives ``(None, status)``.
    """
    by_query: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
    for q, name, desc in rows:
        by_query[q or ""].append((name, desc))
    out: dict[str, tuple[str | None, str]] = {}
    for q, nodes in by_query.items():
        found = [(name, d) for name, d in nodes if name is not None]
        exact = [x for x in found if x[0] == q]
        if not found:
            out[q] = (None, "none")
        elif len(exact) == 1:
            out[q] = (exact[0][1] or None, "exact")
        elif len(exact) > 1:
            out[q] = (None, "ambiguous")
        elif len(found) == 1:
            out[q] = (found[0][1] or None, "variant")
        else:
            out[q] = (None, "ambiguous")
    return out


def fetch(out: Path, diag: Path = DIAG) -> Mapping[str, int]:
    """Read the descriptions and write them into ``pairs.jsonl``.

    Args:
        out: The private directory.
        diag: The read-only wrapper.

    Returns:
        How many pairs have two (``both``), one or no description, and how many names matched
        each way (``name_exact``, ``name_variant``, ``name_ambiguous``, ``name_none``).
    """
    pairs = load_pairs(out)
    names = sorted({n for p in pairs for n in (p.a, p.b)})
    resolved = resolve(parse_cypher_rows(run_diag(description_query(names), diag)))
    counts: Counter[str] = Counter()
    updated: list[StoredPair] = []
    for p in pairs:
        desc_a, match_a = resolved.get(p.a, (None, "none"))
        desc_b, match_b = resolved.get(p.b, (None, "none"))
        counts[f"name_{match_a}"] += 1
        counts[f"name_{match_b}"] += 1
        counts[("both", "one", "none")[2 - bool(desc_a) - bool(desc_b)]] += 1
        updated.append(replace(p, desc_a=desc_a, desc_b=desc_b, match_a=match_a, match_b=match_b))
    write_jsonl(out / "pairs.jsonl", (asdict(p) for p in updated))
    return dict(counts)


# ── loading and the leak statistics ───────────────────────────────────────────


#: Phrases that state an identity or a relation inside a description. A class that holds many of
#: them has a shortcut that does not need the names.
_RELATION_PHRASES = re.compile(
    r"\b(also known as|aka|a\.k\.a|alias|same as|short for|abbreviat\w*|synonym\w*|variant|"
    r"alternative name|formerly|refers to|stands for|nickname|translat\w*)\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


def leak_stats(pairs: Sequence[StoredPair], gold: Mapping[str, str]) -> dict[str, dict[str, float]]:
    """Count, per class, the features of the input that could give the label away.

    A feature that differs a lot between classes is a shortcut that a model could use. It is not a
    leak of the label by construction (the labeller did not read the descriptions), but the report
    must show it.

    Args:
        pairs: The stored pairs with descriptions.
        gold: Pair id to class.

    Returns:
        Per class: ``n``, share of pairs with both descriptions, with none, mean description
        length, share where one description holds the other name, share where the two
        descriptions are the same text, share where the stored order puts the longer name first.
    """
    acc: dict[str, Counter[str]] = defaultdict(Counter)
    for p in pairs:
        c = acc[gold[p.id]]
        da, db = p.desc_a or "", p.desc_b or ""
        c["n"] += 1
        c["both"] += bool(da and db)
        c["none"] += not (da or db)
        c["chars"] += len(da) + len(db)
        c["described"] += bool(da) + bool(db)
        na, nb = _norm(p.a), _norm(p.b)
        c["name_in_other_desc"] += bool((na and na in _norm(db)) or (nb and nb in _norm(da)))
        c["same_desc"] += bool(da and da == db)
        c["relation_phrase"] += bool(_RELATION_PHRASES.search(da) or _RELATION_PHRASES.search(db))
        c["longer_first"] += len(p.a) > len(p.b)
    return {
        cls: {
            "n": c["n"],
            "both_described": c["both"] / c["n"],
            "none_described": c["none"] / c["n"],
            "mean_desc_chars": c["chars"] / c["described"] if c["described"] else 0.0,
            "name_in_other_description": c["name_in_other_desc"] / c["n"],
            "same_description": c["same_desc"] / c["n"],
            "relation_phrase_in_description": c["relation_phrase"] / c["n"],
            "longer_name_first": c["longer_first"] / c["n"],
        }
        for cls, c in sorted(acc.items())
    }
