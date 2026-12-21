"""FRE-1774 step 2: the claim-evidence rule is in both prompts, static, and stated once.

A prompt test shows that the rule reaches the model. It cannot show that the model
follows it: the owner checks that after the deploy.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from personal_agent.governance.models import Mode
from personal_agent.orchestrator import Channel, Orchestrator
from personal_agent.orchestrator.prompts import GROUNDING_CONTRACT_PROMPT
from personal_agent.orchestrator.sub_agent import _CLAIM_EVIDENCE_RULE as _HELPER_RULE
from personal_agent.orchestrator.sub_agent import (
    _SUB_AGENT_SYSTEM_PROMPT,
    _build_sub_agent_system_prompt,
)
from personal_agent.orchestrator.worker_types import WorkerType
from tests.personal_agent.orchestrator.test_sub_agent import _typed_spec
from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

# The five points of the helper's rule, as stable fragments (the wording may be refined).
_SHARED_FRAGMENTS = (
    "verified, confirmed or healthy",  # (1)
    "for that exact thing",
    "An earlier answer, also your own, is a claim to check, not evidence",  # (2)
    "does not exist, stopped or did not happen",  # (3)
    "An empty result is not proof",  # (4)
    '"not checked" or "my queries did not find it"',  # (5)
)

# The same points in the grounding section of the primary prompt (FRE-1929, final text).
_PRIMARY_FRAGMENTS = (
    '"Verified", "confirmed" or "healthy" need a tool result of this turn about that exact thing',
    "An earlier answer, your own too, is a claim to check",
    '"Does not exist" or "did not happen" needs a query that could have found it',
    "an empty result proves nothing until the same query finds a known case",
    '"not checked" are correct answers',
    "A helper's report is a source, and your claim is no stronger than the report",
)

# The helper base prompt lines that ADR-0150 D5 and FRE-1493 fix, verbatim.
_ADR_0150_LINES = (
    "You are a focused sub-agent executing a specific sub-task. Do not ask follow-up "
    "questions.\n"
    "Do not invent missing facts, inputs, tool results, or assumptions. When the "
    "evidence is not there, say what you could not determine.\n"
    "Complete only the assigned task. Do not broaden its scope or solve the parent task.\n"
    "Only what you write in your report reaches the parent. Nothing else you read or "
    "did survives.\n"
    "When you tried and could not determine something, saying so and naming what you "
    "tried and where is a complete answer for that part. It needs no apology and no "
    "guess in its place.\n"
)


def _llm_response(content: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 50, "prompt_tokens": 30, "completion_tokens": 20},
        "raw": {},
    }


class TestMainModelRule:
    """The rule sits in the grounding section of the primary prompt, once (FRE-1929)."""

    def test_rule_has_the_points_and_the_helper_clause(self) -> None:
        """The main model's grounding section holds the points and the helper-report clause."""
        for fragment in _PRIMARY_FRAGMENTS:
            assert fragment in GROUNDING_CONTRACT_PROMPT, fragment

    @pytest.mark.parametrize("rule", [GROUNDING_CONTRACT_PROMPT, _HELPER_RULE])
    def test_rule_is_general_and_static(self, rule: str) -> None:
        """The rule names no component, so it never varies. The helper's rule holds no digit.

        The grounding section holds one, in its example of a marker (FRE-1929).
        """
        for name in ("neo4j", "sysgraph", "429", "redis", "elasticsearch", "postgres"):
            assert name not in rule.lower()
        if rule is _HELPER_RULE:
            assert not any(ch.isdigit() for ch in rule)

    @pytest.mark.asyncio
    @patch("personal_agent.llm_client.factory.get_llm_client")
    async def test_real_turn_system_prompt_carries_the_rule_and_is_static(
        self, mock_client_class: Any
    ) -> None:
        """Two turns with different messages send the same system prompt, rule included."""
        mock_client = AsyncMock()
        configure_mock_llm_client_model_configs(mock_client)
        mock_client_class.return_value = mock_client
        mock_client.respond.return_value = _llm_response("Answer.")

        prompts: list[str] = []
        for session_id, message in (
            ("claim-rule-a", "Rerun the deep healthcheck. Verify the previous analysis."),
            ("claim-rule-b", "What is Python?"),
        ):
            mock_client.respond.reset_mock()
            await Orchestrator().handle_user_request(
                session_id=session_id,
                user_message=message,
                mode=Mode.NORMAL,
                channel=Channel.CHAT,
                probe_turn=False,
            )
            call = mock_client.respond.call_args_list[0]
            prompts.append(call.kwargs.get("system_prompt") or "")

        assert prompts[0].count(GROUNDING_CONTRACT_PROMPT) == 1
        assert prompts[0] == prompts[1]


class TestHelperRule:
    """The rule sits in the base helper prompt, shared by every worker type."""

    def test_adr_0150_lines_are_unchanged_and_come_first(self) -> None:
        """The ADR-0150 lines stay verbatim at the head of the base prompt."""
        assert _SUB_AGENT_SYSTEM_PROMPT.startswith(_ADR_0150_LINES)

    def test_tool_gap_sentence_still_ends_the_prompt(self) -> None:
        """The TOOL_GAP sentence still ends the base prompt."""
        assert _SUB_AGENT_SYSTEM_PROMPT.endswith("(one tool name, no other text on that line).")

    @pytest.mark.parametrize("worker_type", list(WorkerType))
    def test_built_system_message_carries_the_rule_once_for_every_type(
        self, worker_type: WorkerType
    ) -> None:
        """The built system message of every worker type carries the rule once."""
        system = _build_sub_agent_system_prompt(_typed_spec(worker_type, "standard"))

        assert system.count(_HELPER_RULE) == 1
        assert system.startswith(_ADR_0150_LINES)

    def test_base_prompt_is_byte_identical_across_types_levels_and_tasks(self) -> None:
        """The base prompt is the same bytes at the head of every built message."""
        a = _build_sub_agent_system_prompt(_typed_spec(WorkerType.RESEARCHER, "quick", "task a"))
        b = _build_sub_agent_system_prompt(_typed_spec(WorkerType.GENERAL, "thorough", "task b"))
        c = _build_sub_agent_system_prompt(_typed_spec(WorkerType.RESEARCHER, "quick", "task c"))
        assert a.startswith(_SUB_AGENT_SYSTEM_PROMPT)
        assert b.startswith(_SUB_AGENT_SYSTEM_PROMPT)
        assert a == c

    def test_helper_rule_has_the_five_points_and_no_main_only_clause(self) -> None:
        """The helper's rule holds the five points and not the helper-report clause."""
        for fragment in _SHARED_FRAGMENTS:
            assert fragment in _HELPER_RULE, fragment
        assert "report" not in _HELPER_RULE
        assert "in this task" in _HELPER_RULE
        assert "this turn" not in _HELPER_RULE
