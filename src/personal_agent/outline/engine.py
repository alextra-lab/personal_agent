"""The rules of the living outline, with no database (FRE-2004).

:func:`apply_op` takes the state of one outline in memory and one validated operation. It either
returns what changed or raises :class:`Refused`. The store writes the result. Keeping the rules apart
from the SQL makes each rule a plain unit test.

The rules, in the order that they matter:

* **One operation changes one entry.** ``add``, ``ask`` and ``contradict`` make one new entry. The
  others change the one entry that they name. A move never shifts another entry.
* **A change needs the version that the caller read.** A stale version is refused, and the refusal
  carries the current entry, so the caller can decide again.
* **Only the words of the person change an entry.** The assistant sends ``basis`` with ``add``,
  ``correct``, ``retire`` and ``resolve``. ``said`` means that the person said it. ``inferred`` means
  that the assistant concluded it. An inferred ``add`` is stored as ``to_check``. An inferred
  ``correct``, ``retire`` or ``resolve`` is refused: the assistant asks (``ask``) or lists two
  statements that disagree (``contradict``) instead.
* **Two statements that disagree stay both.** ``contradict`` adds a contradiction entry that names
  them. While it is open, the assistant cannot correct or retire either entry. The person settles it
  (``resolve``), and then the entries can change.
* **Nothing is deleted.** ``retire`` keeps the entry readable.
* **No text goes to a log from here.**
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final
from uuid import UUID, uuid4

from personal_agent.outline.model import (
    CORRECTABLE,
    MAX_ENTRIES,
    MAX_SECTIONS,
    MIN_POSITION_GAP,
    POSITION_STEP,
    Author,
    Entry,
    Op,
    OpInvalid,
    check_period,
    now,
    short,
)

_SPACES = re.compile(r"\s+")

#: The operations in which the assistant must say who said it.
_NEEDS_BASIS: Final = frozenset({"add", "correct", "retire", "resolve"})
#: Of those, the ones that change or close something that a person said.
_NEEDS_PERSON: Final = frozenset({"correct", "retire", "resolve"})


class Refused(Exception):
    """An operation was not applied.

    Attributes:
        code: A stable word: ``not_found``, ``stale_version``, ``retired``, ``wrong_kind``,
            ``basis_required``, ``needs_person_words``, ``in_open_contradiction``,
            ``similar_entry_exists``, ``already_listed``, ``already_asked``, ``no_change``,
            ``invalid``, ``too_many_entries`` or ``too_many_sections``.
        message: What to do next, in plain words.
        current: The entry as it is now, when the refusal is about one entry.
    """

    def __init__(self, code: str, message: str, current: Entry | None = None) -> None:
        """Build the refusal.

        Args:
            code: The stable word.
            message: What to do next.
            current: The entry as it is now, if any.
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.current = current


@dataclass(frozen=True)
class Applied:
    """One applied operation.

    Attributes:
        op: The operation.
        before: The entry before the change, ``None`` for a new entry.
        after: The entry after the change.
        changed: The names of the fields that changed.
        line: One line for the person: what changed.
        notes: Remarks for the caller (for example that the time changed but the dates did not).
        layout: ``(n, position)`` of other entries that a renumbering moved. Not a change of content.
    """

    op: Op
    before: Entry | None
    after: Entry
    changed: tuple[str, ...]
    line: str
    notes: tuple[str, ...] = ()
    layout: tuple[tuple[int, float], ...] = ()


class OutlineState:
    """The entries of one outline in memory, and the counter of the next number."""

    def __init__(self, outline_id: UUID, entries: list[Entry], next_num: int) -> None:
        """Build the state.

        Args:
            outline_id: The outline.
            entries: Every entry of the outline, in every state.
            next_num: The number that the next new entry gets.
        """
        self.outline_id = outline_id
        self.entries: dict[int, Entry] = {e.n: e for e in entries}
        self.next_num = max(next_num, max(self.entries, default=0) + 1)

    def sections(self) -> list[str]:
        """Return the section names in the order of their oldest entry.

        Returns:
            The distinct names, never the empty one.
        """
        order: dict[str, int] = {}
        for entry in sorted(self.entries.values(), key=lambda e: e.n):
            if entry.kind == "entry" and entry.section:
                order.setdefault(entry.section, entry.n)
        return sorted(order, key=lambda name: order[name])

    def in_section(self, section: str) -> list[Entry]:
        """Return the entries of a section, in order (every state).

        Args:
            section: The exact section name.

        Returns:
            The entries sorted by position, then number.
        """
        found = [e for e in self.entries.values() if e.kind == "entry" and e.section == section]
        return sorted(found, key=lambda e: (e.position, e.n))


def _norm(text: str) -> str:
    return _SPACES.sub(" ", text).strip().casefold()


def _section_name(state: OutlineState, name: str) -> str:
    """Return the spelling that the outline already uses for a section, or the new name."""
    wanted = _norm(name)
    existing = state.sections()
    for known in existing:
        if _norm(known) == wanted:
            return known
    if len(existing) >= MAX_SECTIONS:
        raise Refused(
            "too_many_sections",
            f"The outline has {MAX_SECTIONS} sections. Use one of them: "
            + ", ".join(existing[:20]),
        )
    return name


def _get(state: OutlineState, n: int | None) -> Entry:
    entry = state.entries.get(n) if n is not None else None
    if entry is None:
        raise Refused("not_found", f"There is no entry with number {n}. Read the outline again.")
    return entry


def _check_version(entry: Entry, v: int | None) -> None:
    if v != entry.version:
        raise Refused(
            "stale_version",
            f"#{entry.n} changed since you read it: you sent version {v}, it is now version "
            f"{entry.version}. The current entry is in `current`. Decide again from it.",
            entry,
        )


def _open_contradictions(state: OutlineState, n: int) -> list[int]:
    return sorted(
        e.n
        for e in state.entries.values()
        if e.kind == "contradiction" and e.state == "active" and n in e.links
    )


def _check_basis(op: Op, author: Author, entry: Entry | None = None) -> str:
    """Return the basis of an operation, or refuse it. The owner always speaks for themself."""
    if author == "owner":
        return "said"
    if op.name in _NEEDS_BASIS and op.basis is None:
        raise Refused(
            "basis_required",
            "Send basis: `said` when the person said it in this conversation, `inferred` when you "
            "concluded it yourself.",
            entry,
        )
    if op.name in _NEEDS_PERSON and op.basis != "said":
        raise Refused(
            "needs_person_words",
            "Only the words of the person change, retire or settle an entry. If you only suspect "
            "it, use ask (a question) or contradict (two statements that disagree).",
            entry,
        )
    return op.basis or "said"


def _renumber(state: OutlineState, section: str) -> list[tuple[int, float]]:
    """Give the entries of a section the positions 1, 2, 3 ... in their present order."""
    moved: list[tuple[int, float]] = []
    for index, entry in enumerate(state.in_section(section), start=1):
        position = index * POSITION_STEP
        if entry.position != position:
            state.entries[entry.n] = replace(entry, position=position)
            moved.append((entry.n, position))
    return moved


def _place(
    state: OutlineState, section: str, after: int | None, skip: int | None = None
) -> tuple[float, list[tuple[int, float]]]:
    """Return the position for an entry in a section, and the renumbering that it needed."""
    peers = [e for e in state.in_section(section) if e.n != skip]
    if after is None or (after != 0 and not peers):
        return (peers[-1].position + POSITION_STEP if peers else POSITION_STEP), []
    if after == 0:
        return (peers[0].position - POSITION_STEP if peers else POSITION_STEP), []
    anchor = next((e for e in peers if e.n == after), None)
    if anchor is None:
        raise Refused(
            "not_found",
            f"after={after} is not an entry of the section {section!r}. Use 0 for the start.",
        )
    index = peers.index(anchor)
    if index == len(peers) - 1:
        return anchor.position + POSITION_STEP, []
    following = peers[index + 1]
    if following.position - anchor.position < 2 * MIN_POSITION_GAP:
        moved = _renumber(state, section)
        anchor = state.entries[anchor.n]
        following = state.entries[following.n]
        return (anchor.position + following.position) / 2, moved
    return (anchor.position + following.position) / 2, []


def _new_entry(
    state: OutlineState,
    *,
    kind: str,
    section: str,
    position: float,
    title: str,
    text: str,
    certainty: str,
    links: tuple[int, ...],
    make_id: Callable[[], UUID],
    clock: datetime,
    more: dict[str, Any] | None = None,
) -> Entry:
    """Make the next entry of the outline and put it in the state."""
    if len(state.entries) >= MAX_ENTRIES:
        raise Refused("too_many_entries", f"The outline holds {MAX_ENTRIES} entries, the limit.")
    extra = more or {}
    n = state.next_num
    state.next_num += 1
    entry = Entry(
        id=make_id(),
        outline_id=state.outline_id,
        n=n,
        kind=kind,  # type: ignore[arg-type]
        section=section,
        position=position,
        title=title,
        text=text,
        when_text=str(extra.get("when_text", "")),
        when_from=extra.get("when_from"),
        when_to=extra.get("when_to"),
        people=tuple(extra.get("people", ())),
        places=tuple(extra.get("places", ())),
        certainty=certainty,  # type: ignore[arg-type]
        state="active",
        links=links,
        version=1,
        created_at=clock,
        updated_at=clock,
    )
    state.entries[n] = entry
    return entry


def _value_text(value: object) -> str:
    if isinstance(value, (tuple, list)):
        return ", ".join(str(v) for v in value) or "none"
    return short(str(value)) if value not in (None, "") else "none"


_LABEL: Final = {
    "title": "title",
    "text": "text",
    "when_text": "when",
    "when_from": "from",
    "when_to": "to",
    "people": "people",
    "places": "places",
    "certainty": "certainty",
    "section": "section",
    "position": "place",
}

_Handler = Callable[["OutlineState", Op, Author, Callable[[], UUID], datetime], Applied]


def apply_op(
    state: OutlineState,
    op: Op,
    author: Author,
    *,
    make_id: Callable[[], UUID] = uuid4,
    clock: Callable[[], datetime] = now,
) -> Applied:
    """Apply one operation to the state in memory.

    Args:
        state: The outline. It changes when the operation is applied, and stays as it was when it
            is refused.
        op: The validated operation.
        author: ``assistant`` for a tool call, ``owner`` for a change by the person on the page.
        make_id: Makes the id of a new entry.
        clock: Gives the current time.

    Returns:
        What changed.

    Raises:
        Refused: The rules do not allow the operation. The message says what to do next.
    """
    stamp = clock()
    handler = _HANDLERS[op.name]
    snapshot = (dict(state.entries), state.next_num)
    try:
        return handler(state, op, author, make_id, stamp)
    except (Refused, OpInvalid) as exc:
        state.entries, state.next_num = snapshot
        if isinstance(exc, OpInvalid):
            raise Refused("invalid", str(exc)) from exc
        raise


def _add(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    basis = _check_basis(op, author)
    fields = dict(op.fields)
    section = _section_name(state, str(fields["section"]))
    title = str(fields["title"])
    for other in state.entries.values():
        if other.kind == "entry" and other.state == "active" and _norm(other.title) == _norm(title):
            raise Refused(
                "similar_entry_exists",
                f"#{other.n} already has this title. If the person corrected it, use correct on "
                f"#{other.n} (version {other.version}). If two statements disagree, use contradict.",
                other,
            )
    certainty = "to_check" if basis == "inferred" else str(fields.get("certainty", "sure"))
    if op.after is not None and op.after != 0:
        anchor = state.entries.get(op.after)
        if anchor is None or anchor.kind != "entry" or anchor.section != section:
            raise Refused(
                "not_found", f"after={op.after} is not an entry of the section {section!r}."
            )
    position, moved = _place(state, section, op.after)
    entry = _new_entry(
        state,
        kind="entry",
        section=section,
        position=position,
        title=title,
        text=str(fields.get("text", "")),
        certainty=certainty,
        links=(),
        make_id=make_id,
        clock=stamp,
        more=fields,
    )
    when = f" ({entry.when_text})" if entry.when_text else ""
    doubt = ", to check" if entry.certainty == "to_check" else ""
    return Applied(
        op=op,
        before=None,
        after=entry,
        changed=("added",),
        line=f'#{entry.n} added to "{section}": "{short(title)}"{when}{doubt}',
        layout=tuple(moved),
    )


def _correct(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    entry = _get(state, op.n)
    _check_version(entry, op.v)
    if entry.kind == "contradiction":
        raise Refused(
            "wrong_kind",
            f"#{entry.n} is a contradiction. Settle it with resolve, or change one of the two "
            "entries it names.",
            entry,
        )
    if entry.state != "active":
        raise Refused(
            "retired",
            f"#{entry.n} is {entry.state}, so it does not change. Add a new entry instead.",
            entry,
        )
    _check_basis(op, author, entry)
    if author == "assistant":
        open_ones = _open_contradictions(state, entry.n)
        if open_ones:
            raise Refused(
                "in_open_contradiction",
                f"#{entry.n} is in the open contradiction #{open_ones[0]}. Ask the person which is "
                f"right, then resolve #{open_ones[0]}. Then change the entry.",
                entry,
            )
    updates: dict[str, Any] = {}
    for key in CORRECTABLE:
        if key in op.fields and op.fields[key] != getattr(entry, key):
            updates[key] = op.fields[key]
    if not updates:
        raise Refused("no_change", f"#{entry.n} already says this. Nothing changed.", entry)
    check_period(
        updates.get("when_from", entry.when_from),
        updates.get("when_to", entry.when_to),
    )
    if "title" in updates and entry.kind == "entry":
        title = str(updates["title"])
        for other in state.entries.values():
            if (
                other.n != entry.n
                and other.kind == "entry"
                and other.state == "active"
                and _norm(other.title) == _norm(title)
            ):
                raise Refused(
                    "similar_entry_exists",
                    f"#{other.n} already has this title. If two statements disagree, use "
                    "contradict.",
                    other,
                )
    after = replace(entry, **updates, version=entry.version + 1, updated_at=stamp)
    state.entries[entry.n] = after
    notes: list[str] = []
    if "when_text" in updates and not ({"when_from", "when_to"} & set(updates)):
        if entry.when_from or entry.when_to:
            notes.append(
                "The time in words changed, but from and to did not. Send them too if they changed."
            )
    detail = "; ".join(
        f"{_LABEL[k]} {_value_text(getattr(entry, k))} -> {_value_text(v)}"
        for k, v in updates.items()
    )
    return Applied(
        op=op,
        before=entry,
        after=after,
        changed=tuple(_LABEL[k] for k in updates),
        line=f"#{entry.n} corrected: {detail}",
        notes=tuple(notes),
    )


def _move(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    entry = _get(state, op.n)
    _check_version(entry, op.v)
    if entry.kind != "entry" or entry.state != "active":
        raise Refused(
            "wrong_kind", f"#{entry.n} is not an active entry, so it does not move.", entry
        )
    wanted = op.fields.get("section")
    section = _section_name(state, str(wanted)) if wanted else entry.section
    if op.after == entry.n:
        raise Refused("invalid", "after cannot be the entry itself.", entry)
    if section == entry.section and op.after is None:
        raise Refused("no_change", f"#{entry.n} is already in {section!r}.", entry)
    if op.after not in (None, 0):
        anchor = state.entries.get(op.after) if op.after is not None else None
        if anchor is None or anchor.kind != "entry" or anchor.section != section:
            raise Refused(
                "not_found", f"after={op.after} is not an entry of the section {section!r}."
            )
    position, moved = _place(state, section, op.after, skip=entry.n)
    entry = state.entries[entry.n]
    if section == entry.section and position == entry.position:
        raise Refused("no_change", f"#{entry.n} is already there.", entry)
    after = replace(
        entry, section=section, position=position, version=entry.version + 1, updated_at=stamp
    )
    state.entries[entry.n] = after
    changed = tuple(
        label
        for key, label in (("section", "section"), ("position", "place"))
        if getattr(entry, key) != getattr(after, key)
    )
    where = f'to "{section}"' if section != entry.section else "within its section"
    return Applied(
        op=op,
        before=entry,
        after=after,
        changed=changed,
        line=f'#{entry.n} moved {where}: "{short(entry.title)}"',
        layout=tuple(moved),
    )


def _retire(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    entry = _get(state, op.n)
    _check_version(entry, op.v)
    if entry.state != "active":
        raise Refused("retired", f"#{entry.n} is already {entry.state}.", entry)
    _check_basis(op, author, entry)
    if author == "assistant" and entry.kind == "entry":
        open_ones = _open_contradictions(state, entry.n)
        if open_ones:
            raise Refused(
                "in_open_contradiction",
                f"#{entry.n} is in the open contradiction #{open_ones[0]}. Ask the person which is "
                f"right, then resolve #{open_ones[0]}. Then retire the entry that is wrong.",
                entry,
            )
    after = replace(entry, state="retired", version=entry.version + 1, updated_at=stamp)
    state.entries[entry.n] = after
    return Applied(
        op=op,
        before=entry,
        after=after,
        changed=("state",),
        line=f'#{entry.n} retired (it stays readable): "{short(entry.title)}"',
    )


def _ask(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    text = str(op.fields["text"])
    for other in state.entries.values():
        if (
            other.kind == "question"
            and other.state == "active"
            and _norm(other.text) == _norm(text)
        ):
            raise Refused("already_asked", f"#{other.n} is already this open question.", other)
    links: tuple[int, ...] = ()
    if op.about is not None:
        _get(state, op.about)
        links = (op.about,)
    section = str(op.fields.get("section", ""))
    entry = _new_entry(
        state,
        kind="question",
        section=_section_name(state, section) if section else "",
        position=float(state.next_num),
        title=short(text, 120),
        text=text,
        certainty="sure",
        links=links,
        make_id=make_id,
        clock=stamp,
    )
    return Applied(
        op=op,
        before=None,
        after=entry,
        changed=("added",),
        line=f'#{entry.n} open question: "{short(text)}"',
    )


def _contradict(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    pair = sorted((int(op.a or 0), int(op.b or 0)))
    for number in pair:
        found = _get(state, number)
        if found.kind != "entry" or found.state != "active":
            raise Refused(
                "wrong_kind",
                f"#{number} is not an active entry. A contradiction names two active entries.",
                found,
            )
    for other in state.entries.values():
        if (
            other.kind == "contradiction"
            and other.state == "active"
            and sorted(other.links) == pair
        ):
            raise Refused(
                "already_listed", f"#{other.n} is already this open contradiction.", other
            )
    text = str(op.fields["text"])
    entry = _new_entry(
        state,
        kind="contradiction",
        section="",
        position=float(state.next_num),
        title=short(text, 120),
        text=text,
        certainty="to_check" if author == "assistant" else "sure",
        links=(pair[0], pair[1]),
        make_id=make_id,
        clock=stamp,
    )
    return Applied(
        op=op,
        before=None,
        after=entry,
        changed=("added",),
        line=(
            f"#{entry.n} contradiction between #{pair[0]} and #{pair[1]}: both stay until the "
            "person settles it"
        ),
    )


def _resolve(
    state: OutlineState, op: Op, author: Author, make_id: Callable[[], UUID], stamp: datetime
) -> Applied:
    entry = _get(state, op.n)
    _check_version(entry, op.v)
    if entry.kind == "entry":
        raise Refused(
            "wrong_kind",
            f"#{entry.n} is an entry. Only a question or a contradiction is resolved.",
            entry,
        )
    if entry.state != "active":
        raise Refused("retired", f"#{entry.n} is already {entry.state}.", entry)
    _check_basis(op, author, entry)
    if op.keep is not None and (entry.kind != "contradiction" or op.keep not in entry.links):
        raise Refused(
            "invalid",
            f"keep must be one of the two entries of the contradiction: {list(entry.links)}.",
            entry,
        )
    settled = f"Settled: {op.note}" + (f" Right: #{op.keep}." if op.keep is not None else "")
    text = f"{entry.text}\n{settled}" if entry.text else settled
    after = replace(entry, text=text, state="resolved", version=entry.version + 1, updated_at=stamp)
    state.entries[entry.n] = after
    return Applied(
        op=op,
        before=entry,
        after=after,
        changed=("state", "text"),
        line=f'#{entry.n} resolved: "{short(op.note)}"',
    )


_HANDLERS: Final[dict[str, _Handler]] = {
    "add": _add,
    "correct": _correct,
    "move": _move,
    "retire": _retire,
    "ask": _ask,
    "contradict": _contradict,
    "resolve": _resolve,
}
