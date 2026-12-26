"""Types, limits and the checks of one operation of the living outline (FRE-2004).

The outline is one document in single entries. The model never writes the whole document: it
adds, corrects, moves or retires one entry at a time (study FRE-1986). This module holds what needs
no database: the entry, the operation and its checks. The rules that need the other entries of the
outline are in :mod:`personal_agent.outline.engine`.

No function here logs. An entry holds the words of a person, so no log line may hold it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from personal_agent.outline.periods import read_when, resolve_period

Kind = Literal["entry", "question", "contradiction"]
Certainty = Literal["sure", "to_check"]
State = Literal["active", "retired", "resolved"]
Author = Literal["owner", "assistant"]
OpName = Literal["add", "correct", "move", "retire", "ask", "contradict", "resolve"]
Basis = Literal["said", "inferred"]
Visibility = Literal["private"]

OP_NAMES: Final[tuple[str, ...]] = (
    "add",
    "correct",
    "move",
    "retire",
    "ask",
    "contradict",
    "resolve",
)
KINDS: Final[tuple[str, ...]] = ("entry", "question", "contradiction")

#: The most operations in one call.
MAX_OPS_PER_CALL: Final = 12
#: The most entries (every kind and state) in one outline.
MAX_ENTRIES: Final = 5000
#: The most outlines of one user.
MAX_OUTLINES: Final = 20
#: The most distinct sections in one outline.
MAX_SECTIONS: Final = 60

MAX_SECTION_CHARS: Final = 80
MAX_TITLE_CHARS: Final = 120
MAX_TEXT_CHARS: Final = 2000
MAX_WHEN_CHARS: Final = 80
MAX_REASON_CHARS: Final = 300
MAX_QUOTE_CHARS: Final = 500
MAX_NAME_CHARS: Final = 80
MAX_NAMES: Final = 20
MAX_OUTLINE_TITLE_CHARS: Final = 200

#: Two positions of a section closer than this are renumbered (a layout change, not a version).
MIN_POSITION_GAP: Final = 1e-6
POSITION_STEP: Final = 1.0

#: The text fields that a ``correct`` may change, and the other fields of an entry that it may change.
CORRECTABLE: Final[tuple[str, ...]] = (
    "title",
    "text",
    "when_text",
    "when_from",
    "when_to",
    "people",
    "places",
    "certainty",
)

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: A line break or a tab. A one-line field (a title, a section, a name, a date) holds none, so a stored
#: value cannot start a new line in a list, a heading or a table when a program renders it (FRE-2004).
_LINE_BREAK = re.compile(r"[\n\r\t\x85\u2028\u2029]")
_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
_MIN_YEAR: Final = 1000
_MAX_YEAR: Final = 2200


class OpInvalid(ValueError):
    """One operation is malformed. The message says which field and why."""


@dataclass(frozen=True)
class Entry:
    """One entry of an outline, as stored.

    Attributes:
        id: The row id.
        outline_id: The outline.
        n: The short number inside the outline. The tools and the page use it.
        kind: ``entry``, ``question`` or ``contradiction``.
        section: The section name. A question and a contradiction may have none.
        position: The order inside the section, ascending.
        title: A short line.
        text: The words of the entry.
        when_text: The time in words ("about 1987").
        when_from: The first day that the time can be, or ``None``.
        when_to: The last day that the time can be, or ``None``.
        people: The people that it is about.
        places: The places that it is about.
        certainty: ``sure`` or ``to_check``.
        state: ``active``, ``retired`` or ``resolved``.
        links: The numbers of other entries. A contradiction names the two entries that disagree.
        version: Starts at 1 and goes up by one with each change.
        created_at: When the entry was made.
        updated_at: When it changed last.
    """

    id: UUID
    outline_id: UUID
    n: int
    kind: Kind
    section: str
    position: float
    title: str
    text: str
    when_text: str
    when_from: date | None
    when_to: date | None
    people: tuple[str, ...]
    places: tuple[str, ...]
    certainty: Certainty
    state: State
    links: tuple[int, ...]
    version: int
    created_at: datetime
    updated_at: datetime

    def value(self) -> dict[str, Any]:
        """Return the complete value that the change log keeps (no id, no clock).

        Returns:
            A JSON-ready dict of every field that a change can touch.
        """
        return {
            "n": self.n,
            "kind": self.kind,
            "section": self.section,
            "position": self.position,
            "title": self.title,
            "text": self.text,
            "when_text": self.when_text,
            "when_from": self.when_from.isoformat() if self.when_from else None,
            "when_to": self.when_to.isoformat() if self.when_to else None,
            "people": list(self.people),
            "places": list(self.places),
            "certainty": self.certainty,
            "state": self.state,
            "links": list(self.links),
            "version": self.version,
        }

    def full_view(self) -> dict[str, Any]:
        """Return the entry as the model and the page read it: empty fields are left out.

        Returns:
            A JSON-ready dict. ``v`` is the version that a later operation must send.
        """
        view: dict[str, Any] = {"n": self.n, "v": self.version, "title": self.title}
        if self.kind != "entry":
            view["kind"] = self.kind
        if self.state != "active":
            view["state"] = self.state
        for key, value in (
            ("section", self.section),
            ("text", self.text),
            ("when", self.when_text),
            ("from", self.when_from.isoformat() if self.when_from else ""),
            ("to", self.when_to.isoformat() if self.when_to else ""),
            ("people", list(self.people)),
            ("places", list(self.places)),
            ("links", list(self.links)),
        ):
            if value:
                view[key] = value
        if self.certainty == "to_check":
            view["certainty"] = "to_check"
        return view

    def line_view(self) -> dict[str, Any]:
        """Return the short form of the overview: number, version, title, time, doubt.

        Returns:
            A JSON-ready dict with no text.
        """
        view: dict[str, Any] = {"n": self.n, "v": self.version, "title": self.title}
        if self.when_text:
            view["when"] = self.when_text
        if self.certainty == "to_check":
            view["certainty"] = "to_check"
        if self.state != "active":
            view["state"] = self.state
        return view


@dataclass(frozen=True)
class Op:
    """One validated operation.

    Attributes:
        name: The operation.
        reason: One line that says why (kept in the change log).
        index: The place of the operation in the call, from 0.
        n: The target entry, for an operation on an existing entry.
        v: The version that the caller read, for an operation on an existing entry.
        basis: ``said`` when the person said it, ``inferred`` when the assistant concluded it.
        fields: The entry fields that the operation sets. Only the keys that the caller sent.
        after: For ``add`` and ``move``: the number of the entry to place it after, 0 for the start.
        a: For ``contradict``: the first of the two entries.
        b: For ``contradict``: the second.
        about: For ``ask``: the entry that the question is about.
        keep: For ``resolve``: the entry that is right.
        note: For ``resolve``: how it was settled, in the words of the person. For ``contradict`` of
            two existing entries: the pair is settled at once (for example "both can be true").
        quote: For ``correct``: the exact words of the person, in this turn, that take the old value back.
    """

    name: OpName
    reason: str
    index: int = 0
    n: int | None = None
    v: int | None = None
    basis: Basis | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)
    after: int | None = None
    a: int | None = None
    b: int | None = None
    about: int | None = None
    keep: int | None = None
    note: str = ""
    quote: str = ""

    def with_fields(self, **changes: Any) -> Op:
        """Return a copy with more fields set.

        Args:
            **changes: Entry fields to set.

        Returns:
            The new operation.
        """
        return replace(self, fields={**self.fields, **changes})


def clean_text(
    value: object, name: str, limit: int, *, required: bool = False, multiline: bool = False
) -> str:
    """Check a text field and return it stripped.

    Args:
        value: The value that the caller sent.
        name: The field name, for the message.
        limit: The longest accepted length in characters.
        required: Whether an empty text is refused.
        multiline: True for a field that may hold line breaks (the text of an entry, a note, a
            quote). A one-line field (the default) refuses a line break and a tab.

    Returns:
        The stripped text.

    Raises:
        OpInvalid: Not a string, too long, holds a control character, holds a line break in a
            one-line field, or empty when required.
    """
    if not isinstance(value, str):
        raise OpInvalid(f"{name} must be text")
    text = value.strip()
    if _CONTROL.search(text):
        raise OpInvalid(f"{name} holds a control character")
    if not multiline and _LINE_BREAK.search(text):
        raise OpInvalid(f"{name} must be one line, without a line break or a tab")
    if len(text) > limit:
        raise OpInvalid(f"{name} has {len(text)} characters, the limit is {limit}")
    if required and not text:
        raise OpInvalid(f"{name} is required")
    return text


def clean_names(value: object, name: str) -> tuple[str, ...]:
    """Check a list of names (people or places).

    Args:
        value: The value that the caller sent.
        name: The field name, for the message.

    Returns:
        The names, stripped, without empty ones and without repeats.

    Raises:
        OpInvalid: Not a list of texts, too many names, or a name that is too long.
    """
    if not isinstance(value, Sequence) or isinstance(value, str):
        raise OpInvalid(f"{name} must be a list of texts")
    if len(value) > MAX_NAMES:
        raise OpInvalid(f"{name} has {len(value)} names, the limit is {MAX_NAMES}")
    seen: dict[str, None] = {}
    for item in value:
        text = clean_text(item, name, MAX_NAME_CHARS)
        if text:
            seen.setdefault(text, None)
    return tuple(seen)


def parse_date(value: object, name: str, *, end: bool) -> date | None:
    """Read a date as precise as it is known.

    A year is the whole year, a month is the whole month. ``from`` takes the first day and ``to`` the last.

    Args:
        value: ``YYYY``, ``YYYY-MM`` or ``YYYY-MM-DD``, or an empty text for no date.
        name: The field name, for the message.
        end: True for the last day of the period (the ``to`` side).

    Returns:
        The day, or ``None`` for an empty text.

    Raises:
        OpInvalid: The text is not one of the three forms, or not a real day.
    """
    text = clean_text(value, name, 10)
    if not text:
        return None
    match = _DATE.match(text)
    if match is None:
        raise OpInvalid(f"{name} must be YYYY, YYYY-MM or YYYY-MM-DD")
    year, month, day = int(match.group(1)), match.group(2), match.group(3)
    if not _MIN_YEAR <= year <= _MAX_YEAR:
        raise OpInvalid(f"{name}: the year must be between {_MIN_YEAR} and {_MAX_YEAR}")
    try:
        if day is not None and month is not None:
            return date(year, int(month), int(day))
        if month is not None:
            first = date(year, int(month), 1)
            return _last_of_month(first) if end else first
    except ValueError as exc:
        raise OpInvalid(f"{name} is not a real day") from exc
    return date(year, 12, 31) if end else date(year, 1, 1)


def _last_of_month(first: date) -> date:
    nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def _int(raw: Mapping[str, Any], key: str, *, minimum: int = 0) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise OpInvalid(f"{key} must be a whole number of at least {minimum}")
    return value


def _entry_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Read the entry fields that a call may set, each checked. Only the keys that are present."""
    fields: dict[str, Any] = {}
    if "section" in raw:
        fields["section"] = clean_text(raw["section"], "section", MAX_SECTION_CHARS)
    if "title" in raw:
        fields["title"] = clean_text(raw["title"], "title", MAX_TITLE_CHARS)
    if "text" in raw:
        fields["text"] = clean_text(raw["text"], "text", MAX_TEXT_CHARS, multiline=True)
    if "when" in raw:
        fields["when_text"] = clean_text(raw["when"], "when", MAX_WHEN_CHARS)
    if "people" in raw:
        fields["people"] = clean_names(raw["people"], "people")
    if "places" in raw:
        fields["places"] = clean_names(raw["places"], "places")
    if "certainty" in raw:
        if raw["certainty"] not in ("sure", "to_check"):
            raise OpInvalid("certainty must be sure or to_check")
        fields["certainty"] = raw["certainty"]
    return fields


def _unit(raw: Mapping[str, Any], name: str) -> tuple[date, date] | None:
    """The first and the last day of the unit that ``from`` or ``to`` names, or ``None`` when it is empty.

    A text that is not a date but that the words reader can read ("in 2012") is accepted.
    """
    value = raw.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        first = parse_date(value, name, end=False)
        last = parse_date(value, name, end=True)
    except OpInvalid:
        read = read_when(str(value))
        if read is None:
            raise
        return read
    return None if first is None or last is None else (first, last)


def check_period(when_from: date | None, when_to: date | None) -> None:
    """Refuse a period that ends before it starts.

    Args:
        when_from: The first day, or ``None``.
        when_to: The last day, or ``None``.

    Raises:
        OpInvalid: ``when_from`` is after ``when_to``.
    """
    if when_from is not None and when_to is not None and when_from > when_to:
        raise OpInvalid("from is after to")


_ALLOWED_KEYS: Final = frozenset(
    {
        "op",
        "reason",
        "n",
        "v",
        "basis",
        "section",
        "title",
        "text",
        "when",
        "from",
        "to",
        "people",
        "places",
        "certainty",
        "after",
        "a",
        "b",
        "about",
        "keep",
        "note",
        "quote",
    }
)


def parse_op(raw: object, index: int) -> Op:
    """Check one operation of a call and build it.

    Args:
        raw: One item of the ``ops`` list.
        index: Its place in the list, from 0.

    Returns:
        The validated operation.

    Raises:
        OpInvalid: The operation is malformed. The message says which field.
    """
    if not isinstance(raw, Mapping):
        raise OpInvalid("an operation must be an object")
    unknown = sorted(str(k) for k in raw if k not in _ALLOWED_KEYS)
    if unknown:
        raise OpInvalid("unknown field: " + ", ".join(unknown))
    name = raw.get("op")
    if name not in OP_NAMES:
        raise OpInvalid(f"op must be one of {', '.join(OP_NAMES)}")
    reason = clean_text(raw.get("reason", ""), "reason", MAX_REASON_CHARS, required=True)
    basis = raw.get("basis")
    if basis is not None and basis not in ("said", "inferred"):
        raise OpInvalid("basis must be said or inferred")
    fields = _entry_fields(raw)
    # The program builds the whole range from `when`, `from` and `to`, so no half of an old range stays.
    period = resolve_period(str(fields.get("when_text", "")), _unit(raw, "from"), _unit(raw, "to"))
    fields.pop("when_from", None)
    fields.pop("when_to", None)
    if period is not None:
        fields["when_from"], fields["when_to"] = period
    check_period(fields.get("when_from"), fields.get("when_to"))
    op = Op(
        name=name,
        reason=reason,
        index=index,
        n=_int(raw, "n", minimum=1),
        v=_int(raw, "v", minimum=1),
        basis=basis,
        fields=fields,
        after=_int(raw, "after"),
        a=_int(raw, "a", minimum=1),
        b=_int(raw, "b", minimum=1),
        about=_int(raw, "about", minimum=1),
        keep=_int(raw, "keep", minimum=1),
        note=clean_text(raw.get("note", ""), "note", MAX_TEXT_CHARS, multiline=True),
        quote=clean_text(raw.get("quote", ""), "quote", MAX_QUOTE_CHARS, multiline=True),
    )
    return _check_shape(op)


def _check_shape(op: Op) -> Op:
    """Check that an operation carries what it needs and nothing that it must not carry."""
    needs_entry = op.name in ("correct", "move", "retire", "resolve")
    if needs_entry and (op.n is None or op.v is None):
        raise OpInvalid("n and v are required: the number and the version that you read")
    if op.name == "add":
        if not op.fields.get("section"):
            raise OpInvalid("section is required")
        if not op.fields.get("title"):
            raise OpInvalid("title is required")
    elif op.name == "correct":
        if not set(op.fields) & set(CORRECTABLE):
            raise OpInvalid("correct needs at least one of " + ", ".join(CORRECTABLE))
        if "section" in op.fields:
            raise OpInvalid("a correction does not move: use move to change the section")
        if "title" in op.fields and not op.fields["title"]:
            raise OpInvalid("title cannot be empty")
    elif op.name == "move":
        if not op.fields.get("section") and op.after is None:
            raise OpInvalid("move needs section, after, or both")
    elif op.name == "ask":
        if not op.fields.get("text"):
            raise OpInvalid("text (the question) is required")
    elif op.name == "contradict":
        has_statement = bool(op.fields.get("title"))
        if op.a is None:
            raise OpInvalid(
                "a is required: the number of the entry that the other statement disagrees with"
            )
        if op.b is not None and has_statement:
            raise OpInvalid(
                "send b (an entry that exists) or the new statement (title, ...), not both"
            )
        if op.b is None and not has_statement:
            raise OpInvalid(
                "send the new statement (title, text, when, from, to, people, places) "
                "or b, the number of a second entry that exists"
            )
        if op.b is not None and op.a == op.b:
            raise OpInvalid("a and b must be the numbers of two different entries")
        if op.b is not None and not op.fields.get("text"):
            raise OpInvalid("text (what disagrees) is required with b")
        if op.note and op.b is None:
            raise OpInvalid("note settles a pair at once: use it with a and b only")
    elif op.name == "resolve" and not op.note:
        raise OpInvalid("note is required: how it was settled, in the words of the person")
    return op


def parse_ops(raw: object) -> list[Op | OpInvalid]:
    """Check every operation of a call. A bad one does not stop the others.

    Args:
        raw: The ``ops`` argument.

    Returns:
        One item for each operation: the :class:`Op`, or the :class:`OpInvalid` that explains why not.

    Raises:
        OpInvalid: ``ops`` is not a list, is empty, or holds more than ``MAX_OPS_PER_CALL`` items.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        raise OpInvalid("ops must be a list")
    if not raw:
        raise OpInvalid("ops is empty")
    if len(raw) > MAX_OPS_PER_CALL:
        raise OpInvalid(
            f"ops has {len(raw)} operations, the limit is {MAX_OPS_PER_CALL} for one call"
        )
    parsed: list[Op | OpInvalid] = []
    for index, item in enumerate(raw):
        try:
            parsed.append(parse_op(item, index))
        except OpInvalid as exc:
            parsed.append(exc)
    return parsed


def now() -> datetime:
    """Return the current time in UTC. One place, so that a test can replace it.

    Returns:
        A timezone-aware datetime.
    """
    return datetime.now(UTC)


def short(value: str, limit: int = 60) -> str:
    """Cut a text for a one-line summary, with a mark when it was cut.

    Args:
        value: The text.
        limit: The longest result in characters.

    Returns:
        The text, or its start followed by an ellipsis.
    """
    flat = " ".join(value.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
