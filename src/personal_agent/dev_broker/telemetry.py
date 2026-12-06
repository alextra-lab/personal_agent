"""What the broker ships to Elasticsearch (ADR-0159; FRE-1831).

The broker runs in its own container and, until FRE-1831, shipped nothing to ``agent-logs-*``. It
now attaches the process's Elasticsearch handler, behind a filter that lets through only the
events that hold numbers and ids, by their exact names (:data:`SHIPPED_EVENTS`):

- the broker's own events and the job events (``dev_job_model_call`` among them);
- the model client's two call events (``model_call_started``, ``model_call_completed``), which
  carry the job and the call from the route's context.

A name is not matched by its prefix: an event that a later change adds is console-only until
someone adds its name here and checks its fields. No shipped event holds the text of an exception
(``error=str(exc)``), only its class name (``error_type``).

Every other record stays on the console only. The client's failure lines (``litellm_request_failed``
and the like) can hold the text of a provider's error, and a provider's error can echo the request,
which holds file contents. A filter that names what passes is safer than one that names what stops.
"""

from __future__ import annotations

import logging

#: The exact event names that pass. Each holds ids, numbers, enum words and exception class names.
SHIPPED_EVENTS: frozenset[str] = frozenset(
    {
        "model_call_started",
        "model_call_completed",
        "dev_job_model_call",
        "dev_job_token_issued",
        "dev_job_token_revoked",
        "dev_broker_started",
        "dev_broker_stopped",
        "dev_broker_es_attached",
        "dev_broker_reserved",
        "dev_broker_budget_step",
        "dev_broker_cap_busy",
        "dev_broker_boundary_hold",
        "dev_broker_model_unpriced",
        "dev_broker_dispatch_failed",
        "dev_broker_settle_failed",
        "dev_broker_settle_skipped",
        "dev_broker_cached_tokens_not_stored",
        "dev_broker_stale_reservation",
        "dev_broker_stale_reservations_settled",
        "dev_broker_stale_sweep_failed",
        "dev_broker_relayed",
        "dev_broker_relay_closed_on_revocation",
        "dev_broker_relay_job_not_current",
        "dev_broker_relay_target_refused",
        "dev_broker_relay_unauthenticated",
        "dev_broker_relay_upstream_failed",
    }
)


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
        return event in SHIPPED_EVENTS
