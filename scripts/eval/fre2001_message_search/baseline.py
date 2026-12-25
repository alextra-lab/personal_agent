"""The plain word ranking of the study of FRE-1986 (stage 3), kept as the baseline of FRE-2001.

It cuts every message into pieces of 1,100 characters, ranks ALL pieces of the store for a
question with BM25 (the word statistics of the whole store), and fills 11,000 characters. The
code is the study's own (``chunks_offline.py``, ``story.py``), apart from names and types. The
tokenizer reads ``a-z`` only: it is the instrument of the study, and it stays as it was.
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Sequence

STOP = set(
    "the a an of to in is are was were be how what which who when where do does did i you my me it "
    "its on at for with and or that this from by as many much will would after before have has not "
    "one give".split()
)
LIMIT = 11_000


def tok(s: str) -> list[str]:
    """Split a text into the words of the study."""
    return [
        re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 4 and w.isalpha() else w
        for w in re.findall(r"[a-z]+|\d+(?:[.,]\d+)*", s.lower())
        if w not in STOP
    ]


def pieces(text: str, size: int) -> list[str]:
    """Cut a text into pieces of about ``size`` characters (the study's cut)."""
    out: list[str] = []
    cur = ""
    for line in re.split(r"(?<=[.!?])\s+|\n", text):
        if cur and len(cur) + len(line) > size:
            out.append(cur)
            cur = cur[-min(120, size // 4) :]
        cur += " " + line
    return [*out, cur] if cur.strip() else out


class Index:
    """BM25 statistics of a list of pieces, built once and used for every question."""

    def __init__(self, texts: Sequence[str]) -> None:
        """Count the words of every piece."""
        self.texts = list(texts)
        self.docs = [collections.Counter(tok(p)) for p in self.texts]
        self.n = len(self.docs)
        self.avg = sum(sum(x.values()) for x in self.docs) / self.n
        self.df = collections.Counter(w for x in self.docs for w in x)
        self.lengths = [sum(x.values()) for x in self.docs]

    def rank(self, q: str) -> list[int]:
        """Return the indexes of the pieces, best first."""
        words = set(tok(q))
        scores = []
        for x, length in zip(self.docs, self.lengths, strict=True):
            scores.append(
                sum(
                    math.log(1 + (self.n - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    * x[w]
                    * 2.2
                    / (x[w] + 1.2 * (0.25 + 0.75 * length / self.avg))
                    for w in words
                    if w in x
                )
            )
        return sorted(range(self.n), key=lambda i: -scores[i])

    def find(self, q: str) -> list[int]:
        """Return the indexes of the pieces that fill the 11,000 characters, best first."""
        best: list[int] = []
        used = 0
        for k in self.rank(q):
            if used + len(self.texts[k]) > LIMIT:
                break
            best.append(k)
            used += len(self.texts[k]) + 5
        return best
