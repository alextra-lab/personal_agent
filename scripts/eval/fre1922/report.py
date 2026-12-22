"""FRE-1922: render the results of the runs as one Markdown text for the Linear comment.

The text holds real names from the owner's graph. ``run.py report`` writes it into the private
directory. It goes to Linear only, never into the repository.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from statistics import mean

from scripts.eval.fre1922 import scoring
from scripts.eval.fre1922.adjudicator import Combined
from scripts.eval.fre1922.data import CallRow, Frozen, StoredPair

Run = tuple[Mapping[str, Combined], Sequence[CallRow]]


def _cell(text: str) -> str:
    return text.replace("|", "/").replace("\n", " ")


def _rate_row(name: str, rate: scoring.Rate, bar: float | None = None) -> str:
    bar_text = (
        ""
        if bar is None
        else f" (bar {bar:.2f}: {'met' if (rate.value or 0) >= bar else 'MISSED'})"
    )
    return f"| {name} | {rate.text()}{bar_text} |"


def _call_stats(rows: Sequence[CallRow]) -> dict[str, object]:
    secs = [r.secs for r in rows]
    tokens = [r.completion_tokens for r in rows if r.completion_tokens is not None]
    return {
        "calls": len(rows),
        "unparsed": sum(not r.parsed for r in rows),
        "not_stop": sum(r.finish_reason != "stop" for r in rows),
        "mean_s": round(mean(secs), 2) if secs else 0,
        "max_s": max(secs) if secs else 0,
        "completion_tokens_mean": round(mean(tokens), 1) if tokens else 0,
        "fingerprints": sorted({r.fingerprint or "none" for r in rows}),
        "waited_for_owner_s": sum(r.waited_for_owner_s for r in rows),
    }


def render_report(
    *,
    pairs: Sequence[StoredPair],
    gold: Mapping[str, str],
    sim: Mapping[str, float],
    runs: Mapping[str, Run],
    frozen: Frozen,
    seeded: Mapping[str, object],
    leak: Mapping[str, object],
    coverage: Mapping[str, object],
) -> str:
    """Render the report.

    Args:
        pairs: The rows of ``pairs.jsonl`` (names, descriptions, match status).
        gold: Pair id to class.
        sim: Pair id to the cosine of the log (reported, never shown to the model).
        runs: Run id to ``(combined labels, call rows)``.
        frozen: The content of ``frozen.json``.
        seeded: The content of ``seeded.json`` (AC-2).
        leak: The per-class input statistics.
        coverage: The description coverage that ``fetch`` counted.

    Returns:
        The Markdown text.
    """
    by_id = {p.id: p for p in pairs}
    classes = Counter(gold.values())
    scores = {rid: scoring.score_run(gold, c) for rid, (c, _) in runs.items()}
    out: list[str] = []
    add = out.append

    add("## Setup")
    add(f"- Prompt SHA-256 (frozen before the first scored call): `{frozen.prompt_sha256}`")
    add(f"- Code commit at the freeze: `{frozen.commit}`")
    add(
        f"- Deployment `{frozen.deployment}`, mode `{frozen.mode}`, sampler and thinking "
        f"controls from the catalog mode: {frozen.sampler}, `max_tokens` {frozen.max_tokens}, "
        "one call at a time."
    )
    add(f"- Served model: `{frozen.served_model}`")
    for rid, (_, rows) in runs.items():
        add(f"- Run `{rid}` calls: {_call_stats(rows)}")
    prints = {r.fingerprint for _, rows in runs.values() for r in rows}
    add(f"- `system_fingerprint` values over all scored calls: {sorted(map(str, prints))}")
    add(
        f"- Pairs: {len(gold)} (classes {dict(sorted(classes.items()))}). The analysis comment "
        "lists 150, but its class C holds 95 rows and not 97: it omits two rows of bare first names."
    )

    add("\n## Descriptions read from the graph (read-only)")
    add(
        f"- Pairs with both / one / no description (and how the 296 names matched a graph node): {coverage}"
    )
    add(
        f"- Per class (share of pairs, mean description length, one description holds the other name): {dict(leak)}"
    )

    add("\n## AC-2: the seeded check of the scorer")
    add(
        f"- Scorer reports the 5 written labels correct and the 5 rotated labels wrong: "
        f"**{'PASS' if seeded['scorer_ok'] else 'FAIL'}**. Exact labels back: {seeded['exact_labels']}. "
        f"Against wrong classes: {seeded['correct_vs_wrong_classes']} correct, precision "
        f"{seeded['wrong_classes_precision']}, recall {seeded['wrong_classes_recall']}."
    )
    add(f"- Per seeded pair: {seeded['per_pair']}")

    add("\n## The bar (ADR-0114 AC-2), one table per run")
    add(
        "Rule fixed before the first scored call: the bar is met only when **every** run meets "
        "both numbers at the point estimate."
    )
    for rid, s in scores.items():
        add(
            f"\n**Run `{rid}`** (both orders combined; disagreement is `uncertain`, which counts as DISTINCT)"
        )
        add("| Number | Value |\n| -- | -- |")
        add(_rate_row("Precision, A vs C (the bar)", s.precision, scoring.PRECISION_BAR))
        add(_rate_row("Recall, class A (the bar)", s.recall, scoring.RECALL_BAR))
        add(_rate_row("Precision when B and D merges also count as wrong", s.strict_precision))
        add(f"| Class B labels (n={classes['B']}) | {dict(s.b_labels)} |")
        add(f"| Class D pair | {s.d_label} |")
    verdict = all(s.meets_bar() for s in scores.values())
    add(
        f"\n**Verdict: the bar is {'MET' if verdict else 'NOT MET'}** at the point estimates of "
        f"{', '.join(f'`{r}`' for r in scores)}."
    )

    add("\n## Wrong merges (class B, C or D that came back ALIAS_OF)")
    for rid, s in scores.items():
        add(f"\nRun `{rid}`: {len(s.wrong_merges)}")
        for pid in s.wrong_merges:
            p = by_id[pid]
            add(f"- {pid} class {gold[pid]}, {sim[pid]}: {p.a} / {p.b} ({p.type})")

    ids_all = list(runs)
    both = [
        pid
        for pid in scores[ids_all[0]].wrong_merges
        if all(pid in sc.wrong_merges for sc in scores.values())
    ]
    either = sorted({pid for sc in scores.values() for pid in sc.wrong_merges})
    add(
        f"\nWrong merges in every run: {len(both)} ({', '.join(both)}). In at least one run: {len(either)} ({', '.join(either)})."
    )

    add("\n## Class A pairs that were not merged (missed aliases)")
    for rid, (c, _) in runs.items():
        missed = [pid for pid in sorted(gold) if gold[pid] == "A" and c[pid].label != "ALIAS_OF"]
        add(f"\nRun `{rid}`: {len(missed)}")
        for pid in missed:
            p = by_id[pid]
            add(
                f"- {pid}, {sim[pid]}: {p.a} / {p.b}; stored order {c[pid].forward.label}, reversed {c[pid].backward.label}, combined {c[pid].label}"
            )

    add("\n## Order sensitivity")
    for rid, (c, _) in runs.items():
        add(f"- Run `{rid}`: {dict(scoring.order_sensitivity(c))}")
        for name, s in scoring.single_order_scores(gold, c).items():
            add(f"  - {name} only: precision {s.precision.text()}, recall {s.recall.text()}")
    add(
        "Rule: both orders must give the same label (and, for SUBSUMED_BY, the same narrower "
        "record). Any disagreement is `uncertain`, thus DISTINCT, so it never merges."
    )

    ids = list(runs)
    if len(ids) >= 2:
        add("\n## Noise between runs")
        for other in ids[1:]:
            add(
                f"- `{ids[0]}` against `{other}`: {dict(scoring.noise(runs[ids[0]][0], runs[other][0]))}"
            )

    pos = classes["A"]
    best = scoring.best_case(pos, max(1, round(pos * 0.9)))
    add("\n## What these numbers cannot decide")
    add(f"- Even a perfect result has a wide interval on this sample: {best}.")
    add(
        "- So no result here can show precision of at least 0.95 at 95% confidence. It can show that "
        'the bar is missed. A pass means "not ruled out".'
    )
    add("- One labeller; the labels were made by hand from names, not from descriptions.")
    add(
        "- The 95 class C pairs are the pairs that the guard rejected at 0.92 or more. A merge that "
        "the guard accepts, and a pair below 0.92, are outside this sample."
    )

    add("\n## Per pair")
    head = (
        "| id | class | sim | type | name 1 | name 2 | desc | "
        + " | ".join(f"{rid} fwd | {rid} rev | {rid} label" for rid in ids)
        + " | expected |"
    )
    add(head)
    add("|" + " -- |" * (head.count("|") - 1))
    expected_text = {"A": "ALIAS_OF", "B": "SUBSUMED_BY", "C": "RELATED or DISTINCT", "D": "(none)"}
    for pid in sorted(gold):
        p = by_id[pid]
        desc = "both" if p.desc_a and p.desc_b else "one" if p.desc_a or p.desc_b else "none"
        cells = []
        for rid in ids:
            res = runs[rid][0][pid]
            mark = scoring.is_correct(gold[pid], res.label)
            cells += [
                res.forward.label,
                res.backward.label,
                res.label + ("" if mark is None else " ok" if mark else " WRONG"),
            ]
        add(
            f"| {pid} | {gold[pid]} | {sim[pid]} | {p.type} | {_cell(p.a)} | {_cell(p.b)} | {desc} | "
            + " | ".join(cells)
            + f" | {expected_text[gold[pid]]} |"
        )
    return "\n".join(out) + "\n"
