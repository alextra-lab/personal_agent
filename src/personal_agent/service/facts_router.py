"""Routes of the facts check for the app (FRE-2011, the server).

* ``GET  /api/facts?session_id=``              the checks of one conversation, with their items
* ``GET  /api/facts/open``                     every conversation of the caller with open items, and a count each
* ``POST /api/facts/items/{id}/decision``      ``{"decision", "correction"}``: open | corrected | kept | unimportant
* ``POST /api/facts/check``                    ``{"session_id", "message_id", "text"}``: check a selected text
* ``POST /api/facts/conversation``             ``{"session_id"}``: check the old answers of one conversation (FRE-2017)
* ``GET|POST /api/facts/settings``             the user's lookup setting: ``on`` | ``on_demand`` | ``off``

The facts check is an aid, not a verdict. Own rows only, for every route: a row of another user answers 404,
as for a row that was never made. A probe identity reaches none of these routes (the allow-list of
``service.auth``). With ``fact_check_enabled`` off, ``GET /api/facts`` answers ``enabled: false`` and every other
route answers 404, and no statement names a table.

Log lines carry counts and ids, never the text of a statement, a quote or a source.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from personal_agent.config import settings
from personal_agent.fact_check import corrections, runner, store
from personal_agent.fact_check.pipeline import statement_cap
from personal_agent.fact_check.plain import clean_plain
from personal_agent.fact_check.quote import spans
from personal_agent.fact_check.slm import SlmClient
from personal_agent.fact_check.views import check_json, open_count
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.telemetry import get_logger
from personal_agent.tools.web import fact_check_search_price_usd

log = get_logger(__name__)

router = APIRouter(prefix="/api/facts", tags=["facts"])

#: The shortest and the longest selected text of a check on demand, in characters.
MIN_SELECTION_CHARS = 8


class DecisionBody(BaseModel):
    """Body of ``POST /api/facts/items/{id}/decision``."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["open", "corrected", "kept", "unimportant"]
    correction: str | None = Field(default=None, max_length=1000)


class CheckBody(BaseModel):
    """Body of ``POST /api/facts/check``."""

    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    message_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=MIN_SELECTION_CHARS, max_length=runner.MAX_SELECTION_CHARS)
    confirm_private: bool = False


class ConversationBody(BaseModel):
    """Body of ``POST /api/facts/conversation``."""

    model_config = ConfigDict(extra="forbid")

    session_id: UUID


class SettingsBody(BaseModel):
    """Body of ``POST /api/facts/settings``."""

    model_config = ConfigDict(extra="forbid")

    lookup: Literal["on", "on_demand", "off"]


def _require_enabled() -> None:
    if not settings.fact_check_enabled:
        raise HTTPException(status_code=404, detail="the facts check is off")


def _uuid(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="the id must be a valid UUID") from exc


def _run_json(session_id: UUID) -> dict[str, Any] | None:
    run = runner.current_run(session_id)
    return run.as_json() if run is not None else None


def _refuse(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


#: How long the route waits for the privacy guard, in seconds.
GUARD_TIMEOUT_S = 30.0


async def _private_probability(selected: str) -> float:
    """Ask the local model how likely a selected text is private. It raises when it cannot say."""
    return await asyncio.wait_for(SlmClient().private(selected, wait=False), GUARD_TIMEOUT_S)


async def _limits(user_id: UUID) -> dict[str, Any]:
    spent = await store.spent_today(user_id, datetime.now(UTC).date())
    cap = settings.fact_check_daily_usd_per_user
    return {
        "searches_per_answer": settings.fact_check_searches_per_answer,
        "ask_searches_per_day": settings.fact_check_ask_searches_per_day,
        # ``None``: no daily limit (the trial, FRE-2031). The spend of the day is still counted.
        "daily_usd": cap,
        "spent_usd": round(spent, 6),
        "paused": "daily_limit" if cap is not None and spent >= cap else None,
    }


async def _unchecked(user_id: UUID, session_id: UUID) -> dict[str, Any] | None:
    """The answers of a conversation without a finished check, and the most that checking them can cost.

    The highest cost is the sum, over the answers, of the searches that the cap of the answer still allows
    (3, one more for about each 1,000 characters, at most ``fact_check_searches_per_answer``; an answer that a
    stop left half checked keeps the searches that it made), times the price of one search at both providers.
    No more searches are made, because one search checks one statement. ``None`` when the conversation is not
    the caller's.
    """
    answers = await store.unchecked_answers(session_id, user_id)
    if answers is None:
        return None
    searches = sum(
        max(
            statement_cap(a.chars, settings.fact_check_searches_per_answer) - a.searches,
            0,
        )
        for a in answers
    )
    return {
        "count": len(answers),
        "max_usd": round(searches * fact_check_search_price_usd(), 6),
    }


@router.get("")
async def list_checks(
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
    session_id: Annotated[str, Query()],
) -> dict[str, Any]:
    """Return the checks of one conversation of the caller.

    Args:
        request_user: The caller.
        session_id: The conversation.

    Returns:
        ``enabled``, ``lookup`` (the setting), ``limits`` (with ``paused``) and ``checks``: one for each
        checked answer, each with its ``items`` (the main claim first), ``icon`` and ``open_count``.
        ``unchecked`` (``count``, ``max_usd``): the answers without a finished check and the most that checking
        them can cost. ``run``: the progress of "Check this conversation" in this process, or ``None``.
    """
    if not settings.fact_check_enabled:
        return {"enabled": False, "lookup": "off", "limits": None, "checks": []}
    rows = await store.checks_with_items(request_user.user_id, session_id=_uuid(session_id))
    unchecked = await _unchecked(request_user.user_id, _uuid(session_id))
    return {
        "enabled": True,
        "lookup": await store.get_lookup(request_user.user_id),
        "limits": await _limits(request_user.user_id),
        "checks": [check_json(c, i) for c, i in rows],
        "unchecked": unchecked or {"count": 0, "max_usd": 0.0},
        # The progress of a conversation of another user is not shown.
        "run": _run_json(_uuid(session_id)) if unchecked is not None else None,
    }


@router.get("/open")
async def list_open(
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Return every conversation of the caller that has an open item that needs a look.

    Args:
        request_user: The caller.

    Returns:
        ``enabled``, ``lookup``, ``limits``, ``total_open`` and ``sessions``: for each conversation its
        ``session_id``, ``open_count`` (open ``wrong`` and ``values_differ`` items, as the red icon counts) and
        its ``checks``, each with only its open items that are not ``confirmed``.
    """
    if not settings.fact_check_enabled:
        return {"enabled": False, "lookup": "off", "limits": None, "total_open": 0, "sessions": []}
    rows = await store.checks_with_items(request_user.user_id, open_only=True)
    by_session: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    counts: dict[UUID, int] = defaultdict(int)
    for check, items in rows:
        by_session[check.session_id].append(check_json(check, items))
        counts[check.session_id] += open_count(items)
    return {
        "enabled": True,
        "lookup": await store.get_lookup(request_user.user_id),
        "limits": await _limits(request_user.user_id),
        "total_open": sum(counts.values()),
        "sessions": [
            {"session_id": str(sid), "open_count": counts[sid], "checks": by_session[sid]}
            for sid in by_session
        ],
    }


@router.get("/settings")
async def read_settings(
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Return the lookup setting of the caller.

    Args:
        request_user: The caller.

    Returns:
        ``enabled`` (the server switch), ``lookup`` (``on``, ``on_demand`` or ``off``) and ``options``.
    """
    lookup = await store.get_lookup(request_user.user_id) if settings.fact_check_enabled else "off"
    return {
        "enabled": settings.fact_check_enabled,
        "lookup": lookup,
        "options": list(store.LOOKUPS),
    }


@router.post("/settings")
async def write_settings(
    body: SettingsBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Store the lookup setting of the caller.

    Args:
        body: ``lookup``: ``on`` (check each answer by itself), ``on_demand`` (only when I ask), ``off``.
        request_user: The caller.

    Returns:
        The setting after the change.

    Raises:
        HTTPException: 404 when the switch is off.
    """
    _require_enabled()
    await store.set_lookup(request_user.user_id, body.lookup)
    return {"enabled": True, "lookup": body.lookup, "options": list(store.LOOKUPS)}


@router.post("/items/{item_id}/decision")
async def decide_item(
    item_id: str,
    body: DecisionBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Store the decision of the caller on one item.

    ``corrected`` stores the correction and gives it to the memory: ONE fact of that turn (the one that holds
    most words of the statement; none on a tie) takes it as its text. A bare value goes into the sentence or
    after "Correction:". The app shows the ``found`` text of the item, the person sees it and saves it (a tap
    on "Correct it" or an edit), and the body carries it. The server never uses ``found`` by itself: only text
    in the body counts. The text is cleaned (no control characters, no Markdown, no links, at most 200
    characters). A later decision other than ``corrected`` gives the old text back to the memory. The stored
    message is not rewritten. ``memory_facts_corrected`` says how many facts the correction reached (0 or 1).

    Args:
        item_id: The item.
        body: The decision and, for ``corrected``, the correction.
        request_user: The caller.

    Returns:
        The item after the change.

    Raises:
        HTTPException: 404 when the switch is off or the item is not the caller's. 422 ``correction_needed``
            when ``corrected`` has no text left after the cleaning.
    """
    _require_enabled()
    pair = await store.get_item(request_user.user_id, _uuid(item_id))
    if pair is None:
        raise HTTPException(status_code=404, detail="Item not found")
    check, item = pair
    correction: str | None = None
    reached = 0
    if body.decision == "corrected":
        correction = clean_plain(body.correction) or None
        if correction is None:
            raise _refuse(422, "correction_needed", "Send the corrected value in `correction`.")
        reached = await _correct_memory(
            request_user.user_id, check.message_id, item.id, item.statement, correction
        )
    elif item.decision == "corrected":
        await _restore_memory(request_user.user_id, check.message_id, item.id)
    changed = await store.set_decision(
        request_user.user_id, item.id, body.decision, correction, reached
    )
    if changed is None:  # pragma: no cover - the item was read a moment ago
        raise HTTPException(status_code=404, detail="Item not found")
    log.info(
        "fact_item_decided", item_id=str(item.id), decision=body.decision, memory_facts=reached
    )
    return {"item": changed.as_json()}


async def _correct_memory(
    user_id: UUID, turn_id: str, item_id: UUID, statement: str, correction: str
) -> int:
    """Give a correction to the memory. A fault is logged and the decision is stored all the same."""
    from personal_agent.service import app as app_module  # noqa: PLC0415

    memory = app_module.memory_service
    if memory is None:
        return 0
    try:
        return await corrections.apply_to_memory(
            memory,
            user_id=user_id,
            turn_id=turn_id,
            item_id=item_id,
            statement=statement,
            correction=correction,
        )
    except Exception:  # noqa: BLE001 - the decision is in Postgres first and must not fail for Neo4j
        log.warning("fact_correction_memory_failed", turn_id=turn_id)
        return 0


async def _restore_memory(user_id: UUID, turn_id: str, item_id: UUID) -> None:
    """Give back the old text of the fact that the item corrected. A fault is logged, never raised."""
    from personal_agent.service import app as app_module  # noqa: PLC0415

    memory = app_module.memory_service
    if memory is None:
        return
    try:
        await corrections.restore_in_memory(
            memory, user_id=user_id, turn_id=turn_id, item_id=item_id
        )
    except Exception:  # noqa: BLE001 - the decision is stored all the same
        log.warning("fact_correction_restore_failed", turn_id=turn_id)


@router.post("/check", status_code=202)
async def check_selection(
    body: CheckBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Check a selected text of one of the caller's answers, on demand.

    The check runs in the background like the automatic one. The route answers at once with the check in
    state ``running``, and the ``fact_check`` event carries the result.

    Args:
        body: The conversation, the answer (``message_id``, its trace id) and the selected text.
        request_user: The caller.

    Returns:
        ``check``: the check of the answer, in state ``running``.

    Raises:
        HTTPException: 404 when the switch is off, or the conversation or answer is not the caller's.
            403 ``lookup_off``. 409 ``ask_limit``, ``daily_limit``, ``private_text`` or ``running``.
            503 ``private_check_failed`` (fail closed). 422 ``text_not_in_answer``.
    """
    _require_enabled()
    user_id = request_user.user_id
    if request_user.is_probe:
        raise HTTPException(status_code=403, detail="not for this identity")
    answer = await store.read_answer(body.session_id, user_id, body.message_id)
    if answer is None or (answer.channel or "").upper() == "EVAL":
        raise HTTPException(status_code=404, detail="Answer not found")
    if not runner.lookup_allows(await store.get_lookup(user_id), "ask"):
        raise _refuse(403, "lookup_off", "The lookup is off in your settings.")
    if not spans(answer.answer, body.text):
        raise _refuse(422, "text_not_in_answer", "The selected text is not in the answer.")
    limits = await _limits(user_id)
    if limits["paused"]:
        raise _refuse(409, "daily_limit", "The daily limit of the facts check is spent.")
    if (
        await store.ask_searches_today(body.session_id, datetime.now(UTC).date())
        >= settings.fact_check_ask_searches_per_day
    ):
        raise _refuse(409, "ask_limit", "This conversation used its checks on demand for today.")
    if not body.confirm_private:
        # The privacy guard. Fail closed: no answer of the model means no search. A selection is the person's
        # own decision, so the person can send it anyway with ``confirm_private``.
        try:
            probability = await _private_probability(body.text)
        except Exception as exc:  # noqa: BLE001 - one reason code, never the text
            log.warning(
                "fact_check_private_guard_failed",
                session_id=str(body.session_id),
                error_type=type(exc).__name__,
            )
            raise _refuse(
                503,
                "private_check_failed",
                "The privacy check did not answer, so nothing was searched.",
            ) from exc
        if probability >= settings.fact_check_private_at:
            log.info("fact_check_private_text", session_id=str(body.session_id))
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "private_text",
                    "message": "This looks private, so it is not searched on the internet.",
                    "confirm_field": "confirm_private",
                },
            )
    row = await store.begin_check(
        body.session_id, body.message_id, user_id, rerun=True, **runner.judge_fields()
    )
    if row is None:
        raise _refuse(409, "running", "A check of this answer is running.")
    runner.enqueue(
        runner.Job(
            body.session_id, user_id, body.message_id, "ask", selection=body.text, row_id=row.id
        )
    )
    log.info("fact_check_requested", session_id=str(body.session_id), text_chars=len(body.text))
    rows = await store.checks_with_items(user_id, session_id=body.session_id)
    pair = next(((c, i) for c, i in rows if c.id == row.id), (row, []))
    return {"check": check_json(*pair)}


@router.post("/conversation", status_code=202)
async def check_conversation(
    body: ConversationBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Check the old answers of one of the caller's conversations, newest first, in the background.

    The jobs wait behind every new answer and every "Check this". A waiting answer has no row. A second call
    during the run queues nothing and answers with the progress. The daily limit stops the run, and the next
    call on a later day continues with the answers that stayed unchecked.

    Args:
        body: The conversation.
        request_user: The caller.

    Returns:
        ``run`` (``total``, ``done``, ``stopped``, ``active``) and ``unchecked`` (``count``, ``max_usd``).

    Raises:
        HTTPException: 404 when the switch is off, or the conversation is not the caller's (or is an
            evaluation conversation). 403 for a probe identity and 403 ``lookup_off``. 409 ``daily_limit``.
    """
    _require_enabled()
    user_id = request_user.user_id
    if request_user.is_probe:
        raise HTTPException(status_code=403, detail="not for this identity")
    ids = await store.unchecked_message_ids(body.session_id, user_id)
    if ids is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not runner.lookup_allows(await store.get_lookup(user_id), "ask"):
        raise _refuse(403, "lookup_off", "The lookup is off in your settings.")
    current = runner.current_run(body.session_id)
    if current is None or not current.active:
        if (await _limits(user_id))["paused"]:
            raise _refuse(409, "daily_limit", "The daily limit of the facts check is spent.")
        if ids:
            current = runner.start_run(body.session_id, user_id, ids)
            log.info("fact_check_run_started", session_id=str(body.session_id), answers=len(ids))
    return {
        "run": current.as_json() if current is not None else None,
        "unchecked": await _unchecked(user_id, body.session_id),
    }
