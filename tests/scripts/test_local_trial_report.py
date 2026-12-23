# ruff: noqa: D102, D103, D107
"""Tests of the local-model trial report (FRE-1971).

A fake Elasticsearch on a loopback port stands in for production. No test reads a real index.
"""

from __future__ import annotations

import fnmatch
import io
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime, timezone
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from scripts.monitors import local_trial_report as report

PASSWORD = "es-ro-password-0123456789"
SECRET_TEXT = "Zanzibar-quokka-private-sentence"
DAY = date(2026, 12, 20)


def _trace(n: int) -> str:
    return uuid.UUID(int=n).hex


def _call(
    n: int,
    *,
    at: str = "2026-12-20T10:00:00Z",
    session: str = "s1",
    fingerprint: str | None = "b400-cecd421",
    tool_calls: int | None = 1,
    reasoning: int | None = 100,
    input_tokens: int | None = 4000,
    cache: int | None = 3900,
    probe: bool = False,
    server: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "@timestamp": at,
        "event_type": "model_call_completed",
        "provider": "slm_local",
        "role": "primary",
        "trace_id": _trace(n),
        "session_id": session,
        "tool_calls": tool_calls,
        "reasoning_content_chars": reasoning,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache,
        "probe_turn": probe,
    }
    if fingerprint:
        doc["system_fingerprint"] = fingerprint
    if server:
        doc["inference_server"] = server
    return doc


def _event(n: int, event_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "@timestamp": "2026-12-20T10:00:05Z",
        "event_type": event_type,
        "trace_id": _trace(n),
        **extra,
    }


def _capture(n: int, text: str, *, session: str = "s1", outcome: str | None = "completed") -> dict:
    doc: dict[str, Any] = {
        "timestamp": "2026-12-20T10:00:09Z",
        "trace_id": str(uuid.UUID(int=n)),  # captures keep the dashes
        "session_id": session,
        "assistant_response": text,
    }
    if outcome:
        doc["outcome"] = outcome
    return doc


class FakeEs:
    """Evaluates ``range``, ``term`` and ``terms`` filters over seeded documents."""

    def __init__(self) -> None:
        self.docs: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[tuple[str, str | None, dict[str, Any]]] = []
        self.fail_status: int | None = None

    def _match(self, doc: dict[str, Any], clause: dict[str, Any]) -> bool:
        if "range" in clause:
            ((field, bounds),) = clause["range"].items()
            value = doc.get(field)
            if value is None:
                return False
            return ("gte" not in bounds or value >= bounds["gte"]) and (
                "lt" not in bounds or value < bounds["lt"]
            )
        if "term" in clause:
            ((field, wanted),) = clause["term"].items()
            return doc.get(field) == wanted
        if "terms" in clause:
            ((field, wanted),) = clause["terms"].items()
            return doc.get(field) in wanted
        raise AssertionError(f"the fake does not know {clause}")

    async def search(self, request: web.Request) -> web.Response:
        body = await request.json()
        index = request.match_info["index"]
        self.requests.append((index, request.headers.get("Authorization"), body))
        if self.fail_status:
            return web.Response(status=self.fail_status, text=f"denied for {PASSWORD}")
        filters = body["query"]["bool"]["filter"]
        hits = [
            d
            for name, d in self.docs
            if fnmatch.fnmatch(name, index) and all(self._match(d, c) for c in filters)
        ]
        time_field = "timestamp" if "captures" in index else "@timestamp"
        hits.sort(key=lambda d: d.get(time_field, ""))
        out: dict[str, Any] = {
            "hits": {
                "total": {"value": len(hits), "relation": "eq"},
                "hits": [{"_source": d} for d in hits[: body["size"]]],
            }
        }
        if "aggs" in body:
            keys = sorted({d["session_id"] for d in hits})
            out["aggregations"] = {"s": {"buckets": [{"key": k, "doc_count": 1} for k in keys]}}
        return web.json_response(out)


@pytest_asyncio.fixture
async def es() -> AsyncIterator[tuple[FakeEs, str]]:
    fake = FakeEs()
    app = web.Application()
    app.router.add_post("/{index}/_search", fake.search)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        yield fake, f"http://127.0.0.1:{server.port}"
    finally:
        await server.close()


def _seed(fake: FakeEs, *, calls: list[dict] = (), events: list[dict] = (), caps: list[dict] = ()):
    fake.docs += [("agent-logs-2026-12", d) for d in (*calls, *events)]
    fake.docs += [("agent-captains-captures-2026-12", d) for d in caps]
    # the sub-agent index must never be read
    fake.docs += [("agent-captains-captures-subagents-2026-12", _capture(999, SECRET_TEXT))]


async def _run(url: str, **kwargs: Any) -> tuple[dict, dict]:
    options: dict[str, Any] = {
        "password": PASSWORD,
        "es_url": url,
        "since": DAY,
        "until": DAY,
        "trial_start": None,
        "include_probe": False,
    }
    return await report.run(**{**options, **kwargs})


def _only(rows: dict, engine: str = "llama.cpp") -> report.Row:
    return rows[(DAY, engine)]


# ---------------------------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------------------------


def test_engine_comes_from_the_reported_fingerprint() -> None:
    assert report.engine_of("b400-cecd421") == "llama.cpp"
    assert report.engine_of("b13000-8b8de44c2") == "llama.cpp"
    assert report.engine_of("splash-1.9.1-4250b866") == "splash"
    assert report.engine_of(None) == "unknown"
    assert report.engine_of("") == "unknown"
    assert report.engine_of("zzz") == "other"


def test_the_reported_build_decides_and_not_the_configured_server() -> None:
    """During a switch the configuration can still name the other server (FRE-1972)."""
    call = report.parse_call(_call(1, fingerprint="b400-cecd421", server="splash"))
    assert call is not None and call.engine == "llama.cpp"


@pytest.mark.asyncio
async def test_rows_are_split_by_engine(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    _seed(
        fake,
        calls=[
            _call(1),
            _call(2, session="s2", fingerprint="splash-1.9.1-4250b866"),
            _call(3, session="s3", fingerprint=None),
        ],
    )
    rows, _ = await _run(url)
    assert {k[1] for k in rows} == {"llama.cpp", "splash", "unknown"}
    assert all(r.turns == 1 for r in rows.values())


# ---------------------------------------------------------------------------------------------
# measure 1: broken tool calls
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broken_tool_calls_count_the_refused_and_the_unreadable(
    es: tuple[FakeEs, str],
) -> None:
    fake, url = es
    refused = {"success": False, "executed": False}
    _seed(
        fake,
        calls=[_call(1)],
        events=[
            _event(1, "tool_call_completed", success=True, executed=True),
            _event(1, "tool_call_completed", error_code="invalid_arguments", **refused),
            _event(1, "tool_call_completed", error_code="missing_parameter", **refused),
            # policy refusals and tool-side failures are not broken arguments
            _event(1, "tool_call_completed", error_code="path_refused", **refused),
            _event(1, "tool_call_completed", success=False, executed=True, error_code="http_error"),
            _event(1, "broken_tool_call_reply"),
            _event(1, "tool_call_invalid_parameters_filtered"),
            # another turn, not in the report
            _event(77, "tool_call_completed", error_code="invalid_arguments", **refused),
        ],
    )
    rows, _ = await _run(url)
    row = _only(rows)
    assert (row.tool_calls, row.broken_args, row.broken_reply, row.params_filtered) == (5, 2, 1, 1)


# ---------------------------------------------------------------------------------------------
# measure 2: answers that end inside the thinking
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ended_in_thinking_counts_distinct_turns(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    end = {"tool_calls": 0, "reasoning": 300}
    _seed(
        fake,
        calls=[
            _call(1, session="a", **end),  # empty reply
            _call(2, session="b", **end),  # reply is the trace (whitespace around it)
            _call(3, session="c", **end),  # a real answer after the thinking
            _call(4, session="d", tool_calls=1, reasoning=300),  # ended on a tool call
            _call(5, session="e", tool_calls=0, reasoning=0),  # no thinking at all
            _call(6, session="f", **end),  # failed turn: capture without outcome
            _call(7, session="g", **end),  # stopped at the bound, and the reply is the trace
        ],
        events=[_event(7, "primary_generation_hit_bound")],
        caps=[
            _capture(1, ""),
            _capture(2, "x" * 296, session="b"),
            _capture(3, "x" * 100, session="c"),
            _capture(4, "", session="d"),
            _capture(5, "", session="e"),
            _capture(6, "", session="f", outcome=None),
            _capture(7, "x" * 300, session="g"),
        ],
    )
    rows, _ = await _run(url)
    row = _only(rows)
    assert (row.ended_empty, row.ended_trace, row.hit_bound) == (1, 2, 1)
    assert row.ended_thinking == 3  # turn 7 holds two reasons and counts once


# ---------------------------------------------------------------------------------------------
# measure 3: long new reads
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_long_new_reads_skip_the_first_call_of_a_chat(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    cold = {"input_tokens": 20_000, "cache": 100}
    _seed(
        fake,
        calls=[
            _call(1, at="2026-12-20T10:00:00Z", **cold),  # first call of the chat: not counted
            _call(2, at="2026-12-20T10:01:00Z", input_tokens=20_000, cache=19_000),  # 1,000 new
            _call(3, at="2026-12-20T10:02:00Z", **cold),  # 19,900 new: long
            _call(4, at="2026-12-20T10:03:00Z", input_tokens=9_000, cache=None),  # 0 cached: long
            _call(5, at="2026-12-20T10:04:00Z", input_tokens=5_000, cache=None),  # 5,000: not above
            _call(6, at="2026-12-20T10:05:00Z", session="other", **cold),  # first of its chat
        ],
    )
    rows, _ = await _run(url)
    row = _only(rows)
    assert (row.later_calls, row.long_new_reads, row.later_no_cache) == (4, 2, 2)


@pytest.mark.asyncio
async def test_a_chat_that_began_before_the_window_has_no_first_call_in_it(
    es: tuple[FakeEs, str],
) -> None:
    fake, url = es
    cold = {"input_tokens": 20_000, "cache": 0}
    _seed(
        fake,
        calls=[
            _call(1, at="2026-12-19T09:00:00Z", **cold),
            _call(2, at="2026-12-20T10:00:00Z", **cold),
        ],
    )
    rows, _ = await _run(url)
    assert (_only(rows).later_calls, _only(rows).long_new_reads) == (1, 1)


# ---------------------------------------------------------------------------------------------
# measure 4: planning sentences
# ---------------------------------------------------------------------------------------------


def test_planning_sentences_use_the_fixed_openers() -> None:
    text = (
        "Let me check the weather.\nlet me  CHECK the weather!\nThe weather is mild. I'll now look."
    )
    assert report.planning_sentences(text) == [
        "let me check the weather",
        "let me check the weather",
        "i'll now look",
    ]
    assert report.planning_sentences("Ok. Let me.") == []  # too short to be a sentence


@pytest.mark.asyncio
async def test_repeated_planning_in_a_reply_and_across_replies(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    twice = "Let me look at the files. Here is a result. Let me look at the files."
    once = "Let me look at the files. Done."
    _seed(
        fake,
        calls=[_call(1, session="a"), _call(2, session="b"), _call(3, session="b")],
        caps=[
            _capture(1, twice, session="a"),
            _capture(2, once, session="b"),
            _capture(3, once, session="b"),
        ],
    )
    rows, _ = await _run(url)
    row = _only(rows)
    assert (row.replies, row.repeat_in_reply, row.repeat_across) == (3, 1, 1)


# ---------------------------------------------------------------------------------------------
# scope
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_turns_are_counted_and_left_out(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    _seed(
        fake,
        calls=[_call(1), _call(2, session="p", probe=True)],
        events=[_event(2, "broken_tool_call_reply")],
    )
    rows, _ = await _run(url)
    assert (_only(rows).turns, _only(rows).probe_turns, _only(rows).broken_reply) == (1, 1, 0)
    rows, _ = await _run(url, include_probe=True)
    assert (_only(rows).turns, _only(rows).broken_reply) == (2, 1)


@pytest.mark.asyncio
async def test_only_local_primary_calls_are_read(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    cloud = {**_call(2, session="c"), "provider": "anthropic"}
    helper = {**_call(3, session="h"), "role": "sub_agent"}
    _seed(fake, calls=[_call(1), cloud, helper])
    rows, _ = await _run(url)
    assert _only(rows).turns == 1
    assert "agent-captains-captures-2*" in {i for i, _, _ in fake.requests}
    assert "agent-captains-captures-*" not in {i for i, _, _ in fake.requests}


@pytest.mark.asyncio
async def test_the_trial_start_splits_the_summary(es: tuple[FakeEs, str]) -> None:
    fake, url = es
    _seed(
        fake,
        calls=[
            _call(1, at="2026-12-20T10:00:00Z"),
            _call(2, at="2026-12-23T10:00:00Z", session="t", fingerprint="splash-1.9.1-x"),
        ],
    )
    rows, summary = await _run(url, until=date(2026, 12, 23), trial_start=date(2026, 12, 23))
    assert summary[("baseline", "llama.cpp")].turns == 1
    assert summary[("trial", "splash")].turns == 1
    assert ("baseline", "splash") not in summary
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_a_window_over_one_page_is_split_and_nothing_is_lost(
    es: tuple[FakeEs, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = es
    monkeypatch.setattr(report, "_PAGE", 3)
    _seed(
        fake,
        calls=[_call(i, session=f"s{i}", at=f"2026-12-20T{i:02d}:00:00Z") for i in range(1, 11)],
    )
    rows, _ = await _run(url)
    assert _only(rows).turns == 10


@pytest.mark.asyncio
async def test_a_minute_over_one_page_fails_loudly(
    es: tuple[FakeEs, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = es
    monkeypatch.setattr(report, "_PAGE", 2)
    _seed(fake, calls=[_call(i, session=f"s{i}") for i in range(1, 6)])  # same instant
    with pytest.raises(report.ReportReadError):
        await _run(url)


# ---------------------------------------------------------------------------------------------
# secrets and text
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_password_goes_in_the_header_and_never_in_an_error(
    es: tuple[FakeEs, str],
) -> None:
    fake, url = es
    _seed(fake, calls=[_call(1)])
    await _run(url)
    assert all(auth and auth.startswith("Basic ") for _, auth, _ in fake.requests)
    fake.fail_status = 403
    with pytest.raises(report.ReportReadError) as err:
        await _run(url)
    assert PASSWORD not in str(err.value)


@pytest.mark.asyncio
async def test_the_output_holds_numbers_and_no_conversation_text(
    es: tuple[FakeEs, str], capsys: pytest.CaptureFixture[str]
) -> None:
    fake, url = es
    _seed(
        fake,
        calls=[_call(1, tool_calls=0)],
        caps=[_capture(1, f"Let me think about {SECRET_TEXT}. Let me think about {SECRET_TEXT}.")],
    )
    for extra in ([], ["--json"]):
        code = await _main_in_thread(url, extra)
        out = capsys.readouterr()
        assert code == 0
        assert SECRET_TEXT.lower() not in (out.out + out.err).lower()
        assert PASSWORD not in out.out + out.err
    assert "repeat_in" in report.render_table({}, {})


async def _main_in_thread(url: str, extra: list[str]) -> int:
    import asyncio

    argv = ["--since", "2026-12-20", "--until", "2026-12-20", "--es-url", url, *extra]
    return await asyncio.to_thread(report.main, argv, stdin=io.StringIO(PASSWORD + "\nsecond\n"))


def test_the_cli_refuses_a_missing_password_and_a_bad_window(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert report.main(["--days", "3"], stdin=io.StringIO("\n")) == 2
    assert (
        report.main(["--since", "2026-12-21", "--until", "2026-12-20"], stdin=io.StringIO("x")) == 2
    )
    assert PASSWORD not in capsys.readouterr().err


def test_day_boundaries_are_utc() -> None:
    call = report.parse_call(_call(1, at="2026-12-20T23:59:59+00:00"))
    assert call is not None
    assert call.at == datetime(2026, 12, 20, 23, 59, 59, tzinfo=timezone.utc)
