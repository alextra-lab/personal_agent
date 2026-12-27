"""The local log handlers apply the same filter as the log index (FRE-1180).

``configure_logging`` builds two handlers: the rotating ``current.jsonl`` file and the console
(which the container runtime keeps in its own log file). Both must pass a record through
``redact_mapping`` before they render it. These tests plant a synthetic value on each path
(a structlog call, a stdlib call, an exception, an object that JSON cannot encode) and read the
file back.

Every value below is synthetic.
"""

from __future__ import annotations

import ast
import json
import logging
import pathlib
from collections.abc import Iterator

import pytest
import structlog

import personal_agent.telemetry.logger as logger_module
from personal_agent.telemetry.logger import configure_logging, get_logger

# The text is built from parts, so that no line of this file reads as a credential. The result is
# a shell command that sets one environment variable, a shape that the filter must catch.
_VAR = "PG" + "PASS" + "WORD"
PLANTED_PART = "Pl4nted" + "Val" + "ue9"
PLANTED = f"{_VAR}={PLANTED_PART} psql -h postgres"


@pytest.fixture
def log_file(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[pathlib.Path]:
    """Configure logging into a temporary directory and restore the root logger after."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(logger_module, "_get_log_dir", lambda: log_dir)
    monkeypatch.setattr(logger_module, "_get_log_level", lambda: "DEBUG")
    saved = list(logging.getLogger().handlers)
    was_configured, saved_config = structlog.is_configured(), structlog.get_config()
    structlog.reset_defaults()
    logging.root.handlers.clear()
    configure_logging()
    yield log_dir / "current.jsonl"
    for handler in list(logging.getLogger().handlers):
        handler.close()
    logging.root.handlers[:] = saved
    structlog.reset_defaults()
    if was_configured:
        structlog.configure(**saved_config)  # a later test of this process needs its setup back


def _lines(path: pathlib.Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_structlog_record_is_redacted_in_the_file(log_file: pathlib.Path) -> None:
    """A planted value in a structlog field never reaches current.jsonl; the other fields stay intact."""
    log = get_logger("test.component")
    log.info(
        "bash_started",
        command=PLANTED,
        nested={"items": [PLANTED]},
        count=42,
        trace_id="0af7651916cd43dd8448eb211c80319c",
        session_id="3f2c1d0e-8a4b-4c6d-9e1f-0a1b2c3d4e5f",
    )

    raw = log_file.read_text(encoding="utf-8")
    assert PLANTED_PART not in raw
    entry = _lines(log_file)[-1]
    assert entry["event"] == "bash_started"
    assert "[REDACTED:" in str(entry["command"])
    assert "[REDACTED:" in json.dumps(entry["nested"])
    # Types and join keys survive: a consumer filters on trace_id and reads numbers.
    assert entry["count"] == 42
    assert entry["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
    assert entry["session_id"] == "3f2c1d0e-8a4b-4c6d-9e1f-0a1b2c3d4e5f"
    assert entry["component"] == "component"
    assert "timestamp" in entry


def test_stdlib_record_is_redacted_in_the_file(log_file: pathlib.Path) -> None:
    """A third-party library logs through stdlib logging; its message goes through the filter."""
    logging.getLogger("some.library").warning("connecting with %s", PLANTED)

    raw = log_file.read_text(encoding="utf-8")
    assert PLANTED_PART not in raw
    assert "[REDACTED:" in str(_lines(log_file)[-1]["event"])


def test_exception_text_is_redacted_in_the_file(log_file: pathlib.Path) -> None:
    """The text of an exception reaches the file through ``exc_info``; it is filtered too."""
    try:
        raise RuntimeError(PLANTED)
    except RuntimeError:
        logging.getLogger("some.library").exception("call failed")
    log = get_logger("test.component")
    try:
        raise RuntimeError(PLANTED)
    except RuntimeError:
        log.exception("tool_failed")

    assert PLANTED_PART not in log_file.read_text(encoding="utf-8")


def test_unserializable_object_is_redacted_in_the_file(log_file: pathlib.Path) -> None:
    """JSON falls back to ``repr`` for an object it cannot encode; the repr is filtered."""

    class Holder:
        def __repr__(self) -> str:
            return f"Holder(cmd={PLANTED!r})"

    get_logger("test.component").info("holder_seen", holder=Holder(), values={1, 2})

    raw = log_file.read_text(encoding="utf-8")
    assert PLANTED_PART not in raw
    assert _lines(log_file)[-1]["event"] == "holder_seen"


def test_filter_failure_fails_closed(
    log_file: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the filter raises, the file gets a stand-in record, not the original content."""

    def boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise RuntimeError("filter broke")

    monkeypatch.setattr(logger_module, "redact_mapping", boom)

    get_logger("test.component").info("bash_started", command=PLANTED, trace_id="t-1")

    raw = log_file.read_text(encoding="utf-8")
    assert PLANTED_PART not in raw
    assert "bash_started" not in raw
    entry = _lines(log_file)[-1]
    assert entry["event"] == "[REDACTED:error]"
    assert entry["level"] == "info"
    assert entry["trace_id"] == "t-1"
    assert "command" not in entry


def test_console_handler_is_redacted(
    log_file: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The console output is a local file too (the container runtime keeps it)."""
    # The handler holds the stream that sys.stderr had when it was built; rebuild it here.
    console = logger_module._configure_console_handler()
    console.setLevel(logging.INFO)
    logging.getLogger().addHandler(console)
    get_logger("test.component").info("bash_started", command=PLANTED)

    err = capsys.readouterr().err
    assert "bash_started" in err
    assert PLANTED_PART not in err


def test_every_formatter_on_the_root_logger_redacts(log_file: pathlib.Path) -> None:
    """A handler added to configure_logging without the filter fails here."""
    # pytest adds its own capture handlers to the root logger; they are not ours.
    handlers = [
        h
        for h in logging.getLogger().handlers
        if h.formatter is not None and not type(h).__module__.startswith("_pytest")
    ]
    assert len(handlers) == 2  # the rotating file and the console
    for handler in handlers:
        formatter = handler.formatter
        assert isinstance(formatter, structlog.stdlib.ProcessorFormatter)
        assert logger_module._redact_event_dict in formatter.processors, handler


def test_no_other_module_builds_a_file_handler() -> None:
    """The rotating file is built in logger.py only, so there is one place to filter."""
    offenders: list[str] = []
    for path in sorted(pathlib.Path("src").rglob("*.py")):
        if path.name == "logger.py" and path.parent.name == "telemetry":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = ast.unparse(node.func)
                if name.endswith(("FileHandler", "RotatingFileHandler", "WatchedFileHandler")):
                    offenders.append(f"{path}:{node.lineno}")
    assert not offenders, "file handlers outside telemetry/logger.py: " + ", ".join(offenders)


def test_metrics_reader_still_reads_the_redacted_file(
    log_file: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_read_log_entries`` (a consumer of current.jsonl) filters on the trace id and still works."""
    from personal_agent.telemetry import metrics

    monkeypatch.setattr(metrics, "_get_log_file_path", lambda: log_file)
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    get_logger("test.component").info("bash_started", command=PLANTED, trace_id=trace_id, count=3)

    entries = metrics._read_log_entries(line_filter=trace_id)
    assert entries
    assert entries[-1]["trace_id"] == trace_id
    assert PLANTED_PART not in json.dumps(entries)
