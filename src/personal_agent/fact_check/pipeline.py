"""The steps of the check of one answer (FRE-2011), with the model and the search injected.

The method is the one of the study of FRE-2009 (``docs/reference/FACT_CHECK.md``):

1. Split: the local model picks up to 3 statements (the main claim first), each with its exact quote.
2. A statement about the assistant itself is dropped.
3. For each statement: a query (local model), one search, the best passages (3 sites, then 3 more).
4. The decision judge reads passages 1 to 3. The rule of :mod:`~personal_agent.fact_check.rule` gives the
   verdict. The safe loop reads passages 4 to 6 only for a statement that is about to turn red.
5. For ``wrong`` and ``values_differ``: the chat judge looks for the sentence that decides. It never
   changes the verdict. Without a confirmed sentence the card shows the links alone.

Nothing here touches the database. Nothing here logs text. The caller counts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from importlib import resources
from typing import Protocol

from personal_agent.fact_check import passages as passage_tools
from personal_agent.fact_check.passages import Passage
from personal_agent.fact_check.plain import MAX_PLAIN_CHARS, clean_plain
from personal_agent.fact_check.quote import locate
from personal_agent.fact_check.rule import Limits, Reading, Verdict, needs_loop, supports, verdict

#: At most this many statements for one answer (the main claim and two more).
MAX_STATEMENTS = 3
#: The longest text that the model reads (the answer and the question), in characters.
MAX_ANSWER_CHARS = 16_000
MAX_QUESTION_CHARS = 2_000
#: The caps of the stored text.
MAX_STATEMENT_CHARS = 400
MAX_QUOTE_CHARS = 1_000
MAX_QUERY_CHARS = 120
MAX_FOUND_CHARS = MAX_PLAIN_CHARS
#: A statement with this probability or more of being private is not searched (the default of the setting).
DEFAULT_PRIVATE_AT = 0.3

_ASSISTANT = re.compile(
    r"\b(assistant|language model|modèle de langage|knowledge (cutoff|base|update)|"
    r"base de connaissances|training data|données d'entraînement|my knowledge|"
    r"ma connaissance)\b",
    re.IGNORECASE,
)


def _prompt(name: str) -> str:
    return resources.files("personal_agent.fact_check").joinpath("prompts", name).read_text("utf-8")


class Model(Protocol):
    """The local model: text and decisions."""

    def chat(self, system: str, user: str, *, max_tokens: int) -> Awaitable[str]:
        """Return the text of a chat answer."""
        ...

    def decide(self, passage: str, statement: str, today: str) -> Awaitable[Reading]:
        """Return the probabilities of the three choices for one passage."""
        ...

    def private(self, statement: str) -> Awaitable[float]:
        """Return the probability that the statement is about a private person or the user's own life."""
        ...


@dataclass(frozen=True)
class SearchResult:
    """What the search of one query returned.

    Attributes:
        hits: The hits: ``title``, ``url``, ``content`` and optional ``published_date``.
        cost_usd: The cost of the search.
        providers_ok: How many providers answered. 0 means that the search itself failed.
    """

    hits: Sequence[Mapping[str, str | None]]
    cost_usd: float
    providers_ok: int


class Search(Protocol):
    """The search of one query."""

    def __call__(self, query: str) -> Awaitable[SearchResult]:
        """Search the web once."""
        ...


class Budget(Protocol):
    """The limits of the searches: for one answer and for one user and day."""

    async def reserve(self) -> str | None:
        """Take one search. Return ``None`` when allowed, else ``search_limit`` or ``daily_limit``."""
        ...

    async def charge(self, usd: float) -> None:
        """Add the cost of the search that was made."""
        ...


class SearchUnavailableError(Exception):
    """Both search providers failed for a query."""


@dataclass(frozen=True)
class Statement:
    """One checkable statement of an answer.

    Attributes:
        statement: One short sentence with one fact.
        quote: The words of the answer that make the claim.
        main: Whether it is the main claim (the answer to the question itself).
    """

    statement: str
    quote: str
    main: bool


@dataclass(frozen=True)
class Source:
    """One source of an item.

    Attributes:
        title: The page title.
        url: The page link (http or https).
        site: The site of the page.
        stance: ``supports``, ``contradicts`` or ``unsettled``.
    """

    title: str
    url: str
    site: str
    stance: str

    def as_json(self) -> dict[str, str]:
        """Return the source for the API."""
        return {"title": self.title, "url": self.url, "site": self.site, "stance": self.stance}


@dataclass(frozen=True)
class ItemResult:
    """The result for one statement.

    Attributes:
        statement: The statement.
        quote: The quote of the model.
        span: ``(start, end)`` in UTF-16 units of the stored answer, or ``None``.
        main: Whether it is the main claim.
        verdict: The verdict.
        found: The deciding sentence of a source (``wrong`` and ``values_differ`` only), or ``None``.
        sources: The links.
    """

    statement: str
    quote: str
    span: tuple[int, int] | None
    main: bool
    verdict: Verdict
    found: str | None
    sources: tuple[Source, ...]


@dataclass
class Counts:
    """What one run did, for the log line. Never holds text."""

    statements: int = 0
    searches: int = 0
    judge_calls: int = 0
    chat_calls: int = 0
    loops: int = 0
    cost_usd: float = 0.0
    verdicts: dict[str, int] = field(default_factory=dict)
    reason: str = ""
    private: int = 0


def parse_split(raw: str, *, limit: int = MAX_STATEMENTS) -> list[Statement]:
    """Read the answer of the split prompt.

    Args:
        raw: The text of the model: a JSON object with ``main`` and ``facts``.
        limit: The most statements. The main claim comes first, then the facts in order.

    Returns:
        The statements. Empty when the text is not JSON or holds nothing to check.
    """
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match is None:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    entries: list[tuple[object, bool]] = [(data.get("main"), True)]
    facts = data.get("facts")
    entries += [(f, False) for f in facts] if isinstance(facts, list) else []
    out: list[Statement] = []
    seen: set[str] = set()
    for entry, is_main in entries:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("statement") or "").strip()
        quote = str(entry.get("quote") or "").strip()
        key = " ".join(text.split()).casefold()
        if not text or not quote or key in seen or _ASSISTANT.search(text):
            continue
        seen.add(key)
        out.append(
            Statement(text[:MAX_STATEMENT_CHARS], quote[:MAX_QUOTE_CHARS], is_main and not out)
        )
        if len(out) >= limit:
            break
    return out


async def split_answer(model: Model, question: str, answer: str) -> list[Statement]:
    """Pick the statements of an answer (step 1).

    Args:
        model: The local model.
        question: The question of the person.
        answer: The stored answer.

    Returns:
        Up to 3 statements. Empty when the answer holds nothing to check.
    """
    user = (
        f"<question>\n{question[:MAX_QUESTION_CHARS]}\n</question>\n\n"
        f"<answer>\n{answer[:MAX_ANSWER_CHARS]}\n</answer>"
    )
    raw = await model.chat(_prompt("split.txt"), user, max_tokens=1200)
    return parse_split(raw)


async def write_query(model: Model, statement: str) -> str:
    """Write the search query of a statement (step 3).

    Args:
        model: The local model.
        statement: The statement.

    Returns:
        One line of at most 120 characters, without quotation marks.
    """
    raw = await model.chat(_prompt("query.txt"), statement, max_tokens=60)
    line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    line = line.strip("\"'`“”").strip()[:MAX_QUERY_CHARS]
    return line or statement[:MAX_QUERY_CHARS]


def _norm(text: str) -> str:
    return re.sub(r"\W+", "", text.lower())


def _stance(reading: Reading, limits: Limits) -> str:
    if reading.contradicted >= limits.against:
        return "contradicts"
    if reading.supported >= limits.support:
        return "supports"
    return "unsettled"


def _source(passage: Passage, reading: Reading, limits: Limits) -> Source:
    return Source(passage.title, passage.url, passage.site, _stance(reading, limits))


def _chosen_sources(
    result: Verdict, chosen: Sequence[Passage], readings: Sequence[Reading], limits: Limits
) -> tuple[Source, ...]:
    """The links that go with a verdict: the passages that decided it, else the passages judged."""
    pairs = list(zip(chosen, readings, strict=False))
    if result in ("wrong", "values_differ"):
        deciding = [(p, r) for p, r in pairs if r.contradicted >= limits.against]
    elif result == "confirmed":
        deciding = [(p, r) for p, r in pairs if r.supported >= limits.support]
    else:
        deciding = pairs
    return tuple(_source(p, r, limits) for p, r in deciding)


async def _deciding_sentence(
    model: Model,
    statement: str,
    chosen: Sequence[Passage],
    readings: Sequence[Reading],
    counts: Counts,
    limits: Limits,
) -> str | None:
    """Ask the chat judge for the sentence that decides (step 5). It never changes the verdict.

    The quote is kept only when the chat judge says ``contradicted`` and the quote is found in the passage.
    """
    system = _prompt("judge_chat_system.txt")
    template = _prompt("judge_chat_user.txt")
    for passage, reading in zip(chosen, readings, strict=False):
        if reading.contradicted < limits.against:
            continue
        user = template.replace("{passage}", passage.text).replace("{statement}", statement)
        counts.chat_calls += 1
        raw = await model.chat(system, user, max_tokens=300)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match is None:
            continue
        try:
            data = json.loads(match.group(0))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("verdict") != "contradicted":
            continue
        quote = str(data.get("quote") or "").strip()
        if _norm(quote) and _norm(quote) in _norm(passage.text):
            plain = clean_plain(quote, MAX_FOUND_CHARS)
            return plain or None
    return None


async def check_statement(
    model: Model,
    search: Search,
    statement: Statement,
    answer: str,
    *,
    today: date,
    counts: Counts,
    limits: Limits,
) -> ItemResult:
    """Check one statement (steps 3 to 5).

    Args:
        model: The local model.
        search: The web search. The caller has taken the search from the budget.
        statement: The statement.
        answer: The stored answer, for the position of the quote.
        today: The date of today.
        counts: The counts of the run.
        limits: The thresholds of the judge.

    Returns:
        The item.

    Raises:
        SearchUnavailableError: Both search providers failed.
    """
    span = locate(answer, statement.quote)
    query = await write_query(model, statement.statement)
    found = await search(query)
    counts.searches += 1
    counts.cost_usd += found.cost_usd
    if found.providers_ok == 0:
        raise SearchUnavailableError("both providers failed")
    chosen = passage_tools.pick(found.hits, statement.statement, query, limit=6, today=today)
    first_passages = chosen[:3]
    first: list[Reading] = []
    for passage in first_passages:
        first.append(await model.decide(passage.text, statement.statement, today.isoformat()))
        counts.judge_calls += 1
    more: list[Reading] = []
    if needs_loop(statement.statement, first, limits):
        counts.loops += 1
        for passage in chosen[3:6]:
            more.append(await model.decide(passage.text, statement.statement, today.isoformat()))
            counts.judge_calls += 1
            if supports(more, limits):
                break
    result = verdict(statement.statement, first, more, limits)
    sentence: str | None = None
    if result in ("wrong", "values_differ"):
        sentence = await _deciding_sentence(
            model, statement.statement, first_passages, first, counts, limits
        )
    counts.verdicts[result] = counts.verdicts.get(result, 0) + 1
    return ItemResult(
        statement=statement.statement,
        quote=statement.quote,
        span=span,
        main=statement.main,
        verdict=result,
        found=sentence,
        sources=_chosen_sources(result, first_passages, first, limits),
    )


async def check_answer(
    model: Model,
    search: Search,
    budget: Budget,
    statements: Sequence[Statement],
    answer: str,
    counts: Counts,
    limits: Limits,
    *,
    today: date | None = None,
    on_item: Callable[[ItemResult], Awaitable[None]] | None = None,
    private_at: float | None = DEFAULT_PRIVATE_AT,
) -> list[ItemResult]:
    """Check each statement one after the other, inside the limits of the budget.

    The run stops at the first limit. The items that are finished stay. ``counts.reason`` says why it stopped:
    ``search_limit``, ``daily_limit`` or ``search_unavailable``.

    Args:
        model: The local model.
        search: The web search.
        budget: The search limits.
        statements: The statements (already split).
        answer: The stored answer.
        counts: The counts of the run.
        limits: The thresholds of the judge.
        today: The date of today. Defaults to the UTC date.
        on_item: Called with each finished item, so that a crash later in the run keeps what is done.
        private_at: The privacy guard. Before the query of a statement the local model says how likely it is
            about a private person or the user's own life. At this value or more the statement is dropped: no
            query, no search, nothing stored but ``counts.private``. ``None`` turns the guard off (a selection
            that the person confirmed). A model that does not answer raises, so no search follows.

    Returns:
        The items, in the order of the statements.
    """
    day = today or datetime.now(UTC).date()
    items: list[ItemResult] = []
    counts.statements = len(statements)
    for statement in statements:
        if private_at is not None and await model.private(statement.statement) >= private_at:
            counts.private += 1
            continue
        refused = await budget.reserve()
        if refused is not None:
            counts.reason = refused
            break

        async def metered(query: str) -> SearchResult:
            result = await search(query)
            await budget.charge(result.cost_usd)
            return result

        try:
            item = await check_statement(
                model, metered, statement, answer, today=day, counts=counts, limits=limits
            )
            items.append(item)
            if on_item is not None:
                await on_item(item)
        except SearchUnavailableError:
            counts.reason = "search_unavailable"
            break
    return items
