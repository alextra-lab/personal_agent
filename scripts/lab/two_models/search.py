"""Web search for the models of driver 1, with the spend guard (FRE-2040, stage 2).

Search is offered only in the discussions of phase 1 and phase 2 (spec section 10). The
module is used by the driver alone: the plan runner and the exam runner hold no search tool,
so a step of a plan can never search.

Every search goes through these gates, in this order:

1. the request offers search (the phase and the prompt), and the query is not empty or long;
2. the query holds no text of the exam tasks (a query is an exit path);
3. the control gate, as before a model call: ``PAUSE`` waits, ``STOP`` ends the run;
4. the copy file of master's copy step is fresh (no spend that the owner cannot see);
5. the ledger reserves the worst price, and refuses at the cap or the hard limit;
6. the intent goes to the spend file and the run log with fsync, and only then the HTTP call.

The search goes only through ``personal_agent.tools.web.search_providers``. It writes no
``api_costs`` row and sends no owner alert. No page is fetched.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal

import structlog
from pydantic import BaseModel, ConfigDict, JsonValue

from scripts.lab.core.events import (
    SearchFailed,
    SearchIntent,
    SearchLimits,
    SearchNoKey,
    SearchPaid,
    SearchRefused,
    SpendNotice,
    read_events,
)
from scripts.lab.core.run import Run
from scripts.lab.core.spend import CopyGate, SpendLedger, SpendRefused
from scripts.lab.core.wire import ModelName
from scripts.lab.two_models import texts
from scripts.lab.two_models.plan import PageTerms
from scripts.lab.two_models.scenario import SearchConfig
from scripts.lab.two_models.tasks import Task
from scripts.lab.two_models.view import MAX_SEARCHES_PER_REPLY, SEARCH_PHASES

log = structlog.get_logger(__name__)
MAX_QUERY_CHARS = 300
SHINGLE_WORDS = 5
_WORDS = re.compile(r"[\w'-]+")
Reason = Literal[
    "not_offered",
    "empty",
    "too_long",
    "too_many",
    "query",
    "stale_copy",
    "cap",
    "budget",
    "ledger",
]


class Hit(BaseModel):
    """One search hit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    url: str
    content: str
    provider: str


class SearchOutcome(BaseModel):
    """What one search gave: the merged hits and the cost of each provider that billed.

    Attributes:
        costs: The real cost of each provider that billed.
        unknown: Providers that have a key and ended with no HTTP status (a timeout, a connect
            error). They may have billed, so the guard settles them at their reserved share.
        no_key: Providers that have no key. They made no call and cost nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    hits: tuple[Hit, ...]
    costs: dict[str, float]
    hit_counts: dict[str, int]
    unknown: tuple[str, ...] = ()
    no_key: tuple[str, ...] = ()


#: Runs one search: (query, trace id) to the outcome. Tests inject a fake.
SearchFn = Callable[[str, str], Awaitable[SearchOutcome]]


async def provider_search(query: str, trace_id: str) -> SearchOutcome:
    """Search Exa and Brave through ``search_providers`` of Seshat. This is the paid path.

    It writes no ``api_costs`` row. The keys come from the settings of Seshat, as Seshat reads
    them, and nothing here prints them.

    Args:
        query: The query.
        trace_id: The id of the paid call, for logs.

    Returns:
        The merged hits and the cost of each provider that billed.
    """
    from personal_agent.config import settings  # noqa: PLC0415
    from personal_agent.security import create_guarded_http_client  # noqa: PLC0415
    from personal_agent.tools import web  # noqa: PLC0415

    async with create_guarded_http_client(timeout=settings.web_search_timeout_seconds) as client:
        result = await web.search_providers(query, client=client, trace_id=trace_id)
    keys = {"exa": settings.exa_api_key, "brave": settings.brave_api_key}
    unkeyed = {p for p, k in keys.items() if not (k and k.get_secret_value().strip())}
    # A call with no HTTP status ended before a status: a timeout or a connect error. It may
    # have been billed. A call with a non-2xx status was not billed.
    silent = [c.provider for c in result.calls if c.cost_usd is None and c.http_status is None]
    return SearchOutcome(
        hits=tuple(
            Hit(title=h.title, url=h.url, content=h.content, provider=h.provider)
            for h in result.hits
        ),
        costs={c.provider: c.cost_usd for c in result.calls if c.cost_usd is not None},
        hit_counts={c.provider: len(c.hits) for c in result.calls},
        unknown=tuple(p for p in silent if p not in unkeyed),
        no_key=tuple(p for p in silent if p in unkeyed),
    )


def list_prices_usd() -> dict[str, float]:
    """Return the list price of one call to each provider, from the settings of Seshat."""
    from personal_agent.config import settings  # noqa: PLC0415

    return {
        "exa": settings.exa_search_cost_per_call_usd,
        "brave": settings.brave_search_cost_per_call_usd,
    }


def _shingles(text: str) -> set[tuple[str, ...]]:
    words = [w.casefold() for w in _WORDS.findall(text)]
    return {tuple(words[i : i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1)}


class QueryCheck:
    """Refuses a query that holds text of the exam tasks.

    A query goes to outside services, so it is an exit path. The check refuses a run of
    ``SHINGLE_WORDS`` words that stands in a task, and a number or a name that a task owns.

    Args:
        tasks: The tasks that the query must not hold: exam A and exam B.
        allowed_text: Texts of the script. Their words are never refused as names.
    """

    def __init__(self, tasks: Sequence[Task], allowed_text: str = "") -> None:
        """Index the tasks."""
        self._shingles: set[tuple[str, ...]] = set()
        for task in tasks:
            self._shingles |= _shingles(task.pages_text())
        # max_doc_freq=0 keeps no rare words: only the numbers and the names of the tasks.
        self._terms = PageTerms(tasks, allowed_text, max_doc_freq=0)

    def holds_task_text(self, query: str) -> bool:
        """Return whether the query holds text of a task."""
        return bool(_shingles(query) & self._shingles) or bool(self._terms.terms_in(query))


class SearchTool:
    """Runs the searches that a model asked for in one reply.

    Args:
        run: The run parts (log, control, clock).
        config: The search section of the scenario.
        search_fn: Runs one paid search.
        check: The query check against the exam tasks.
        prices: The list price of one call to each provider. The reservation is their sum
            times ``reserve_margin``. A provider whose billing is unknown is settled at its
            own price times the margin.
    """

    def __init__(
        self,
        run: Run,
        config: SearchConfig,
        search_fn: SearchFn,
        check: QueryCheck,
        prices: Mapping[str, float],
    ) -> None:
        """Hold the parts, start the ledger on a first start, and record the limits in use."""
        self._run = run
        self._config = config
        self._search = search_fn
        self._check = check
        self._prices = dict(prices)
        self._price = round(sum(prices.values()) * config.reserve_margin, 6)
        self._ledger = SpendLedger(config.spend_file, run.clock)
        self._copy = CopyGate(config.copy_file, config.copy_max_age_s, run.clock)
        self._noticed = False
        earlier = read_events(run.dir)
        self._known_ids = {e.call_id for e in earlier if isinstance(e, SearchIntent)}
        self._no_key_noted = {e.provider for e in earlier if isinstance(e, SearchNoKey)}
        if not self._known_ids:
            # The first start of this run: only here may a missing ledger be started. A later
            # start with a missing or empty ledger does not start it, and every search refuses.
            try:
                self._ledger.init(run.events.run_id)
            except SpendRefused as exc:
                log.error("lab_spend_file_not_started", detail=str(exc)[:200])
        last = next((e for e in reversed(earlier) if isinstance(e, SearchLimits)), None)
        changed = last is not None and (
            (last.notice_usd, last.hard_limit_usd) != (config.notice_usd, config.hard_limit_usd)
        )
        run.events.emit(
            SearchLimits(
                notice_usd=config.notice_usd,
                hard_limit_usd=config.hard_limit_usd,
                spend_file=str(config.spend_file),
                exa_price_usd=self._prices.get("exa", 0.0),
                brave_price_usd=self._prices.get("brave", 0.0),
                reserve_margin=config.reserve_margin,
                reserve_usd=self._price,
                changed=changed,
                previous_notice_usd=last.notice_usd if last else None,
                previous_hard_limit_usd=last.hard_limit_usd if last else None,
            ),
            durable=True,
        )

    async def handle(
        self, model: ModelName, phase: str, requests: Sequence[JsonValue], *, offered: bool
    ) -> list[str]:
        """Run the search requests of one reply.

        Args:
            model: The model that asked.
            phase: The phase of the request.
            requests: The ``searches`` list of the reply. An item is a query text or an
                object with a ``query`` field.
            offered: Whether the request offered search to the model.

        Returns:
            One text for each request, in order, for the next prompt of the model.

        Raises:
            StopRun: The owner's ``STOP`` file stands.
        """
        lines: list[str] = []
        for index, raw in enumerate(requests):
            if index >= MAX_SEARCHES_PER_REPLY:
                lines.append(
                    self._refuse(
                        model,
                        phase,
                        "too_many",
                        "",
                        texts.SEARCH_TOO_MANY.format(limit=MAX_SEARCHES_PER_REPLY),
                    )
                )
                continue
            value = raw.get("query") if isinstance(raw, dict) else raw
            query = " ".join(value.split()) if isinstance(value, str) else ""
            lines.append(await self._one(model, phase, query, offered=offered))
        return lines

    def _refuse(
        self,
        model: str,
        phase: str,
        reason: Reason,
        query: str,
        text: str,
        *,
        checked: bool = False,
    ) -> str:
        """Write a refusal. The query text is kept only when the query check has passed it."""
        shown = query[:MAX_QUERY_CHARS] if checked else ""
        self._run.events.emit(
            SearchRefused(
                model=model,
                phase=phase,
                reason=reason,
                query=shown,
                query_hash=hashlib.sha256(query.encode("utf-8")).hexdigest(),
            ),
            durable=True,
        )
        log.info("lab_search_refused", model=model, phase=phase, reason=reason)
        return text

    async def _one(self, model: ModelName, phase: str, query: str, *, offered: bool) -> str:
        def no(reason: Reason, text: str, *, checked: bool = True) -> str:
            return self._refuse(model, phase, reason, query, text, checked=checked)

        if not offered or phase not in SEARCH_PHASES:
            return no("not_offered", texts.SEARCH_NOT_OFFERED, checked=False)
        if not query:
            return no("empty", texts.SEARCH_EMPTY, checked=False)
        if len(query) > MAX_QUERY_CHARS:
            return no(
                "too_long", texts.SEARCH_TOO_LONG.format(limit=MAX_QUERY_CHARS), checked=False
            )
        limit_text = texts.SEARCH_LIMIT.format(limit=self._config.max_per_model_phase)
        if self._check.holds_task_text(query):
            # The refusal costs a search of the cap, and its text is the text of the cap, so
            # that a model cannot probe the check for free or tell the two apart.
            try:
                self._ledger.charge_refusal(
                    run_id=self._run.events.run_id,
                    model=model,
                    phase=phase,
                    max_per_model_phase=self._config.max_per_model_phase,
                )
            except SpendRefused as exc:
                if exc.reason == "cap":
                    return no("cap", limit_text, checked=False)
                log.error("lab_spend_file_refused", detail=str(exc)[:200])
                return no("ledger", texts.SEARCH_UNAVAILABLE, checked=False)
            return no("query", limit_text, checked=False)
        await self._run.control.before_call(f"search:{model}")
        # The wait above may have been long, so the copy is read after it.
        if self._copy.problem() is not None:
            return no("stale_copy", texts.SEARCH_UNAVAILABLE)
        events = self._run.events
        try:
            reservation = self._ledger.reserve(
                run_id=events.run_id,
                model=model,
                phase=phase,
                query=query,
                price_usd=self._price,
                hard_limit_usd=self._config.hard_limit_usd,
                max_per_model_phase=self._config.max_per_model_phase,
                known_ids=self._known_ids,
            )
        except SpendRefused as exc:
            match exc.reason:
                case "cap":
                    return no("cap", limit_text)
                case "budget":
                    return no("budget", texts.SEARCH_BUDGET)
                case "ledger":
                    log.error("lab_spend_file_refused", detail=str(exc)[:200])
                    return no("ledger", texts.SEARCH_UNAVAILABLE)
        self._known_ids.add(reservation.call_id)
        events.emit(
            SearchIntent(
                call_id=reservation.call_id,
                model=model,
                phase=phase,
                providers=("exa", "brave"),
                query=query,
                reserved_usd=reservation.reserved_usd,
                total_usd=reservation.total_usd,
                hard_limit_usd=self._config.hard_limit_usd,
            ),
            durable=True,
        )

        def failed(
            reason: Literal["exception", "settle_failed", "billing_unknown", "not_billed"],
            provider: str = "",
            detail: str = "",
        ) -> None:
            events.emit(
                SearchFailed(
                    call_id=reservation.call_id,
                    model=model,
                    phase=phase,
                    reason=reason,
                    provider=provider,
                    detail=detail[:200],
                ),
                durable=True,
            )

        try:
            outcome = await self._search(query, reservation.call_id)
        except Exception as exc:  # noqa: BLE001 - whether it billed is unknown: the intent stays
            log.error("lab_search_failed", error_type=type(exc).__name__)
            failed("exception", detail=type(exc).__name__)
            return texts.SEARCH_UNAVAILABLE
        # A provider that ended with no status may have billed: it is settled at its reserved
        # share, never at zero.
        shares = {
            p: round(self._prices.get(p, 0.0) * self._config.reserve_margin, 6)
            for p in outcome.unknown
        }
        costs = {**outcome.costs, **shares}
        try:
            total = self._ledger.settle(
                reservation.call_id, events.run_id, costs, unknown=outcome.unknown
            )
        except SpendRefused as exc:
            # The intent stays open at its reserved price, and the next reservation fails closed.
            log.error("lab_spend_file_refused_result", detail=str(exc)[:200])
            failed("settle_failed", detail=exc.reason)
            return texts.SEARCH_UNAVAILABLE
        for provider in outcome.no_key:
            if provider not in self._no_key_noted:
                self._no_key_noted.add(provider)
                events.emit(SearchNoKey(provider=provider), durable=True)
        for provider, cost in costs.items():
            events.emit(
                SearchPaid(
                    call_id=reservation.call_id,
                    model=model,
                    phase=phase,
                    provider=provider,
                    query=query,
                    cost_usd=cost,
                    total_usd=total,
                    hits=outcome.hit_counts.get(provider, 0),
                    billing_unknown=provider in outcome.unknown,
                ),
                durable=True,
            )
        for provider in outcome.unknown:
            failed("billing_unknown", provider=provider, detail="no HTTP status")
        if not costs:
            failed("not_billed")
        if total >= self._config.notice_usd and not self._noticed:
            self._noticed = True
            events.emit(
                SpendNotice(
                    total_usd=total,
                    notice_usd=self._config.notice_usd,
                    hard_limit_usd=self._config.hard_limit_usd,
                ),
                durable=True,
            )
        return self._format(query, outcome)

    def _format(self, query: str, outcome: SearchOutcome) -> str:
        head = texts.SEARCH_RESULT_HEAD.format(query=query)
        if not outcome.hits:
            return f"{head}\n{texts.SEARCH_NO_RESULTS}"
        shown = [
            texts.SEARCH_HIT.format(
                title=" ".join(h.title.split())[:200],
                url=h.url[:300],
                content=" ".join(h.content.split())[: self._config.hit_chars],
            )
            for h in outcome.hits[: self._config.max_results]
        ]
        return head + "\n" + "\n".join(shown)
