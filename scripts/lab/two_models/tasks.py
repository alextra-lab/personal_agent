"""Tasks and the answer key of driver 1 (FRE-2040).

A task holds a request, numbered search entries and a key. The key lives in the scenario
folder, outside the folders of the models. The four sets are ``practice`` (both models see
entries, misses and right values), ``check`` (totals only), ``exam_a`` and ``exam_b``
(nobody until the end).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from scripts.lab.core.score import Pattern
from scripts.lab.two_models import texts

TaskSet = Literal["practice", "check", "exam_a", "exam_b"]
MAX_ENTRY_CHARS = 2000


class Entry(BaseModel):
    """One search entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = Field(ge=1)
    text: str = Field(max_length=MAX_ENTRY_CHARS)


class Key(BaseModel):
    """The answer key of a task.

    Attributes:
        facts: The key facts as patterns, each with good and bad samples.
        key_sentences: Sentences that the essence should keep (study and writing tasks too).
        false_claims: Regular expressions for claims that are false in the pages.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    facts: tuple[Pattern, ...]
    key_sentences: tuple[str, ...] = ()
    false_claims: tuple[str, ...] = ()


class Task(BaseModel):
    """One task of a set."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    set: TaskSet
    kind: Literal["fact", "study", "write"]
    request: str
    entries: tuple[Entry, ...]
    short_entries: tuple[Entry, ...] | None = None
    key: Key

    @model_validator(mode="after")
    def _numbered(self) -> Task:
        numbers = [e.n for e in self.entries]
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError(f"task {self.id}: entries must be numbered 1..n in order")
        return self

    def entries_text(self, entries: tuple[Entry, ...] | None = None) -> str:
        """Render entries as ``[n] text`` lines.

        Args:
            entries: The entries to show. ``None`` means all entries of the task. An empty
                tuple means none, and it never falls back to all.
        """
        chosen = self.entries if entries is None else entries
        if not chosen:
            return texts.NO_ENTRIES
        return "\n".join(f"[{e.n}] {e.text}" for e in chosen)

    def pages_text(self) -> str:
        """Return every text of the task that a quote or a value may come from."""
        return self.request + "\n" + "\n".join(e.text for e in self.entries)
