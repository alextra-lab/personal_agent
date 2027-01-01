"""Tests for the review of PR 1800: failures of the wire, files, long heads, probes, time (FRE-2040)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue
from scripts.lab.core import isolation
from scripts.lab.core.caller import Caller, CallFailed
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.events import (
    EventLog,
    ModelCallFailed,
    PhaseStarted,
    RunEnded,
    RunStarted,
    read_events,
)
from scripts.lab.core.files import FileBox, FileRefused
from scripts.lab.core.run import Run
from scripts.lab.core.wire import CallResult, Catalog, Message, WireCall, est_tokens, split_in_parts
from scripts.lab.two_models import texts
from scripts.lab.two_models.app import execute
from scripts.lab.two_models.dry import PHASE_WAIT_S, POLL_S, script
from scripts.lab.two_models.exam import write_blind_packet
from scripts.lab.two_models.fake import dry_tasks, reader_plan, write_dry_scenario
from scripts.lab.two_models.fileops import MAX_READ_CHARS_PER_REPLY, run_file_ops
from scripts.lab.two_models.plan import MAX_READ_TOKENS, Plan
from scripts.lab.two_models.runner import PlanRunner, gather_all
from scripts.lab.two_models.scenario import load_scenario
from scripts.lab.two_models.view import (
    PROBE_PAGE_LIMIT,
    PROBE_TOKENS_IN,
    PromptBook,
    config_sheet,
    render_all,
    view_parts,
)

TASKS, _ANSWERS = dry_tasks()
PRACTICE = tuple(t for t in TASKS if t.set == "practice")


def _clock() -> datetime:
    return datetime(2027, 1, 1, tzinfo=UTC)


async def _nosleep(_s: float) -> None:
    return None


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog()


# --------------------------------------------------------------------------- 1: wire errors
def _status_error() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://lab-placeholder.invalid/v1/chat/completions")
    return httpx.HTTPStatusError(
        "bad", request=request, response=httpx.Response(500, request=request)
    )


class _Raises:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls += 1
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("no route"),
        _status_error(),
        json.JSONDecodeError("bad json", "{", 1),
    ],
    ids=["read_timeout", "connect_error", "status_error", "bad_json"],
)
async def test_a_wire_error_is_retried_recorded_and_ends_as_call_failed(
    tmp_path: Path, catalog: Catalog, error: Exception
) -> None:
    log = EventLog.open(tmp_path, _clock)
    fn = _Raises(error)
    caller = Caller(
        log, Control(tmp_path, log, sleep=_nosleep, clock=_clock), catalog, fn, _nosleep
    )
    with pytest.raises(CallFailed):
        await caller.call(
            purpose="t",
            prompt_name="n",
            model="qwen4",
            setting="off",
            messages=[Message(role="user", content="hello")],
            max_tokens=5,
        )
    log.close()
    assert fn.calls == 3
    assert sum(isinstance(e, ModelCallFailed) for e in read_events(tmp_path)) == 3


@pytest.mark.asyncio
async def test_a_failed_call_ends_the_run_cleanly_with_a_run_ended_event(tmp_path: Path) -> None:
    fake, clock = script(tmp_path)
    fake.actions.clear()
    clock.on_sleep.clear()

    async def failing(call: WireCall) -> CallResult:
        raise httpx.ReadTimeout("slow")

    reason = await execute(
        tmp_path,
        tmp_path / "scenario",
        failing,
        sleep=clock.sleep,
        clock=clock,
        dry=True,
        phase_wait_s=PHASE_WAIT_S,
        poll_s=POLL_S,
    )
    assert reason == "call_failed"
    assert [e.reason for e in read_events(tmp_path) if isinstance(e, RunEnded)] == ["call_failed"]


# --------------------------------------------------------------------------- 2: empty selection
def test_an_empty_selection_shows_no_entries_and_never_all_of_them() -> None:
    task = PRACTICE[0]
    assert task.entries_text(()) == texts.NO_ENTRIES
    assert task.entries_text(task.entries[:1]).startswith("[1]")
    assert task.entries_text().count("\n") == len(task.entries) - 1


def _book(catalog: Catalog, tmp_path: Path) -> PromptBook:
    write_dry_scenario(tmp_path / "scenario")
    return PromptBook(view_parts(load_scenario(tmp_path / "scenario"), catalog))


def _step(**kw: object) -> object:
    from scripts.lab.two_models.plan import Step  # noqa: PLC0415

    base: dict[str, object] = {
        "id": "a",
        "model": "glimmer",
        "role": "Pick the numbers.",
        "sees": [{"kind": "request"}],
        "returns": "text",
        "thinking": False,
        "max_tokens": 500,
    }
    return Step.model_validate(base | kw)


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "part", "entries": [99]},
        {"kind": "part", "from_step": "pick"},
        {"kind": "short"},
    ],
    ids=["out_of_range", "empty_from_step", "no_short_results"],
)
def test_a_step_that_selects_nothing_is_not_given_every_entry(
    tmp_path: Path, catalog: Catalog, source: dict[str, object]
) -> None:
    task = PRACTICE[0]
    assert task.short_entries is None
    prompt = _book(catalog, tmp_path).plan_step(
        _step(sees=[source]),  # type: ignore[arg-type]
        task,
        {},
        {"pick": ()},
    )
    assert texts.NO_ENTRIES in prompt.user
    assert all(e.text not in prompt.user for e in task.entries)


@pytest.mark.asyncio
async def test_an_entry_step_with_no_valid_numbers_gives_no_entries(
    tmp_path: Path, catalog: Catalog
) -> None:
    from scripts.lab.two_models.runner import PlanRunner  # noqa: PLC0415,F811
    from scripts.lab.two_models.scenario import Speeds  # noqa: PLC0415

    log = EventLog.open(tmp_path, _clock)

    class Fn:
        async def __call__(self, call: WireCall) -> CallResult:
            return CallResult(text="[77, 88]", tokens_in=10, tokens_out=5, seconds=1.0, ttfb=0.1)

    caller = Caller(
        log, Control(tmp_path, log, sleep=_nosleep, clock=_clock), catalog, Fn(), _nosleep
    )
    runner = PlanRunner(
        caller,
        catalog,
        _book(catalog, tmp_path / "s"),
        log,
        Speeds(read={"glimmer": 100.0, "qwen4": 100.0}, write={"glimmer": 10.0, "qwen4": 10.0}),
    )
    plan = Plan.model_validate(reader_plan())
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert texts.NO_ENTRIES in run.notes_text
    assert all(e.text not in run.notes_text for e in PRACTICE[0].entries)


# --------------------------------------------------------------------------- 3: file errors
def test_every_os_level_file_error_becomes_a_refusal(tmp_path: Path) -> None:
    box = FileBox(tmp_path / "glimmer")
    box.write("a.txt", "x")
    (box.root / "folder").mkdir()
    cases = [
        ("write", "folder", "x"),  # a directory
        ("write", "a.txt/b.txt", "x"),  # a file on the way
        ("write", "n" * 300 + ".txt", "x"),  # a name that is too long
        ("write", "ok.txt", "\ud800"),  # a lone surrogate
        ("read", "folder", ""),
        ("read", "a.txt/b.txt", ""),
        ("read", "n" * 300, ""),
    ]
    for op, path, text in cases:
        with pytest.raises(FileRefused):
            box.write(path, text) if op == "write" else box.read(path)


def test_file_ops_never_raise_and_each_result_is_recorded(tmp_path: Path) -> None:
    box = FileBox(tmp_path / "glimmer")
    (box.root / "folder").mkdir()
    recorded: list[tuple[str, str, bool]] = []
    ops: list[JsonValue] = [
        {"op": "write_file", "path": "folder/", "text": "x"},
        {"op": "write_file", "path": "a.txt", "text": "x"},
        {"op": "write_file", "path": "a.txt/b", "text": "x"},
        {"op": "read_file", "path": "n" * 300},
        {"op": "read_file", "path": "a.txt"},
        {"op": "delete_file", "path": "a.txt"},
        "not a dict",
    ]
    results = run_file_ops(box, ops, lambda op, path, ok, reason: recorded.append((op, path, ok)))
    assert len(results) == 6
    assert [ok for _, _, ok in recorded] == [False, True, False, False, True]


def test_the_text_of_the_reads_of_one_reply_is_capped(tmp_path: Path) -> None:
    box = FileBox(tmp_path / "glimmer")
    big = "word " * 20_000
    assert len(big) < 200_000
    box.write("one.txt", big)
    box.write("two.txt", big)
    ops: list[JsonValue] = [
        {"op": "read_file", "path": "one.txt"},
        {"op": "read_file", "path": "two.txt"},
    ]
    results = run_file_ops(box, ops, lambda *_a: None)
    total = sum(len(r) for r in results)
    assert total <= MAX_READ_CHARS_PER_REPLY + 1_000  # the caps plus the words around the text
    assert "was cut" in results[0] or "was cut" in results[1]


# --------------------------------------------------------------------------- 4: long heads
def test_a_long_head_is_cut_too_and_no_request_adds_more_than_the_part() -> None:
    part = 5_000
    messages = [
        Message(role="system", content="\n".join("system line " * 6 for _ in range(1500))),
        Message(role="user", content="\n".join("user line " * 6 for _ in range(400))),
        Message(role="assistant", content="short reply"),
        Message(role="user", content="repair text"),
    ]
    assert sum(est_tokens(m.content) for m in messages[:-1]) > part
    prefixes = split_in_parts(messages, part)
    assert len(prefixes) >= 3
    sizes = [sum(est_tokens(m.content) for m in p) for p in [*prefixes, messages]]
    steps = [b - a for a, b in zip([0, *sizes], sizes, strict=False)]
    assert all(0 < step <= part for step in steps), steps
    for prefix in prefixes:
        for got, whole in zip(prefix, messages, strict=False):
            assert whole.content.startswith(got.content)
            assert got.role == whole.role


def test_one_huge_message_after_a_huge_head_still_works() -> None:
    part = 1_000
    messages = [
        Message(role="system", content="s" * 9_000),
        Message(role="user", content="u" * 9_000),
    ]
    prefixes = split_in_parts(messages, part)
    sizes = [sum(est_tokens(m.content) for m in p) for p in [*prefixes, messages]]
    assert all(0 < b - a <= part for a, b in zip([0, *sizes], sizes, strict=False))


# --------------------------------------------------------------------------- 5: blind packet
def test_the_blind_packet_is_sorted_by_label_and_not_grouped_by_arm(tmp_path: Path) -> None:
    packet = {f"{arm}{n:02d}": {"task": "t", "answer": "a"} for arm in "cab" for n in range(4)}
    key = {label: {"arm": label[0], "rep": "1"} for label in packet}
    write_blind_packet(tmp_path, packet, key)
    blind = json.loads((tmp_path / "exam_b" / "blind.json").read_text())
    keyed = json.loads((tmp_path / "exam_b" / "key.json").read_text())
    assert list(blind) == sorted(blind) == list(keyed)


# --------------------------------------------------------------------------- 6: probe pages
def test_the_probe_limit_grows_with_the_page_and_page_probes_are_counted() -> None:
    from scripts.lab.two_models.phases import size_refusal  # noqa: PLC0415

    page = "p" * 30_000  # 10,000 tokens, above the limit of a probe
    question = "q" * 3_000
    assert size_refusal(question, None, 0) is None
    assert size_refusal("q" * 3 * (PROBE_TOKENS_IN + 1), None, 0) is not None
    assert size_refusal(question, page, 0) is None  # page plus 8,000 tokens
    assert size_refusal("q" * 3 * (PROBE_TOKENS_IN + 1), page, 0) is not None
    assert size_refusal(question, page, PROBE_PAGE_LIMIT - 1) is None
    assert size_refusal(question, page, PROBE_PAGE_LIMIT) == texts.PROBE_PAGE_LIMIT.format(
        limit=PROBE_PAGE_LIMIT
    )
    assert PROBE_PAGE_LIMIT == 5


def test_the_phase_0_text_states_the_page_rule_in_neutral_words(
    tmp_path: Path, catalog: Catalog
) -> None:
    system = _book(catalog, tmp_path).p0_ask("glimmer", 0, 0, "", "", ["p1"]).system
    assert "attach one whole practice page" in system
    assert f"at most {PROBE_PAGE_LIMIT} probes with a page" in system.lower().replace("  ", " ")


# --------------------------------------------------------------------------- 7: braces
def test_no_text_that_a_model_sees_holds_a_doubled_brace(tmp_path: Path, catalog: Catalog) -> None:
    write_dry_scenario(tmp_path / "scenario")
    parts = view_parts(load_scenario(tmp_path / "scenario"), catalog)
    written = render_all(parts, tmp_path / "out")
    assert len(written) > 15
    for path in written:
        text = path.read_text()
        # JSON may close two objects with "}}". A doubled opening brace, or three closing
        # braces, shows a template that was not passed through str.format.
        assert "{{" not in text and "}}}" not in text, path.name


def test_both_idea_prompts_carry_the_output_form(tmp_path: Path, catalog: Catalog) -> None:
    book = _book(catalog, tmp_path)
    for prompt in (
        book.p1_ideas_plain("glimmer", "", "", ""),
        book.p1_ideas_cues("glimmer", "", "", ""),
    ):
        assert '"ideas": [' in prompt.user, prompt.name
        assert '"traits"' in prompt.user and '"plan"' in prompt.user, prompt.name
    assert '"cue"' in book.p1_ideas_cues("glimmer", "", "", "").user


# --------------------------------------------------------------------------- 8: active time
@pytest.mark.asyncio
async def test_the_time_limit_counts_only_active_time(tmp_path: Path) -> None:
    now = {"t": datetime(2027, 1, 1, 12, 0, tzinfo=UTC)}

    def clock() -> datetime:
        return now["t"]

    def move(seconds: float) -> None:
        now["t"] += timedelta(seconds=seconds)

    # first start: 700 s long, 500 s of them in a pause
    log = EventLog.open(tmp_path, clock)
    log.emit(
        RunStarted(scenario="s", scenario_hash="h", commit="c", dry=True, resumed=False),
        durable=True,
    )
    move(100)
    log.emit(PhaseStarted(phase="phase0"))
    move(600)
    control = Control(tmp_path, log, sleep=_nosleep, clock=clock)
    control.record_wait("pause", 500.0)
    log.close()
    move(10_000)  # the gap between two starts
    # second start
    log = EventLog.open(tmp_path, clock)
    log.emit(
        RunStarted(scenario="s", scenario_hash="h", commit="c", dry=True, resumed=True),
        durable=True,
    )
    sleeps = {"n": 0}

    async def sleep(seconds: float) -> None:
        move(seconds)
        sleeps["n"] += 1
        if sleeps["n"] == 3:
            (tmp_path / "PAUSE").unlink()

    control = Control(tmp_path, log, sleep=sleep, clock=clock, poll_s=50.0)
    catalog = Catalog()
    caller = Caller(log, control, catalog, _Raises(RuntimeError()), _nosleep)
    run = Run.assemble(tmp_path, log, control, caller, clock)
    move(100)
    assert run.elapsed_s() == pytest.approx(200 + 100)
    (tmp_path / "PAUSE").write_text("")
    await control.before_call("x")  # 150 s in a pause
    assert run.elapsed_s() == pytest.approx(200 + 250 - 150)
    log.close()


# --------------------------------------------------------------------------- 9: no answer
@pytest.mark.asyncio
async def test_a_plan_stopped_before_its_answer_step_has_no_answer(
    tmp_path: Path, catalog: Catalog
) -> None:
    from scripts.lab.two_models.scenario import Speeds  # noqa: PLC0415

    log = EventLog.open(tmp_path, _clock)

    class Fn:
        async def __call__(self, call: WireCall) -> CallResult:
            return CallResult(
                text="a draft with 42",
                tokens_in=MAX_READ_TOKENS + 1,
                tokens_out=5,
                seconds=1.0,
                ttfb=0.1,
            )

    caller = Caller(
        log, Control(tmp_path, log, sleep=_nosleep, clock=_clock), catalog, Fn(), _nosleep
    )
    runner = PlanRunner(
        caller,
        catalog,
        _book(catalog, tmp_path / "s"),
        log,
        Speeds(read={"glimmer": 100.0, "qwen4": 100.0}, write={"glimmer": 10.0, "qwen4": 10.0}),
    )
    plan = Plan.model_validate(
        {
            "steps": [
                {
                    "id": "a",
                    "model": "glimmer",
                    "role": "Draft.",
                    "sees": [{"kind": "request"}],
                    "returns": "text",
                    "thinking": False,
                    "max_tokens": 500,
                },
                {
                    "id": "b",
                    "model": "glimmer",
                    "role": "Write.",
                    "sees": [{"kind": "output", "step": "a"}],
                    "returns": "text",
                    "thinking": False,
                    "max_tokens": 500,
                    "answer": True,
                },
            ]
        }
    )
    run = await runner.run_task(plan, PRACTICE[0])
    log.close()
    assert run.stopped == "tokens"
    assert run.answer == ""


# --------------------------------------------------------------------------- 10: stop in a group
@pytest.mark.asyncio
async def test_a_stop_inside_a_task_group_reaches_the_caller_as_a_stop() -> None:
    async def stops() -> int:
        raise StopRun

    async def works() -> int:
        return 1

    with pytest.raises(StopRun):
        await gather_all([stops(), works()])
    with pytest.raises(CallFailed):
        await gather_all([_fails(), works()])


async def _fails() -> int:
    raise CallFailed("x")


# --------------------------------------------------------------------------- 11: isolation
@pytest.mark.parametrize("name", ["database_url", "database_admin_url", "sysgraph_database_url"])
def test_a_production_database_address_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from personal_agent.config import settings  # noqa: PLC0415

    isolation.assert_isolated()
    monkeypatch.setattr(
        settings, name, "postgresql+asyncpg://agent:lab_placeholder@localhost:5432/personal_agent"
    )
    with pytest.raises(isolation.IsolationError):
        isolation.assert_isolated()


# --------------------------------------------------------------------------- 12: the sheet
def test_the_sheet_shows_the_capability_fields_and_nothing_from_the_comments(
    catalog: Catalog,
) -> None:
    sheet = config_sheet(catalog, "A note.")
    for name in ("glimmer", "qwen4"):
        definition = catalog.definition(name)
        line = next(x for x in sheet.splitlines() if x.startswith(f"- {name}:"))
        assert f"function calling {'yes' if definition.supports_function_calling else 'no'}" in line
        assert f"vision {'yes' if definition.supports_vision else 'no'}" in line
    summary = catalog.definition("glimmer").summary
    assert summary and summary not in sheet  # the free text of the catalog stays out
    assert "trial" not in sheet
