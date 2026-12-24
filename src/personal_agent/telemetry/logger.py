"""Structured logging configuration using structlog.

This module configures structlog for structured JSON logging with:
- JSON formatter for file output
- Pretty-printed console output for debugging
- UTC timestamps
- File rotation for log management
- Component and event tracking
"""

import logging
import logging.handlers
import pathlib
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import structlog
from opentelemetry import trace

from personal_agent.telemetry.redaction import redact_mapping, redact_text

if TYPE_CHECKING:
    # Import-time only: es_handler imports es_logger, which imports this module
    # for get_logger, so a runtime import here would close a cycle.
    from personal_agent.telemetry.es_handler import ElasticsearchHandler


def _get_log_level() -> str:
    """Get log level from configuration.

    Returns:
        Log level string (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    """
    # Bootstrap from environment to avoid circular imports during startup.
    # Full configuration is still loaded/validated via personal_agent.config.settings.
    from personal_agent.config.bootstrap import get_bootstrap_log_level  # noqa: PLC0415

    return get_bootstrap_log_level()


def _get_log_dir() -> pathlib.Path:
    """Get log directory path.

    Returns:
        Path to telemetry/logs directory.
    """
    # Try to get from settings, otherwise use project root
    try:
        from personal_agent.config.settings import get_settings  # noqa: PLC0415

        return pathlib.Path(str(get_settings().log_dir))
    except Exception:
        # Config module not yet implemented, use default
        # Assume we're in src/personal_agent/telemetry, go up to project root
        project_root = pathlib.Path(__file__).parent.parent.parent.parent
        return project_root / "telemetry" / "logs"


def _add_timestamp(
    logger: logging.Logger, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Add UTC timestamp to log event.

    Args:
        logger: The logger instance.
        method_name: The log method name (info, error, etc.).
        event_dict: The event dictionary.

    Returns:
        Event dictionary with timestamp added.
    """
    event_dict["timestamp"] = datetime.now(timezone.utc).isoformat()
    return event_dict


def _add_component(
    logger: logging.Logger, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Add component name to log event.

    Args:
        logger: The logger instance.
        method_name: The log method name (info, error, etc.).
        event_dict: The event dictionary.

    Returns:
        Event dictionary with component added.
    """
    # Extract component name from logger name (e.g., "personal_agent.orchestrator" -> "orchestrator")
    # Guard against None logger (can happen with third-party libraries during shutdown)
    if logger is None or not hasattr(logger, "name"):
        event_dict["component"] = "unknown"
        return event_dict

    logger_name = logger.name
    if "." in logger_name:
        component = logger_name.split(".")[-1]
    else:
        component = logger_name
    event_dict["component"] = component
    return event_dict


def _add_component_from_event_dict(
    logger: Any, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Add component name to log event from event_dict logger name.

    This processor works with structlog's event_dict which contains the logger name
    after add_logger_name processor runs.

    Args:
        logger: The structlog logger instance.
        method_name: The log method name (info, error, etc.).
        event_dict: The event dictionary.

    Returns:
        Event dictionary with component added.
    """
    # Get logger name from event_dict (added by add_logger_name processor)
    logger_name = event_dict.get("logger", "")

    # Extract component name (last part of dotted name)
    if "." in logger_name:
        component = logger_name.split(".")[-1]
    else:
        component = logger_name or "unknown"

    event_dict["component"] = component
    return event_dict


def _add_span_context(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Inject the active OpenTelemetry span's trace/span identity (ADR-0129 D4).

    Reads the current span via ``opentelemetry.trace.get_current_span()`` —
    independent of any project-specific context threading — so identity
    propagates through OTel's own context mechanism rather than needing to be
    passed as an explicit argument at every log call site (ADR-0129 D1).
    ``session_id`` is deliberately left untouched here: it continues to reach
    the record through ``structlog.contextvars`` (ADR-0107 D5, merged earlier
    in the processor chain) wherever it is already bound.

    Args:
        logger: The structlog logger instance.
        method_name: The log method name (info, error, etc.).
        event_dict: The event dictionary.

    Returns:
        Event dictionary with trace_id/span_id added, or unchanged if no span
        is active (ADR-0129 D8 drops sentinels rather than inventing one).
    """
    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return event_dict

    event_dict["trace_id"] = format(span_context.trace_id, "032x")
    event_dict["span_id"] = format(span_context.span_id, "016x")
    return event_dict


#: Keys of a record that a stand-in record keeps when the filter fails. All hold a level, a name,
#: a time or an id, never the text of the message.
_FAIL_CLOSED_KEYS: tuple[str, ...] = (
    "level",
    "logger",
    "component",
    "timestamp",
    "trace_id",
    "span_id",
    "session_id",
)
_FAIL_CLOSED_MARKER = "[REDACTED:error]"


def _redact_event_dict(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Apply the secret filter of the log index to a record before a local handler renders it.

    FRE-1180. ``redact_mapping`` governs ``agent-logs-*`` at ``ElasticsearchLogger._index_agent_log``
    (FRE-1068). This processor applies the same function with the same rule to every local
    handler, and :func:`_formatter` is the only way ``configure_logging`` builds one, so a new
    handler cannot skip it. Keys and non-string values keep their type, so a reader of the
    rotating file (it filters on ``trace_id`` and reads numbers) sees the same shape.

    Fails closed: when the filter raises, the record becomes a stand-in with the level, the
    logger name, the time and the ids, and the event ``[REDACTED:error]``. The raw content is
    never written.

    Args:
        logger: The stdlib logger of the formatter (unused).
        method_name: The log method name (unused).
        event_dict: The record about to be rendered.

    Returns:
        A new dict with secret-shaped text replaced by markers.
    """
    try:
        return redact_mapping(event_dict)
    except Exception:
        stand_in: dict[str, Any] = {
            key: event_dict[key]
            for key in _FAIL_CLOSED_KEYS
            if isinstance(event_dict.get(key), str)
        }
        stand_in["event"] = _FAIL_CLOSED_MARKER
        return stand_in


def _json_default(obj: object) -> str:
    """Render an object that JSON cannot encode, and filter the text.

    ``JSONRenderer`` falls back to ``repr`` for such an object, and the repr can carry text that
    ``redact_mapping`` never saw (it only reads strings, lists and mappings).

    Args:
        obj: The object that ``json.dumps`` rejected.

    Returns:
        The filtered repr, or the fail-closed marker when the repr or the filter raises.
    """
    try:
        return redact_text(repr(obj))
    except Exception:
        return _FAIL_CLOSED_MARKER


def _formatter(renderer: structlog.typing.Processor) -> structlog.stdlib.ProcessorFormatter:
    """Build the formatter of a local handler: pre-chain, secret filter, then the renderer.

    Args:
        renderer: Final processor; returns the string that the handler writes.

    Returns:
        A formatter in which the secret filter runs before the renderer.
    """
    return structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            _redact_event_dict,  # type: ignore[list-item]
            renderer,
        ],
        foreign_pre_chain=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            _add_timestamp,  # type: ignore[list-item]
            _add_component,  # type: ignore[list-item]
        ],
    )


def _configure_file_handler(log_dir: pathlib.Path) -> logging.handlers.RotatingFileHandler:
    """Configure rotating file handler for JSON logs.

    Args:
        log_dir: Directory for log files.

    Returns:
        Configured RotatingFileHandler.
    """
    # Ensure log directory exists
    log_dir.mkdir(parents=True, exist_ok=True)

    # Create rotating file handler
    log_file = log_dir / "current.jsonl"
    handler = logging.handlers.RotatingFileHandler(
        filename=str(log_file),
        maxBytes=100 * 1024 * 1024,  # 100 MB
        backupCount=5,
        encoding="utf-8",
    )

    # Set formatter to JSON
    handler.setFormatter(_formatter(structlog.processors.JSONRenderer(default=_json_default)))

    return handler


def _configure_console_handler() -> logging.StreamHandler[Any]:
    """Configure console handler for pretty-printed logs.

    Returns:
        Configured StreamHandler.
    """
    handler = logging.StreamHandler(sys.stderr)

    # Set formatter to pretty-printed console output
    handler.setFormatter(_formatter(structlog.dev.ConsoleRenderer(colors=True)))

    return handler


def configure_logging() -> None:
    """Configure structlog for structured logging.

    This function should be called once at application startup to set up
    structured logging with JSON file output and pretty-printed console output.
    """
    log_level = _get_log_level()
    log_dir = _get_log_dir()

    # Root logger accepts all levels; individual handlers gate output.
    # This ensures telemetry INFO events reach the ES handler and file
    # handler even when the user-configured level is WARNING.
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=logging.DEBUG,
    )

    # Get root logger and add handlers
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    root_logger.handlers.clear()  # Remove default handler

    # Silence noisy third-party loggers.
    logging.getLogger("elastic_transport").setLevel(logging.ERROR)
    logging.getLogger("elastic_transport.transport").setLevel(logging.ERROR)
    logging.getLogger("elastic_transport.node_pool").setLevel(logging.ERROR)
    logging.getLogger("elasticsearch").setLevel(logging.ERROR)
    logging.getLogger("neo4j").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # LiteLLM debug text holds call parameters and message bodies (FRE-1734).
    logging.getLogger("LiteLLM").setLevel(logging.WARNING)

    configured_level = getattr(logging, log_level, logging.INFO)

    # File handler captures INFO+ (telemetry events) regardless of user config
    file_handler = _configure_file_handler(log_dir)
    file_handler.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)

    # Console handler uses the user-configured level (e.g. WARNING)
    console_handler = _configure_console_handler()
    console_handler.setLevel(configured_level)
    root_logger.addHandler(console_handler)

    # Configure structlog
    structlog.configure(
        processors=[
            # ADR-0107 D5: merges trace_id/session_id/user_id bound via
            # structlog.contextvars.bind_contextvars() into every log call in
            # scope, without needing them threaded as an explicit kwarg per site.
            structlog.contextvars.merge_contextvars,
            # ADR-0129 D4: injects trace_id/span_id from the active OTel span,
            # independent of and superseding any hand-threaded trace_id above.
            _add_span_context,  # type: ignore[list-item]
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            _add_component_from_event_dict,  # type: ignore[list-item]
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.UnicodeDecoder(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def add_elasticsearch_handler(handler: logging.Handler) -> None:
    """Add an Elasticsearch handler to the logging system.

    This should be called after the process has connected to Elasticsearch
    to enable automatic forwarding of all logs.

    Idempotent: attaching a handler that is already on the root logger is a
    no-op. This was safe to omit while the function had exactly one call site,
    but FRE-1056 adds a second (the standalone gateway lifespan), and a double
    attach would index every log record twice — a duplication that reads as
    genuine traffic in every aggregation built on ``agent-logs-*``.

    Args:
        handler: Elasticsearch logging handler (already connected).
    """
    root_logger = logging.getLogger()
    if handler in root_logger.handlers:
        return
    root_logger.addHandler(handler)


async def detach_elasticsearch_handler(handler: "ElasticsearchHandler") -> None:
    """Drain an Elasticsearch handler, then remove it from the root logger.

    The async counterpart to :func:`add_elasticsearch_handler`, and the single
    place the teardown *order* is stated. It matters: ``disconnect`` drains the
    delivery queue and only then closes the client, whereas ``close`` marks the
    handler disconnected immediately. Detaching first would leave every record
    still queued to be consumed as ``dropped_not_connected`` — delivered
    nowhere, on a graceful shutdown that had time to deliver them.

    Detachment runs in a ``finally`` because ``disconnect`` can raise — a loop
    ownership error, or a failure closing the client — and a handler left
    attached to the root logger with a dead client behind it would charge every
    subsequent log record against a pipeline that can no longer deliver. The
    original exception still propagates.

    Args:
        handler: The connected handler to drain and detach.

    Raises:
        ESHandlerLoopError: If ``disconnect`` is called from a loop other than
            the one that owns the handler. Propagated deliberately — the handler
            is detached first, so the caller learns of a real ownership bug
            rather than inheriting a silently half-torn-down pipeline.
    """
    try:
        await handler.disconnect()
    finally:
        handler.close()


def get_logger(name: str) -> Any:  # Returns structlog.stdlib.BoundLogger
    """Get a structured logger instance.

    Args:
        name: Logger name (typically __name__ of the calling module).

    Returns:
        Configured structlog logger instance.

    Example:
        >>> from personal_agent.telemetry import get_logger
        >>> log = get_logger(__name__)
        >>> log.info("task_started", task_id="123", trace_id="abc")
    """
    # Ensure logging is configured (idempotent)
    if not structlog.is_configured():
        configure_logging()

    return structlog.get_logger(name)
