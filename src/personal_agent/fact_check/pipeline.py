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
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from importlib import resources
from typing import Literal, Protocol

from personal_agent.fact_check import passages as passage_tools
from personal_agent.fact_check.passages import Passage
from personal_agent.fact_check.plain import MAX_PLAIN_CHARS, clean_plain
from personal_agent.fact_check.quote import locate
from personal_agent.fact_check.rule import Limits, Reading, Verdict, needs_loop, supports, verdict
from personal_agent.fact_check.slm import ModelUnavailableError

#: At most this many statements for a selection ("Check this") and for the old split (the main claim and two more).
MAX_STATEMENTS = 3
#: The number of statements that one round checks (FRE-2031).
ROUND_SIZE = 3
#: The cap of a short answer, and how many more an answer gets for each ``CHARS_PER_EXTRA`` characters.
MIN_CAP = 3
CHARS_PER_EXTRA = 1_000
#: An answer up to this long is listed in one call. A longer one is cut into sections of at most ``SECTION_CHARS``.
SHORT_CHARS = 3_500
SECTION_CHARS = 3_000
#: Two statements with at least this share of the same words (and the same numbers) are one statement.
DUPLICATE_SHARE = 0.85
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
#: The name of the judge in the stored result when the caller gives none (the runner gives the catalog key).
DEFAULT_JUDGE_NAME = "judge"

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

    def decide(self, passage: str, statement: str) -> Awaitable[Reading]:
        """Return the probabilities of the three choices for one passage."""
        ...

    def private(self, statement: str) -> Awaitable[float]:
        """Return the probability that the statement is about a private person or the user's own life."""
        ...


class Judge(Protocol):
    """A decision judge: the probabilities of the three choices for one passage."""

    def decide(self, passage: str, statement: str) -> Awaitable[Reading]:
        """Return the probabilities of the three choices for one passage."""
        ...


@dataclass(frozen=True)
class FurtherJudge:
    """A further judge of the trial (FRE-2011, FRE-2023): it reads the same passages after the main judge.

    Its verdict is stored with the item and never decides it. The main judge alone does.

    Attributes:
        judge: The judge.
        name: The key of its deployment, stored with each item.
        limits: Its own thresholds.
    """

    judge: Judge
    name: str
    limits: Limits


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


#: How much the answer depends on a statement, most relevant first (FRE-2031). ``core``: the main point depends
#: on it. ``act``: the person would act on it or repeat it. ``detail``: it changes little.
Relevance = Literal["core", "act", "detail"]
RELEVANCE_LEVELS: tuple[Relevance, ...] = ("core", "act", "detail")


def relevance_rank(level: Relevance) -> int:
    """Return the place of a level in the order of relevance: 0 for ``core``, the most relevant."""
    return RELEVANCE_LEVELS.index(level)


@dataclass(frozen=True)
class Statement:
    """One checkable statement of an answer.

    Attributes:
        statement: One short sentence with one fact.
        quote: The words of the answer that make the claim.
        main: Whether it is the main claim (the answer to the question itself).
        relevance: How much the answer depends on it, or ``None`` for a selection and for the old split.
    """

    statement: str
    quote: str
    main: bool
    relevance: Relevance | None = None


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
class JudgeRun:
    """What one judge read for one statement, and what it decided alone.

    Attributes:
        name: The key of the deployment of the judge.
        limits: The thresholds that the judge used.
        first: Its readings of the passages 1 to 3.
        more: Its readings of the passages 4 to 6 (the safe loop; empty when it did not run).
        verdict: The verdict of this judge alone.
    """

    name: str
    limits: Limits
    first: tuple[Reading, ...]
    more: tuple[Reading, ...]
    verdict: Verdict

    def as_json(self) -> dict[str, str]:
        """Return the entry of the item for the API: the judge and its own verdict, no probabilities."""
        return {"name": self.name, "verdict": self.verdict}

    def stored(self) -> dict[str, object]:
        """Return the entry for the database column: verdict, thresholds and probabilities. No text."""

        def rows(readings: Sequence[Reading]) -> list[list[float]]:
            return [
                [round(r.supported, 4), round(r.contradicted, 4), round(r.not_settled, 4)]
                for r in readings
            ]

        return {
            "name": self.name,
            "verdict": self.verdict,
            "against": self.limits.against,
            "for": self.limits.support,
            "readings": rows(self.first),
            "more": rows(self.more),
        }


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
        judges: What each judge read and decided alone, the main judge first. Only the main judge decides the item.
        relevance: The relevance of the statement, or ``None``.
        cost_usd: The cost of the search of this statement.
        seconds: The time that this statement took (query, search, judges, deciding sentence).
    """

    statement: str
    quote: str
    span: tuple[int, int] | None
    main: bool
    verdict: Verdict
    found: str | None
    sources: tuple[Source, ...]
    judges: tuple[JudgeRun, ...] = ()
    relevance: Relevance | None = None
    cost_usd: float = 0.0
    seconds: float = 0.0


@dataclass
class FurtherCount:
    """What one further judge did in a run.

    Attributes:
        calls: The decision calls that it made.
        items: The statements that it read to the end.
        down: The reason code of the failure that ended its pass, or an empty string.
    """

    calls: int = 0
    items: int = 0
    down: str = ""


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
    off_quote: int = 0
    dropped: list[Statement] = field(default_factory=list)
    further: dict[str, FurtherCount] = field(default_factory=dict)


def _level(value: object) -> Relevance:
    """Read the relevance of a model entry. A missing or unknown word reads ``act``."""
    text = str(value or "").strip().lower()
    return next((level for level in RELEVANCE_LEVELS if level == text), "act")


def parse_split(
    raw: str, *, limit: int = MAX_STATEMENTS, relevance: bool = False, main: bool = True
) -> list[Statement]:
    """Read the answer of the split prompt or of the list prompt.

    Args:
        raw: The text of the model: a JSON object with ``main`` and ``facts``.
        limit: The most statements. The main claim comes first, then the facts in order.
        relevance: Read ``relevance`` of each entry (the list prompt). The split prompt has none.
        main: ``False`` for a later part of a long answer: an entry under ``main`` counts as a plain fact.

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
    entries: list[tuple[object, bool]] = [(data.get("main"), main)]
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
            Statement(
                text[:MAX_STATEMENT_CHARS],
                quote[:MAX_QUOTE_CHARS],
                is_main and not out,
                _level(entry.get("relevance")) if relevance else None,
            )
        )
        if len(out) >= limit:
            break
    return out


async def split_answer(model: Model, question: str, answer: str) -> list[Statement]:
    """Pick the statements of an answer (step 1).

    Used for a selection ("Check this"). The check of a whole answer uses :func:`list_statements`.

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


def statement_cap(chars: int, ceiling: int) -> int:
    """Return how many statements (and so searches) one answer gets (FRE-2031).

    3 for a short answer, one more for about each 1,000 characters, and never more than ``ceiling``
    (the setting ``fact_check_searches_per_answer``, at most 12). The cost of one answer never passes
    this number times the price of one search.

    Args:
        chars: The length of the stored answer in characters.
        ceiling: The most statements for one answer.

    Returns:
        The cap, at least 1.
    """
    return max(1, min(ceiling, MIN_CAP + chars // CHARS_PER_EXTRA))


def split_sections(answer: str) -> list[str]:
    """Cut a long answer into sections of at most ``SECTION_CHARS`` characters, for the list of statements.

    A short answer is one section. A longer one is cut at blank lines, so that a paragraph and its heading stay
    whole; a paragraph that is longer than a section is cut after a sentence. Every section is a piece of the
    answer as it is stored, so that a quote is found in it.

    Args:
        answer: The stored answer. Only its first ``MAX_ANSWER_CHARS`` characters are read.

    Returns:
        The sections, in order. Empty only for an empty answer.
    """
    text = answer[:MAX_ANSWER_CHARS]
    if len(text) <= SHORT_CHARS:
        return [text] if text.strip() else []
    pieces: list[tuple[int, int]] = []
    start = 0
    for gap in re.finditer(r"\n{2,}", text):
        pieces.append((start, gap.start()))
        start = gap.end()
    pieces.append((start, len(text)))
    cut: list[tuple[int, int]] = []
    for lo, hi in pieces:
        while hi - lo > SECTION_CHARS:
            window = text[lo : lo + SECTION_CHARS]
            stop = max(window.rfind(". "), window.rfind(".\n"), window.rfind("\n"))
            at = lo + (stop + 1 if stop > SECTION_CHARS // 2 else SECTION_CHARS)
            cut.append((lo, at))
            lo = at
        if hi > lo:
            cut.append((lo, hi))
    sections: list[str] = []
    first = last = None
    for lo, hi in cut:
        if first is not None and hi - first > SECTION_CHARS:
            sections.append(text[first:last])
            first = None
        if first is None:
            first = lo
        last = hi
    if first is not None:
        sections.append(text[first:last])
    return [section for section in sections if section.strip()]


_NUMBER_WORDS = {
    word: str(n)
    for n, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen twenty".split()
    )
}


_STOP_WORDS = frozenset(
    "the and was were that with for from has have are its this these those which who into about than".split()
)


def _words(text: str) -> frozenset[str]:
    """The words of a statement without stop words, with the number words as digits ("sixteen" is "16")."""
    found = (_NUMBER_WORDS.get(w, w) for w in re.findall(r"\w+", text.casefold()))
    return frozenset(w for w in found if (len(w) > 2 and w not in _STOP_WORDS) or w.isdigit())


def _same(a: Statement, b: Statement) -> bool:
    """Tell in code whether two statements say the same fact: the same quote, or the same words and numbers.

    It is strict on purpose: "the first claim stands" and "the second claim stands" are two statements. A fact
    in other words is found by the dedupe call of :func:`list_statements`.
    """
    if _norm(a.quote) == _norm(b.quote):
        return True
    wa, wb = _words(a.statement), _words(b.statement)
    if not wa or not wb or {w for w in wa if w.isdigit()} != {w for w in wb if w.isdigit()}:
        return False
    return len(wa & wb) / len(wa | wb) >= DUPLICATE_SHARE


def _merge(kept: list[Statement], twin: int, other: Statement) -> None:
    """Fold ``other`` into ``kept[twin]``: the text of the first stays, the higher relevance and the main flag win."""
    first = kept[twin]
    best = min((x.relevance or "act" for x in (first, other)), key=relevance_rank)
    kept[twin] = Statement(first.statement, first.quote, first.main or other.main, best)


def unique_statements(parts: Sequence[Sequence[Statement]]) -> list[Statement]:
    """Put the statements of the sections in one list and drop the ones that say the same (words and figures)."""
    kept: list[Statement] = []
    for part in parts:
        for statement in part:
            twin = next((i for i, k in enumerate(kept) if _same(k, statement)), None)
            if twin is None:
                kept.append(statement)
            else:
                _merge(kept, twin, statement)
    return kept


def parse_same(raw: str, count: int) -> list[list[int]]:
    """Read the groups of the dedupe prompt: lists of 1-based numbers of statements that are the same fact.

    Args:
        raw: The text of the model: a JSON object with ``same``.
        count: How many statements the list holds. A number out of range ends its group.

    Returns:
        The groups of at least two valid numbers, each in order, with no number twice. Empty when the text is
        not JSON.
    """
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match is None:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    groups = data.get("same") if isinstance(data, dict) else None
    out: list[list[int]] = []
    used: set[int] = set()
    for group in groups if isinstance(groups, list) else []:
        numbers = sorted(
            {n for n in group if isinstance(n, int) and 1 <= n <= count and n not in used}
            if isinstance(group, list)
            else set()
        )
        if len(numbers) >= 2:
            out.append(numbers)
            used.update(numbers)
    return out


def apply_same(statements: Sequence[Statement], groups: Sequence[Sequence[int]]) -> list[Statement]:
    """Drop the statements that the model found to say the same as an earlier one.

    The first of a group stays and takes the highest relevance of the group. A group of more than half of
    the list is not believed and changes nothing.
    """
    kept = list(statements)
    gone: set[int] = set()
    for group in groups:
        indexes = [n - 1 for n in group]
        if len(indexes) > len(kept) // 2:
            continue
        for other in indexes[1:]:
            _merge(kept, indexes[0], kept[other])
            gone.add(other)
    return [s for i, s in enumerate(kept) if i not in gone]


def order_statements(statements: Sequence[Statement], answer: str) -> list[Statement]:
    """Order a list for the rounds: the main claim first, then by relevance, then by place in the answer.

    A statement with no relevance reads ``act``. Only one statement keeps the main flag.
    """
    head = [s for s in statements if s.main][:1]
    rest = [s for s in statements if s not in head]

    def place(s: Statement) -> int:
        found = locate(answer, s.quote)
        return found[0] if found is not None else len(answer)

    rest.sort(key=lambda s: (relevance_rank(s.relevance or "act"), place(s)))
    return [*head, *(Statement(s.statement, s.quote, False, s.relevance or "act") for s in rest)]


def merge_lists(parts: Sequence[Sequence[Statement]], answer: str) -> list[Statement]:
    """Make one list from the lists of the sections: no duplicate of words, the most relevant first."""
    return order_statements(unique_statements(parts), answer)


async def list_statements(model: Model, question: str, answer: str) -> list[Statement]:
    """List the statements of a whole answer, the most relevant first (FRE-2031).

    One call for a short answer. For a long one, one call for each section, and then one list without
    duplicates: the same words are found in code, and one more call finds the same fact in other words. The
    model has no thinking and every call waits while a chat turn runs.

    Args:
        model: The local model.
        question: The question of the person.
        answer: The stored answer.

    Returns:
        The statements: the main claim first when there is one, then by relevance. Empty when the answer holds
        nothing to check.
    """
    sections = split_sections(answer)
    parts: list[list[Statement]] = []
    for index, section in enumerate(sections, start=1):
        note = f"<part>{index} of {len(sections)}</part>\n\n" if len(sections) > 1 else ""
        user = (
            f"<question>\n{question[:MAX_QUESTION_CHARS]}\n</question>\n\n"
            f"{note}<answer>\n{section}\n</answer>"
        )
        raw = await model.chat(_prompt("list.txt"), user, max_tokens=2000)
        parts.append(parse_split(raw, limit=9, relevance=True, main=index == 1))
    merged = unique_statements(parts)
    if len(sections) > 1 and len(merged) > 1:
        numbered = "\n".join(f"{n}. {s.statement}" for n, s in enumerate(merged, start=1))
        raw = await model.chat(_prompt("dedupe.txt"), numbered, max_tokens=300)
        merged = apply_same(merged, parse_same(raw, len(merged)))
    return order_statements(merged, answer)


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


async def _read(
    judge: Judge,
    name: str,
    statement: str,
    chosen: Sequence[Passage],
    limits: Limits,
    counts: Counts,
    *,
    further: FurtherCount | None = None,
) -> JudgeRun:
    """Apply the whole rule of one judge to the passages: three passages, the type rule, the safe loop."""
    first: list[Reading] = []
    for passage in chosen[:3]:
        first.append(await judge.decide(passage.text, statement))
        counts.judge_calls += 1
        if further is not None:
            further.calls += 1
    more: list[Reading] = []
    if needs_loop(statement, first, limits):
        counts.loops += 1
        for passage in chosen[3:6]:
            more.append(await judge.decide(passage.text, statement))
            counts.judge_calls += 1
            if further is not None:
                further.calls += 1
            if supports(more, limits):
                break
    return JudgeRun(
        name, limits, tuple(first), tuple(more), verdict(statement, first, more, limits)
    )


@dataclass
class _Draft:
    """A statement after the search and the main judge, before the further judges and the item."""

    statement: Statement
    span: tuple[int, int] | None
    chosen: Sequence[Passage]
    runs: list[JudgeRun]
    cost_usd: float = 0.0
    seconds: float = 0.0


async def _draft(
    model: Model,
    search: Search,
    statement: Statement,
    answer: str,
    *,
    today: date,
    counts: Counts,
    limits: Limits,
    judge_name: str,
) -> _Draft:
    """Steps 3 and 4 for the first judge: the query, the search, the passages and the readings."""
    started = time.monotonic()
    span = locate(answer, statement.quote)
    query = await write_query(model, statement.statement)
    found = await search(query)
    counts.searches += 1
    counts.cost_usd += found.cost_usd
    if found.providers_ok == 0:
        raise SearchUnavailableError("both providers failed")
    chosen = passage_tools.pick(found.hits, statement.statement, query, limit=6, today=today)
    run = await _read(model, judge_name, statement.statement, chosen, limits, counts)
    return _Draft(statement, span, chosen, [run], found.cost_usd, time.monotonic() - started)


async def _item(model: Model, draft: _Draft, counts: Counts) -> ItemResult:
    """Step 5: the verdict of the item, its links and the deciding sentence of a red verdict."""
    started = time.monotonic()
    # The main judge alone decides. The further judges only note their verdict.
    deciding = draft.runs[0]
    result = deciding.verdict
    first_passages = draft.chosen[:3]
    sentence: str | None = None
    if result in ("wrong", "values_differ"):
        sentence = await _deciding_sentence(
            model,
            draft.statement.statement,
            first_passages,
            deciding.first,
            counts,
            deciding.limits,
        )
    counts.verdicts[result] = counts.verdicts.get(result, 0) + 1
    return ItemResult(
        statement=draft.statement.statement,
        quote=draft.statement.quote,
        span=draft.span,
        main=draft.statement.main,
        verdict=result,
        found=sentence,
        sources=_chosen_sources(result, first_passages, deciding.first, deciding.limits),
        judges=tuple(draft.runs),
        relevance=draft.statement.relevance,
        cost_usd=draft.cost_usd,
        seconds=round(draft.seconds + time.monotonic() - started, 3),
    )


async def check_statement(
    model: Model,
    search: Search,
    statement: Statement,
    answer: str,
    *,
    today: date,
    counts: Counts,
    limits: Limits,
    judge_name: str = DEFAULT_JUDGE_NAME,
) -> ItemResult:
    """Check one statement with one judge (steps 3 to 5).

    Args:
        model: The local model.
        search: The web search. The caller has taken the search from the budget.
        statement: The statement.
        answer: The stored answer, for the position of the quote.
        today: The date of today, for the date tier of the passages.
        counts: The counts of the run.
        limits: The thresholds of the judge.
        judge_name: The name of the judge, stored with the item.

    Returns:
        The item.

    Raises:
        SearchUnavailableError: Both search providers failed.
    """
    draft = await _draft(
        model,
        search,
        statement,
        answer,
        today=today,
        counts=counts,
        limits=limits,
        judge_name=judge_name,
    )
    return await _item(model, draft, counts)


async def _further_pass(further: FurtherJudge, drafts: Sequence[_Draft], counts: Counts) -> None:
    """Let one further judge read the passages of every draft, in one run of calls.

    The main judge has read all statements before this starts, so the further model loads once. A judge that
    does not answer ends its own pass: the drafts that it did not read keep the other judges, and
    ``counts.further[name].down`` holds the reason code. The check does not fail.
    """
    tally = counts.further.setdefault(further.name, FurtherCount())
    for draft in drafts:
        if not draft.chosen:
            continue
        started = time.monotonic()
        try:
            run = await _read(
                further.judge,
                further.name,
                draft.statement.statement,
                draft.chosen,
                further.limits,
                counts,
                further=tally,
            )
        except ModelUnavailableError as exc:
            tally.down = (str(exc) or "unavailable")[:64]
            return
        draft.runs.append(run)
        draft.seconds += time.monotonic() - started
        tally.items += 1


@dataclass(frozen=True)
class Guarded:
    """The result of the privacy guard on a list of statements.

    Attributes:
        kept: The statements that passed, in order. At most ``want``.
        private: The statements that the guard dropped.
        rest: The statements that were not asked, because ``want`` had passed already.
    """

    kept: list[Statement]
    private: list[Statement]
    rest: list[Statement]


async def guard_statements(
    model: Model, statements: Sequence[Statement], private_at: float, want: int
) -> Guarded:
    """Run the privacy guard on each statement, in order, until ``want`` of them passed.

    Every statement goes through the guard before any query or any search. A statement at ``private_at`` or
    more is dropped: it is counted by the caller and its text is never stored. The guard fails closed: a model
    that gives no valid answer raises, so no search follows.

    Args:
        model: The local model.
        statements: The listed statements, the most relevant first.
        private_at: The probability of yes at which a statement is dropped.
        want: How many statements the caller can check (the cap of the answer).

    Returns:
        The statements that passed, the dropped ones and the ones that were not asked.
    """
    kept: list[Statement] = []
    private: list[Statement] = []
    for index, statement in enumerate(statements):
        if len(kept) >= want:
            return Guarded(kept, private, list(statements[index:]))
        if await model.private(statement.statement) >= private_at:
            private.append(statement)
        else:
            kept.append(statement)
    return Guarded(kept, private, [])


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
    judge_name: str = DEFAULT_JUDGE_NAME,
    further: Sequence[FurtherJudge] = (),
) -> list[ItemResult]:
    """Check each statement one after the other, inside the limits of the budget.

    The run stops at the first limit. The items that are finished stay. ``counts.reason`` says why it stopped:
    ``search_limit``, ``daily_limit`` or ``search_unavailable``.

    The main judge alone decides the verdict, the links and the deciding sentence of an item. With ``further``
    the order is: the main judge reads every statement (query, search, passages, readings), then each further
    judge in turn reads the same passages of every statement and its result is stored with the item, then the
    items are made and handed to ``on_item``. A further judge makes no search and takes nothing from the
    budget. Without ``further`` each item is made and handed over right after its statement.

    Args:
        model: The local model.
        search: The web search.
        budget: The search limits.
        statements: The statements (already split).
        answer: The stored answer.
        counts: The counts of the run.
        limits: The thresholds of the first judge.
        today: The date of today. Defaults to the UTC date.
        on_item: Called with each finished item, so that a crash later in the run keeps what is done.
        private_at: The privacy guard. Before the query of a statement the local model says how likely it is
            about a private person or the user's own life. At this value or more the statement is dropped: no
            query, no search, nothing stored but ``counts.private``. ``None`` turns the guard off (a selection
            that the person confirmed). A model that does not answer raises, so no search follows.
        judge_name: The name of the first judge, stored with each item.
        further: The further judges of the trial, in order. Their names differ from each other and from
            ``judge_name`` (the caller checks). Empty: one judge.

    Returns:
        The items, in the order of the statements.
    """
    day = today or datetime.now(UTC).date()
    items: list[ItemResult] = []
    drafts: list[_Draft] = []
    counts.statements += len(statements)

    async def finish(draft: _Draft) -> None:
        item = await _item(model, draft, counts)
        items.append(item)
        if on_item is not None:
            await on_item(item)

    try:
        for statement in statements:
            if private_at is not None and await model.private(statement.statement) >= private_at:
                counts.private += 1
                counts.dropped.append(statement)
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
                draft = await _draft(
                    model,
                    metered,
                    statement,
                    answer,
                    today=day,
                    counts=counts,
                    limits=limits,
                    judge_name=judge_name,
                )
            except SearchUnavailableError:
                counts.reason = "search_unavailable"
                break
            if not further:
                await finish(draft)
            else:
                drafts.append(draft)
    except Exception:
        # A fault of the main judge: the statements that it read keep the main judge alone.
        for draft in drafts:
            try:
                await finish(draft)
            except Exception:  # noqa: BLE001, S110 - the first fault is the one to report
                break
        raise
    if further:
        for judge in further:
            await _further_pass(judge, drafts, counts)
        for draft in drafts:
            await finish(draft)
    return items
