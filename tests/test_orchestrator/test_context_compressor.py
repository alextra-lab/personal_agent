"""Tests for context compressor — summarizes evicted conversation turns."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from personal_agent.orchestrator.context_compressor import (
    _COMPRESSOR_SYSTEM_PROMPT,
    FALLBACK_MARKER,
    _format_messages_for_compression,
    compress_turns,
)


class TestSystemPromptCacheEligibility:
    """The compressor system prompt must be ≥1024 tokens.

    OpenAI prompt caching activates when the prompt prefix is at least
    1024 tokens. The compressor's user message is fully variable (it is
    the evicted-turn payload), so the only stable cacheable region is the
    system message. Keeping it above 1024 tokens unlocks automatic
    caching on every compressor call after the first.

    See FRE-365 diagnostic (2026-05-16): before this lock-in the system
    prompt was ~188 tokens and every gpt-5.4-nano compressor call missed
    cache despite 50%+ of calls being eligible by total prompt size.
    """

    def test_system_prompt_is_cache_eligible_under_tiktoken(self) -> None:
        """Token count under tiktoken must be ≥1024.

        tiktoken is OpenAI's authoritative tokenizer for cache
        eligibility; the project's char-based estimator is only a fast
        approximation.
        """
        tiktoken = pytest.importorskip("tiktoken")
        encoding = tiktoken.encoding_for_model("gpt-4o")
        token_count = len(encoding.encode(_COMPRESSOR_SYSTEM_PROMPT))
        assert token_count >= 1024, (
            f"Compressor system prompt is {token_count} tokens — below the "
            "1024-token OpenAI cache-eligibility floor. Cache hits will fail."
        )

    def test_system_prompt_is_stable_across_invocations(self) -> None:
        """The constant must not be mutated at import or call time.

        Cache hits depend on byte-identical prefixes between requests; any
        mutation (timestamp interpolation, machine-specific path injection,
        randomised example shuffling) would defeat caching.
        """
        from personal_agent.orchestrator import context_compressor

        first = context_compressor._COMPRESSOR_SYSTEM_PROMPT
        # Re-import to simulate a fresh request boundary
        import importlib

        importlib.reload(context_compressor)
        second = context_compressor._COMPRESSOR_SYSTEM_PROMPT
        assert first == second


def _msg(role: str, content: str) -> dict[str, Any]:
    return {"role": role, "content": content}


class TestFormatMessages:
    def test_formats_user_and_assistant(self) -> None:
        messages = [
            _msg("user", "What database should we use?"),
            _msg("assistant", "I recommend PostgreSQL for this use case."),
        ]
        result = _format_messages_for_compression(messages)
        assert "[user]: What database should we use?" in result
        assert "[assistant]: I recommend PostgreSQL" in result

    def test_skips_empty_content(self) -> None:
        messages = [_msg("user", ""), _msg("assistant", "Hello")]
        result = _format_messages_for_compression(messages)
        assert "[user]" not in result
        assert "[assistant]: Hello" in result

    def test_empty_list(self) -> None:
        assert _format_messages_for_compression([]) == ""


class TestCompressTurns:
    @pytest.mark.asyncio
    async def test_returns_summary_on_success(self) -> None:
        mock_response = {
            "role": "assistant",
            "content": "## Conversation Summary\n- **Decisions:** Use PostgreSQL",
            "tool_calls": [],
            "reasoning_trace": None,
            "usage": {},
            "response_id": None,
            "raw": {},
        }
        mock_client = AsyncMock()
        mock_client.respond.return_value = mock_response

        with patch(
            "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
            return_value=mock_client,
        ) as mock_get_client:
            result = await compress_turns(
                [_msg("user", "Use PostgreSQL"), _msg("assistant", "OK")],
                trace_id="test-trace",
            )

        assert "Conversation Summary" in result
        assert "PostgreSQL" in result
        # FRE-869: compressor_role is a resolved model key, not a factory role name —
        # get_llm_client_for_key takes budget_role explicitly (main_inference) rather
        # than relying on get_llm_client's budget_role_for(role_name) lookup, which
        # cannot map a resolved model key back to its budget lane.
        assert mock_get_client.call_args.kwargs["budget_role"] == "main_inference"

    @pytest.mark.asyncio
    async def test_returns_fallback_on_empty_response(self) -> None:
        mock_response = {
            "role": "assistant",
            "content": "",
            "tool_calls": [],
            "reasoning_trace": None,
            "usage": {},
            "response_id": None,
            "raw": {},
        }
        mock_client = AsyncMock()
        mock_client.respond.return_value = mock_response

        with patch(
            "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
            return_value=mock_client,
        ):
            result = await compress_turns(
                [_msg("user", "Hello")],
                trace_id="test-trace",
            )

        assert result == FALLBACK_MARKER

    @pytest.mark.asyncio
    async def test_returns_fallback_on_llm_error(self) -> None:
        from personal_agent.llm_client.types import LLMClientError

        mock_client = AsyncMock()
        mock_client.respond.side_effect = LLMClientError("timeout")

        with patch(
            "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
            return_value=mock_client,
        ):
            result = await compress_turns(
                [_msg("user", "Hello")],
                trace_id="test-trace",
            )

        assert result == FALLBACK_MARKER

    @pytest.mark.asyncio
    async def test_returns_fallback_on_unexpected_error(self) -> None:
        mock_client = AsyncMock()
        mock_client.respond.side_effect = RuntimeError("unexpected")

        with patch(
            "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
            return_value=mock_client,
        ):
            result = await compress_turns(
                [_msg("user", "Hello")],
                trace_id="test-trace",
            )

        assert result == FALLBACK_MARKER

    @pytest.mark.asyncio
    async def test_returns_fallback_for_empty_messages(self) -> None:
        result = await compress_turns([], trace_id="test-trace")
        assert result == FALLBACK_MARKER

    @pytest.mark.asyncio
    async def test_missing_compressor_role_returns_fallback_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Returns FALLBACK_MARKER immediately and warns only once when role is absent."""
        import personal_agent.orchestrator.context_compressor as cc_module

        monkeypatch.setattr(cc_module, "_compressor_role_missing_logged", False)

        with patch(
            "personal_agent.orchestrator.context_compressor.resolve_role_model_key",
            side_effect=cc_module.ModelRoleError("role 'compressor' is not declared"),
        ):
            result1 = await compress_turns([_msg("user", "hello")], trace_id="t-1")
            result2 = await compress_turns([_msg("user", "world")], trace_id="t-2")

        assert result1 == FALLBACK_MARKER
        assert result2 == FALLBACK_MARKER
        assert cc_module._compressor_role_missing_logged is True

    @pytest.mark.asyncio
    async def test_missing_role_event_names_its_fallback_fallback_action(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FRE-1904: ``fallback`` is a boolean in the log index, so the text is ``fallback_action``."""
        import personal_agent.orchestrator.context_compressor as cc_module

        monkeypatch.setattr(cc_module, "_compressor_role_missing_logged", False)
        with (
            patch(
                "personal_agent.orchestrator.context_compressor.resolve_role_model_key",
                side_effect=cc_module.ModelRoleError("role 'compressor' is not declared"),
            ),
            patch("personal_agent.orchestrator.context_compressor.log") as mock_log,
        ):
            await compress_turns([_msg("user", "hello")], trace_id="t-1")

        events = [
            c.kwargs
            for c in mock_log.warning.call_args_list
            if c.args[0] == "context_compressor_role_missing"
        ]
        assert len(events) == 1
        assert events[0]["fallback_action"] == "static_marker"
        assert "fallback" not in events[0]


class TestClassifyCompressionFailure:
    """FRE-941 — stable cause categorisation of compaction fallbacks."""

    def test_model_role_error_is_role_missing(self) -> None:
        from personal_agent.config.model_loader import ModelRoleError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_ROLE_MISSING,
            classify_compression_failure,
        )

        assert classify_compression_failure(ModelRoleError("undeclared")) == CAUSE_ROLE_MISSING

    def test_model_config_missing_role_is_role_missing(self) -> None:
        """The runtime 'resolved key absent from catalog' error (client.py) is graceful."""
        from personal_agent.config.model_loader import ModelConfigError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_ROLE_MISSING,
            classify_compression_failure,
        )

        exc = ModelConfigError("No configuration found for role: compressor")
        assert classify_compression_failure(exc) == CAUSE_ROLE_MISSING

    def test_other_model_config_error_is_not_masked_as_role_missing(self) -> None:
        """A genuine config-load/validation error must NOT be graceful (Codex finding 1)."""
        from personal_agent.config.model_loader import ModelConfigError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_ASSEMBLY_ERROR,
            classify_compression_failure,
        )

        exc = ModelConfigError("model catalog failed to load: invalid YAML")
        assert classify_compression_failure(exc) == CAUSE_ASSEMBLY_ERROR

    def test_budget_denied_is_budget_denied(self) -> None:
        from datetime import datetime, timezone
        from decimal import Decimal

        from personal_agent.cost_gate.types import BudgetDenied
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_BUDGET_DENIED,
            classify_compression_failure,
        )

        exc = BudgetDenied(
            role="main_inference",
            time_window="daily",
            current_spend=Decimal("5.0"),
            cap=Decimal("5.0"),
            window_resets_at=datetime.now(timezone.utc),
        )
        assert classify_compression_failure(exc) == CAUSE_BUDGET_DENIED

    def test_rate_limited_llm_error(self) -> None:
        from personal_agent.llm_client.types import LLMClientError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_RATE_LIMITED,
            classify_compression_failure,
        )

        exc = LLMClientError(
            "LiteLLM call failed: litellm.RateLimitError: OpenAIException - "
            "You exceeded your current quota"
        )
        assert classify_compression_failure(exc) == CAUSE_RATE_LIMITED

    def test_timeout_llm_error(self) -> None:
        from personal_agent.llm_client.types import LLMClientError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_TIMEOUT,
            classify_compression_failure,
        )

        assert classify_compression_failure(LLMClientError("request timed out")) == CAUSE_TIMEOUT

    def test_generic_llm_error(self) -> None:
        from personal_agent.llm_client.types import LLMClientError
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_LLM_ERROR,
            classify_compression_failure,
        )

        assert classify_compression_failure(LLMClientError("connection reset")) == CAUSE_LLM_ERROR

    def test_unexpected_error_is_assembly_error(self) -> None:
        from personal_agent.orchestrator.context_compressor import (
            CAUSE_ASSEMBLY_ERROR,
            classify_compression_failure,
        )

        assert classify_compression_failure(RuntimeError("boom")) == CAUSE_ASSEMBLY_ERROR


class TestCompressTurnsFailureRouting:
    """FRE-941 — role-missing is a graceful skip; real failures carry ``cause``."""

    @pytest.mark.asyncio
    async def test_model_config_error_is_graceful_skip_not_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reproducing test: a runtime compressor-role ModelConfigError must NOT emit
        ``context_compression_failed`` — it is the graceful role-missing skip (the bug).
        """
        import personal_agent.orchestrator.context_compressor as cc_module
        from personal_agent.config.model_loader import ModelConfigError

        monkeypatch.setattr(cc_module, "_compressor_role_missing_logged", False)

        mock_client = AsyncMock()
        mock_client.respond.side_effect = ModelConfigError(
            "No configuration found for role: compressor"
        )

        with (
            patch(
                "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
                return_value=mock_client,
            ),
            patch.object(cc_module, "log") as mock_log,
        ):
            result = await compress_turns([_msg("user", "hello")], trace_id="t-1")

        assert result == FALLBACK_MARKER
        events = [call.args[0] for call in mock_log.warning.call_args_list]
        assert "context_compression_failed" not in events
        assert "context_compressor_role_missing" in events

    @pytest.mark.asyncio
    async def test_llm_error_emits_failed_with_cause(self) -> None:
        """A genuine LLM failure keeps ``context_compression_failed`` and carries ``cause``."""
        import personal_agent.orchestrator.context_compressor as cc_module
        from personal_agent.llm_client.types import LLMClientError

        mock_client = AsyncMock()
        mock_client.respond.side_effect = LLMClientError("connection reset")

        with (
            patch(
                "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
                return_value=mock_client,
            ),
            patch.object(cc_module, "log") as mock_log,
        ):
            result = await compress_turns([_msg("user", "hello")], trace_id="t-1")

        assert result == FALLBACK_MARKER
        failed = [
            c for c in mock_log.warning.call_args_list if c.args[0] == "context_compression_failed"
        ]
        assert len(failed) == 1
        assert failed[0].kwargs["cause"] == cc_module.CAUSE_LLM_ERROR
