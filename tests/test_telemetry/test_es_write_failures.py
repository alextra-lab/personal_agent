"""FRE-1899: a log event that Elasticsearch rejects leaves a trace.

The trace holds the event name, the error type and the field name. It never holds the
reason text or the document, because both can hold the rejected value.
"""

import logging
from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig
from elasticsearch import BadRequestError

from personal_agent.observability import es_write_failures as summary
from personal_agent.telemetry import es_handler as es_handler_module
from personal_agent.telemetry import es_logger as es_logger_module
from personal_agent.telemetry import es_write_failures as wf
from personal_agent.telemetry.es_handler import ElasticsearchHandler
from personal_agent.telemetry.es_logger import ElasticsearchLogger

SECRET = "hunter2-SECRET-value"


def _bad_request(reason: str, error_type: str = "document_parsing_exception") -> BadRequestError:
    meta = ApiResponseMeta(
        status=400,
        http_version="1.1",
        headers=HttpHeaders(),
        duration=0.1,
        node=NodeConfig("http", "localhost", 9200),
    )
    return BadRequestError(
        error_type, meta, {"error": {"type": error_type, "reason": reason}, "status": 400}
    )


def _mapping_error() -> BadRequestError:
    """A type-clash rejection in the shape of an Elasticsearch 8.x response.

    The shape is the documented one (``root_cause``, ``reason``, ``caused_by``), written
    from the product documentation, not captured from the live cluster. The rejected
    value appears in all three places, which is why none of them may be recorded.
    """
    reason = (
        "[1:77] failed to parse field [reply_count] of type [long] in document with id 'x'. "
        f"Preview of field's value: '{SECRET}'"
    )
    meta = ApiResponseMeta(
        status=400,
        http_version="1.1",
        headers=HttpHeaders(),
        duration=0.1,
        node=NodeConfig("http", "localhost", 9200),
    )
    body = {
        "error": {
            "root_cause": [{"type": "document_parsing_exception", "reason": reason}],
            "type": "document_parsing_exception",
            "reason": reason,
            "caused_by": {
                "type": "illegal_argument_exception",
                "reason": f'For input string: "{SECRET}"',
            },
        },
        "status": 400,
    }
    return BadRequestError("document_parsing_exception", meta, body)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch) -> tuple[wf.WriteFailureRegistry, MagicMock, _Clock]:
    """A fresh registry wired into es_logger and es_handler, with a mock log."""
    clock = _Clock()
    reg = wf.WriteFailureRegistry(clock=clock)
    mock_log = MagicMock()
    monkeypatch.setattr(wf, "log", mock_log)
    monkeypatch.setattr(es_logger_module, "write_failures", reg)
    monkeypatch.setattr(es_handler_module, "write_failure_registry", reg)
    return reg, mock_log, clock


# --- classification -------------------------------------------------------------------


def test_classify_takes_type_and_field_and_drops_the_value() -> None:
    """Classify takes type and field and drops the value."""
    failure = wf.classify(_mapping_error())
    assert failure == wf.WriteFailure("document_parsing_exception", "reply_count", 400)
    assert SECRET not in repr(failure)


def test_a_value_that_looks_like_a_field_is_not_taken_as_the_field() -> None:
    """A value that looks like a field is not taken as the field."""
    exc = _bad_request(
        "failed to parse field [since] of type [date]. "
        "Preview of field's value: 'failed to parse field [evil]'"
    )
    assert wf.classify(exc).field == "since"


def test_a_field_name_with_unsafe_characters_is_dropped() -> None:
    """A field name with unsafe characters is dropped."""
    exc = _bad_request("failed to parse field [a b'; drop] of type [long]")
    assert wf.classify(exc).field == wf.UNKNOWN


def test_an_error_without_a_body_keeps_only_the_class_name() -> None:
    """An error without a body keeps only the class name."""
    failure = wf.classify(ConnectionError(f"cannot reach host with {SECRET}"))
    assert failure == wf.WriteFailure("ConnectionError", wf.UNKNOWN, None)


# --- criterion 1: a mapping error records the event name and the field, no content ----


@pytest.mark.asyncio
async def test_a_mapping_error_records_event_and_field_and_no_content(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """A mapping error records event and field and no content."""
    reg, mock_log, _ = fresh
    es_logger = ElasticsearchLogger("http://localhost:9201")
    client = AsyncMock()
    client.index = AsyncMock(side_effect=_mapping_error())
    es_logger.client = client

    # On the old code this raised a TypeError from the log call ("multiple values
    # for argument 'event'"), and nothing was recorded.
    result = await es_logger.log_event(
        "permission_decision", {"reply_count": SECRET, "note": SECRET}, "trace-1"
    )

    assert result is None
    assert reg.snapshot() == {
        ("permission_decision", "document_parsing_exception", "reply_count"): 1
    }
    mock_log.error.assert_called_once()
    args, kwargs = mock_log.error.call_args
    assert kwargs["failed_event"] == "permission_decision"
    assert kwargs["field"] == "reply_count"
    assert kwargs["error_type"] == "document_parsing_exception"
    assert SECRET not in repr(mock_log.mock_calls)
    assert SECRET not in repr(reg.snapshot())


@pytest.mark.asyncio
async def test_the_handler_counts_a_rejected_write_under_its_event_name(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """The handler counts a rejected write under its event name."""
    reg, _, _ = fresh
    handler = ElasticsearchHandler(queue_maxsize=10)
    es = cast(Any, handler.es_logger)
    es.connect = AsyncMock(return_value=True)
    es.disconnect = AsyncMock(return_value=None)
    assert await handler.connect() is True
    client = AsyncMock()
    client.index = AsyncMock(side_effect=_mapping_error())
    es.client = client

    handler.emit(
        logging.LogRecord(
            name="personal_agent.tests.x",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg={"event": "tool_call_denied", "reply_count": SECRET},
            args=(),
            exc_info=None,
        )
    )
    assert await handler.drain(timeout=2.0) is True

    assert handler.stats().write_failures >= 1
    assert ("tool_call_denied", "document_parsing_exception", "reply_count") in reg.snapshot()
    await handler.disconnect()


@pytest.mark.asyncio
async def test_an_exception_that_leaves_log_event_is_recorded_by_the_handler(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """An exception that leaves log event is recorded by the handler."""
    reg, _, _ = fresh
    handler = ElasticsearchHandler(queue_maxsize=10)
    es = cast(Any, handler.es_logger)
    es.connect = AsyncMock(return_value=True)
    es.disconnect = AsyncMock(return_value=None)
    es.client = object()
    es.log_event = AsyncMock(side_effect=RuntimeError(f"boom {SECRET}"))
    assert await handler.connect() is True

    handler.emit(
        logging.LogRecord(
            name="personal_agent.tests.x",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg={"event": "some_event"},
            args=(),
            exc_info=None,
        )
    )
    assert await handler.drain(timeout=2.0) is True

    assert reg.snapshot()[("some_event", "RuntimeError", wf.UNKNOWN)] == 1
    assert SECRET not in repr(reg.snapshot())
    await handler.disconnect()


# --- no loop ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_neither_failure_line_reaches_the_elasticsearch_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real handler on the root logger sees no record from the recorder or the summary.

    No log object is mocked, so this checks the logger names that structlog really
    stamps on the records, and it covers a failed summary write (criterion 2).
    """
    reg = wf.WriteFailureRegistry()
    monkeypatch.setattr(es_logger_module, "write_failures", reg)
    monkeypatch.setattr(es_handler_module, "write_failure_registry", reg)
    handler = ElasticsearchHandler(queue_maxsize=10)
    es = cast(Any, handler.es_logger)
    es.connect = AsyncMock(return_value=True)
    es.disconnect = AsyncMock(return_value=None)
    es.client = object()
    es.log_event = AsyncMock(return_value="doc-1")
    assert await handler.connect() is True
    seen: list[str] = []
    probe = logging.Handler()
    probe.emit = lambda record: seen.append(record.name)  # type: ignore[method-assign]
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    root.addHandler(probe)
    try:
        reg.record("permission_decision", _mapping_error())
        client = AsyncMock()
        client.index = AsyncMock(side_effect=_mapping_error())
        await summary.run_scheduled_write_failure_summary(es_client=client, reg=reg)
        assert await handler.drain(timeout=2.0) is True
    finally:
        root.removeHandler(handler)
        root.removeHandler(probe)
        root.setLevel(old_level)

    # The probe proves both lines were emitted at all. Without it, 0 would prove nothing.
    assert wf.__name__ in seen
    assert summary.__name__ in seen
    assert handler.stats().enqueued == 0
    await handler.disconnect()


# --- rate limit -------------------------------------------------------------------------


def test_one_log_line_per_event_name_per_interval(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """One log line per event name per interval."""
    reg, mock_log, clock = fresh
    exc = _mapping_error()
    for _ in range(5):
        reg.record("noisy_event", exc)
    reg.record("other_event", exc)

    assert mock_log.error.call_count == 2  # one per event name
    assert reg.snapshot()[("noisy_event", "document_parsing_exception", "reply_count")] == 5

    clock.now += wf.LOG_INTERVAL_S + 1
    reg.record("noisy_event", exc)
    assert mock_log.error.call_count == 3
    assert mock_log.error.call_args.kwargs["suppressed_since_last_line"] == 4


def test_distinct_keys_are_bounded(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """Distinct events and distinct data-keyed fields add at most one key past the bound."""
    reg, _, _ = fresh
    for i in range(wf.MAX_DISTINCT_KEYS + 20):
        reg.record(f"event_{i}", _mapping_error())
    for i in range(50):
        reg.record(
            f"late_event_{i}", _bad_request(f"failed to parse field [field_{i}] of type [long]")
        )
    snap = reg.snapshot()
    assert len(snap) <= wf.MAX_DISTINCT_KEYS + 1
    overflow = [k for k in snap if k[0] == wf.OVERFLOW_EVENT]
    assert len(overflow) == 1
    assert snap[overflow[0]] == 70


def test_record_never_raises(fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock]) -> None:
    """Record never raises."""
    reg, mock_log, _ = fresh
    mock_log.error.side_effect = RuntimeError("log is broken")
    reg.record("e", _mapping_error())  # must not raise


# --- the scheduled summary ----------------------------------------------------------------


def test_the_summary_holds_names_and_counts_only(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """The summary holds names and counts only."""
    reg, _, _ = fresh
    reg.record("permission_decision", _mapping_error())
    reg.record("permission_decision", _mapping_error())
    reg.record("other", ConnectionError(SECRET))

    doc = summary.build_summary(
        reg, run_at=datetime(2026, 12, 20, tzinfo=timezone.utc), trace_id="t"
    )

    assert doc["failing_events"] == ["other", "permission_decision"]
    assert doc["signatures"][0] == "permission_decision|document_parsing_exception|reply_count|2"
    assert doc["total_failures"] == 3
    assert SECRET not in repr(doc)


@pytest.mark.asyncio
async def test_the_summary_goes_to_the_monthly_monitor_index(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock],
) -> None:
    """The summary goes to the monthly monitor index."""
    reg, _, _ = fresh
    reg.record("permission_decision", _mapping_error())
    es = AsyncMock()

    doc = await summary.run_scheduled_write_failure_summary(es_client=es, reg=reg)

    assert doc is not None
    es.index.assert_awaited_once()
    kwargs = es.index.await_args.kwargs
    assert kwargs["index"].startswith("agent-monitors-es-write-failures-")
    assert kwargs["document"]["failing_events"] == ["permission_decision"]


@pytest.mark.asyncio
async def test_no_client_means_no_document() -> None:
    """No client means no document."""
    assert await summary.run_scheduled_write_failure_summary(es_client=None) is None


# --- criterion 2: a failure of the summary write does not recurse -----------------------------


@pytest.mark.asyncio
async def test_a_failed_summary_write_does_not_recurse(
    fresh: tuple[wf.WriteFailureRegistry, MagicMock, _Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed summary write does not recurse."""
    reg, mock_log, _ = fresh
    reg.record("permission_decision", _mapping_error())
    before = reg.snapshot()
    es = AsyncMock()
    es.index = AsyncMock(side_effect=_mapping_error())
    summary_log = MagicMock()
    monkeypatch.setattr(summary, "log", summary_log)

    doc = await summary.run_scheduled_write_failure_summary(es_client=es, reg=reg)

    assert doc is not None  # the tick ends; the scheduler does not retry in a tight loop
    assert es.index.await_count == 1  # no second attempt
    assert reg.snapshot() == before  # the failed summary was not counted as a rejected write
    summary_log.warning.assert_called_once()
    assert summary_log.warning.call_args.kwargs["error_type"] == "BadRequestError"
    assert SECRET not in repr(summary_log.mock_calls)


# --- the same ``event=`` collision in the other log calls of es_logger ------------------


@pytest.mark.asyncio
async def test_log_event_without_a_client_returns_none() -> None:
    """The not-connected warning must not raise (it passed ``event=`` next to the name)."""
    es_logger = ElasticsearchLogger("http://localhost:9201")
    es_logger.client = None
    assert await es_logger.log_event("some_event", {"component": "x"}, "t") is None


@pytest.mark.asyncio
async def test_latency_breakdown_without_a_client_returns_none() -> None:
    """The not-connected warning of the latency breakdown must not raise."""
    es_logger = ElasticsearchLogger("http://localhost:9201")
    es_logger.client = None
    assert await es_logger.index_latency_breakdown("t", [{"phase": "p"}]) is None


@pytest.mark.asyncio
async def test_latency_breakdown_write_failures_do_not_raise() -> None:
    """A failed breakdown write and a failed phase write are logged, not raised."""
    es_logger = ElasticsearchLogger("http://localhost:9201")
    client = AsyncMock()
    es_logger.client = client
    rows = [{"phase": "init"}]

    client.index = AsyncMock(side_effect=_mapping_error())
    assert await es_logger.index_latency_breakdown("t1", rows) is None

    client.index = AsyncMock(side_effect=[{"_id": "t2"}, _mapping_error()])
    assert await es_logger.index_latency_breakdown("t2", rows) == "t2"


def test_no_log_call_in_src_passes_event_next_to_the_event_name() -> None:
    """A log call with ``event=`` next to the name raises a TypeError in structlog: none may exist in src."""
    import ast
    from pathlib import Path

    levels = {"debug", "info", "warning", "error", "exception", "critical"}
    offenders: list[str] = []
    for path in Path(es_logger_module.__file__).parents[1].rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in levels
                and node.args
                and any(k.arg == "event" for k in node.keywords)
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


# --- review fixes -------------------------------------------------------------------------


def test_a_data_keyed_field_name_is_not_taken_as_the_field() -> None:
    """An address used as a dict key must not reach the record (dynamic introduction)."""
    exc = _bad_request(
        "mapping set to strict, dynamic introduction of [alice@example.com] within [payload] "
        "is not allowed",
        "strict_dynamic_mapping_exception",
    )
    assert "alice" not in wf.classify(exc).field
    nested = _bad_request(
        "mapping set to strict, dynamic introduction of [payload.alice@example.com] within "
        "[_doc] is not allowed",
        "strict_dynamic_mapping_exception",
    )
    assert "alice" not in wf.classify(nested).field
    obj = _bad_request(
        "object mapping for [payload.alice@example.com] tried to parse field "
        "[alice@example.com] as object, but found a concrete value"
    )
    assert "alice" not in wf.classify(obj).field


def test_an_introduced_field_keeps_only_its_parent_path() -> None:
    """For a name that data can choose, only the parent path is kept."""
    exc = _bad_request(
        "mapping set to strict, dynamic introduction of [payload.new_key] within [_doc] "
        "is not allowed",
        "strict_dynamic_mapping_exception",
    )
    assert wf.classify(exc).field == "payload"


def test_a_segment_that_looks_like_data_gives_unknown() -> None:
    """A parent segment made of digits or hex is data, not a field name."""
    exc = _bad_request(
        "mapping set to strict, dynamic introduction of [by_id.3f2a9c4e8b1d.x] within [_doc] "
        "is not allowed",
        "strict_dynamic_mapping_exception",
    )
    assert wf.classify(exc).field == wf.UNKNOWN


@pytest.mark.asyncio
async def test_a_failed_latency_write_logs_no_reason_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``elasticsearch_index_failed`` lines log the error type, never ``str(e)``."""
    mock_log = MagicMock()
    monkeypatch.setattr(es_logger_module, "log", mock_log)
    es_logger = ElasticsearchLogger("http://localhost:9201")
    client = AsyncMock()
    es_logger.client = client
    rows = [{"phase": "init"}]

    client.index = AsyncMock(side_effect=_mapping_error())
    assert await es_logger.index_latency_breakdown("t1", rows) is None
    client.index = AsyncMock(side_effect=[{"_id": "t2"}, _mapping_error()])
    assert await es_logger.index_latency_breakdown("t2", rows) == "t2"

    assert mock_log.warning.call_count == 2
    assert SECRET not in repr(mock_log.mock_calls)
    for call in mock_log.warning.call_args_list:
        assert call.kwargs["error_type"] == "document_parsing_exception"


def test_no_es_log_call_logs_the_text_of_an_elasticsearch_error() -> None:
    """The text of a rejected write holds the rejected value: log the error type instead.

    Narrow on purpose: only the two Elasticsearch modules. The connect failure is exempt,
    because it runs before any document exists.
    """
    import ast
    from pathlib import Path

    levels = {"debug", "info", "warning", "error", "exception", "critical"}
    exempt = {"elasticsearch_connection_failed"}
    offenders: list[str] = []
    for module in (es_logger_module, es_handler_module):
        path = Path(module.__file__ or "")
        for node in ast.walk(ast.parse(path.read_text())):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in levels
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value not in exempt
            ):
                continue
            for kw in node.keywords:
                if (
                    kw.arg in {"error", "reason", "message"}
                    and isinstance(kw.value, ast.Call)
                    and isinstance(kw.value.func, ast.Name)
                    and kw.value.func.id == "str"
                ):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []
