"""Tests for web search in the lab (FRE-2040, stage 2): the gates, the events and the spend.

Nothing here reaches Exa or Brave. The search function is a fake, or the real one on an
``httpx.MockTransport``.
"""

from __future__ import annotations

import ast
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr
from scripts.lab.core.caller import Caller
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.events import (
    ControlSignal,
    EventLog,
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
from scripts.lab.core.spend import SpendLedger, SpendRefused
from scripts.lab.core.wire import CallResult, Catalog, WireCall
from scripts.lab.two_models import texts
from scripts.lab.two_models.fake import FakeClock, FakeCopyStep, FakeSearch, dry_tasks
from scripts.lab.two_models.scenario import SearchConfig
from scripts.lab.two_models.search import (
    Hit,
    QueryCheck,
    SearchOutcome,
    SearchTool,
    provider_search,
)

OK = "harbor committee relay commissioning records"
REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "test_tools" / "fixtures" / "web_search"
PRICES = {"exa": 0.007, "brave": 0.005}
PRICE = 0.024


class Rig:
    """A run with a search tool, a fake clock, a fake copy step and a fake search function."""

    def __init__(self, tmp_path: Path, name: str = "run", **config: object) -> None:
        self.clock = FakeClock()
        self.root = tmp_path
        self.config = SearchConfig(
            spend_file=tmp_path / "lab-spend" / "spend.jsonl",
            copy_file=tmp_path / "lab-spend" / "copy.seq",
            **config,  # type: ignore[arg-type]
        )
        self.copy = FakeCopyStep(self.config.copy_file, self.clock)
        self.search = FakeSearch()
        run_dir = tmp_path / name
        self.events = EventLog.open(run_dir, self.clock)
        self.control = Control(
            run_dir, self.events, sleep=self.clock.sleep, clock=self.clock, poll_s=10.0
        )

        async def unused(call: WireCall) -> CallResult:
            raise AssertionError("no model call in this test")

        caller = Caller(self.events, self.control, Catalog(), unused, self.clock.sleep)
        self.run = Run.assemble(run_dir, self.events, self.control, caller, self.clock)
        exam = [t for t in dry_tasks()[0] if t.set in ("exam_a", "exam_b")]
        self.tool = SearchTool(self.run, self.config, self.search, QueryCheck(exam), PRICES)
        self.run_dir = run_dir

    def seen(self, kind: type) -> list:
        return [e for e in read_events(self.run_dir) if isinstance(e, kind)]

    def spend_lines(self) -> list[str]:
        path = self.config.spend_file
        lines = path.read_text().splitlines() if path.exists() else []
        return [x for x in lines if json.loads(x)["t"] != "init"]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def flow(rig: Rig) -> list:
    """The events of the run, without the start record of the limits."""
    return [e for e in read_events(rig.run_dir) if not isinstance(e, SearchLimits)]


async def ask(rig: Rig, query: str = OK, *, phase: str = "phase1", model: str = "glimmer") -> str:
    lines = await rig.tool.handle(model, phase, [{"query": query}], offered=True)  # type: ignore[arg-type]
    return lines[0]


# --------------------------------------------------------------------------- the paid path
@pytest.mark.asyncio
async def test_a_paid_search_writes_an_intent_first_and_each_paid_call_as_an_event(
    rig: Rig,
) -> None:
    text = await ask(rig)
    assert "Harbor committee notes" in text and "https://example.invalid/harbor" in text
    kinds = [type(e).__name__ for e in flow(rig)]
    assert kinds == ["SearchIntent", "SearchPaid", "SearchPaid"]
    intent, exa, brave = flow(rig)
    assert intent.model == "glimmer" and intent.query == OK and intent.reserved_usd == PRICE
    assert (exa.provider, exa.cost_usd, exa.model, exa.query) == ("exa", 0.0103, "glimmer", OK)
    assert (brave.provider, brave.cost_usd) == ("brave", 0.005)
    assert exa.total_usd == pytest.approx(0.0153) and exa.ts.tzinfo is not None
    ledger = [json.loads(x) for x in rig.spend_lines()]
    assert [x["t"] for x in ledger] == ["intent", "settled"]
    assert ledger[1]["costs"] == {"exa": 0.0103, "brave": 0.005}


@pytest.mark.asyncio
async def test_the_intent_is_on_disk_before_the_http_call(rig: Rig) -> None:
    seen: dict[str, list[str]] = {}

    async def spy(query: str, trace_id: str) -> SearchOutcome:
        seen["ledger"] = rig.spend_lines()
        seen["events"] = [type(e).__name__ for e in flow(rig)]
        return await FakeSearch()(query, trace_id)

    rig.tool._search = spy  # noqa: SLF001
    await ask(rig)
    assert [json.loads(x)["t"] for x in seen["ledger"]] == ["intent"]
    assert seen["events"] == ["SearchIntent"]


@pytest.mark.asyncio
async def test_a_crash_after_the_call_leaves_an_intent_that_counts_at_its_reserved_price(
    rig: Rig,
) -> None:
    async def dies(query: str, trace_id: str) -> SearchOutcome:
        raise RuntimeError("the process is gone")

    rig.tool._search = dies  # noqa: SLF001
    text = await ask(rig)
    assert text == texts.SEARCH_UNAVAILABLE
    assert [json.loads(x)["t"] for x in rig.spend_lines()] == ["intent"]
    assert SpendLedger(rig.config.spend_file, rig.clock).total() == pytest.approx(PRICE)


@pytest.mark.asyncio
async def test_two_runs_of_one_scenario_share_one_spend_total(tmp_path: Path) -> None:
    a = Rig(tmp_path, "run-a")
    await ask(a)
    b = Rig(tmp_path, "run-b")  # a second run, the same spend file
    await ask(b)
    intent = b.seen(SearchIntent)[0]
    assert intent.total_usd == pytest.approx(0.0153 + PRICE)  # it saw the spend of run A
    assert a.events.run_id != b.events.run_id
    assert len(a.spend_lines()) == 4
    assert SpendLedger(a.config.spend_file, a.clock).total() == pytest.approx(0.0306)


@pytest.mark.asyncio
async def test_a_call_at_the_hard_limit_is_refused_with_a_neutral_text_and_no_paid_call(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, notice_usd=0.01, hard_limit_usd=0.03)
    assert "Harbor" in await ask(rig)  # 0.024 fits under 0.03
    text = await ask(rig)  # 0.0153 + 0.024 passes 0.03
    assert text == texts.SEARCH_BUDGET
    assert len(rig.search.queries) == 1  # no second paid call
    assert [type(e).__name__ for e in flow(rig)][-1] == "SearchRefused"
    assert rig.seen(SearchRefused)[-1].reason == "budget"
    assert len(rig.spend_lines()) == 2  # no intent for the refused call
    assert "budget" in texts.SEARCH_BUDGET and "$" not in texts.SEARCH_BUDGET


@pytest.mark.asyncio
async def test_a_stale_or_missing_copy_file_refuses_a_paid_call(rig: Rig) -> None:
    rig.copy.frozen = True
    stamp = rig.clock.now.timestamp() - 901
    os.utime(rig.config.copy_file, (stamp, stamp))
    assert await ask(rig) == texts.SEARCH_UNAVAILABLE
    rig.config.copy_file.unlink()
    assert await ask(rig) == texts.SEARCH_UNAVAILABLE
    assert [e.reason for e in rig.seen(SearchRefused)] == ["stale_copy", "stale_copy"]
    assert rig.search.queries == [] and rig.spend_lines() == []
    assert "page" not in texts.SEARCH_UNAVAILABLE  # the text names no watch page


@pytest.mark.asyncio
async def test_the_notice_event_comes_once_when_the_total_passes_the_notice_level(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, notice_usd=0.02)
    await ask(rig)
    assert rig.seen(SpendNotice) == []
    await ask(rig)
    await ask(rig)
    notices = rig.seen(SpendNotice)
    assert len(notices) == 1 and notices[0].total_usd >= 0.02
    assert (notices[0].notice_usd, notices[0].hard_limit_usd) == (0.02, 10.0)


@pytest.mark.asyncio
async def test_the_search_cap_is_for_each_model_and_phase_and_survives_a_restart(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, max_per_model_phase=2)
    for _ in range(2):
        assert "Harbor" in await ask(rig)
    assert await ask(rig) == texts.SEARCH_LIMIT.format(limit=2)
    assert "Harbor" in await ask(rig, model="qwen4")
    assert "Harbor" in await ask(rig, phase="phase2")
    again = SearchTool(rig.run, rig.config, rig.search, QueryCheck([]), PRICES)  # a second start
    assert (await again.handle("glimmer", "phase1", [{"query": OK}], offered=True))[
        0
    ] == texts.SEARCH_LIMIT.format(limit=2)


@pytest.mark.asyncio
async def test_a_reply_may_hold_two_searches_and_the_third_is_not_run(rig: Rig) -> None:
    lines = await rig.tool.handle(
        "glimmer", "phase1", [{"query": OK}, OK + " two", {"query": OK + " three"}], offered=True
    )
    assert "Harbor" in lines[0] and "Harbor" in lines[1]
    assert lines[2] == texts.SEARCH_TOO_MANY.format(limit=2)
    assert len(rig.search.queries) == 2


@pytest.mark.asyncio
async def test_an_empty_or_long_query_is_refused(rig: Rig) -> None:
    assert await ask(rig, "   ") == texts.SEARCH_EMPTY
    assert await ask(rig, "word " * 200) == texts.SEARCH_TOO_LONG.format(limit=300)
    assert rig.search.queries == []


# --------------------------------------------------------------------------- where search is allowed
@pytest.mark.asyncio
async def test_search_is_refused_in_phase_0_in_the_exam_and_when_the_request_does_not_offer_it(
    rig: Rig,
) -> None:
    for phase in ("phase0", "exam", "plan"):
        line = (await rig.tool.handle("glimmer", phase, [{"query": OK}], offered=True))[0]
        assert line == texts.SEARCH_NOT_OFFERED, phase
    line = (await rig.tool.handle("glimmer", "phase1", [{"query": OK}], offered=False))[0]
    assert line == texts.SEARCH_NOT_OFFERED
    assert rig.search.queries == [] and rig.spend_lines() == []
    assert {e.reason for e in rig.seen(SearchRefused)} == {"not_offered"}


# --------------------------------------------------------------------------- the query check
def test_the_query_check_refuses_text_of_an_exam_task_and_passes_other_text() -> None:
    exam = [t for t in dry_tasks()[0] if t.set in ("exam_a", "exam_b")]
    check = QueryCheck(exam)
    assert check.holds_task_text("what is it: the Dravik relay reports a capacity of 45 units")
    assert check.holds_task_text("commissioned by the harbor committee in year 1953")
    assert check.holds_task_text("Osmel")  # a name of a task
    assert check.holds_task_text("figure 1963 capacity")  # a number of a task
    assert not check.holds_task_text(OK)
    assert not check.holds_task_text("how do relays work in a harbor")


@pytest.mark.asyncio
async def test_a_refused_query_is_not_written_to_the_log_and_the_text_does_not_name_the_term(
    rig: Rig,
) -> None:
    leak = "the Dravik relay reports a capacity of 45 units per cycle"
    text = await ask(rig, leak)
    assert text == texts.SEARCH_LIMIT.format(limit=5) and "Dravik" not in text
    refused = rig.seen(SearchRefused)[0]
    assert (refused.reason, refused.query) == ("query", "") and len(refused.query_hash) == 64
    assert "Dravik" not in (rig.run_dir / "events.jsonl").read_text()
    assert rig.search.queries == []
    assert [json.loads(x)["t"] for x in rig.spend_lines()] == ["refused"]  # it counts in the cap


# --------------------------------------------------------------------------- PAUSE and STOP
@pytest.mark.asyncio
async def test_stop_comes_before_a_search_like_before_a_model_call(rig: Rig) -> None:
    (rig.run_dir / "STOP").write_text("")
    with pytest.raises(StopRun):
        await ask(rig)
    signals = rig.seen(ControlSignal)
    assert signals[0].signal == "STOP" and signals[0].where == "search:glimmer"
    assert rig.search.queries == [] and rig.spend_lines() == []


@pytest.mark.asyncio
async def test_pause_holds_a_search_and_the_copy_file_is_read_after_the_wait(rig: Rig) -> None:
    pause = rig.run_dir / "PAUSE"
    pause.write_text("")
    sleeps = {"n": 0}

    def hook(_total: float) -> None:
        sleeps["n"] += 1
        if sleeps["n"] == 3:
            pause.unlink()
            rig.copy.frozen = True  # the copy step died during the pause
            stamp = rig.clock.now.timestamp() - 3600
            os.utime(rig.config.copy_file, (stamp, stamp))

    rig.clock.on_sleep.append(hook)
    assert await ask(rig) == texts.SEARCH_UNAVAILABLE
    assert [(s.signal, s.state) for s in rig.seen(ControlSignal)] == [
        ("PAUSE", "seen"),
        ("PAUSE", "released"),
    ]
    assert rig.search.queries == []


# --------------------------------------------------------------------------- the real path
@pytest.mark.asyncio
async def test_the_real_search_uses_the_public_provider_call_and_writes_no_cost_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.tools import web

    monkeypatch.setattr(web.settings, "exa_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(web.settings, "brave_api_key", SecretStr("test-key-not-real"))
    exa = json.loads((FIXTURES / "exa_search.json").read_text()) | {
        "costDollars": {"total": 0.0123}
    }
    brave = json.loads((FIXTURES / "brave_llm_context.json").read_text())

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=exa if request.url.host == "api.exa.ai" else brave)

    def client(**_: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    record, executor = AsyncMock(), AsyncMock()
    with (
        patch("personal_agent.security.create_guarded_http_client", client),
        patch.object(web, "record_vendor_cost", record),
        patch.object(web, "web_search_executor", executor),
    ):
        outcome = await provider_search("paris temperature", "trace")
    assert outcome.costs == {"exa": 0.0123, "brave": web.settings.brave_search_cost_per_call_usd}
    assert outcome.hits and outcome.hit_counts["exa"] > 0
    record.assert_not_called()
    executor.assert_not_called()


def test_the_lab_never_names_the_tool_that_writes_cost_rows() -> None:
    banned = {"web_search_executor", "record_vendor_cost", "_record_search_cost", "_call_provider"}
    for path in (REPO / "scripts" / "lab").rglob("*.py"):
        tree = ast.parse(path.read_text())
        used: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                used.add(node.id)
            elif isinstance(node, ast.Attribute):
                used.add(node.attr)
            elif isinstance(node, ast.ImportFrom | ast.Import):
                used |= {a.name.split(".")[-1] for a in node.names}
        assert not used & banned, (path, used & banned)


def test_no_step_of_a_plan_and_no_exam_code_holds_a_search_tool() -> None:
    folder = REPO / "scripts" / "lab" / "two_models"
    for name in ("runner.py", "plan.py", "scoring.py", "exam.py", "tasks.py"):
        source = (folder / name).read_text()
        assert "two_models.search" not in source and "SearchTool" not in source, name
        assert "search_fn" not in source and "provider_search" not in source, name


@pytest.mark.asyncio
async def test_a_failed_write_of_the_result_does_not_end_the_run_and_the_intent_stays_open(
    rig: Rig,
) -> None:
    with patch.object(rig.tool._ledger, "settle", side_effect=SpendRefused("ledger")):  # noqa: SLF001
        text = await ask(rig)
    assert text == texts.SEARCH_UNAVAILABLE  # the call was made, and the run goes on
    assert rig.search.queries == [OK]
    assert [json.loads(x)["t"] for x in rig.spend_lines()] == ["intent"]
    assert SpendLedger(rig.config.spend_file, rig.clock).total() == pytest.approx(PRICE)
    assert "Harbor" in await ask(rig)  # the next search works and sees the open reservation
    assert rig.seen(SearchIntent)[-1].total_usd == pytest.approx(2 * PRICE)


# --------------------------------------------------------------------------- review of PR 1801
def outcome(costs: dict[str, float], unknown: tuple[str, ...] = (), no_key: tuple[str, ...] = ()):
    hit = Hit(title="t", url="https://example.invalid/x", content="c", provider="brave")
    return SearchOutcome(
        hits=(hit,),
        costs=costs,
        hit_counts={"brave": 1},
        unknown=unknown,
        no_key=no_key,
    )


def fixed(result: SearchOutcome):
    async def fn(query: str, trace_id: str) -> SearchOutcome:
        return result

    return fn


@pytest.mark.asyncio
async def test_a_provider_with_no_status_is_settled_at_its_reserved_share_not_at_zero(
    rig: Rig,
) -> None:
    rig.tool._search = fixed(outcome({"brave": 0.005}, unknown=("exa",)))  # noqa: SLF001
    await ask(rig)
    settled = json.loads(rig.spend_lines()[-1])
    assert settled["costs"] == {"brave": 0.005, "exa": 0.014}  # 0.007 times the margin 2.0
    assert settled["unknown"] == ["exa"]
    assert SpendLedger(rig.config.spend_file, rig.clock).total() == pytest.approx(0.019)
    paid = {e.provider: e for e in rig.seen(SearchPaid)}
    assert paid["exa"].billing_unknown and paid["exa"].cost_usd == 0.014
    assert not paid["brave"].billing_unknown
    failed = rig.seen(SearchFailed)
    assert [(e.reason, e.provider) for e in failed] == [("billing_unknown", "exa")]


@pytest.mark.asyncio
async def test_two_silent_providers_keep_the_whole_reservation_in_the_total(rig: Rig) -> None:
    rig.tool._search = fixed(outcome({}, unknown=("exa", "brave")))  # noqa: SLF001
    await ask(rig)
    assert SpendLedger(rig.config.spend_file, rig.clock).total() == pytest.approx(PRICE)


@pytest.mark.asyncio
async def test_a_provider_with_no_key_costs_nothing_and_is_noted_once_for_each_run(
    rig: Rig,
) -> None:
    rig.tool._search = fixed(outcome({"brave": 0.005}, no_key=("exa",)))  # noqa: SLF001
    await ask(rig)
    await ask(rig)
    assert [e.provider for e in rig.seen(SearchNoKey)] == ["exa"]
    assert SpendLedger(rig.config.spend_file, rig.clock).total() == pytest.approx(0.01)
    assert rig.seen(SearchFailed) == []
    again = SearchTool(rig.run, rig.config, rig.tool._search, QueryCheck([]), PRICES)  # noqa: SLF001
    await again.handle("glimmer", "phase1", [{"query": OK}], offered=True)
    assert len(rig.seen(SearchNoKey)) == 1  # a second start does not note it again


@pytest.mark.asyncio
async def test_a_search_that_nobody_billed_has_a_closing_event(rig: Rig) -> None:
    rig.tool._search = fixed(outcome({}, no_key=("exa", "brave")))  # noqa: SLF001
    await ask(rig)
    assert [e.reason for e in rig.seen(SearchFailed)] == ["not_billed"]
    assert {e.provider for e in rig.seen(SearchNoKey)} == {"exa", "brave"}


def _client(handle) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
async def test_the_real_search_tells_silent_failures_from_statuses_and_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.tools import web

    monkeypatch.setattr(web.settings, "exa_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(web.settings, "brave_api_key", SecretStr("test-key-not-real"))
    brave = json.loads((FIXTURES / "brave_llm_context.json").read_text())

    def run(exa: httpx.Response | Exception, key_of_brave: bool = True):
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.exa.ai":
                if isinstance(exa, Exception):
                    raise exa
                return exa
            return httpx.Response(200, json=brave)

        if not key_of_brave:
            monkeypatch.setattr(web.settings, "brave_api_key", SecretStr(""))
        return patch(
            "personal_agent.security.create_guarded_http_client", lambda **_: _client(handle)
        )

    with run(httpx.ReadTimeout("slow")):
        silent = await provider_search("q", "t")
    assert silent.unknown == ("exa",) and silent.no_key == () and "exa" not in silent.costs
    with run(httpx.Response(429, json={"error": "x"})):
        refused = await provider_search("q", "t")
    assert refused.unknown == () and refused.no_key == ()  # a status came: not billed
    with run(httpx.ConnectError("no route"), key_of_brave=False):
        both = await provider_search("q", "t")
    assert both.unknown == ("exa",) and both.no_key == ("brave",)


@pytest.mark.asyncio
async def test_an_exception_and_a_failed_settle_each_write_a_search_failed_event(
    rig: Rig,
) -> None:
    async def dies(query: str, trace_id: str) -> SearchOutcome:
        raise RuntimeError("gone")

    rig.tool._search = dies  # noqa: SLF001
    await ask(rig)
    rig.tool._search = rig.search  # noqa: SLF001
    with patch.object(rig.tool._ledger, "settle", side_effect=SpendRefused("ledger")):  # noqa: SLF001
        await ask(rig)
    assert [e.reason for e in rig.seen(SearchFailed)] == ["exception", "settle_failed"]
    closed = {e.call_id for e in rig.seen(SearchFailed)}
    assert {e.call_id for e in rig.seen(SearchIntent)} == closed  # no intent is left open


# ------------------------------------------------ the ledger is never started by a search
@pytest.mark.asyncio
async def test_a_missing_ledger_is_started_on_the_first_start_and_never_after_a_search(
    tmp_path: Path,
) -> None:
    first = Rig(tmp_path)
    assert first.config.spend_file.exists()  # the first start of a run started it
    await ask(first)
    first.config.spend_file.unlink()  # the file is lost
    second = SearchTool(first.run, first.config, first.search, QueryCheck([]), PRICES)
    text = (await second.handle("glimmer", "phase1", [{"query": OK}], offered=True))[0]
    assert text == texts.SEARCH_UNAVAILABLE
    assert not first.config.spend_file.exists()  # it was not started at zero again
    assert first.seen(SearchRefused)[-1].reason == "ledger"
    assert len(first.search.queries) == 1


@pytest.mark.asyncio
async def test_an_emptied_ledger_refuses_once_the_run_holds_an_intent(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await ask(rig)
    rig.config.spend_file.write_text("")
    again = SearchTool(rig.run, rig.config, rig.search, QueryCheck([]), PRICES)
    text = (await again.handle("glimmer", "phase1", [{"query": OK}], offered=True))[0]
    assert text == texts.SEARCH_UNAVAILABLE and rig.config.spend_file.read_text() == ""
    assert len(rig.search.queries) == 1


@pytest.mark.asyncio
async def test_a_ledger_that_was_started_again_in_a_run_is_refused(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await ask(rig)
    rig.config.spend_file.unlink()
    SpendLedger(rig.config.spend_file, rig.clock).init()  # an explicit restart: zero spend
    assert await ask(rig) == texts.SEARCH_UNAVAILABLE  # the intent of this run is missing
    assert len(rig.search.queries) == 1


def test_settle_does_not_append_onto_the_cut_last_line_of_another_process(tmp_path: Path) -> None:
    ledger = SpendLedger(tmp_path / "spend.jsonl", lambda: datetime(2027, 1, 1, tzinfo=UTC))
    ledger.init()
    reservation = ledger.reserve(
        run_id="r",
        model="glimmer",
        phase="phase1",
        query="q",
        price_usd=0.02,
        hard_limit_usd=10,
        max_per_model_phase=5,
    )
    with (tmp_path / "spend.jsonl").open("a") as handle:
        handle.write('{"id": "x", "run_id": "other", "ts": "2027-01-01T1')  # a crash mid-write
    assert ledger.settle(reservation.call_id, "r", {"exa": 0.01}) == pytest.approx(0.01)
    lines = (tmp_path / "spend.jsonl").read_text().splitlines()
    assert [json.loads(x)["t"] for x in lines] == ["init", "intent", "settled"]


def test_spend_init_starts_the_file_of_a_scenario_once(tmp_path: Path, capsys) -> None:
    from scripts.lab.two_models import cli
    from scripts.lab.two_models.fake import write_dry_scenario

    write_dry_scenario(tmp_path / "scenario", tmp_path / "spend")
    assert cli._spend_init(tmp_path / "scenario") == 0  # noqa: SLF001
    assert "started" in capsys.readouterr().out
    lines = (tmp_path / "spend" / "spend.jsonl").read_text().splitlines()
    assert [json.loads(x)["t"] for x in lines] == ["init"]
    assert cli._spend_init(tmp_path / "scenario") == 0  # noqa: SLF001
    assert "before" in capsys.readouterr().out
    assert len((tmp_path / "spend" / "spend.jsonl").read_text().splitlines()) == 1
    write_dry_scenario(tmp_path / "plain")
    assert cli._spend_init(tmp_path / "plain") == 2  # noqa: SLF001


# ------------------------------------------------ the query check is not a free oracle
@pytest.mark.asyncio
async def test_a_refused_query_counts_in_the_cap_and_has_the_text_of_the_cap(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, max_per_model_phase=2)
    leak = "the Dravik relay reports a capacity of 45 units per cycle"
    first = await ask(rig, leak)
    second = await ask(rig, "a query about Osmel")
    assert first == second == texts.SEARCH_LIMIT.format(limit=2)
    third = await ask(rig)  # a clean query now meets the cap
    assert third == first  # the same text: the two cannot be told apart
    assert rig.search.queries == []
    assert [e.reason for e in rig.seen(SearchRefused)] == ["query", "query", "cap"]
    refused = rig.seen(SearchRefused)
    assert [e.query for e in refused[:2]] == ["", ""]  # a refusal of the check keeps no query
    assert all(len(e.query_hash) == 64 for e in refused)
    assert await ask(rig, leak, model="qwen4") == first  # the cap is for each model
    assert "Harbor" in await ask(rig, model="qwen4", phase="phase2")


@pytest.mark.asyncio
async def test_a_query_that_was_not_checked_is_never_written_to_the_log(rig: Rig) -> None:
    secret = "the Dravik relay reports a capacity of 45 units"
    await rig.tool.handle("glimmer", "phase0", [{"query": secret}], offered=True)
    await rig.tool.handle("glimmer", "phase1", [{"query": "x " * 400 + secret}], offered=True)
    await rig.tool.handle(
        "glimmer", "phase1", [{"query": OK}] * 2 + [{"query": secret}], offered=True
    )
    log = (rig.run_dir / "events.jsonl").read_text()
    assert "Dravik" not in log
    reasons = [e.reason for e in rig.seen(SearchRefused)]
    assert reasons == ["not_offered", "too_long", "too_many"]
    assert all(e.query == "" and len(e.query_hash) == 64 for e in rig.seen(SearchRefused))
    rig.copy.frozen = True
    os.utime(rig.config.copy_file, (1, 1))
    await ask(rig, OK + " again")
    assert rig.seen(SearchRefused)[-1].query == OK + " again"  # checked, so it may be kept


# ------------------------------------------------ the limits are recorded
@pytest.mark.asyncio
async def test_the_limits_and_prices_are_recorded_at_each_start_and_a_change_is_marked(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    first = rig.seen(SearchLimits)[0]
    assert (first.notice_usd, first.hard_limit_usd, first.changed) == (5.0, 10.0, False)
    assert (first.exa_price_usd, first.brave_price_usd) == (0.007, 0.005)
    assert (first.reserve_margin, first.reserve_usd) == (2.0, 0.024)
    assert first.spend_file == str(rig.config.spend_file)
    same = SearchTool(rig.run, rig.config, rig.search, QueryCheck([]), PRICES)
    assert rig.seen(SearchLimits)[-1].changed is False
    raised = rig.config.model_copy(update={"hard_limit_usd": 20.0})
    SearchTool(rig.run, raised, rig.search, QueryCheck([]), PRICES)
    last = rig.seen(SearchLimits)[-1]
    assert (last.changed, last.previous_hard_limit_usd, last.hard_limit_usd) == (True, 10.0, 20.0)
    assert same is not None
