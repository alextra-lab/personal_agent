"""Record which log event Elasticsearch rejected, and why (FRE-1899).

A rejected log document used to leave no trace. ``ElasticsearchLogger.log_event``
logged the failure with a keyword that structlog refuses (``event=``), so the log
call itself raised, and the handler counted one anonymous ``write_failures``. FRE-1896
(four events lost for months) was found by chance.

This module keeps one counter per ``(event name, error type, field name)`` and writes
one rate-limited line per event name to the process log. A scheduled monitor
(:mod:`personal_agent.observability.es_write_failures`) writes the counters to the
monitor index family.

Two rules govern what is recorded.

* **No loop.** This module logs through ``personal_agent.telemetry.es_write_failures``.
  ``ElasticsearchHandler`` rejects that logger name at the door
  (``_SELF_DIAGNOSTIC_LOGGERS``), so the line reaches stdout and the file sink only.
  It never queues another Elasticsearch write.
* **No content.** The reason text of Elasticsearch can hold the rejected value
  ("Preview of field's value: ..."). Only the error type and the field name are kept,
  and both must match a strict character set. The document body is never read.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from personal_agent.telemetry import get_logger

log = get_logger(__name__)

LOG_INTERVAL_S = 60.0
"""Minimum gap between two log lines for the same event name."""

MAX_DISTINCT_KEYS = 500
"""Bound on distinct ``(event, error type, field)`` keys held in memory.

A key beyond the bound is counted under ``OVERFLOW_EVENT``, so a producer that
builds event names at run time cannot grow the registry without limit.
"""

OVERFLOW_EVENT = "<other>"
UNKNOWN = "unknown"
_MAX_NAME_LEN = 120

# Each pattern takes the first bracketed name; in the reason text the field name comes
# before any "Preview of field's value" part, so a value cannot be matched first. The flag
# says whether the name can be chosen by data (a dict key in the logged event). For those,
# only the parent path is kept.
_FIELD_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (re.compile(r"failed to parse field \[([^\]]+)\]"), False),
    (re.compile(r"object mapping for \[([^\]]+)\] tried to parse field"), True),
    (re.compile(r"dynamic introduction of \[([^\]]+)\] within"), True),
    (re.compile(r"mapper \[([^\]]+)\] cannot be changed"), False),
)
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_NOT_PRINTABLE = re.compile(r"[^\x21-\x7e]")


@dataclass(frozen=True)
class WriteFailure:
    """What is safe to keep about one rejected write.

    Attributes:
        error_type: Elasticsearch error type (``document_parsing_exception``) or
            the exception class name when the failure has no response body.
        field: Name of the offending field, or ``unknown``.
        status_code: HTTP status, or ``None`` when there was no response.
    """

    error_type: str
    field: str
    status_code: int | None


def _safe(value: object, *, limit: int = _MAX_NAME_LEN) -> str:
    """Return ``value`` when it looks like a name, else ``unknown``."""
    if isinstance(value, str) and len(value) <= limit and _SAFE_NAME.fullmatch(value):
        return value
    return UNKNOWN


def _looks_like_data(segment: str) -> bool:
    """Return True when a path segment is not a plain field name (id, hash, number)."""
    if _SEGMENT.fullmatch(segment) is None:
        return True
    digits = sum(c.isdigit() for c in segment)
    if len(segment) >= 6 and digits * 2 > len(segment):
        return True
    return len(segment) >= 8 and all(c in "0123456789abcdefABCDEF-" for c in segment)


def _field_name(raw: str, *, data_keyed: bool) -> str:
    """Reduce a bracketed name from the reason text to a name that is safe to record.

    Args:
        raw: Name as it appears in the reason text.
        data_keyed: True when data can choose the name (a dict key). Only the parent
            path is kept then, because the last segment may be the data.

    Returns:
        The name, or ``unknown`` when it does not look like a path of plain field names.
    """
    path = raw.split(".")
    if data_keyed and len(path) > 1:
        path = path[:-1]
    if _safe(".".join(path)) == UNKNOWN or any(_looks_like_data(seg) for seg in path):
        return UNKNOWN
    return ".".join(path)


def classify(exc: BaseException) -> WriteFailure:
    """Reduce an exception to its error type and field name.

    The type comes from the response body (``error.type``) when the client gives
    one. The field name exists only inside the reason text, so it is taken from
    it with a fixed set of patterns and must then pass a strict character check.
    The reason text itself is dropped.

    Args:
        exc: Exception raised by the Elasticsearch client.

    Returns:
        The error type, the field name and the status code.
    """
    status = getattr(exc, "status_code", None)
    status_code = status if isinstance(status, int) else None
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, Mapping) else None
    if not isinstance(error, Mapping):
        return WriteFailure(_safe(type(exc).__name__), UNKNOWN, status_code)

    error_type = _safe(error.get("type"))
    if error_type == UNKNOWN:
        error_type = _safe(type(exc).__name__)
    reason = error.get("reason")
    field = UNKNOWN
    if isinstance(reason, str):
        for pattern, data_keyed in _FIELD_PATTERNS:
            match = pattern.search(reason)
            if match:
                field = _field_name(match.group(1), data_keyed=data_keyed)
                break
    return WriteFailure(error_type, field, status_code)


class WriteFailureRegistry:
    """Counts rejected writes per event and rate-limits their log lines.

    Safe to call from any thread. :meth:`record` never raises.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create an empty registry.

        Args:
            clock: Monotonic clock in seconds. Tests inject their own.
        """
        self._clock = clock
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str, str], int] = {}
        self._last_logged: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self._started_at = datetime.now(timezone.utc)

    @property
    def started_at(self) -> datetime:
        """Return the time this registry was created (process start)."""
        return self._started_at

    def record(
        self,
        event_name: str,
        exc: BaseException,
        *,
        trace_id: str | None = None,
    ) -> None:
        """Count one rejected write and log it, at most once per interval per event.

        Args:
            event_name: Name of the log event that was rejected.
            exc: Exception raised by the Elasticsearch client.
            trace_id: Trace of the rejected event, for the log line.
        """
        try:
            self._record(event_name, exc, trace_id)
        except Exception:  # noqa: BLE001 - a failure report must not break delivery
            pass

    def _record(self, event_name: str, exc: BaseException, trace_id: str | None) -> None:
        failure = classify(exc)
        # The event name is set in code, not by data: keep it readable and bounded.
        name = _NOT_PRINTABLE.sub("?", event_name)[:_MAX_NAME_LEN] or UNKNOWN
        now = self._clock()
        with self._lock:
            key = (name, failure.error_type, failure.field)
            if key not in self._counts and len(self._counts) >= MAX_DISTINCT_KEYS:
                # One constant key: a field name can be data, so keeping it here would
                # let the overflow itself grow without bound.
                key = (OVERFLOW_EVENT, OVERFLOW_EVENT, OVERFLOW_EVENT)
            self._counts[key] = self._counts.get(key, 0) + 1
            last = self._last_logged.get(key[0])
            if last is not None and now - last < LOG_INTERVAL_S:
                self._suppressed[key[0]] = self._suppressed.get(key[0], 0) + 1
                return
            self._last_logged[key[0]] = now
            suppressed = self._suppressed.pop(key[0], 0)
        log.error(
            "elasticsearch_write_rejected",
            failed_event=key[0],
            error_type=failure.error_type,
            field=failure.field,
            status_code=failure.status_code,
            suppressed_since_last_line=suppressed,
            trace_id=trace_id,
        )

    def snapshot(self) -> dict[tuple[str, str, str], int]:
        """Return a copy of the counts, keyed by event, error type and field."""
        with self._lock:
            return dict(self._counts)

    def reset(self) -> None:
        """Clear all counts and rate-limit state (tests)."""
        with self._lock:
            self._counts.clear()
            self._last_logged.clear()
            self._suppressed.clear()


registry = WriteFailureRegistry()
"""Process-wide registry. One per process, like the handler it serves."""
