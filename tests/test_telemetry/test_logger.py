"""Tests for structured logging configuration."""

import json
import logging
import pathlib
from collections.abc import Iterator

import pytest
import structlog

from personal_agent.telemetry.logger import configure_logging, get_logger


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """Give the process its log setup back: these tests replace it, and later tests need it.

    A logger that an earlier test used keeps the processor list of that setup. ``capture_logs()`` changes
    the list of the present setup, so with a new list it misses the lines of such a logger.
    """
    was_configured, saved = structlog.is_configured(), structlog.get_config()
    handlers, level = list(logging.root.handlers), logging.root.level
    yield
    structlog.reset_defaults()
    if was_configured:
        structlog.configure(**saved)
    logging.root.handlers[:] = handlers
    logging.root.setLevel(level)


class TestLoggerConfiguration:
    """Test logger configuration and setup."""

    def test_get_logger_returns_bound_logger(self) -> None:
        """Test that get_logger returns a logger that can be used."""
        log = get_logger(__name__)
        # structlog returns a proxy initially, but it should have the info method
        assert hasattr(log, "info")
        assert hasattr(log, "error")
        assert hasattr(log, "warning")

    def test_get_logger_configures_on_first_call(self) -> None:
        """Test that get_logger configures logging on first call."""
        # Reset structlog configuration
        structlog.reset_defaults()

        # First call should configure
        get_logger("test.module1")
        assert structlog.is_configured()

        # Second call should reuse configuration
        log2 = get_logger("test.module2")
        assert hasattr(log2, "info")
        assert hasattr(log2, "error")

    def test_logger_emits_structured_logs(self, tmp_path: pathlib.Path) -> None:
        """Test that logger emits structured JSON logs to file."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()

            configure_logging()

            log = get_logger("test.component")
            log.info("test_event", key1="value1", key2=42, trace_id="trace-123")

            log_file = log_dir / "current.jsonl"
            assert log_file.exists()

            with open(log_file, encoding="utf-8") as f:
                lines = f.readlines()
                assert len(lines) > 0

                log_entry = json.loads(lines[-1])
                assert log_entry["event"] == "test_event"
                assert log_entry["key1"] == "value1"
                assert log_entry["key2"] == 42
                assert log_entry["trace_id"] == "trace-123"
                assert "timestamp" in log_entry
                assert "component" in log_entry
                assert log_entry["component"] == "component"
        finally:
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_logger_includes_timestamp(self, tmp_path: pathlib.Path) -> None:
        """Test that log entries include UTC timestamp."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()
            configure_logging()

            log = get_logger("test")
            log.info("test_event")

            log_file = log_dir / "current.jsonl"
            with open(log_file, encoding="utf-8") as f:
                lines = f.readlines()
                log_entry = json.loads(lines[-1])
                assert "timestamp" in log_entry
                timestamp = log_entry["timestamp"]
                assert "T" in timestamp or "Z" in timestamp or "+00:00" in timestamp
        finally:
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_logger_includes_component(self, tmp_path: pathlib.Path) -> None:
        """Test that log entries include component name."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()
            configure_logging()

            log = get_logger("personal_agent.orchestrator")
            log.info("test_event")

            log_file = log_dir / "current.jsonl"
            with open(log_file, encoding="utf-8") as f:
                lines = f.readlines()
                log_entry = json.loads(lines[-1])
                assert log_entry["component"] == "orchestrator"
        finally:
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_logger_handles_nested_module_names(self, tmp_path: pathlib.Path) -> None:
        """Test that logger extracts component from nested module names."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()
            configure_logging()

            log = get_logger("personal_agent.tools.filesystem")
            log.info("test_event")

            log_file = log_dir / "current.jsonl"
            with open(log_file, encoding="utf-8") as f:
                lines = f.readlines()
                log_entry = json.loads(lines[-1])
                assert log_entry["component"] == "filesystem"
        finally:
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_litellm_logger_is_quiet_after_setup(self, tmp_path: pathlib.Path) -> None:
        """LiteLLM debug text holds call parameters and message bodies (FRE-1734).

        The root logger is at DEBUG, so the library logger must be raised to WARNING.
        """
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        original_level = logging.getLogger("LiteLLM").level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()
            logging.getLogger("LiteLLM").setLevel(logging.NOTSET)

            configure_logging()

            assert logging.getLogger("LiteLLM").level == logging.WARNING
            assert not logging.getLogger("LiteLLM").isEnabledFor(logging.DEBUG)
        finally:
            logging.getLogger("LiteLLM").setLevel(original_level)
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_logger_merges_bound_contextvars(self, tmp_path: pathlib.Path) -> None:
        """Verify bound contextvars are merged into emitted log records.

        ADR-0107 D5: trace_id/session_id/user_id bound via
        structlog.contextvars.bind_contextvars() must be merged into every
        log call made while bound, without being passed as an explicit
        kwarg — this is the mechanism the whole propagation fix depends on.
        """
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        original_get_log_level = logger_module._get_log_level
        logger_module._get_log_dir = lambda: log_dir
        logger_module._get_log_level = lambda: "DEBUG"

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()
            configure_logging()

            structlog.contextvars.bind_contextvars(
                trace_id="trace-xyz", session_id="sess-xyz", user_id="user-xyz"
            )
            try:
                log = get_logger("test.component")
                log.info("test_event_with_bound_context")
            finally:
                structlog.contextvars.clear_contextvars()

            log_file = log_dir / "current.jsonl"
            with open(log_file, encoding="utf-8") as f:
                lines = f.readlines()
                log_entry = json.loads(lines[-1])
                assert log_entry["event"] == "test_event_with_bound_context"
                assert log_entry["trace_id"] == "trace-xyz"
                assert log_entry["session_id"] == "sess-xyz"
                assert log_entry["user_id"] == "user-xyz"
        finally:
            logger_module._get_log_dir = original_get_log_dir
            logger_module._get_log_level = original_get_log_level

    def test_logger_creates_log_directory(self, tmp_path: pathlib.Path) -> None:
        """Test that logger creates log directory if it doesn't exist."""
        log_dir = tmp_path / "new_logs" / "subdir"

        import personal_agent.telemetry.logger as logger_module

        original_get_log_dir = logger_module._get_log_dir
        logger_module._get_log_dir = lambda: log_dir

        try:
            structlog.reset_defaults()
            logging.root.handlers.clear()

            # Directory shouldn't exist yet
            assert not log_dir.exists()

            # Configure should create it
            configure_logging()

            # Directory should now exist
            assert log_dir.exists()
        finally:
            logger_module._get_log_dir = original_get_log_dir
