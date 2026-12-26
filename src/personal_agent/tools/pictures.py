"""The ``show_pictures`` tool: pictures in the chat when the person asks to see something (FRE-2006).

One call takes the subjects in the order that the person named them. For each subject it runs one
Brave Image Search request (safe search strict), downloads the best results on the server through the
guarded client, writes each picture new as WebP without metadata, and stores it for the owner of the
conversation. The app shows the row of pictures under the answer, each with its title, its site and a
link to the page. The model never writes a picture address, and the app never contacts a foreign site.

Limits: at most 8 places for each answer (counted across all calls of the turn), at most 2 for each
subject, one hard deadline for the whole call (``settings.pictures_deadline_seconds``). A picture
that cannot be fetched or that is refused keeps its place as a title and a link.

The tool is skill-provided: the model sees it after it loads the ``show-pictures`` skill. It registers
only when ``settings.pictures_enabled`` is on, and the skill is hidden when it is off, so the first
prompt does not change. The log holds counts, never a subject, a title, an address or bytes.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import httpx

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import record_vendor_cost
from personal_agent.pictures import search, store
from personal_agent.pictures.decode import CleanPicture, PictureRefused, normalise_picture
from personal_agent.pictures.download import (
    PictureNotFetched,
    download_picture,
    make_picture_client,
)
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools import web_search_alerts
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

PicturesCode = Literal["missing_subjects", "no_conversation", "answer_full", "search_unavailable"]

#: The most subjects that one call may name.
MAX_SUBJECTS = 8
#: The most places for one subject (ticket: 2).
MAX_PER_SUBJECT = 2
#: How many search results are downloaded for each subject. A few spare ones replace a failed download.
TRY_CANDIDATES = 4
_MAX_SUBJECT_CHARS = 120
#: The time limit of each phase of a request, so one slow site cannot hold the deadline alone.
_PHASE_TIMEOUT_SECONDS = 6.0


class PicturesToolError(ToolError[PicturesCode]):
    """A ``show_pictures`` failure (ADR-0156 D6.1)."""


@dataclass(frozen=True)
class _Place:
    """One place of the answer before it is stored."""

    candidate: search.Candidate
    picture: CleanPicture | None


@dataclass(frozen=True)
class _SubjectOutcome:
    """What one subject gave: its places, or the reason that the search failed."""

    subject: str
    places: tuple[_Place, ...]
    failure: search.SearchFailure | None
    billed: bool


def parse_subjects(raw: object) -> list[str]:
    """Read the subjects argument: a list, a JSON list sent as text, or lines of text.

    Args:
        raw: What the model sent.

    Returns:
        The cleaned subjects in order, without empty ones or repeats (case-insensitive), at most
        ``MAX_SUBJECTS``.
    """
    items: Sequence[object]
    if isinstance(raw, str):
        text = raw.strip()
        decoded: object = None
        if text.startswith("["):
            try:
                decoded = json.loads(text)
            except ValueError:
                decoded = None
        items = decoded if isinstance(decoded, list) else text.splitlines()
    elif isinstance(raw, Sequence):
        items = raw
    else:
        items = []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        subject = re.sub(r"\s+", " ", item).strip()[:_MAX_SUBJECT_CHARS]
        if subject and subject.lower() not in seen:
            seen.add(subject.lower())
            out.append(subject)
    return out[:MAX_SUBJECTS]


def allocate_slots(subject_count: int, free: int) -> list[int]:
    """Give each subject its places in order: at most 2 each, at most ``free`` in all.

    Args:
        subject_count: How many subjects the call names.
        free: How many places the answer still has.

    Returns:
        One number for each subject. A subject after the last free place gets 0.
    """
    slots: list[int] = []
    left = max(free, 0)
    for _ in range(subject_count):
        give = min(MAX_PER_SUBJECT, left)
        slots.append(give)
        left -= give
    return slots


async def _fetch_candidate(client: httpx.AsyncClient, candidate: search.Candidate) -> CleanPicture:
    """Download and clean one candidate; raise on any failure."""
    data = await download_picture(client, candidate.image_url)
    return await asyncio.to_thread(normalise_picture, data)


async def _one_subject(
    client: httpx.AsyncClient, subject: str, slots: int, deadline: float
) -> _SubjectOutcome:
    """Search one subject and fetch its pictures before ``deadline`` (a ``time.monotonic`` value)."""
    try:
        async with asyncio.timeout(max(deadline - time.monotonic(), 0.1)):
            candidates = await search.search_images(client, subject)
    except search.PictureSearchError as exc:
        return _SubjectOutcome(subject, (), exc.kind, exc.billed)
    except TimeoutError:
        return _SubjectOutcome(subject, (), "unavailable", False)
    tried = candidates[:TRY_CANDIDATES]
    tasks = [asyncio.create_task(_fetch_candidate(client, c)) for c in tried]
    late: set[asyncio.Task[CleanPicture]] = set()
    if tasks:
        _, late = await asyncio.wait(tasks, timeout=max(deadline - time.monotonic(), 0))
        for task in late:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    good: list[_Place] = []
    failed: list[_Place] = []
    for candidate, task in zip(tried, tasks, strict=True):
        picture: CleanPicture | None = None
        if task not in late and task.exception() is None:
            picture = task.result()
        else:
            log.info(
                "picture_not_shown",
                reason="deadline" if task in late else _failure_reason(task),
                from_proxy=candidate.from_proxy,
            )
        (good if picture is not None else failed).append(_Place(candidate, picture))
    # A picture that came is taken in the order of the results. A place that is still free keeps the
    # title and the link of a result that failed.
    chosen = good[:slots]
    chosen += failed[: max(slots - len(chosen), 0)]
    return _SubjectOutcome(subject, tuple(chosen), None, True)


def _failure_reason(task: asyncio.Task[CleanPicture]) -> str:
    """Name the reason that a download task gave no picture, for the log: a code, no address."""
    exc = task.exception()
    if isinstance(exc, (PictureNotFetched, PictureRefused)):
        return exc.reason
    return type(exc).__name__ if exc is not None else "none"


async def _record_cost(ctx: TraceContext, count: int) -> float:
    """Write one ``api_costs`` row for each billed search request. Returns the total in USD."""
    cost = settings.brave_search_cost_per_call_usd
    for _ in range(count):
        await record_vendor_cost(
            provider="brave",
            model=search.COST_MODEL,
            tokens=0,
            cost_usd=cost,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            purpose=search.COST_PURPOSE,
        )
    return cost * count


def _identity(ctx: TraceContext) -> tuple[UUID, UUID]:
    """Return the user and the session of the turn, or refuse the call."""
    session: UUID | None = None
    if ctx.session_id:
        try:
            session = UUID(str(ctx.session_id))
        except ValueError:
            session = None
    if ctx.user_id is None or session is None or not ctx.trace_id:
        raise PicturesToolError(
            "no_conversation",
            "Pictures belong to the user of a conversation, and this call has none.",
            retryable=False,
            next_action="Do not call show_pictures again. Tell the person that you cannot show pictures here.",
        )
    return ctx.user_id, session


async def show_pictures_executor(
    subjects: object = None,
    *,
    ctx: TraceContext,
) -> dict[str, object]:
    """Search, fetch and store pictures for the subjects, in order.

    Args:
        subjects: The things the person wants to see, in the order that they named them.
        ctx: Trace context. ``user_id``, ``session_id`` and ``trace_id`` place the pictures.

    Returns:
        A dict with ``shown`` (the places stored), ``subjects`` (for each: its places with number,
        title, site, link and whether the picture came) and ``note``.

    Raises:
        PicturesToolError: No subject, no conversation, the answer is full, or no search was served.
    """
    names = parse_subjects(subjects)
    if not names:
        raise PicturesToolError(
            "missing_subjects",
            "subjects is empty. Name what the person wants to see, one short phrase each.",
            retryable=True,
            next_action="Call show_pictures again with subjects, for example ['Eiffel Tower', 'Notre-Dame'].",
        )
    user_id, session_id = _identity(ctx)
    free = store.MAX_PER_ANSWER - await store.used_places(user_id, session_id, ctx.trace_id)
    if free <= 0:
        raise PicturesToolError(
            "answer_full",
            f"This answer already shows {store.MAX_PER_ANSWER} pictures, the most for one answer.",
            retryable=False,
            next_action="Do not call show_pictures again in this answer. Say what the pictures show.",
        )
    slots = allocate_slots(len(names), free)
    wanted = [(name, n) for name, n in zip(names, slots, strict=True) if n > 0]
    deadline = time.monotonic() + settings.pictures_deadline_seconds
    async with make_picture_client(timeout_seconds=_PHASE_TIMEOUT_SECONDS) as client:
        outcomes = await asyncio.gather(*(_one_subject(client, s, n, deadline) for s, n in wanted))
    billed = sum(1 for o in outcomes if o.billed)
    total_cost = await _record_cost(ctx, billed)
    if billed:
        web_search_alerts.note_search_served(served_cost_usd=total_cost, trace_id=ctx.trace_id)

    served = [o for o in outcomes if o.failure is None]
    if not served:
        kind = outcomes[0].failure if outcomes else "unavailable"
        raise _search_error(kind)
    new = [
        store.NewPicture(
            subject=o.subject,
            title=p.candidate.title,
            site=p.candidate.site,
            page_url=p.candidate.page_url,
            webp=p.picture.webp if p.picture else None,
            width=p.picture.width if p.picture else None,
            height=p.picture.height if p.picture else None,
        )
        for o in served
        for p in o.places
    ]
    stored = await store.add_pictures(user_id, session_id, ctx.trace_id, new) if new else []
    log.info(
        "show_pictures_completed",
        trace_id=ctx.trace_id,
        subjects=len(names),
        searched=len(wanted),
        searches_billed=billed,
        stored=len(stored),
        pictures_ok=sum(1 for s in stored if s.status == "ok"),
        pictures_failed=sum(1 for s in stored if s.status == "failed"),
    )
    return _result(names, stored, outcomes, wanted_names={s for s, _ in wanted})


def _search_error(kind: search.SearchFailure | None) -> PicturesToolError:
    """Build the failure for a call where no subject was searched."""
    if kind in ("no_key", "not_in_plan"):
        return PicturesToolError(
            "search_unavailable",
            "The picture search is not set up here (no key, or the plan has no image search).",
            retryable=False,
            next_action="Do not call show_pictures again. Tell the person that pictures are not available now.",
        )
    return PicturesToolError(
        "search_unavailable",
        "The picture search did not answer.",
        retryable=kind == "rate_limited" or kind == "unavailable",
        next_action="Call show_pictures once more. If it fails again, tell the person that pictures are not available now.",
    )


def _result(
    names: Sequence[str],
    stored: Sequence[store.PictureMeta],
    outcomes: Sequence[_SubjectOutcome],
    *,
    wanted_names: set[str],
) -> dict[str, object]:
    """Build the result that the model reads: titles and links, never bytes."""
    by_subject: dict[str, list[dict[str, object]]] = {}
    for meta in stored:
        by_subject.setdefault(meta.subject, []).append(
            {
                "n": meta.position,
                "title": meta.title,
                "site": meta.site,
                "link": meta.page_url,
                "shown": meta.status == "ok",
            }
        )
    failed_searches = {o.subject for o in outcomes if o.failure is not None}
    rows: list[dict[str, object]] = []
    for name in names:
        row: dict[str, object] = {"subject": name, "pictures": by_subject.get(name, [])}
        if name not in wanted_names:
            row["skipped"] = "no free place left in this answer"
        elif name in failed_searches:
            row["skipped"] = "the search failed"
        elif not by_subject.get(name):
            row["skipped"] = "no picture found"
        rows.append(row)
    return {
        "shown": sum(1 for s in stored if s.status == "ok"),
        "subjects": rows,
        "note": (
            "The app shows these pictures under your answer, in this order, each with its title, site "
            "and link. Do not write picture links or Markdown images. Say in one short line what is "
            "shown. Name each subject that has no picture and say why."
        ),
    }


show_pictures_tool = ToolDefinition(
    name="show_pictures",
    description=(
        "Show pictures in the chat: one search with all the subjects, in the order the person named "
        "them. The server fetches and stores the pictures, and the app shows them under your answer "
        "with their source. At most 2 for each subject and 8 for each answer. Use it only when the "
        "person asks to see something. Not for `web_search`. Example: show_pictures(subjects=['Eiffel Tower', 'Notre-Dame'])."
    ),
    category="read_only",
    parameters=[
        ToolParameter(
            name="subjects",
            type="array",
            description="What to show, one short phrase each (at most 8), in the order of the request.",
            required=True,
            private=True,
            json_schema={
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": _MAX_SUBJECT_CHARS},
                "minItems": 1,
                "maxItems": MAX_SUBJECTS,
            },
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=15,
    error_codes=error_codes(PicturesToolError),
    max_result_tokens=3_000,
    truncation_next_action="Call show_pictures again with fewer subjects.",
    skill_provided=True,
)
