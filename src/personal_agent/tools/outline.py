"""The ``outline_read`` and ``outline_change`` tools: the living outline (FRE-2004).

One document that the owner and Seshat extend over many conversations, in single entries with
versions, open questions and contradictions. The model never writes the whole document. It reads
a page, and it changes one entry at a time. The program renders the document and keeps every
version.

Both tools are skill-provided: the model sees them after it loads the ``living-outline`` skill. Both
register only when ``settings.outline_enabled`` is on, and the skill is hidden when it is off, so
the first prompt does not change.

The arguments are private (FRE-1941): the log holds their type and length, never the words of the
person. No log line of this module holds an entry. The result of a read stays in the conversation
for the turn only (``result_retention="turn"``): a later turn reads the outline again.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from personal_agent.outline import render, store
from personal_agent.outline.model import MAX_OPS_PER_CALL, OpInvalid, parse_ops
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.turn_message_context import current_session_visibility, current_turn_message

log = get_logger(__name__)

OutlineCode = Literal[
    "outline_is_private",
    "missing_user_id",
    "invalid_arguments",
    "no_outline",
    "no_such_outline",
    "outline_limit",
    "outline_unavailable",
]

#: The most entries that ``ids`` names in one read.
MAX_IDS = 30
#: The most words of a search.
MAX_SEARCH_WORDS = 6
#: The most entries that a search returns.
MAX_SEARCH_RESULTS = 200


class OutlineToolError(ToolError[OutlineCode]):
    """An ``outline_read`` or ``outline_change`` failure (ADR-0156 D6.1)."""


def _require_private_conversation() -> None:
    """Refuse the call unless the session row says the conversation is private (FRE-2004).

    The assistant's words about an outline become group memory in a group conversation (the
    consolidator reads them), so the tools do not run there. A value that no turn set (a background
    task) is refused too: only a row that says ``private`` opens the tools. The page of the app is not
    affected: it has no conversation.

    Raises:
        OutlineToolError: ``outline_is_private`` for a group conversation or an unknown value.
    """
    if current_session_visibility() != "private":
        raise OutlineToolError(
            "outline_is_private",
            "The outline is private. Open a private conversation for it.",
            retryable=False,
            next_action="Tell the person: the outline is private. Open a private conversation for it.",
        )


def _user(ctx: TraceContext) -> UUID:
    if ctx.user_id is None:
        raise OutlineToolError(
            "missing_user_id",
            "The outline belongs to a signed-in person, and this call has none.",
            retryable=False,
            next_action="Tell the person that the outline is not available in this conversation.",
        )
    return ctx.user_id


def _session_uuid(ctx: TraceContext) -> UUID | None:
    try:
        return UUID(ctx.session_id) if ctx.session_id else None
    except ValueError:
        return None


def _unavailable(exc: Exception, ctx: TraceContext) -> OutlineToolError:
    log.error("outline_store_unavailable", trace_id=ctx.trace_id, error_type=type(exc).__name__)
    return OutlineToolError(
        "outline_unavailable",
        "The outline store did not answer. The migration 0063 may be missing, or the database is down.",
        retryable=True,
        next_action="Call once more. If it fails again, tell the person that the outline is not available now.",
    )


async def _outline_list(user_id: UUID, note: str) -> dict[str, Any]:
    """Return the outlines of the person as a normal result, with a note (FRE-2004).

    The titles are the words of the person. They go in a result, which the model reads and the
    capture masks, and not in an error text, which a log line carries.
    """
    return {
        "outlines": [
            {
                "title": s.outline.title,
                "entries": s.entries,
                "open_questions": s.open_questions,
                "open_contradictions": s.open_contradictions,
            }
            for s in await store.list_outlines(user_id)
        ],
        "note": note,
    }


async def _pick(
    ctx: TraceContext, ref: str | None, *, create: bool
) -> tuple[store.OutlineRow, bool] | dict[str, Any]:
    """Find the outline that a call names, or make it when asked.

    Returns:
        ``(outline, created)``, or a normal result (a dict) that lists the outlines when the call
        names none or a wrong one. The caller returns that dict as its own result.

    Raises:
        OutlineToolError: No user, no outline at all, or the outline could not be made.
    """
    user_id = _user(ctx)
    found, own = await store.find_own(user_id, ref)
    if found is not None:
        return found, False
    if ref is None:
        if own:
            return await _outline_list(
                user_id,
                "Several outlines. Nothing was done. Call again with outline=<title>.",
            )
        raise OutlineToolError(
            "no_outline",
            "The person has no outline yet.",
            retryable=True,
            next_action=(
                "Ask which project it is for. Then call outline_change with outline set to a short "
                "title and create=true."
            ),
        )
    if create:
        try:
            return await store.create_outline(user_id, ref), True
        except store.OutlineError as exc:
            code: OutlineCode = (
                "outline_limit" if exc.code == "too_many_outlines" else "invalid_arguments"
            )
            raise OutlineToolError(
                code, exc.message, retryable=False, next_action="Use an existing outline."
            ) from exc
    return await _outline_list(
        user_id,
        "No outline has this title. Nothing was done. Call again with one of these titles, "
        "or with create=true to start a new one.",
    )


# ── outline_read ────────────────────────────────────────────────────────────


async def outline_read_executor(
    *,
    ctx: TraceContext,
    outline: str | None = None,
    section: str | None = None,
    ids: list[int] | None = None,
    search: str | None = None,
    kind: str | None = None,
    retired: bool = False,
    page: int = 1,
) -> dict[str, Any]:
    """Read the outline: the overview, or one section, some entries, one kind, or a word search.

    Args:
        ctx: Trace context. ``ctx.user_id`` is the owner of the outline.
        outline: The title of the outline. Optional when the person has one outline.
        section: Return the full entries of this section.
        ids: Return these entries by number.
        search: Return the entries that hold every word of this text.
        kind: ``question`` or ``contradiction``: list all of that kind.
        retired: Include retired and resolved entries in a section, a kind or a search.
        page: The page, from 1. Every list says when it has more pages.

    Returns:
        A JSON-ready dict that fits one tool result. It says what it did not show.

    Raises:
        OutlineToolError: No user, several outlines and none named, a bad argument, or the store failed.
    """
    _require_private_conversation()
    modes = [
        name
        for name, value in (("section", section), ("ids", ids), ("search", search), ("kind", kind))
        if value
    ]
    if len(modes) > 1:
        raise OutlineToolError(
            "invalid_arguments",
            "Use only one of section, ids, search and kind in one call.",
            retryable=True,
            next_action="Call again with one of them.",
        )
    if kind is not None and kind not in ("question", "contradiction"):
        raise OutlineToolError(
            "invalid_arguments",
            "kind must be question or contradiction.",
            retryable=True,
            next_action="Call again with a valid kind.",
        )
    user_id = _user(ctx)
    try:
        try:
            found = await _pick(ctx, outline, create=False)
        except OutlineToolError as exc:
            if exc.code == "no_outline":
                return {
                    "outlines": [],
                    "note": "The person has no outline yet. Nothing to read. To start one, call "
                    "outline_change with outline=<short title> and create=true.",
                }
            raise
        if isinstance(found, dict):
            return found
        row, _ = found
        entries = await store.load_entries(user_id, row.id)
        if entries is None:  # lost access between two statements
            raise OutlineToolError(
                "no_such_outline", "The outline is gone.", retryable=False, next_action="Stop."
            )
        result = await _read_mode(
            ctx,
            row,
            entries,
            section=section,
            ids=ids,
            search=search,
            kind=kind,
            retired=retired,
            page=page,
        )
    except SQLAlchemyError as exc:
        raise _unavailable(exc, ctx) from exc
    log.info(
        "outline_read",
        trace_id=ctx.trace_id,
        mode=(modes or ["overview"])[0],
        entries=len(entries),
    )
    return {"outline": row.title, **result}


async def _read_mode(
    ctx: TraceContext,
    row: store.OutlineRow,
    entries: list[Any],
    *,
    section: str | None,
    ids: list[int] | None,
    search: str | None,
    kind: str | None,
    retired: bool,
    page: int,
) -> dict[str, Any]:
    wanted_page = max(page, 1)
    if section:
        names = {
            e.section.casefold(): e.section for e in entries if e.kind == "entry" and e.section
        }
        name = names.get(" ".join(section.split()).casefold())
        if name is None:
            return {
                "entries": [],
                "notes": [
                    "There is no such section. The sections: "
                    + "; ".join(sorted(set(names.values())))
                    + "."
                ],
            }
        members = sorted(
            (
                e
                for e in entries
                if e.kind == "entry" and e.section == name and (retired or e.state == "active")
            ),
            key=lambda e: (e.position, e.n),
        )
        return render.listing(
            members,
            page=wanted_page,
            args=f'section="{name}"' + (", retired=true" if retired else ""),
        )
    if ids:
        if len(ids) > MAX_IDS:
            raise OutlineToolError(
                "invalid_arguments",
                f"ids holds {len(ids)} numbers, the limit is {MAX_IDS}.",
                retryable=True,
                next_action="Call again with fewer numbers, or read by section.",
            )
        by_n = {e.n: e for e in entries}
        unique = list(dict.fromkeys(ids))
        found = [by_n[n] for n in unique if n in by_n]
        result = render.listing(found, page=wanted_page, args=f"ids={unique}")
        missing = [n for n in unique if n not in by_n]
        if missing:
            result.setdefault("notes", []).append(f"No entry has the numbers {missing}.")
        return result
    if kind:
        members = sorted(
            (e for e in entries if e.kind == kind and (retired or e.state == "active")),
            key=lambda e: e.n,
        )
        return render.listing(
            members,
            page=wanted_page,
            args=f'kind="{kind}"' + (", retired=true" if retired else ""),
            empty=f"There is no open {kind}.",
        )
    if search:
        words = [w for w in search.split() if w][:MAX_SEARCH_WORDS]
        if not words:
            raise OutlineToolError(
                "invalid_arguments",
                "search is empty.",
                retryable=True,
                next_action="Call again with a word.",
            )
        user_id = _user(ctx)
        matched = await store.search_entries(
            user_id, row.id, words, include_retired=retired, limit=MAX_SEARCH_RESULTS
        )
        hits = matched or []
        result = render.listing(
            hits,
            page=wanted_page,
            args=f'search="{" ".join(words)}"' + (", retired=true" if retired else ""),
            empty="No entry holds all of these words. Try fewer words.",
        )
        if len(hits) >= MAX_SEARCH_RESULTS:
            result.setdefault("notes", []).append(
                f"The search stopped at {MAX_SEARCH_RESULTS} entries. Use more words."
            )
        return result
    return render.overview(row.title, entries, wanted_page)


outline_read_tool = ToolDefinition(
    name="outline_read",
    description=(
        "Read the living outline of the person: one long document, in sections of entries, with "
        "open questions and open contradictions. With no argument it gives the overview: each "
        "section with its entry titles and dates, the open questions and the open "
        "contradictions. Every entry has a number n and a version v. A change needs the v that "
        "you read. `section` gives the full entries of one section. `ids` gives entries by "
        "number. `kind` (question or contradiction) lists all of that kind. `search` finds "
        "entries that hold all the words. `retired=true` adds the retired entries. A long list "
        "comes in pages: the result says what it did not show and which call gives the next "
        "page. Retired entries stay readable. Reads only the outline of the connected person. "
        "Not for the saved notes (`notes_search`) or for earlier conversations "
        "(`recall_personal_history`). "
        'Examples: outline_read(), outline_read(section="Childhood"), outline_read(ids=[4, 9]).'
    ),
    category="memory_read",
    parameters=[
        ToolParameter(
            name="outline",
            type="string",
            description="Title of the outline. Leave out when the person has one outline.",
            required=False,
            private=True,
        ),
        ToolParameter(
            name="section",
            type="string",
            description="Section name: its full entries.",
            required=False,
            private=True,
        ),
        ToolParameter(
            name="ids",
            type="array",
            description="Entry numbers (at most 30): their full entries.",
            required=False,
            json_schema={
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "maxItems": MAX_IDS,
            },
        ),
        ToolParameter(
            name="search",
            type="string",
            description="Words that every entry must hold (at most 6).",
            required=False,
            private=True,
        ),
        ToolParameter(
            name="kind",
            type="string",
            description="question or contradiction: list all of that kind.",
            required=False,
            json_schema={"type": "string", "enum": ["question", "contradiction"]},
        ),
        ToolParameter(
            name="retired",
            type="boolean",
            description="True adds retired and resolved entries.",
            required=False,
        ),
        ToolParameter(
            name="page",
            type="integer",
            description="Page of a long list, from 1.",
            required=False,
            json_schema={"type": "integer", "minimum": 1},
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=20,
    error_codes=error_codes(OutlineToolError),
    max_result_tokens=12_000,
    truncation_next_action="Call outline_read again with a section, or with page=2.",
    skill_provided=True,
)


# ── outline_change ──────────────────────────────────────────────────────────

_OPS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_OPS_PER_CALL,
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["op", "reason"],
        "properties": {
            "op": {
                "type": "string",
                "enum": ["add", "correct", "move", "retire", "ask", "contradict", "resolve"],
            },
            "reason": {"type": "string", "description": "One line: why."},
            "n": {"type": "integer", "minimum": 1, "description": "Entry number."},
            "v": {"type": "integer", "minimum": 1, "description": "Version that you read."},
            "basis": {"type": "string", "enum": ["said", "inferred"]},
            "section": {"type": "string"},
            "title": {"type": "string", "description": "Short, in the words of the person."},
            "text": {"type": "string"},
            "when": {
                "type": "string",
                "description": "The time in their words (about 1987, summer 1988). The program reads the dates.",
            },
            "from": {"type": "string", "description": "Optional: YYYY, YYYY-MM or YYYY-MM-DD."},
            "to": {"type": "string", "description": "Optional: YYYY, YYYY-MM or YYYY-MM-DD."},
            "people": {"type": "array", "items": {"type": "string"}},
            "places": {"type": "array", "items": {"type": "string"}},
            "certainty": {"type": "string", "enum": ["sure", "to_check"]},
            "after": {
                "type": "integer",
                "minimum": 0,
                "description": "Place after this entry; 0 is the start.",
            },
            "a": {"type": "integer", "minimum": 1},
            "b": {"type": "integer", "minimum": 1},
            "about": {"type": "integer", "minimum": 1},
            "keep": {"type": "integer", "minimum": 1},
            "note": {"type": "string"},
            "quote": {
                "type": "string",
                "description": "correct: the exact words of the person in this turn that take the old value back.",
            },
        },
    },
}


#: The most characters of one refused operation that the result repeats.
_MAX_SENT_CHARS = 1500


def _with_sent(result: dict[str, Any], ops: Sequence[object]) -> dict[str, Any]:
    """Add what the model sent to a refused result, and the operation name when it was unreadable.

    Args:
        result: One result of the store.
        ops: The operations as the model sent them.

    Returns:
        The result. A refused one carries ``sent``, the operation as sent, so that the words of the
        person stay in the conversation and only this operation has to be sent again.
    """
    if result.get("ok"):
        return result
    index = result.get("i")
    if not isinstance(index, int) or not 0 <= index < len(ops):
        return result
    sent = ops[index]
    if not result.get("op") and isinstance(sent, Mapping) and isinstance(sent.get("op"), str):
        result["op"] = sent["op"]
    text = json.dumps(sent, ensure_ascii=False, default=str, sort_keys=True)
    result["sent"] = sent if len(text) <= _MAX_SENT_CHARS else text[:_MAX_SENT_CHARS] + "..."
    return result


async def outline_change_executor(
    *,
    ctx: TraceContext,
    ops: list[dict[str, Any]],
    outline: str | None = None,
    create: bool = False,
) -> dict[str, Any]:
    """Apply a list of small operations to the outline, one entry each.

    Args:
        ctx: Trace context. ``ctx.user_id`` is the owner of the outline. ``ctx.session_id`` and
            ``ctx.trace_id`` go into the change log.
        ops: The operations, at most ``MAX_OPS_PER_CALL``.
        outline: The title of the outline. Optional when the person has one outline.
        create: True makes the outline when none has this title.

    Returns:
        ``results``: one item for each operation, applied or refused with a reason. ``lines``: one
        line for each applied change, to show to the person. A refused operation changes nothing and
        does not stop the others.

    Raises:
        OutlineToolError: No user, a malformed list, no outline, or the store failed.
    """
    _require_private_conversation()
    try:
        parsed = parse_ops(ops)
    except OpInvalid as exc:
        raise OutlineToolError(
            "invalid_arguments",
            str(exc),
            retryable=True,
            next_action="Call again with a valid ops list.",
        ) from exc
    user_id = _user(ctx)
    try:
        picked = await _pick(ctx, outline, create=create)
        if isinstance(picked, dict):
            return picked
        row, created = picked
        call = await store.apply_ops(
            user_id,
            row.id,
            parsed,
            author="assistant",
            session_id=_session_uuid(ctx),
            trace_id=ctx.trace_id,
            turn_text=current_turn_message(),
        )
    except SQLAlchemyError as exc:
        raise _unavailable(exc, ctx) from exc
    if call is None:
        raise OutlineToolError(
            "no_such_outline", "The outline is gone.", retryable=False, next_action="Stop."
        )
    results = [_with_sent(r.as_json(), ops) for r in call.results]
    refused = len(results) - call.applied
    payload: dict[str, Any] = {
        "outline": row.title,
        "created": created,
        "applied": call.applied,
        "refused": refused,
        "results": results,
        "lines": [r.applied.line for r in call.results if r.applied is not None],
    }
    if call.applied:
        payload["next_action"] = (
            "Tell the person what changed, in one short line for each change (the lines above). "
            "They can undo any of them."
        )
    if refused:
        payload["refused_note"] = (
            "A refused operation changed nothing, and the applied ones are done: do not send them "
            "again. `sent` repeats what you sent, so no word is lost. Fix each refused one as its "
            "`message` says (for a stale version read `current`), then send only those in a new "
            "call. Tell the person which were not saved and why."
        )
    return payload


outline_change_tool = ToolDefinition(
    name="outline_change",
    description=(
        "Change the living outline of the person, one entry at a time. `ops` is a list of at most "
        "12 small operations. Each has a reason and changes one entry. "
        "add: a new entry (section, title, text, when, people, places, certainty, after). `when` "
        "is the time in their words: the program reads the dates from it, so from and to are "
        "optional. Add a later event of an entry as its own entry. "
        "The result names near entries: if both cannot be true, send contradict. "
        "correct: change fields of one entry (n, v, and the fields). Replacing a date, a place or "
        "words of a statement needs quote, the exact words of the person in this turn, with their "
        "sign that the old value was wrong (no, sorry, I meant ...). A detail that fills a gap "
        "needs none. "
        "move: change the section or the place of one entry (n, v, section, after). "
        "retire: hide one entry; it stays readable (n, v). Also takes back a contradiction that links "
        "entries with nothing in common. "
        "ask: add an open question (text, about). "
        "contradict: a statement that disagrees with an entry that exists. Send a (the entry) and "
        "the new statement (title, text, when, people, places): the program makes its "
        "entry and links both. Or send a and b, two entries that exist, with text and optional "
        "note. Both stay. Entries with nothing in common are refused. "
        "resolve: close a question or a contradiction after the person said how (n, v, note, keep). "
        "basis is `said` when the person said it in this conversation, `inferred` when you "
        "concluded it yourself. An inferred add is stored as to check. A correct, retire or resolve "
        "needs `said`. "
        "A change to an entry needs the v that you read. A stale v is refused and the result shows "
        "the current entry. A refused operation changes nothing and does not stop the others: send only it again, fixed. "
        "The result has one line for each applied change: tell the person. "
        "`outline` names the outline (title); `create=true` makes it when it does not exist. "
        "Write the words of the person, short. Never add what the person did not say. "
        "Not for saved notes (`notes_write`) or files (`artifact_write`). "
        'Example: outline_change(ops=[{"op": "add", "section": "Childhood", "title": "Moved to '
        'Exampleton", "when": "about 1987", "basis": "said", "reason": "the person said it"}]).'
    ),
    category="memory",
    parameters=[
        ToolParameter(
            name="ops",
            type="array",
            description="The operations, 1 to 12.",
            required=True,
            json_schema=_OPS_SCHEMA,
            private=True,
            items_checked_by_tool=True,
        ),
        ToolParameter(
            name="outline",
            type="string",
            description="Title of the outline. Leave out when the person has one outline.",
            required=False,
            private=True,
        ),
        ToolParameter(
            name="create",
            type="boolean",
            description="True makes the outline named in `outline` when it does not exist.",
            required=False,
        ),
    ],
    risk_level="medium",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=30,
    error_codes=error_codes(OutlineToolError),
    max_result_tokens=8_000,
    truncation_next_action="Call outline_read to see what changed.",
    skill_provided=True,
)
