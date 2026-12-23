# ruff: noqa: D102, D103, D107
"""Tests of the probe read-back (FRE-1888).

A fake Elasticsearch on a loopback port and a fake Postgres connection stand in for production.
No test reads a real index or table.
"""

from __future__ import annotations

import base64
import fnmatch
import io
import json
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from scripts.probe import read_back
from scripts.probe.credentials import Redactor

ES_PASSWORD = "es-ro-password-0123456789"
PG_PASSWORD = "pg-ro-password-9876543210"
TRACE = str(uuid.uuid4())
TRACE_HEX = uuid.UUID(TRACE).hex


class FakeEs:
    """Records the requests and answers like Elasticsearch.

    It stores the trace id as 32 lowercase hex characters, as ``agent-logs-*`` does in
    production, and it holds both kinds of joinability document: the result of a walk, and the
    ``-substrate-`` copy that has ``started_at`` but no ``outcome``. It evaluates the parts of
    the query that matter: the trace id, the index pattern and ``exists``.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None, dict[str, Any]]] = []
        self.fail_status: int | None = None
        self.fail_text: str | None = None
        self.log_docs = [
            {"event": "model_call_completed", "trace_id": TRACE_HEX, "model": "m"},
            {"event": "model_call_completed", "trace_id": "f" * 32, "model": "other"},
        ]
        self.joinability_docs = [
            (
                "agent-monitors-joinability-2026.12.20",
                {
                    "started_at": "2026-12-20T05:00:00Z",
                    "outcome": "yellow",
                    "sampled_session_id": "s1",
                    "orphans": [],
                    "substrate_checks": {"a": "ok"},
                    "noise": "x",
                },
            ),
            (
                "agent-monitors-joinability-substrate-2026.12.20",
                {"started_at": "2026-12-20T06:00:00Z", "substrate": "pg"},
            ),
        ]

    async def search(self, request: web.Request) -> web.Response:
        body = await request.json()
        index = request.match_info["index"]
        self.requests.append((index, request.headers.get("Authorization"), body))
        if self.fail_status:
            return web.Response(
                status=self.fail_status, text=self.fail_text or f"denied for {ES_PASSWORD}"
            )
        if index.startswith("agent-monitors-joinability"):
            docs = [d for name, d in self.joinability_docs if fnmatch.fnmatch(name, index)]
            field = body.get("query", {}).get("exists", {}).get("field")
            if field:
                docs = [d for d in docs if field in d]
            docs.sort(key=lambda d: d["started_at"], reverse=True)
            wanted = body.get("_source")
            docs = [{k: v for k, v in d.items() if not wanted or k in wanted} for d in docs]
        else:
            wanted_trace = body["query"]["bool"]["filter"][0]["match_phrase"]["trace_id"]
            docs = [d for d in self.log_docs if d["trace_id"] == wanted_trace]
        return web.json_response({"hits": {"hits": [{"_source": d} for d in docs[: body["size"]]]}})


class FakeConnection:
    """A Postgres connection that records its SQL."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, tuple[Any, ...]]] = []
        self.closed = False

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sql.append((sql, args))
        if "route_traces" in sql:
            return [
                {
                    "id": 1,
                    "trace_id": TRACE,
                    "first_token_ms": 812.5,
                    "user_message_preview": "secret text",
                }
            ]
        return [{"id": 7, "trace_id": TRACE, "cost_usd": Decimal("0.0123")}]

    async def close(self) -> None:
        self.closed = True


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


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"conn": FakeConnection(), "kwargs": {}}

    async def connect(**kwargs: Any) -> FakeConnection:
        state["kwargs"] = kwargs
        return state["conn"]

    monkeypatch.setattr(read_back.asyncpg, "connect", connect)
    return state


async def _read(es_url: str) -> dict[str, Any]:
    return await read_back.read_back(
        TRACE,
        es_password=ES_PASSWORD,
        pg_password=PG_PASSWORD,
        es_url=es_url,
        pg_host="pg.example.invalid",
        pg_port=5432,
        pg_database="db",
        redact=Redactor((ES_PASSWORD, PG_PASSWORD)),
    )


@pytest.mark.asyncio
async def test_reads_every_section(es, pg) -> None:
    fake, url = es
    doc = await _read(url)
    assert [d["trace_id"] for d in doc["model_call_completed"]] == [TRACE_HEX]
    assert doc["joinability_newest"] == {
        "started_at": "2026-12-20T05:00:00Z",
        "outcome": "yellow",
        "sampled_session_id": "s1",
        "orphans": [],
        "substrate_checks": {"a": "ok"},
    }
    assert doc["route_traces"] == [{"id": 1, "trace_id": TRACE, "first_token_ms": 812.5}]
    assert doc["api_costs"][0]["id"] == 7
    assert not read_back.has_error(doc)
    json.dumps(doc, default=str)  # Decimal and UUID values print
    assert pg["conn"].closed


@pytest.mark.asyncio
async def test_the_reported_model_and_fingerprint_are_listed_when_the_event_holds_them(
    es, pg
) -> None:
    fake, url = es
    fake.log_docs = [
        {
            "event": "model_call_completed",
            "trace_id": TRACE_HEX,
            "role": "primary",
            "model": "requested-name",
            "response_model": "served-name",
            "system_fingerprint": "b1-abc",
            "inference_server": "llama.cpp",
            "input_tokens": 5,
        },
        {"event": "model_call_completed", "trace_id": TRACE_HEX, "model": "cloud", "role": "x"},
    ]
    doc = await _read(url)
    assert doc["reported"] == [
        {
            "role": "primary",
            "model": "requested-name",
            "response_model": "served-name",
            "system_fingerprint": "b1-abc",
            "inference_server": "llama.cpp",
        },
        {"role": "x", "model": "cloud"},
    ]


@pytest.mark.asyncio
async def test_no_reported_section_content_when_the_events_are_missing_or_failed(es, pg) -> None:
    fake, url = es
    fake.log_docs = []
    assert (await _read(url))["reported"] == []
    fake.fail_status = 500
    doc = await _read(url)
    assert doc["reported"] == []
    assert read_back.has_error(doc)


@pytest.mark.asyncio
async def test_elasticsearch_is_read_as_seshat_tools_ro_never_elastic(es, pg) -> None:
    fake, url = es
    await _read(url)
    assert fake.requests
    for _, auth, _ in fake.requests:
        assert auth is not None and auth.startswith("Basic ")
        user, _, password = base64.b64decode(auth.split(" ", 1)[1]).decode().partition(":")
        assert user == "seshat_tools_ro"
        assert password == ES_PASSWORD
    assert read_back.ES_USER == "seshat_tools_ro"
    source = open(read_back.__file__).read()
    assert "ELASTIC_PASSWORD" not in source
    assert '"elastic"' not in source


@pytest.mark.asyncio
async def test_postgres_is_read_as_grafana_ro_from_the_two_granted_tables_only(es, pg) -> None:
    _, url = es
    await _read(url)
    assert pg["kwargs"]["user"] == "grafana_ro"
    assert pg["kwargs"]["password"] == PG_PASSWORD
    tables = {sql.split(" FROM ")[1].split()[0] for sql, _ in pg["conn"].sql}
    assert tables == {"route_traces", "api_costs"}  # not sessions: grafana_ro has no grant on it
    for sql, args in pg["conn"].sql:
        assert "$1::uuid" in sql
        assert args == (TRACE,)


@pytest.mark.asyncio
async def test_queries_sort_the_joinability_index_on_started_at(es, pg) -> None:
    fake, url = es
    await _read(url)
    by_index = {index: body for index, _, body in fake.requests}
    joinability = by_index["agent-monitors-joinability-2*"]
    assert joinability["sort"] == [{"started_at": "desc"}]
    assert joinability["query"] == {"exists": {"field": "outcome"}}
    assert "@timestamp" not in json.dumps(joinability)
    logs = json.dumps(by_index["agent-logs-*"])
    assert TRACE_HEX in logs and TRACE not in logs  # 32 hex characters, no dashes
    assert "model_call_completed" in logs


@pytest.mark.asyncio
async def test_either_form_of_the_trace_id_reaches_elasticsearch_as_hex(es, pg) -> None:
    fake, url = es
    for form in (TRACE, TRACE_HEX, TRACE.upper()):
        doc = await read_back.read_back(
            form,
            es_password=ES_PASSWORD,
            pg_password=PG_PASSWORD,
            es_url=url,
            pg_host="pg.example.invalid",
            pg_port=5432,
            pg_database="db",
            redact=Redactor((ES_PASSWORD, PG_PASSWORD)),
        )
        assert len(doc["model_call_completed"]) == 1


@pytest.mark.asyncio
async def test_the_newest_substrate_copy_is_not_taken_for_the_joinability_result(es, pg) -> None:
    fake, url = es
    doc = await _read(url)
    # The substrate document is newer. It must not win.
    assert doc["joinability_newest"]["outcome"] == "yellow"


@pytest.mark.asyncio
async def test_a_secret_that_straddles_the_error_cut_is_not_leaked(es, pg) -> None:
    fake, url = es
    fake.fail_status = 500
    fake.fail_text = "y" * 190 + ES_PASSWORD
    doc = await _read(url)
    text = json.dumps(doc, default=str)
    assert ES_PASSWORD[:6] not in text
    assert "HTTP 500" in doc["model_call_completed"]["error"]


@pytest.mark.asyncio
async def test_a_failed_section_reports_an_error_and_hides_the_password(es, pg) -> None:
    fake, url = es
    fake.fail_status = 401
    doc = await _read(url)
    assert read_back.has_error(doc)
    assert "HTTP 401" in doc["model_call_completed"]["error"]
    assert ES_PASSWORD not in json.dumps(doc, default=str)
    assert doc["route_traces"]  # Postgres still read


@pytest.mark.asyncio
async def test_a_postgres_failure_is_reported_without_the_password(es, monkeypatch) -> None:
    _, url = es

    async def connect(**kwargs: Any) -> None:
        raise OSError(f"cannot connect with {kwargs['password']}")

    monkeypatch.setattr(read_back.asyncpg, "connect", connect)
    doc = await _read(url)
    assert "error" in doc["route_traces"]
    assert PG_PASSWORD not in json.dumps(doc, default=str)


def test_passwords_come_from_two_stdin_lines() -> None:
    assert read_back.read_passwords(io.StringIO("a\nb\n")) == ("a", "b")
    for bad in ("", "only-one\n", "a\n\n", "\nb\n"):
        with pytest.raises(read_back.ReadBackInputError):
            read_back.read_passwords(io.StringIO(bad))


def test_the_parser_has_no_password_option() -> None:
    source = open(read_back.__file__).read()
    assert "--password" not in source
    assert "--es-password" not in source
    assert "os.environ" not in source
    assert "getenv" not in source


def test_main_refuses_a_bad_trace_and_bad_stdin(capsys: pytest.CaptureFixture[str]) -> None:
    assert read_back.main(["--trace", "not-a-uuid"], stdin=io.StringIO("a\nb\n")) == 2
    assert read_back.main(["--trace", TRACE], stdin=io.StringIO("a\n")) == 2
    err = capsys.readouterr().err
    assert "probe-read:" in err
    assert "a\n" not in err
