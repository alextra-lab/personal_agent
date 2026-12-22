"""FRE-1922: score the adjudicator on the labelled pairs, and check the scorer itself.

The bar is ADR-0114 AC-2: pair precision for ``ALIAS_OF`` at least 0.95 and recall at least 0.90.
Class A pairs are the positives and class C pairs are the negatives. Class B pairs (narrower
referents) are reported next to the bar: each one that comes back ``ALIAS_OF`` is a wrong merge.
Class D (one ambiguous pair) is reported and counted nowhere.

A label counts as a merge only when it is ``ALIAS_OF``. ``uncertain`` counts as ``DISTINCT``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from scripts.eval.fre1537.score import wilson
from scripts.eval.fre1922.adjudicator import Combined, Verdict

PRECISION_BAR = 0.95
RECALL_BAR = 0.90
#: The labels that class C may take. ``uncertain`` is ``DISTINCT``.
_NOT_A_MERGE: frozenset[str] = frozenset({"RELATED", "DISTINCT", "uncertain"})
EXPECTED: Mapping[str, frozenset[str]] = {
    "A": frozenset({"ALIAS_OF"}),
    "B": frozenset({"SUBSUMED_BY"}),
    "C": _NOT_A_MERGE,
}


def is_correct(cls: str, label: str) -> bool | None:
    """Say whether a combined label is the expected one for a class (None: the class has none)."""
    expected = EXPECTED.get(cls)
    return None if expected is None else label in expected


@dataclass(frozen=True)
class Rate:
    """A rate with its 95% Wilson interval."""

    k: int
    n: int

    @property
    def value(self) -> float | None:
        """The point estimate, or None when n is 0."""
        return self.k / self.n if self.n else None

    @property
    def interval(self) -> tuple[float, float]:
        """The 95% Wilson interval."""
        return wilson(self.k, self.n)

    def text(self) -> str:
        """Format as ``k/n = 0.xxx (lo to hi)``."""
        if not self.n:
            return f"{self.k}/{self.n} = n/a"
        lo, hi = self.interval
        return f"{self.k}/{self.n} = {self.k / self.n:.3f} (95% CI {lo:.3f} to {hi:.3f})"


@dataclass(frozen=True)
class RunScore:
    """The numbers of one run (one label per pair, both orders already combined).

    Attributes:
        precision: ``ALIAS_OF`` precision on classes A and C: the bar.
        recall: ``ALIAS_OF`` recall on class A: the bar.
        strict_precision: Precision when each class B pair that merged also counts as wrong.
        b_labels: Counts of the labels that the class B pairs received.
        wrong_merges: Pair ids of class B, C and D pairs that came back ``ALIAS_OF``.
        d_label: The label of the class D pair, or None.
        agreement: Pairs whose two orders gave the same label, per class (agreed, total).
    """

    precision: Rate
    recall: Rate
    strict_precision: Rate
    b_labels: Mapping[str, int]
    wrong_merges: tuple[str, ...]
    d_label: str | None
    agreement: Mapping[str, tuple[int, int]]

    def meets_bar(self) -> bool:
        """Whether both bars hold at the point estimate."""
        p, r = self.precision.value, self.recall.value
        return p is not None and r is not None and p >= PRECISION_BAR and r >= RECALL_BAR


def score_run(gold: Mapping[str, str], combined: Mapping[str, Combined]) -> RunScore:
    """Score one run.

    Args:
        gold: Pair id to class (``A``, ``B``, ``C`` or ``D``).
        combined: Pair id to the combined label of the run.

    Returns:
        The run's numbers.
    """
    tp = fp_c = fp_other = n_a = 0
    b_labels: Counter[str] = Counter()
    wrong: list[str] = []
    d_label: str | None = None
    agree: dict[str, list[int]] = {}
    for pair_id, cls in sorted(gold.items()):
        result = combined[pair_id]
        merged = result.label == "ALIAS_OF"
        tally = agree.setdefault(cls, [0, 0])
        tally[0] += int(result.agreed)
        tally[1] += 1
        if cls == "A":
            n_a += 1
            tp += merged
        elif cls == "C":
            fp_c += merged
        elif cls == "B":
            b_labels[result.label] += 1
        elif cls == "D":
            d_label = result.label
        if merged and cls != "A":
            wrong.append(pair_id)
            if cls != "C":
                fp_other += 1
    return RunScore(
        precision=Rate(tp, tp + fp_c),
        recall=Rate(tp, n_a),
        strict_precision=Rate(tp, tp + fp_c + fp_other),
        b_labels=dict(b_labels),
        wrong_merges=tuple(wrong),
        d_label=d_label,
        agreement={cls: (a, t) for cls, (a, t) in agree.items()},
    )


def order_sensitivity(combined: Mapping[str, Combined]) -> Mapping[str, int]:
    """Count how the two orders of a run relate.

    Args:
        combined: Pair id to the combined label.

    Returns:
        ``pairs``, ``label_differs`` (the two raw labels differ), ``not_agreed`` (they differ, or
        a ``SUBSUMED_BY`` pair names two different narrower records), and ``merge_lost`` (a
        single order says ``ALIAS_OF`` and the combined label does not).
    """
    differs = sum(c.forward.label != c.backward.label for c in combined.values())
    not_agreed = sum(not c.agreed for c in combined.values())
    lost = sum(
        (c.forward.label == "ALIAS_OF" or c.backward.label == "ALIAS_OF") and c.label != "ALIAS_OF"
        for c in combined.values()
    )
    return {
        "pairs": len(combined),
        "label_differs": differs,
        "not_agreed": not_agreed,
        "merge_lost": lost,
    }


def single_order_scores(
    gold: Mapping[str, str], combined: Mapping[str, Combined]
) -> Mapping[str, RunScore]:
    """Score the same run with one order only, to show what the second order changes."""
    out: dict[str, RunScore] = {}
    for name, reverse in (("stored order", False), ("reversed order", True)):
        picked: dict[str, Combined] = {}
        for pair_id, c in combined.items():
            verdict: Verdict = c.backward if reverse else c.forward
            picked[pair_id] = Combined(verdict.label, True, c.forward, c.backward)
        out[name] = score_run(gold, picked)
    return out


def noise(first: Mapping[str, Combined], second: Mapping[str, Combined]) -> Mapping[str, int]:
    """Compare two runs of the same set.

    Args:
        first: Pair id to combined label, run 1.
        second: Pair id to combined label, run 2.

    Returns:
        ``calls`` and ``call_flips`` (a single order whose raw label differs between the runs),
        ``pairs`` and ``pair_flips`` (the combined label differs), ``merge_flips`` (the merge
        decision differs).
    """
    calls = call_flips = pair_flips = merge_flips = 0
    for pair_id, a in first.items():
        b = second[pair_id]
        for x, y in ((a.forward, b.forward), (a.backward, b.backward)):
            calls += 1
            call_flips += x.label != y.label
        pair_flips += a.label != b.label
        merge_flips += (a.label == "ALIAS_OF") != (b.label == "ALIAS_OF")
    return {
        "calls": calls,
        "call_flips": call_flips,
        "pairs": len(first),
        "pair_flips": pair_flips,
        "merge_flips": merge_flips,
    }


def best_case(n_positives: int, n_predicted: int) -> Mapping[str, tuple[float, float]]:
    """Give the 95% interval of a perfect result, to show what the sample can decide.

    Args:
        n_positives: The number of class A pairs.
        n_predicted: A plausible number of pairs that the adjudicator merges.

    Returns:
        The interval of recall with all positives found, of precision with no wrong merge, and
        of recall with one positive missed.
    """
    return {
        "recall, all found": wilson(n_positives, n_positives),
        "recall, one missed": wilson(n_positives - 1, n_positives),
        "precision, no wrong merge": wilson(n_predicted, n_predicted),
    }


# ── the check of the scorer (AC-2) ────────────────────────────────────────────

#: The class that a seeded pair takes when its written label is right. A label of class C is
#: any label that is not a merge and not ``SUBSUMED_BY``.
_SEEDED_CLASS: Mapping[str, str] = {
    "ALIAS_OF": "A",
    "SUBSUMED_BY": "B",
    "RELATED": "C",
    "DISTINCT": "C",
    "uncertain": "C",
}
#: The deliberately wrong class of the same pair. A merge becomes a class C pair, and every other
#: pair becomes a class A pair, so the scorer must report no pair as correct.
_WRONG_CLASS: Mapping[str, str] = {
    "ALIAS_OF": "C",
    "SUBSUMED_BY": "A",
    "RELATED": "A",
    "DISTINCT": "A",
    "uncertain": "A",
}


@dataclass(frozen=True)
class SeededResult:
    """The seeded check of the scorer (ADR-0114 AC-2 style: the check can fail).

    Five pairs carry their expected label in the description. The same combined labels are
    scored twice with :func:`score_run` and :func:`is_correct`: against the right classes, where
    the scorer must report every pair correct, and against deliberately wrong classes, where it
    must report every pair wrong.

    Attributes:
        written: Pair id to the label written into the description.
        got: Pair id to the combined label that came back.
        exact: How many pairs came back with exactly the written label.
        correct_right: How many the scorer counts correct against the right classes.
        correct_wrong: How many the scorer counts correct against the wrong classes.
        score_right: The run score against the right classes.
        score_wrong: The run score against the wrong classes.
    """

    written: Mapping[str, str]
    got: Mapping[str, Combined]
    exact: int
    correct_right: int
    correct_wrong: int
    score_right: RunScore
    score_wrong: RunScore

    @property
    def scorer_ok(self) -> bool:
        """True when the scorer counts the right classes correct and the wrong ones wrong."""
        n = len(self.written)
        return (
            self.correct_right == self.exact == n
            and self.correct_wrong == 0
            and self.score_right.meets_bar()
            and self.score_wrong.precision.value == 0.0
            and self.score_wrong.recall.value == 0.0
            and len(self.score_wrong.wrong_merges)
            == sum(v == "ALIAS_OF" for v in self.written.values())
        )


def seeded_check(written: Mapping[str, str], got: Mapping[str, Combined]) -> SeededResult:
    """Score the seeded pairs against the right classes and against wrong ones.

    Args:
        written: Pair id to the label written into the description.
        got: Pair id to the combined label that came back.

    Returns:
        The result.
    """
    right = {p: _SEEDED_CLASS[label] for p, label in written.items()}
    wrong = {p: _WRONG_CLASS[label] for p, label in written.items()}
    return SeededResult(
        written=written,
        got=got,
        exact=sum(got[p].label == written[p] for p in written),
        correct_right=sum(bool(is_correct(right[p], got[p].label)) for p in written),
        correct_wrong=sum(bool(is_correct(wrong[p], got[p].label)) for p in written),
        score_right=score_run(right, got),
        score_wrong=score_run(wrong, got),
    )
