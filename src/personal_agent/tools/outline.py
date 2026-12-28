"""The ``outline`` tool: the numbered list of topics of one conversation (FRE-2015).

The person builds a short list with Seshat, by words: build it, add, change, move, mark as covered,
remove, show. The list belongs to the conversation (``sessions.outline``). The program renders it, so
the model shows the list word for word and never rewrites it.

The tool is skill-provided: the model sees it after it loads the ``outline`` skill. The text of the
arguments is private (FRE-1941): the log and the turn capture hold type and length, never the words.
No log line of this module holds an item text, the words of ``start`` or the words of a question of the person. A
result stays in the conversation for the turn only (``result_retention="turn"``): the present list rides every later
turn by itself. ``op=link`` (FRE-2026) gives the model the questions of the person in this conversation, so its result
is private too: the capture holds a mask of it, as for every result of this tool.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from personal_agent import conversation_outline as ol
from personal_agent.service import session_outline as store
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

OutlineCode = Literal[
    "no_conversation",
    "no_outline",
    "outline_exists",
    "invalid_arguments",
    "outline_limit",
    "outline_unavailable",
]

OPERATIONS = ("show", "build", "add", "change", "move", "mark", "remove", "link")


class OutlineToolError(ToolError[OutlineCode]):
    """An ``outline`` failure (ADR-0156 D6.1)."""


def _operation(
    op: str,
    n: object,
    text: object,
    items: object,
    under: object,
    at: object,
    done: object,
    start: object,
    pairs: object = None,
    page: object = None,
    everything: object = None,
) -> Callable[[ol.Outline | None, ol.Talk], ol.Change]:
    """Return the pure function that does one operation on the present list."""
    match op:
        case "show":
            return lambda o, _t: ol.Change(ol._need(o))
        case "build":
            return lambda o, t: ol.build(o, items, t)
        case "add":
            return lambda o, _t: ol.add(o, items if items is not None else text, under, at)
        case "change":
            return lambda o, _t: ol.change(o, n, text)
        case "move":
            return lambda o, _t: ol.move(o, n, under, at)
        case "mark":
            return lambda o, t: ol.mark(o, n, True if done is None else done, t, start)
        case "remove":
            return lambda o, _t: ol.remove(o, n)
        case "link":
            return lambda o, t: ol.link(o, pairs, t, page, everything)
        case _:
            raise OutlineToolError(
                "invalid_arguments",
                f"op must be one of: {', '.join(OPERATIONS)}.",
                retryable=True,
                next_action="Call again with a valid op.",
            )


def _refusal(exc: ol.OutlineRefused) -> OutlineToolError:
    return OutlineToolError(
        exc.code,
        exc.message,
        retryable=exc.code != "outline_exists",
        next_action={
            "no_outline": "Use op=build with items, or tell the person that there is no outline yet.",
            "outline_exists": "Use op=add to extend the outline, or op=show to read it.",
            "outline_limit": "Tell the person that the outline is full. Do not drop items on your own.",
        }.get(exc.code, "Fix the call as the message says and send it again."),
    )


async def outline_executor(
    *,
    ctx: TraceContext,
    op: str,
    n: str | int | float | None = None,
    text: str | None = None,
    items: list[str] | None = None,
    under: str | int | float | None = None,
    at: int | None = None,
    done: bool | None = None,
    start: str | None = None,
    pairs: list[dict[str, Any]] | None = None,
    page: int | None = None,
    all: bool | None = None,  # noqa: A002 - the name of the argument that the model sends
) -> dict[str, Any]:
    """Do one operation on the outline of the conversation of this call.

    Args:
        ctx: Trace context. ``ctx.session_id`` is the conversation and ``ctx.user_id`` its owner.
        op: ``show``, ``build``, ``add``, ``change``, ``move``, ``mark``, ``remove`` or ``link``.
        n: The number of an item (``2``, ``2.1``). ``mark`` and ``remove`` take several; ``remove`` takes
            ``all`` for the whole outline.
        text: The new text, for ``change`` (and a single item for ``add``).
        items: The texts for ``build`` and ``add``. A text that starts with ``- `` is a sub item.
        under: For ``add`` and ``move``: the number of the top item that becomes the parent.
        at: For ``add`` and ``move``: the place among the siblings, from 1. Left out: the end.
        done: For ``mark``: ``True`` (default) covered, ``False`` open again.
        start: For ``mark``: the first words of the message of the person where the subject began. The
            program finds that message and links the item to its turn (FRE-2024). With no single match,
            it uses its own rule.
        pairs: For ``link``: ``[{"n": "2.1", "question": 14}, ...]``, the item and the number of the question
            of the list that the first step of ``link`` gave (FRE-2026). Left out: the first step.
        page: For the first step of ``link``: the page of questions, from 1.
        all: For ``link``: also the items that have a link already, for a correction.

    Returns:
        ``lines``: one short line for each change. ``list``: the whole list, as Markdown, for ``show`` and
        ``build``. ``link`` without ``pairs`` gives ``items``, ``questions``, ``page``, ``pages`` and
        ``questions_total``. ``next_action`` says what to tell the person.

    Raises:
        OutlineToolError: No conversation, no outline, a bad argument, a full list or the store failed.
    """
    try:
        session_id = UUID(ctx.session_id) if ctx.session_id else None
    except ValueError:
        session_id = None
    if ctx.user_id is None or session_id is None:
        raise OutlineToolError(
            "no_conversation",
            "The outline belongs to a conversation of a signed-in person, and this call has none.",
            retryable=False,
            next_action="Tell the person that the outline is not available here.",
        )
    operation = _operation(op, n, text, items, under, at, done, start, pairs, page, all)
    try:
        change = await store.update(session_id, ctx.user_id, operation, current_turn=ctx.trace_id)
    except ol.OutlineRefused as exc:
        raise _refusal(exc) from exc
    except store.NoSession as exc:
        raise OutlineToolError(
            "no_conversation",
            "This conversation is not stored, so it cannot hold an outline.",
            retryable=False,
            next_action="Tell the person that the outline is not available here.",
        ) from exc
    except SQLAlchemyError as exc:
        log.error("outline_store_unavailable", trace_id=ctx.trace_id, error_type=type(exc).__name__)
        raise OutlineToolError(
            "outline_unavailable",
            "The outline store did not answer. Migration 0067 may be missing, or the database is down.",
            retryable=True,
            next_action="Call once more. If it fails again, tell the person that the outline is not available now.",
        ) from exc
    shown = change.outline is not None and op in ("show", "build")
    log.info(
        "outline_operation",
        trace_id=ctx.trace_id,
        op=op,
        items=0 if change.outline is None else ol.count(change.outline),
        linked=0 if change.outline is None else len(ol.turns_of(change.outline)),
    )
    if op != "show" and change.offer is None:
        await _announce(ctx, session_id, change.outline)
    result: dict[str, Any] = {"op": op, "lines": list(change.lines)}
    if change.outline is not None:
        result["count"] = ol.count(change.outline)
    if change.offer is not None:
        result.update(_offered(change.offer))
    elif shown and change.outline is not None:
        result["list"] = ol.render(change.outline)
        result["next_action"] = (
            "Show `list` to the person word for word, as it is. Do not add, drop, reorder or "
            "reword an item."
        )
    else:
        result["next_action"] = (
            "Tell the person the line or lines above, as they are, and nothing more about the list."
            + (" The numbers of the items after it changed." if change.renumbered else "")
        )
    return result


def _offered(offer: ol.Offer) -> dict[str, Any]:
    """Return the fields of the first step of ``link``: what the model needs to choose the questions."""
    result: dict[str, Any] = {
        "items": list(offer.items),
        "questions": list(offer.questions),
        "page": offer.page,
        "pages": offer.pages,
        "questions_total": offer.total,
    }
    if not offer.items:
        result["next_action"] = (
            "Tell the person that no item is covered yet, so nothing can be linked."
            if not offer.covered
            else "Tell the person that every covered item has a link already."
        )
    else:
        more = (
            f" This is page {offer.page} of {offer.pages}: read the other pages with `page` first."
            if offer.pages > 1
            else ""
        )
        result["next_action"] = (
            "Do not show `items` or `questions` to the person." + more + " For each item, take the "
            "question where its subject began and call op=link with pairs=[{n, question}]. Leave out "
            "an item when you are not sure: a wrong link is worse than none. Then tell the person "
            "the lines of the result."
        )
    return result


async def _announce(ctx: TraceContext, session_id: UUID, outline: ol.Outline | None) -> None:
    """Send the state event that tells the app that the list changed. It never fails the call."""
    try:
        from personal_agent.transport.agui.transport import emit_session_outline  # noqa: PLC0415

        await emit_session_outline(session_id=str(session_id), outline=outline)
    except Exception as exc:  # noqa: BLE001 - the change is stored; only the live update is lost
        log.warning("outline_event_failed", trace_id=ctx.trace_id, error_type=type(exc).__name__)


outline_tool = ToolDefinition(
    name="outline",
    description=(
        "The outline of this conversation: a numbered list of topics that the person builds with "
        "you, at most two levels (1, 1.1) and 60 items, each of at most 120 characters. The "
        "program keeps it and renders it. "
        "op=build: make it from `items` (a text that starts with '- ' is a sub item). "
        "op=add: add `items` at the end, or `under` a top item, or at place `at`. "
        "op=change: new `text` for item `n`. "
        "op=move: item `n` goes `under` another top item, or to place `at`. "
        "op=mark: item or items `n` are covered (`done` false: open again). The program links a "
        "covered item to the place in the talk where its subject began. If you know the message of "
        "the person where it began, give its first words as `start`; if you do not, leave `start` out. "
        "op=remove: item or items `n`, or n=all for the whole outline. "
        "op=link: link covered items to where they began, in two calls (see the skill). "
        "op=show: the whole list. "
        "Numbers are text: '2' or '2.1'. The result holds `list` or `lines`: give them to the person "
        "as they are. Not for saved notes (`notes_write`). "
        'Example: outline(op="add", items=["Daily life"], under="1").'
    ),
    category="memory",
    parameters=[
        ToolParameter(
            name="op",
            type="string",
            description="show, build, add, change, move, mark, remove or link.",
            required=True,
            json_schema={"type": "string", "enum": list(OPERATIONS)},
        ),
        ToolParameter(
            name="n",
            type="string",
            description="Number of the item, such as 2 or 2.1. mark and remove take several. remove takes all.",
            required=False,
            json_schema={"type": ["string", "number"]},
        ),
        ToolParameter(
            name="text",
            type="string",
            description="The new text of the item, for change. At most 120 characters.",
            required=False,
            private=True,
        ),
        ToolParameter(
            name="items",
            type="array",
            description="Short texts for build and add: only the topics that the person named. A text that starts with '- ' is a sub item.",
            required=False,
            json_schema={
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": ol.MAX_ITEMS,
            },
            private=True,
        ),
        ToolParameter(
            name="under",
            type="string",
            description="For add and move: the number of the top item that becomes the parent, such as 2.",
            required=False,
            json_schema={"type": ["string", "number"]},
        ),
        ToolParameter(
            name="at",
            type="integer",
            description="For add and move: the place among the siblings, from 1. Left out: the end.",
            required=False,
            json_schema={"type": "integer", "minimum": 1},
        ),
        ToolParameter(
            name="done",
            type="boolean",
            description="For mark: true (default) covered, false open again.",
            required=False,
        ),
        ToolParameter(
            name="start",
            type="string",
            description=(
                "For mark: the first words of the message of the person where the subject began, "
                "copied from the talk. Left out when you are not sure."
            ),
            required=False,
            private=True,
        ),
        ToolParameter(
            name="pairs",
            type="array",
            description="For link, second call: the item n and the number of its question, from the list of the first call.",
            required=False,
            json_schema={
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "n": {"type": ["string", "number"]},
                        "question": {"type": "integer", "minimum": 1},
                    },
                    "required": ["n", "question"],
                },
                "minItems": 1,
                "maxItems": ol.MAX_ITEMS,
            },
            private=True,
        ),
        ToolParameter(
            name="page",
            type="integer",
            description="For link, first call: the page of 60 questions, from 1.",
            required=False,
            json_schema={"type": "integer", "minimum": 1},
            private=True,
        ),
        ToolParameter(
            name="all",
            type="boolean",
            description="For link: also the items that have a link, to correct one.",
            required=False,
            private=True,
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=20,
    error_codes=error_codes(OutlineToolError),
    max_result_tokens=20_000,  # op=link: 60 questions of 160 characters, 60 items, and escaped accents
    result_retention="turn",
    truncation_next_action="Call outline with op=show.",
    skill_provided=True,
)
