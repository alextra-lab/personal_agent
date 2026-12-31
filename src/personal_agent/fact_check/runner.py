"""The background worker of the facts check (FRE-2011).

One worker task for each process takes the jobs from a queue, one at a time. So the daily limit of a user is
checked and counted without a race, and the local model gets one check at a time. A job is tied to nothing in
the request: it starts in a clean context (no probe mark, no turn recorder, no selection of the turn).

Rules, decided on the server:

* The switch ``fact_check_enabled`` is off by default. Off: nothing starts, no search is paid.
* The automatic check runs only when the user's setting is ``on``. A check on demand runs when it is ``on`` or
  ``on_demand``. ``off`` runs none.
* A probe turn, an eval conversation and a conversation of another user are never checked. The check looks
  again when the job starts.
* The list of statements is made before any row is made (FRE-2031): the local model reads the whole answer,
  section by section when it is long, and lists the statements that can be checked, the most relevant first.
  The privacy guard then asks about each statement, before any query. An answer with nothing to check gets a
  ``done`` row with no item, so that the app can say that the check ran, and when.
* **Rounds of three.** The statements that passed (at most the cap of the answer: 3, one more for about each
  1,000 characters, at most ``fact_check_searches_per_answer``) are checked three at a time. After each round
  the items, the list that waits and the round number are stored and the state event goes out. Before the next
  round the job waits while a chat turn runs (the chat comes first). The list that waits is in the row
  (``fact_checks.plan``), so a check that a restart, the day limit or a long turn stopped is ``failed`` and goes
  on at its next statement when "Check this conversation" runs again. It never starts at statement 1 again,
  and the searches that it made still count against the cap of the answer.
* A turn that starts first goes first: every model call waits while a chat turn is live, and takes a
  ``BACKGROUND`` slot of the deployment (see :mod:`~personal_agent.fact_check.slm`).
* A crash or a restart never leaves ``running``: the task sets ``failed`` in its own ``except`` and the start of
  the gateway sets every ``running`` row to ``failed`` with the reason ``restart``.
* "Check this conversation" (FRE-2017) queues the old answers of one conversation as jobs of a :class:`Run`.
  They go behind every new answer and every "Check this" (priority), newest first. A waiting answer has no
  row: a restart or the daily limit leaves it unchecked, and the next tap continues. The run checks like the
  automatic check (the list, the privacy guard, the rounds, the judges, the daily limit when there is one), but
  the setting ``on_demand`` permits it. It stops for a reason outside the answer (the day is spent, the setting
  turned off, a service is down).
* Telemetry: one log line for each check, with counts, seconds and cost. No text of a statement or a source.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog

from personal_agent.config import settings
from personal_agent.fact_check import store
from personal_agent.fact_check.pipeline import (
    ROUND_SIZE,
    Counts,
    FurtherJudge,
    ItemResult,
    Model,
    SearchResult,
    Statement,
    check_answer,
    guard_statements,
    list_statements,
    relevance_rank,
    split_answer,
    statement_cap,
)
from personal_agent.fact_check.quote import quote_in_answer
from personal_agent.fact_check.rule import Limits
from personal_agent.fact_check.slm import (
    FurtherJudgeClient,
    ModelUnavailableError,
    SlmClient,
    wait_for_idle,
)
from personal_agent.fact_check.views import check_json
from personal_agent.telemetry.trace import SystemTraceContext

log = structlog.get_logger(__name__)

#: How long a job waits for the answer row of its turn, and how often it looks.
ANSWER_WAIT_S = 60.0
ANSWER_POLL_S = 0.5
#: The longest text that a check on demand accepts, in characters.
MAX_SELECTION_CHARS = 600


class _Stop(Exception):
    """A job that must not run (the switch, the setting, no answer). ``reason`` ends a row that exists."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Job:
    """One check to run.

    Attributes:
        session_id: The conversation.
        user_id: The owner.
        message_id: The trace id of the assistant row.
        trigger: ``auto`` (after the answer) or ``ask`` (the person asked for a selection).
        selection: The selected text of a check on demand.
        row_id: The check row, for a job that the route already made (``ask``).
        run: The run of "Check this conversation" that this job belongs to, or ``None``. The job keeps
            ``trigger="auto"`` (the guard, the counter of 3 searches and the origin of its items).
    """

    session_id: UUID
    user_id: UUID
    message_id: str
    trigger: store.Origin
    selection: str | None = None
    row_id: UUID | None = None
    run: Run | None = field(default=None, compare=False)


@dataclass
class Run:
    """One "Check this conversation" run. It lives in memory only, so a restart ends it.

    Attributes:
        session_id: The conversation.
        total: The answers that the run queued.
        done: The answers that the run finished (checked, or left alone because they were checked).
        stopped: The reason code that stopped the run, or empty.
    """

    session_id: UUID
    total: int
    done: int = 0
    stopped: str = ""

    @property
    def active(self) -> bool:
        """Whether answers still wait or run."""
        return not self.stopped and self.done < self.total

    def as_json(self) -> dict[str, Any]:
        """Return the progress for the API."""
        return {
            "total": self.total,
            "done": self.done,
            "stopped": self.stopped or None,
            "active": self.active,
        }


#: The priority of a new answer and of "Check this": first.
PRIORITY_NOW = 0
#: The priority of an old answer that waits for a run of "Check this conversation": behind all the others.
PRIORITY_WAITING = 1

_queue: asyncio.PriorityQueue[tuple[int, int, Job]] | None = None
_worker: asyncio.Task[None] | None = None
_tasks: set[asyncio.Task[None]] = set()
_runs: dict[UUID, Run] = {}
_sequence = itertools.count()
#: One event for each answer whose automatic check is queued or runs. The worker sets it when the job
#: ends, whatever the result. Only a reader that waits for the end of a check uses it (FRE-2033).
_pending: dict[tuple[UUID, str], asyncio.Event] = {}


def pending_check(session_id: UUID, message_id: str) -> asyncio.Event | None:
    """Return the event of the automatic check of an answer, while the check is queued or runs.

    Args:
        session_id: The conversation.
        message_id: The trace id of the answer.

    Returns:
        An event that is set when the check ends, or ``None`` when no automatic check is queued for
        this answer (the switch is off, a probe turn, an eval conversation, or the check ended).
    """
    return _pending.get((session_id, message_id))


def current_limits() -> Limits:
    """Return the two thresholds of the judge from the settings."""
    return Limits(against=settings.fact_check_against, support=settings.fact_check_for)


def _unusable(session_id: UUID, key: str, reason: str) -> None:
    log.warning(
        "fact_check_further_judge_unusable", session_id=str(session_id), judge=key, reason=reason
    )


def further_judges(session_id: UUID) -> list[FurtherJudge]:
    """Return the further judges of the trial, in the order of the setting.

    An entry that is not usable writes one log line (``fact_check_further_judge_unusable``, with its key and a
    reason code) and is left out: the other entries stay. The key of the main judge and a key that an earlier entry
    already uses are left out the same way, so that no two entries of an item have the same name.
    """
    judges: list[FurtherJudge] = []
    taken = {settings.fact_check_judge_model_key}
    for entry in settings.fact_check_further_judges:
        key = entry.key.strip()
        if key in taken:
            reason = "duplicate" if any(j.name == key for j in judges) else "main_judge"
            _unusable(session_id, key, reason)
            continue
        try:
            client = FurtherJudgeClient(key)
        except ModelUnavailableError as exc:
            _unusable(session_id, key, str(exc)[:64])
            continue
        taken.add(key)
        judges.append(
            FurtherJudge(client, key, Limits(against=entry.against, support=entry.support))
        )
    return judges


def judge_fields() -> dict[str, Any]:
    """Return the judge name and thresholds that a check row stores."""
    limits = current_limits()
    return {
        "judge": settings.fact_check_judge_model_key,
        "against": limits.against,
        "support": limits.support,
    }


def lookup_allows(lookup: str, trigger: store.Origin) -> bool:
    """Tell whether the user's setting allows a trigger: ``on`` both, ``on_demand`` only ``ask``."""
    return lookup == "on" or (lookup == "on_demand" and trigger == "ask")


async def _emit(check: store.CheckRow, items: list[store.ItemRow]) -> None:
    """Send the ``fact_check`` state event of a check. A fault is logged and never raised."""
    try:
        from personal_agent.transport.agui.transport import emit_fact_check  # noqa: PLC0415

        await emit_fact_check(session_id=str(check.session_id), payload=check_json(check, items))
    except Exception:  # noqa: BLE001 - the event is an extra
        log.warning("fact_check_event_failed", session_id=str(check.session_id))


async def _snapshot(session_id: UUID, user_id: UUID, message_id: str) -> None:
    """Read the check of an answer and send it as the state event."""
    for check, items in await store.checks_with_items(user_id, session_id=session_id):
        if check.message_id == message_id:
            await _emit(check, items)
            return


class DbBudget:
    """The limits of the searches of one check, kept in the rows (see :mod:`store`)."""

    def __init__(
        self,
        check_id: UUID,
        user_id: UUID,
        session_id: UUID,
        trigger: store.Origin = "auto",
        permit: store.Origin | None = None,
        per_answer: int | None = None,
    ) -> None:
        """Bind the budget to a check row, its owner, its conversation and the kind of check.

        ``permit`` is the kind of check that the setting of the user must allow. It is the trigger, unless a
        run of "Check this conversation" checks like the automatic check and the person asked for it.
        ``per_answer`` is the cap of the answer (see :func:`~personal_agent.fact_check.pipeline.statement_cap`);
        the setting is the default.
        """
        self._per_answer = per_answer
        self._check_id = check_id
        self._user_id = user_id
        self._session_id = session_id
        self._trigger = trigger
        self._permit = permit or trigger

    async def reserve(self) -> str | None:
        """Take one search. ``None`` when allowed, else ``not_allowed``, ``search_limit``, ``ask_limit`` or ``daily_limit``.

        A check on demand has its own counter (one search each, at most
        ``fact_check_ask_searches_per_day`` for the conversation and day). The 3 searches of an answer
        are for the automatic check only.
        """
        # The person can turn the lookup off while a job runs: read the setting again before each search.
        if not await _may_search(self._user_id, self._permit):
            return "not_allowed"
        if self._trigger == "ask":
            return await store.reserve_ask_search(
                self._check_id,
                self._user_id,
                self._session_id,
                datetime.now(UTC).date(),
                per_day=settings.fact_check_ask_searches_per_day,
                daily_usd=settings.fact_check_daily_usd_per_user,
            )
        return await store.reserve_search(
            self._check_id,
            self._user_id,
            datetime.now(UTC).date(),
            per_answer=self._per_answer or settings.fact_check_searches_per_answer,
            daily_usd=settings.fact_check_daily_usd_per_user,
        )

    async def charge(self, usd: float) -> None:
        """Add the cost of a search."""
        await store.charge_search(self._check_id, self._user_id, datetime.now(UTC).date(), usd)


def _web_search(session_id: UUID, user_id: UUID) -> Any:
    """Return the search function: the web search code, with the cost recorded as ``fact_check``."""
    from personal_agent.tools.web import search_for_fact_check  # noqa: PLC0415

    ctx = SystemTraceContext.new("fact_check", session_id=str(session_id), user_id=user_id)

    async def search(query: str) -> SearchResult:
        found = await search_for_fact_check(query, ctx=ctx)
        hits = [
            {
                "title": h.title,
                "url": h.url,
                "content": h.content,
                "published_date": h.published_date,
            }
            for h in found.hits
        ]
        return SearchResult(hits=hits, cost_usd=found.cost_usd, providers_ok=found.providers_ok)

    return search


async def _wait_for_answer(job: Job) -> store.AnswerRow | None:
    """Read the answer of the job, waiting for its row to be stored."""
    deadline = time.monotonic() + ANSWER_WAIT_S
    while True:
        answer = await store.read_answer(job.session_id, job.user_id, job.message_id)
        if answer is not None or time.monotonic() >= deadline:
            return answer
        await asyncio.sleep(ANSWER_POLL_S)


async def _may_search(user_id: UUID, trigger: store.Origin) -> bool:
    """Tell whether the check may go on now: the switch and the user's setting."""
    if not settings.fact_check_enabled:
        return False
    return lookup_allows(await store.get_lookup(user_id), trigger)


def _permit(job: Job) -> store.Origin:
    """Return the kind of check that the setting must allow: a run is asked for by the person, like ``ask``."""
    return "ask" if job.run is not None else job.trigger


async def _allowed(job: Job) -> bool:
    """Tell whether the job may run now."""
    return await _may_search(job.user_id, _permit(job))


def _key(statement: str) -> str:
    """The form of a statement that two reads of it share: lower case, one space."""
    return " ".join(statement.split()).casefold()


def _keeper(
    check_id: UUID, user_id: UUID, origin: store.Origin, round_no: int | None
) -> Callable[[ItemResult], Awaitable[None]]:
    """Return the function that stores one finished item with the number of its round."""

    async def keep(item: ItemResult) -> None:
        await store.add_items(check_id, user_id, [item], origin=origin, round_no=round_no)

    return keep


async def _make_plan(
    client: Model, listed: Sequence[Statement], cap: int, answer: str
) -> tuple[list[Statement], store.NotChecked]:
    """Choose the statements to check from the list: the quote, the relevance limit, the privacy guard, the cap.

    The list is in order, the main claim first. A statement whose quote is not in the answer is left out first,
    before the guard and before any query: the model changed the sentence, and a search for the changed
    sentence could mark a true answer wrong (FRE-2032). A statement below the relevance limit
    (``fact_check_min_relevance``) is left out, but never the main claim. The privacy guard asks about each of
    the others in order, before any query, until ``cap`` of them passed. The text of a statement that was
    left out or dropped is not stored: only a count for each reason and relevance.

    Args:
        client: The local model (the privacy guard).
        listed: The listed statements.
        cap: The most statements to check for this answer.
        answer: The stored answer. A quote is looked for in it.

    Returns:
        The statements to check, and the counts of the others by reason (``cap``, ``private``,
        ``below_limit``, ``quote_not_in_answer``) and relevance. Reasons with no statement are not in the counts.
    """
    in_answer = [s for s in listed if quote_in_answer(answer, s.quote)]
    off_quote = [s for s in listed if s not in in_answer]
    floor = relevance_rank(settings.fact_check_min_relevance)
    wanted = [s for s in in_answer if s.main or relevance_rank(s.relevance or "act") <= floor]
    below = [s for s in in_answer if s not in wanted]
    guarded = await guard_statements(client, wanted, settings.fact_check_private_at, cap)
    others = {
        "cap": guarded.rest,
        "private": guarded.private,
        "below_limit": below,
        "quote_not_in_answer": off_quote,
    }
    return guarded.kept, {
        reason: store.count_by_level(found) for reason, found in others.items() if found
    }


def _add_not_checked(
    counts: store.NotChecked, reason: str, statements: Sequence[Statement]
) -> store.NotChecked:
    """Return ``counts`` with ``statements`` added under ``reason``, by relevance."""
    merged = {r: dict(levels) for r, levels in counts.items()}
    levels = merged.setdefault(reason, {})
    for level, number in store.count_by_level(statements).items():
        levels[level] = levels.get(level, 0) + number
    return merged


async def run_job(
    job: Job,
    model: Model | None = None,
    search: Any = None,
    further: Sequence[FurtherJudge] | None = None,
    idle: Callable[[], Awaitable[None]] | None = None,
) -> str:
    """Run one check from the first read to the last event. It never raises.

    The check of an answer lists its statements once (a selection has one), guards them, stores the list that
    waits, and then checks it in rounds of three. After each round it stores the items and the list that is
    left, announces the check and waits for an idle model (a chat turn first). A job for a row that has a list
    that waits (a check that was stopped) goes on with that list: it lists nothing again and checks no
    statement twice.

    Args:
        job: The job.
        model: The local model. Defaults to :class:`~personal_agent.fact_check.slm.SlmClient`.
        search: The search function. Defaults to the web search code.
        further: The further judges. Defaults to the ones that the setting names (none when it is empty), read
            at the start of each run, so that an edit holds from the next run. Read only when ``model`` is not
            given.
        idle: Waits until no chat turn runs. It runs before each round after the first. Defaults to
            :func:`~personal_agent.fact_check.slm.wait_for_idle`, which gives up after 15 minutes: the job then
            ends ``failed`` with a ``model_busy`` reason and its list stays, so that a run can go on.

    Returns:
        The reason code that ended the job as ``failed``, or an empty string (done, or left alone).
    """
    started = time.monotonic()
    counts = Counts()
    row: store.CheckRow | None = None
    state, reason = "failed", "error"
    announced = job.row_id is not None
    round_no = 0
    nothing = False
    listed: list[Statement] = []
    plan: list[Statement] = []
    try:
        if job.row_id is not None:
            row = await store.get_check(job.user_id, job.row_id)
        if not await _allowed(job):
            raise _Stop("not_allowed")
        answer = await _wait_for_answer(job)
        if answer is None or (answer.channel or "").upper() == "EVAL":
            raise _Stop("no_answer")
        today = datetime.now(UTC).date()
        limit = settings.fact_check_daily_usd_per_user
        if job.run is not None:
            # An old answer of a run: no row before it starts. At the limit the day is spent: no row at all,
            # so that a later run can start it. The claim is one statement, so a second tap starts nothing twice.
            if await store.day_is_spent(job.user_id, today, limit):
                raise _Stop("daily_limit")
            row = await store.begin_run_check(
                job.session_id, job.message_id, job.user_id, **judge_fields()
            )
            if row is None:
                return ""  # it has a check already, or one runs
        client: Model = model or SlmClient()
        persist = job.trigger != "ask"
        resumed = job.run is not None and row is not None and row.pending > 0
        spent = await store.day_is_spent(job.user_id, today, limit)
        not_checked: store.NotChecked = {}
        cap = statement_cap(len(answer.answer), settings.fact_check_searches_per_answer)
        if not persist:
            plan = await _selection_statements(client, answer, job)
        elif resumed and row is not None:
            # A check that was stopped goes on with the list that waits, minus what it checked.
            have = await store.checked_statements(row.id, job.user_id)
            plan = [
                s
                for s in await store.read_plan(row.id, job.user_id)
                if _key(s.statement) not in have
            ]
            round_no = row.rounds
            not_checked = row.not_checked or {}
        elif not spent:
            listed = await list_statements(client, answer.question, answer.answer)
            plan, not_checked = await _make_plan(client, listed, cap, answer.answer)
            counts.private = sum(not_checked.get("private", {}).values())
            counts.off_quote = sum(not_checked.get("quote_not_in_answer", {}).values())
        if row is None:
            # Also with no statement: the app shows that the check ran, and when (owner, 2026-12-28).
            row = await store.begin_check(
                job.session_id, job.message_id, job.user_id, rerun=False, **judge_fields()
            )
        if row is None:
            return ""  # an answer already checked is left alone
        check_id = row.id
        if persist and not resumed and listed:
            await store.save_plan(
                check_id, job.user_id, plan, rounds=0, listed=len(listed), not_checked=not_checked
            )
        elif resumed and not plan:
            await store.save_plan(
                check_id, job.user_id, [], rounds=round_no
            )  # all of it was checked
        if listed or plan or spent or job.row_id is not None:
            announced = True
            await _snapshot(job.session_id, job.user_id, job.message_id)
        if spent:
            counts.reason = "daily_limit"
        elif not (plan or listed or resumed):
            # The row stays (done, ``nothing_to_check``), and only the end is announced.
            announced = True
            nothing = True
        elif plan:
            if further is None and model is None:
                further = further_judges(job.session_id)
            search_fn = search or _web_search(job.session_id, job.user_id)
            budget = DbBudget(
                check_id,
                job.user_id,
                job.session_id,
                job.trigger,
                _permit(job),
                per_answer=cap if persist else None,
            )
            wait = idle or wait_for_idle
            first_round = True
            while plan:
                if not first_round:
                    await wait()  # the chat comes first: no round starts while a turn runs
                first_round = False
                batch, rest = plan[:ROUND_SIZE], plan[ROUND_SIZE:]
                round_no += 1
                items = await check_answer(
                    client,
                    search_fn,
                    budget,
                    batch,
                    answer.answer,
                    counts,
                    current_limits(),
                    on_item=_keeper(
                        check_id, job.user_id, job.trigger, round_no if persist else None
                    ),
                    # The statements passed the privacy guard when the list was made (a selection is the
                    # person's own decision: the route asked the guard and the person may have confirmed).
                    private_at=None,
                    judge_name=settings.fact_check_judge_model_key,
                    further=further or (),
                )
                checked = {_key(i.statement) for i in items}
                plan = [*(s for s in batch if _key(s.statement) not in checked), *rest]
                if persist:
                    await store.save_plan(check_id, job.user_id, plan, rounds=round_no)
                if plan and not counts.reason:
                    # Another round follows: send what this one found now. The end sends the last state.
                    await _snapshot(job.session_id, job.user_id, job.message_id)
                log.info(
                    "fact_check_round",
                    session_id=str(job.session_id),
                    round=round_no,
                    checked=len(items),
                    pending=len(plan),
                    reason=counts.reason,
                    cost_usd=round(counts.cost_usd, 6),
                )
                if counts.reason:
                    break
            if counts.reason == "search_limit":
                # The cap of the answer is used: the statements that wait are counted and not checked.
                not_checked = _add_not_checked(not_checked, "cap", plan)
                plan, counts.reason = [], ""
                if persist:
                    await store.save_plan(
                        check_id, job.user_id, plan, rounds=round_no, not_checked=not_checked
                    )
        if nothing:
            state, reason = "done", "nothing_to_check"
        else:
            state, reason = ("failed", counts.reason) if counts.reason else ("done", "")
    except _Stop as stop:
        state, reason = "failed", stop.reason
    except asyncio.CancelledError:
        state, reason = "failed", "restart"
        await _finish(row, state, reason, started)
        raise
    except ModelUnavailableError as exc:
        state, reason = "failed", f"model_{exc}"[:64]
    except Exception as exc:  # noqa: BLE001 - one reason code, never the text
        state, reason = "failed", type(exc).__name__[:64]
    await _finish(row, state, reason, started)
    if row is not None:
        if announced:
            await _snapshot(job.session_id, job.user_id, job.message_id)
        for name, tally in counts.further.items():
            if tally.down:
                log.warning(
                    "fact_check_further_judge_down",
                    session_id=str(job.session_id),
                    judge=name,
                    reason=tally.down,
                    read=tally.items,
                )
        log.info(
            "fact_check_completed",
            session_id=str(job.session_id),
            trigger=job.trigger,
            run=job.run is not None,
            judge=settings.fact_check_judge_model_key,
            state=state,
            reason=reason,
            listed=len(listed),
            rounds=round_no,
            pending=len(plan),
            statements=counts.statements,
            searches=counts.searches,
            judge_calls=counts.judge_calls,
            chat_calls=counts.chat_calls,
            private_dropped=counts.private,
            quote_not_in_answer=counts.off_quote,
            further={
                name: {"items": tally.items, "calls": tally.calls}
                for name, tally in counts.further.items()
            },
            loops=counts.loops,
            verdicts=counts.verdicts,
            cost_usd=round(counts.cost_usd, 6),
            seconds=round(time.monotonic() - started, 2),
        )
    return reason if state == "failed" else ""


async def _finish(row: store.CheckRow | None, state: str, reason: str, started: float) -> None:
    """Set the end state of a row, shielded from a cancel. A fault is logged and never raised."""
    if row is None:
        return
    try:
        await asyncio.shield(store.finish_check(row.id, state, reason, time.monotonic() - started))
    except Exception:  # noqa: BLE001 - the start sweep still turns a stray ``running`` into ``failed``
        log.warning("fact_check_finish_failed", check_id=str(row.id))


async def _selection_statements(model: Model, answer: store.AnswerRow, job: Job) -> list[Statement]:
    """Make the one statement of a selection: the split reads the selected text alone."""
    selection = (job.selection or "")[:MAX_SELECTION_CHARS]
    found = await split_answer(model, answer.question, selection)
    if not found:
        return []
    return [Statement(found[0].statement, selection, False)]


async def _work() -> None:
    """The worker loop: one job after the other, for the life of the process."""
    assert _queue is not None  # noqa: S101 - set before the task starts
    while True:
        _, _, job = await _queue.get()
        try:
            run = job.run
            if run is not None and run.stopped:
                continue  # the run stopped: this answer stays unchecked and costs no model call
            reason = await run_job(job)
            if run is not None:
                if store.is_outside_reason(reason):
                    run.stopped = reason
                else:
                    run.done += 1
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - run_job does not raise; this keeps the worker alive
            log.exception("fact_check_job_crashed", session_id=str(job.session_id))
        finally:
            done = _pending.pop((job.session_id, job.message_id), None)
            if done is not None:
                done.set()
            _queue.task_done()


def _ensure_worker() -> asyncio.PriorityQueue[tuple[int, int, Job]]:
    """Start the worker task on first use, in a clean context, and return the queue."""
    global _queue, _worker
    if _queue is None:
        _queue = asyncio.PriorityQueue()
    if _worker is None or _worker.done():
        _worker = asyncio.get_running_loop().create_task(_work(), context=contextvars.Context())
    return _queue


def _put(job: Job, priority: int) -> bool:
    """Put a job on the queue of the worker. Never raises. Starts the worker when needed.

    Jobs of the same priority leave in the order they came in.

    Returns:
        Whether the job is on the queue.
    """
    try:
        _ensure_worker().put_nowait((priority, next(_sequence), job))
    except Exception:  # noqa: BLE001 - an aid never reaches the turn
        log.warning("fact_check_enqueue_failed", session_id=str(job.session_id))
        return False
    return True


def enqueue(job: Job) -> bool:
    """Put a job of a new answer or of "Check this" on the queue, before every waiting old answer.

    Args:
        job: The job.

    Returns:
        Whether the job is on the queue.
    """
    return _put(job, PRIORITY_NOW)


def current_run(session_id: UUID) -> Run | None:
    """Return the last run of "Check this conversation" of a conversation in this process, or ``None``."""
    return _runs.get(session_id)


def start_run(session_id: UUID, user_id: UUID, message_ids: Sequence[str]) -> Run:
    """Queue the old answers of a conversation, behind every new answer. A second call during a run queues nothing.

    Args:
        session_id: The conversation.
        user_id: The owner.
        message_ids: The trace ids of the unchecked answers, newest first.

    Returns:
        The run that is active for the conversation: the new one, or the one that was already going.
    """
    current = _runs.get(session_id)
    if current is not None and current.active:
        return current
    run = Run(session_id, total=len(message_ids))
    _runs[session_id] = run
    for message_id in message_ids:
        if not _put(Job(session_id, user_id, message_id, "auto", run=run), PRIORITY_WAITING):
            run.stopped = "unavailable"
            break
    return run


def schedule_after_answer(
    session_id: UUID, user_id: UUID, trace_id: str, *, probe_turn: bool, eval_channel: bool = False
) -> None:
    """Queue the automatic check of an answer, at the end of a turn that ended well.

    Decided here and again when the job starts: the switch, a probe turn, an eval conversation. The user's
    setting is read by the job (they need the database).

    Args:
        session_id: The conversation.
        user_id: The owner.
        trace_id: The trace id of the turn: the ``message_id`` of the answer.
        probe_turn: Whether the turn is a probe turn.
        eval_channel: Whether the conversation belongs to an evaluation run.
    """
    if not settings.fact_check_enabled or probe_turn or eval_channel:
        return
    key = (session_id, trace_id)
    done = _pending.setdefault(key, asyncio.Event())
    if enqueue(Job(session_id, user_id, trace_id, "auto")) is False:
        _pending.pop(key, None)
        done.set()


async def recover_after_restart() -> int:
    """Set every ``running`` check to ``failed`` at the start of the gateway. No check survives a restart.

    Returns:
        The number of rows changed.
    """
    return await store.fail_running("restart")


async def stop_worker() -> None:
    """Cancel the worker at shutdown. The job that runs sets its row to ``failed`` (reason ``restart``)."""
    global _worker
    worker, _worker = _worker, None
    if worker is not None and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
