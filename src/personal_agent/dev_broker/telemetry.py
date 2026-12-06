"""What the broker ships to Elasticsearch (ADR-0159; FRE-1831).

The broker runs in its own container and, until FRE-1831, shipped nothing to ``agent-logs-*``. It
now attaches the process's Elasticsearch handler, behind a filter that lets through only the
events that hold numbers and ids:

- the broker's own events (``dev_broker_*``) and the job events (``dev_job_*``, among them
  ``dev_job_model_call``);
- the model client's two call events (``model_call_started``, ``model_call_completed``), which
  carry the job and the call from the route's context.

Every other record stays on the console only. The client's failure lines (``litellm_request_failed``
and the like) can hold the text of a provider's error, and a provider's error can echo the request,
which holds file contents. A filter that names what passes is safer than one that names what stops.
"""

from __future__ import annotations

import logging

#: The exact event names that pass.
SHIPPED_EVENTS: frozenset[str] = frozenset({"model_call_started", "model_call_completed"})
#: The event-name prefixes that pass.
SHIPPED_PREFIXES: tuple[str, ...] = ("dev_broker_", "dev_job_")


class BrokerEventFilter(logging.Filter):
    """Pass a record only if it is one of the broker's shipped events."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Decide whether the Elasticsearch handler may take ``record``.

        Args:
            record: The log record. A structlog record carries its event dict in ``msg``.

        Returns:
            True for a shipped event, False for anything else.
        """
        event = record.msg.get("event") if isinstance(record.msg, dict) else None
        if not isinstance(event, str):
            return False
        return event in SHIPPED_EVENTS or event.startswith(SHIPPED_PREFIXES)
