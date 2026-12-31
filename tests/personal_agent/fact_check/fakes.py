"""Fakes for the tests of the facts check: a model server and a search, with no network."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from personal_agent.fact_check.pipeline import SearchResult
from personal_agent.fact_check.rule import Reading

_MARK = re.compile(r"\[(?P<id>[\w.]+):p(?P<n>\d)\]")


def prompt_text(name: str) -> str:
    """Read a frozen prompt file."""
    return resources.files("personal_agent.fact_check").joinpath("prompts", name).read_text("utf-8")


@dataclass
class FakeModel:
    """A model server that answers from a table.

    Attributes:
        split: The JSON text that the split call returns (or a function of the answer).
        listing: The JSON text that the list call returns, or a function of the user message. ``None``: the
            text of ``split`` (it has no relevance, so each statement reads ``act``).
        dedupe: The JSON text that the dedupe call returns.
        query: The query that the query call returns.
        probs: ``{(case_id, passage_number): (supported, contradicted, not_settled)}`` for the judge. A passage
            with no entry reads ``not_settled``.
        chat_verdict: What the chat judge says about a passage: ``contradicted`` or ``not_settled``.
        chat_quote: The quote of the chat judge. ``None`` means the first sentence of the passage text.
        raise_on_decide: When set, ``decide`` raises it on the n-th call.
    """

    split: str = '{"main": null, "facts": []}'
    listing: str | Callable[[str], str] | None = None
    dedupe: str = '{"same": []}'
    query: str = "invented query words"
    probs: Mapping[tuple[str, int], tuple[float, float, float]] = field(default_factory=dict)
    chat_verdict: str = "contradicted"
    chat_quote: str | None = None
    raise_on_decide: tuple[int, Exception] | None = None
    private_words: tuple[str, ...] = ()
    private_error: Exception | None = None
    privates: list[str] = field(default_factory=list)
    on_first_decide: Any = None
    chats: list[tuple[str, str]] = field(default_factory=list)
    decisions: list[tuple[str, str]] = field(default_factory=list)
    events: list[str] | None = None

    async def chat(self, system: str, user: str, *, max_tokens: int) -> str:
        """Answer the split, the query and the chat judge, and note the call."""
        self.chats.append((system, user))
        if system == prompt_text("split.txt"):
            return self.split
        if system == prompt_text("list.txt"):
            listing = self.split if self.listing is None else self.listing
            return listing(user) if callable(listing) else listing
        if system == prompt_text("dedupe.txt"):
            return self.dedupe
        if system == prompt_text("query.txt"):
            return self.query
        quote = self.chat_quote
        if quote is None:
            body = user.split("<passage>\n", 1)[1].split("\n</passage>", 1)[0]
            quote = (
                "Invented text of page"
                + body.split("Invented text of page", 1)[1].split(".")[0]
                + "."
            )
        return json.dumps({"quote": quote, "verdict": self.chat_verdict})

    async def private(self, statement: str) -> float:
        """Say 0.9 for a statement that holds one of ``private_words`` and 0.02 for any other."""
        self.privates.append(statement)
        if self.private_error is not None:
            raise self.private_error
        return 0.9 if any(w in statement.lower() for w in self.private_words) else 0.02

    async def decide(self, passage: str, statement: str) -> Reading:
        """Return the stored probabilities of the passage that the marker names."""
        self.decisions.append((passage, statement))
        if self.events is not None:
            self.events.append("first")
        if self.on_first_decide is not None and len(self.decisions) == 1:
            await self.on_first_decide()
        if self.raise_on_decide and len(self.decisions) == self.raise_on_decide[0]:
            raise self.raise_on_decide[1]
        found = _MARK.search(passage)
        key = (found["id"], int(found["n"])) if found else ("", 0)
        return Reading(*self.probs.get(key, (0.0, 0.0, 1.0)))


@dataclass
class FakeJudge:
    """A further decision judge that answers from a table, like the judge of :class:`FakeModel`.

    Attributes:
        probs: ``{(case_id, passage_number): (supported, contradicted, not_settled)}``. A passage with no entry
            reads ``not_settled``.
        error: Raised on the call number ``error_at`` (1 is the first call) and on every call after it.
        error_at: See ``error``.
        calls: The passages and statements that came in.
        events: A log that the first judge of :class:`FakeModel` shares, to check the order of the calls.
        label: What this judge writes to ``events``.
        delay_s: Seconds that each call takes, to check the time of an item.
    """

    probs: Mapping[tuple[str, int], tuple[float, float, float]] = field(default_factory=dict)
    error: Exception | None = None
    error_at: int = 1
    calls: list[tuple[str, str]] = field(default_factory=list)
    events: list[str] | None = None
    label: str = "further"
    delay_s: float = 0.0

    async def decide(self, passage: str, statement: str) -> Reading:
        """Return the stored probabilities of the passage that the marker names."""
        self.calls.append((passage, statement))
        if self.events is not None:
            self.events.append(self.label)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None and len(self.calls) >= self.error_at:
            raise self.error
        found = _MARK.search(passage)
        key = (found["id"], int(found["n"])) if found else ("", 0)
        return Reading(*self.probs.get(key, (0.0, 0.0, 1.0)))


@dataclass
class FakeSearch:
    """A search that returns six invented pages for each query, one site each.

    Attributes:
        case_id: The id in the marker of each page.
        statement: The words of the statement, so that the pages match.
        cost_usd: The cost of one search.
        providers_ok: How many providers answered.
        queries: The queries that came in.
        extra: Text added to the content of every page (for the injection test).
    """

    case_id: str
    statement: str
    cost_usd: float = 0.012
    providers_ok: int = 2
    pages: int = 6
    queries: list[str] = field(default_factory=list)
    extra: str = ""

    async def __call__(self, query: str) -> SearchResult:
        """Return the invented pages."""
        self.queries.append(query)
        hits = [
            {
                "title": f"Invented page {n}",
                "url": f"https://site{n}-{self.case_id.replace('.', '')}.org/page",
                "content": f"[{self.case_id}:p{n}] {self.statement} Invented text of page {n}. {self.extra}",
                "published_date": None,
            }
            for n in range(1, self.pages + 1)
        ]
        return SearchResult(hits=hits, cost_usd=self.cost_usd, providers_ok=self.providers_ok)


@dataclass
class FakeBudget:
    """A budget of a fixed number of searches."""

    allowed: int = 3
    reason: str = "search_limit"
    spent: float = 0.0
    reserved: int = 0

    async def reserve(self) -> str | None:
        """Take one search or refuse."""
        if self.reserved >= self.allowed:
            return self.reason
        self.reserved += 1
        return None

    async def charge(self, usd: float) -> None:
        """Add a cost."""
        self.spent += usd
