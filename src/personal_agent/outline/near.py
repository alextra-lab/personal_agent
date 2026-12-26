"""Which entries of an outline are near each other, and which are related (FRE-2004). No database.

Two statements can disagree and nobody says it (study of the first runs: "Married in June 2008" beside
"Married in September 2008"). The program helps in three places:

* when an entry is added, it names the entries that are **near** it (:func:`near_to`), so that the
  assistant can send ``contradict`` at once;
* the overview and the page list the **possible contradictions** (:func:`possible_pairs`): near pairs that
  nobody has answered yet. Nothing is stored for them: they are computed from the entries, so there is
  nothing to keep in step. A pair that has a contradiction entry, in any state, is answered;
* ``contradict`` by the assistant is refused for two entries that have nothing in common
  (:func:`linkable`), because a link that nothing supports locks both entries for nothing.

*Near* is a guess that helps; it is never a block and it never writes. Two entries are near when they share
an event word (a word of four letters or more that is not a name, a month, a kinship word or a function
word) and they cannot both be true as they stand: their dates do not overlap, or their places differ. The
event word must be rare in the outline, or the two entries must share a person or a place, or they must
share two event words.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from itertools import combinations

from personal_agent.outline.language import KINSHIP_WORDS, content_words
from personal_agent.outline.model import Entry

#: Verbs that a life repeats: two entries that share only one of them are about two events.
GENERIC_EVENT_WORDS = frozenset(
    {"moved", "started", "began", "went", "came", "took", "joined", "visited", "became", "stayed"}
)
#: A word that only one other entry holds is rare enough to relate two entries.
RARE_DOCUMENT_FREQUENCY = 2
#: An index bucket of more entries than this holds a common word; its pairs are not tried.
MAX_BUCKET = 40
#: The most near entries that a result names.
MAX_NEAR_NAMED = 3


def _names(entry: Entry) -> frozenset[str]:
    return frozenset(n.casefold() for n in (*entry.people, *entry.places) if n)


def _name_words(entry: Entry) -> set[str]:
    return content_words(*entry.people, *entry.places, minimum=2)


def event_words(entry: Entry) -> set[str]:
    """Return the words that say what the entry is about, besides who and where.

    Args:
        entry: The entry.

    Returns:
        Content words of the title and the text, without the names of its people and places and
        without words of kinship.
    """
    return (
        content_words(entry.title, entry.text)
        - KINSHIP_WORDS
        - GENERIC_EVENT_WORDS
        - _name_words(entry)
    )


def _frequencies(entries: Iterable[Entry]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for entry in entries:
        counts.update(event_words(entry))
    return counts


def _periods_apart(a: Entry, b: Entry) -> bool:
    if not (a.when_from and a.when_to and b.when_from and b.when_to):
        return False
    return a.when_to < b.when_from or b.when_to < a.when_from


def _places_apart(a: Entry, b: Entry) -> bool:
    first = {p.casefold() for p in a.places if p}
    second = {p.casefold() for p in b.places if p}
    return bool(first) and bool(second) and first.isdisjoint(second)


def _is_near(a: Entry, b: Entry, frequency: Counter[str]) -> bool:
    shared = event_words(a) & event_words(b)
    if not shared:
        return False
    related = (
        len(shared) >= 2
        or bool(_names(a) & _names(b))
        or min(frequency[w] for w in shared) <= RARE_DOCUMENT_FREQUENCY
    )
    return related and (_periods_apart(a, b) or _places_apart(a, b))


def covered_pairs(entries: Iterable[Entry]) -> set[frozenset[int]]:
    """Return the pairs that a contradiction entry names, in any state.

    Args:
        entries: Every entry of the outline.

    Returns:
        One set of two numbers for each such pair. A pair in this set has an answer: it is open, or it
        was settled, or it was marked as both true.
    """
    return {
        frozenset(e.links) for e in entries if e.kind == "contradiction" and len(set(e.links)) == 2
    }


def _live(entries: Iterable[Entry]) -> list[Entry]:
    return [e for e in entries if e.kind == "entry" and e.state == "active"]


def near_to(new: Entry, entries: Iterable[Entry]) -> list[Entry]:
    """Return the entries that are near a new entry and not yet answered.

    Args:
        new: The entry that was just added. It may be in ``entries``.
        entries: Every entry of the outline.

    Returns:
        The near entries, nearest number first, at most :data:`MAX_NEAR_NAMED`.
    """
    everything = list(entries)
    live = _live(everything)
    frequency = _frequencies([*live, *([] if new in live else [new])])
    answered = covered_pairs(everything)
    found = [
        other
        for other in live
        if other.n != new.n
        and frozenset((new.n, other.n)) not in answered
        and _is_near(new, other, frequency)
    ]
    return sorted(found, key=lambda e: e.n)[:MAX_NEAR_NAMED]


def possible_pairs(entries: Sequence[Entry]) -> list[tuple[Entry, Entry]]:
    """Return the near pairs that nobody has answered.

    Args:
        entries: Every entry of the outline.

    Returns:
        Pairs ``(older, newer)`` in the order of their numbers. Pairs that hold a common word are not tried.
    """
    live = _live(entries)
    frequency = _frequencies(live)
    answered = covered_pairs(entries)
    index: dict[str, list[Entry]] = defaultdict(list)
    for entry in live:
        for word in event_words(entry):
            index[word].append(entry)
    tried: set[frozenset[int]] = set()
    pairs: list[tuple[Entry, Entry]] = []
    for bucket in index.values():
        if not 2 <= len(bucket) <= MAX_BUCKET:
            continue
        for a, b in combinations(sorted(bucket, key=lambda e: e.n), 2):
            key = frozenset((a.n, b.n))
            if key in tried:
                continue
            tried.add(key)
            if key not in answered and _is_near(a, b, frequency):
                pairs.append((a, b))
    return sorted(pairs, key=lambda p: (p[0].n, p[1].n))


def linkable(
    first: Entry,
    title: str,
    text: str,
    people: Sequence[str],
    places: Sequence[str],
) -> bool:
    """Return whether an entry and a statement have something in common.

    A person, a place or a word of four letters or more (a name counts) is enough. Two statements with
    nothing in common are not about the same thing, so they cannot disagree.

    Args:
        first: The entry that exists.
        title: The title of the other statement.
        text: Its words.
        people: Its people.
        places: Its places.

    Returns:
        ``True`` when there is something in common.
    """
    names = {n.casefold() for n in (*people, *places) if n}
    if names & _names(first):
        return True
    return bool(content_words(title, text) & content_words(first.title, first.text))


def entries_linkable(a: Entry, b: Entry) -> bool:
    """Return whether two entries have something in common (see :func:`linkable`).

    Args:
        a: One entry.
        b: The other.

    Returns:
        ``True`` when they share a person, a place or a word.
    """
    return linkable(a, b.title, b.text, b.people, b.places)


def period_label(entry: Entry) -> str:
    """Name the time of an entry in a few characters, for a hint.

    Args:
        entry: The entry.

    Returns:
        ``2008-09`` for a month, ``2008`` for a year, ``from to`` for another period, else the place or empty.
    """
    start, end = entry.when_from, entry.when_to
    if start and end:
        if start.year == end.year and start.month == end.month and (start.day == 1):
            return f"{start.year}-{start.month:02d}"
        if (start.month, start.day, end.month, end.day) == (1, 1, 12, 31) and (
            start.year == end.year
        ):
            return str(start.year)
        return f"{start.isoformat()} to {end.isoformat()}"
    if start or end:
        return (start or end).isoformat()  # type: ignore[union-attr]
    return ", ".join(entry.places)
