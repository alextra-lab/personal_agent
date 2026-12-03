"""Tests for error classification (FRE-398).

Each test maps an exception class to its expected ClassifiedError
category, non-empty reason, and next_step guidance.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from personal_agent.cost_gate.types import BudgetDenied
from personal_agent.error_classification import ClassifiedError, classify_error
from personal_agent.llm_client.types import (
    LLMBrokenToolCall,
    LLMConnectionError,
    LLMInvalidResponse,
    LLMOutputCapReached,
    LLMRateLimit,
    LLMServerError,
    LLMTimeout,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _budget_denied() -> BudgetDenied:
    return BudgetDenied(
        role="main_inference",
        time_window="daily",
        current_spend=Decimal("5.00"),
        cap=Decimal("3.00"),
        window_resets_at=datetime(2026, 5, 29, 0, 0, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# ClassifiedError dataclass
# ---------------------------------------------------------------------------


class TestClassifiedError:
    def test_frozen(self) -> None:
        err = ClassifiedError(
            category="generic",
            reason="something broke",
            next_step="retry",
            actions=("retry",),
        )
        with pytest.raises(Exception):
            err.category = "timeout"  # type: ignore[misc]

    def test_partial_defaults_false(self) -> None:
        err = ClassifiedError(
            category="timeout",
            reason="r",
            next_step="n",
            actions=(),
        )
        assert err.partial is False

    def test_partial_can_be_set(self) -> None:
        err = ClassifiedError(
            category="timeout",
            reason="r",
            next_step="n",
            actions=("retry",),
            partial=True,
        )
        assert err.partial is True


# ---------------------------------------------------------------------------
# classify_error — one test per mapping table row
# ---------------------------------------------------------------------------


class TestClassifyLLMServerError:
    def test_category(self) -> None:
        assert classify_error(LLMServerError("524 origin timeout")).category == "model_server"

    def test_reason_non_empty(self) -> None:
        assert classify_error(LLMServerError("msg")).reason

    def test_next_step_mentions_retry(self) -> None:
        result = classify_error(LLMServerError("msg"))
        combined = (result.reason + " " + result.next_step).lower()
        assert "retry" in combined

    def test_actions_include_retry(self) -> None:
        actions = classify_error(LLMServerError("msg")).actions
        assert "retry" in actions

    def test_returns_classified_error(self) -> None:
        assert isinstance(classify_error(LLMServerError("e")), ClassifiedError)


class TestClassifyLLMTimeout:
    def test_category(self) -> None:
        assert classify_error(LLMTimeout("timed out after 251s")).category == "timeout"

    def test_reason_mentions_timeout(self) -> None:
        result = classify_error(LLMTimeout("msg"))
        assert "timeout" in result.reason.lower() or "timed out" in result.reason.lower()

    def test_actions_include_retry(self) -> None:
        actions = classify_error(LLMTimeout("msg")).actions
        assert "retry" in actions


class TestClassifyLLMConnectionError:
    def test_category(self) -> None:
        assert classify_error(LLMConnectionError("ECONNREFUSED")).category == "connection"

    def test_actions_include_retry(self) -> None:
        assert "retry" in classify_error(LLMConnectionError("msg")).actions

    def test_reason_mentions_server(self) -> None:
        reason = classify_error(LLMConnectionError("msg")).reason.lower()
        assert "model" in reason or "server" in reason or "connect" in reason


class TestClassifyLLMRateLimit:
    def test_category(self) -> None:
        assert classify_error(LLMRateLimit("429")).category == "rate_limit"

    def test_next_step_mentions_wait(self) -> None:
        next_step = classify_error(LLMRateLimit("429")).next_step.lower()
        assert "wait" in next_step or "retry" in next_step


class TestClassifyBudgetDenied:
    def test_category(self) -> None:
        assert classify_error(_budget_denied()).category == "budget_denied"

    def test_reason_includes_role_and_window(self) -> None:
        result = classify_error(_budget_denied())
        assert "main_inference" in result.reason or "daily" in result.reason

    def test_next_step_mentions_budget(self) -> None:
        next_step = classify_error(_budget_denied()).next_step.lower()
        assert "budget" in next_step or "reset" in next_step or "cap" in next_step

    def test_actions_include_stop(self) -> None:
        assert "stop" in classify_error(_budget_denied()).actions


class TestClassifyAttachmentUnsupported:
    """ADR-0101 §5/§8a: AttachmentUnsupportedError surfaces as a distinct,
    user-visible failure category — never a generic fallback.
    """

    def test_category(self) -> None:
        from personal_agent.exceptions import AttachmentUnsupportedError

        assert (
            classify_error(AttachmentUnsupportedError("no vision-capable model")).category
            == "attachment_unsupported"
        )

    def test_reason_echoes_the_raised_message(self) -> None:
        from personal_agent.exceptions import AttachmentUnsupportedError

        result = classify_error(AttachmentUnsupportedError("this image cannot be processed"))
        assert result.reason == "this image cannot be processed"

    def test_actions_are_stop_only(self) -> None:
        from personal_agent.exceptions import AttachmentUnsupportedError

        assert classify_error(AttachmentUnsupportedError("x")).actions == ("stop",)


class TestClassifyInferenceSlotTimeout:
    """InferenceSlotTimeout (concurrency.py) should map to timeout category."""

    def test_category(self) -> None:
        from personal_agent.llm_client.concurrency import InferenceSlotTimeout

        assert classify_error(InferenceSlotTimeout("no slot")).category == "timeout"


class TestClassifyContextWindowError:
    """FRE-1527: a context-window rejection gets its own category, not a generic one."""

    @staticmethod
    def _context_window_error() -> Exception:
        from litellm.exceptions import ContextWindowExceededError

        return ContextWindowExceededError(
            "This model's maximum context length is exceeded.",
            model="gpt-x",
            llm_provider="openai",
        )

    def test_category(self) -> None:
        assert classify_error(self._context_window_error()).category == "context_window"

    def test_reason_mentions_context(self) -> None:
        reason = classify_error(self._context_window_error()).reason.lower()
        assert "context" in reason

    def test_actions_include_retry(self) -> None:
        assert "retry" in classify_error(self._context_window_error()).actions

    def test_wrapped_context_window_error_is_still_recognized(self) -> None:
        """This codebase's own taxonomy wraps the origin with ``raise ... from exc``

        (litellm_client.py's cloud and local dispatch branches both do this) — the
        classifier must see through one level of that wrap, same as
        ``is_context_window_error`` itself (FRE-1522).
        """
        try:
            try:
                raise self._context_window_error()
            except Exception as origin:
                raise LLMServerError("wrapped") from origin
        except LLMServerError as wrapped:
            assert classify_error(wrapped).category == "context_window"

    def test_takes_priority_over_llm_server_error(self) -> None:
        """A context-window rejection is more specific than the generic server-error text."""
        result = classify_error(self._context_window_error())
        assert "returned an error" not in result.reason


class TestClassifyGenericFallback:
    def test_category_for_unknown_exception(self) -> None:
        assert classify_error(ValueError("something weird")).category == "generic"

    def test_reason_non_empty(self) -> None:
        assert classify_error(RuntimeError("boom")).reason

    def test_next_step_non_empty(self) -> None:
        assert classify_error(RuntimeError("boom")).next_step

    def test_actions_include_retry(self) -> None:
        assert "retry" in classify_error(RuntimeError("boom")).actions

    def test_llm_invalid_response_gets_generic_or_model_server(self) -> None:
        """LLMInvalidResponse is not a specific category — generic or model_server is acceptable."""
        result = classify_error(LLMInvalidResponse("unexpected format"))
        assert result.category in ("generic", "model_server", "connection")


# ---------------------------------------------------------------------------
# Placement-neutral copy + actions (ADR-0121 T5, FRE-920)
# ---------------------------------------------------------------------------


class TestClassifyPlacementNeutral:
    """Path is removed — no "switch_to_cloud" action, no "local"/"cloud" wording."""

    @pytest.mark.parametrize(
        "error",
        [
            LLMServerError("530"),
            LLMTimeout("timed out"),
            LLMConnectionError("ECONNREFUSED"),
        ],
    )
    def test_no_switch_to_cloud_action(self, error: Exception) -> None:
        result = classify_error(error)
        assert "switch_to_cloud" not in result.actions
        assert "retry" in result.actions
        assert "local" not in (result.reason + " " + result.next_step).lower()
        assert "cloud" not in (result.reason + " " + result.next_step).lower()


class TestOutputCapReached:
    """FRE-1697: a call that spent its whole output cap gets its own category and names the limit."""

    def test_category_and_actions(self) -> None:
        result = classify_error(LLMOutputCapReached("cut", cap=16384, tokens=16384))

        assert result.category == "output_cap"
        assert "retry" in result.actions

    def test_reason_names_the_limit(self) -> None:
        result = classify_error(LLMOutputCapReached("cut", cap=16384, tokens=16384))

        assert "output limit of 16,384 tokens" in result.reason

    def test_reason_without_a_known_cap_still_says_output_limit(self) -> None:
        result = classify_error(LLMOutputCapReached("cut", cap=None, tokens=900))

        assert "output limit" in result.reason
        assert "None" not in result.reason

    def test_takes_priority_over_the_generic_server_error_text(self) -> None:
        result = classify_error(LLMOutputCapReached("cut", cap=16384, tokens=16384))

        assert "returned an error" not in result.reason


class TestBrokenToolCall:
    """FRE-1801: a model that twice wrote only a broken tool call gets its own category."""

    def test_category_reason_and_actions(self) -> None:
        result = classify_error(LLMBrokenToolCall("broken"))

        assert result.category == "broken_tool_call"
        assert "broken tool call" in result.reason
        assert "two times" not in result.reason
        assert "retry" in result.actions
