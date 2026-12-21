"""FRE-1921: the landing trim and the context reserve use one measured baseline.

Trace dd68bc0c: a worker absorbed 418,107 characters of web-search text in five rounds. The
reserve fired on a server-measured estimate over the window (134,739 tokens against 131,072).
The landing trim then judged the same prompt by a character estimate, found that it fit, and
stubbed nothing. The server refused the 137,239-token landing call.

AC-1: the trim measures with the reserve's baseline and stubs until that estimate fits.
AC-2: the reserve looks one round ahead, so it fires before the prompt is over the window.
(AC-3, no retry of a context-window error, lives in
``tests/personal_agent/llm_client/test_local_via_litellm.py``.)
"""

from __future__ import annotations

from collections.abc import MutableMapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog.testing

from personal_agent.config import settings
from personal_agent.orchestrator.context_window import estimate_messages_tokens
from personal_agent.orchestrator.sub_agent import (
    _estimate_added_tokens,
    _trim_for_landing,
    run_sub_agent,
)
from personal_agent.orchestrator.sub_agent_types import SubAgentResult, SubAgentSpec

CONTEXT_LENGTH = 131_072
# The server-reported size of the prompt before the failing landing call (trace dd68bc0c).
INCIDENT_BASELINE = 134_739
# Words, not one repeated character: a repeated character tokenizes far below real text.
_WORDS = "alpha beta gamma delta epsilon zeta eta theta "


def _text(chars: int) -> str:
    return (_WORDS * (chars // len(_WORDS) + 1))[:chars]


def _tool(call_id: str, name: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "name": name, "tool_call_id": call_id, "content": content}


def _assistant(*call_ids: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": c, "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
            for c in call_ids
        ],
    }


# ── AC-1: the trim ─────────────────────────────────────────────────────────


class TestTrimUsesTheMeasuredBaseline:
    @staticmethod
    def _incident_messages() -> list[dict[str, Any]]:
        """Five rounds of two searches. Each result is 8,000 characters."""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": "worker system prompt"},
            {"role": "user", "content": "research the topic"},
        ]
        for r in range(5):
            ids = (f"r{r}a", f"r{r}b")
            messages.append(_assistant(*ids))
            messages.extend(_tool(i, "web_search", _text(8_000)) for i in ids)
        messages.append({"role": "user", "content": "Your context window is nearly full."})
        return messages

    def test_the_character_estimate_alone_says_it_fits(self) -> None:
        """The fixture is the incident's shape: the character estimate sees a prompt that fits."""
        assert estimate_messages_tokens(self._incident_messages()) + 4_096 < CONTEXT_LENGTH

    def test_it_stubs_when_the_measured_baseline_is_over_the_window(self) -> None:
        """AC-1. Fails if the trim returns zero stubs."""
        messages = self._incident_messages()
        # The last round's call measured INCIDENT_BASELINE; only the landing instruction came after.
        measured_count = len(messages) - 1

        trimmed, dropped_results, dropped_chars = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=INCIDENT_BASELINE,
            measured_message_count=measured_count,
        )

        assert dropped_results > 0
        assert dropped_chars == dropped_results * 8_000
        # The estimate of what was stubbed is what the trim subtracted from the measurement.
        saved = estimate_messages_tokens(messages) - estimate_messages_tokens(trimmed)
        added = estimate_messages_tokens(messages[measured_count:])
        assert INCIDENT_BASELINE + added - saved + 4_096 <= CONTEXT_LENGTH

    def test_it_stops_at_the_first_stub_that_makes_the_measured_estimate_fit(self) -> None:
        """No over-trim: older results are stubbed one at a time, oldest first."""
        messages = self._incident_messages()
        stub = {**messages[3], "content": "[stubbed: web_search result, 8,000 chars, dropped]"}
        per_stub = estimate_messages_tokens([messages[3]]) - estimate_messages_tokens([stub])
        # The baseline is over the window by one stub and a half. The newest messages add a few.
        baseline = CONTEXT_LENGTH - 4_096 + per_stub + per_stub // 2

        trimmed, dropped_results, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=baseline,
            measured_message_count=len(messages) - 1,
        )

        assert dropped_results == 2
        assert str(trimmed[3]["content"]).startswith("[stubbed: ")
        assert str(trimmed[4]["content"]).startswith("[stubbed: ")
        assert not str(trimmed[6]["content"]).startswith("[stubbed: ")

    def test_messages_added_since_the_measurement_count_on_top_of_it(self) -> None:
        """A baseline that fits alone does not fit once the new messages are added."""
        messages = self._incident_messages()
        baseline = CONTEXT_LENGTH - 4_096 - 10  # fits with 10 tokens to spare
        _, with_nothing_new, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=baseline,
            measured_message_count=len(messages),
        )
        _, with_the_last_round_new, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=baseline,
            measured_message_count=len(messages) - 3,
        )
        assert with_nothing_new == 0
        assert with_the_last_round_new > 0

    def test_the_tools_array_counts_when_there_is_no_measurement(self) -> None:
        """Without a baseline, the estimate adds the tokens of the tools array the call keeps."""
        messages = self._incident_messages()
        fits_without_tools = _estimate_added_tokens(messages) + 4_096
        window = fits_without_tools + 100

        _, no_tools, _ = _trim_for_landing(messages, 4_096, window)
        _, with_tools, _ = _trim_for_landing(messages, 4_096, window, tools_tokens=5_000)

        assert no_tools == 0
        assert with_tools > 0

    def test_a_result_that_tiktoken_undercounts_is_floored_at_one_token_per_three_chars(
        self,
    ) -> None:
        """Web-search text tokenizes at about 3 characters per token; tiktoken reads about 4.

        The last round's two results (12,000 characters each) came after the measurement. The
        trim counts them at the floor, so it stubs more than the tiktoken figure would call for,
        and the server-scale size then fits the window.
        """
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": "worker system prompt"},
            {"role": "user", "content": "research the topic"},
        ]
        for r in range(3):
            ids = (f"r{r}a", f"r{r}b")
            messages.append(_assistant(*ids))
            messages.extend(_tool(i, "web_search", _text(8_000)) for i in ids)
        measured_count = len(messages)
        messages.append(_assistant("last-a", "last-b"))
        messages.extend(_tool(i, "web_search", _text(12_000)) for i in ("last-a", "last-b"))
        messages.append({"role": "user", "content": "Your context window is nearly full."})
        delta = messages[measured_count:]

        tiktoken_delta = estimate_messages_tokens(delta)
        floored_delta = _estimate_added_tokens(delta)
        gap = floored_delta - tiktoken_delta
        stub = {**messages[2], "content": "[stubbed: web_search result, 8,000 chars, dropped]"}
        one_stub = estimate_messages_tokens([messages[3]]) - estimate_messages_tokens([stub])
        # The fixture is meaningful only if the floor alone is worth more than one stub.
        assert tiktoken_delta < sum(len(str(m["content"])) // 3 for m in delta[1:3])
        assert gap > one_stub
        # By the tiktoken figure the baseline is over the window by a little less than one stub.
        baseline = CONTEXT_LENGTH - 4_096 - tiktoken_delta + one_stub // 2

        trimmed, dropped_results, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=baseline,
            measured_message_count=measured_count,
        )

        assert dropped_results >= 2
        credited = estimate_messages_tokens(messages[:measured_count]) - estimate_messages_tokens(
            trimmed[:measured_count]
        )
        size = baseline + _estimate_added_tokens(trimmed[measured_count:]) - credited
        assert size + 4_096 <= CONTEXT_LENGTH

    def test_a_stub_is_credited_with_the_tiktoken_figure_not_the_floor(self) -> None:
        """A stub never takes off more than the tiktoken estimate of the result it removes."""
        messages = self._incident_messages()
        stub = {**messages[3], "content": "[stubbed: web_search result, 8,000 chars, dropped]"}
        credit = estimate_messages_tokens([messages[3]]) - estimate_messages_tokens([stub])
        floor = -(-8_000 // 3)
        assert credit < floor  # the fixture's tiktoken figure is the lower one
        baseline = CONTEXT_LENGTH - 4_096 + credit + 1  # one token more than one stub removes

        _, dropped_results, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=baseline - estimate_messages_tokens(messages[-1:]),
            measured_message_count=len(messages) - 1,
        )

        assert dropped_results == 2

    def test_the_protected_messages_survive_a_baseline_far_over_the_window(self) -> None:
        """FRE-1522 and FRE-1639 intent: system, task, newest result and read_skill stay."""
        messages = self._incident_messages()
        messages[3] = _tool("r0b", "read_skill", "SKILL BODY")
        newest = messages[-2]["content"]

        trimmed, dropped_results, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=10 * CONTEXT_LENGTH,
            measured_message_count=len(messages) - 1,
        )

        assert dropped_results == 8  # nine tool results before the newest, minus the skill body
        assert trimmed[0] == messages[0]
        assert trimmed[1] == messages[1]
        assert trimmed[3]["content"] == "SKILL BODY"
        assert trimmed[-2]["content"] == newest
        assert trimmed[-1] == messages[-1]

    def test_a_measured_count_past_the_list_is_ignored(self) -> None:
        """A stale count never indexes past the list: the trim falls back to the estimate."""
        messages = self._incident_messages()
        _, dropped_results, _ = _trim_for_landing(
            messages,
            4_096,
            CONTEXT_LENGTH,
            measured_prompt_tokens=INCIDENT_BASELINE,
            measured_message_count=len(messages) + 5,
        )
        assert dropped_results == 0


# ── AC-1 end to end, and AC-2 ──────────────────────────────────────────────


def _spec(tools: list[str]) -> SubAgentSpec:
    return SubAgentSpec(
        task="test task",
        context=[{"role": "user", "content": "do the thing"}],
        max_tokens=1024,
        timeout_seconds=30.0,
        tools=tools,
    )


def _stub_tool_layer(*tool_names: str) -> MagicMock:
    layer = MagicMock()
    layer.registry.get_tool_definitions_for_llm.return_value = [
        {"type": "function", "function": {"name": n, "description": "d", "parameters": {}}}
        for n in tool_names
    ]
    return layer


def _result(call_id: str, name: str, content: str) -> dict[str, Any]:
    return {
        "tool_call_id": call_id,
        "tool_name": name,
        "content": content,
        "success": True,
        "latency_ms": 1.0,
        "output_hash": "h",
        "gate_result": None,
        "args_hash": "",
        "loop_policy": None,
        "tool_layer_output": None,
        "tool_layer_error": None,
    }


def _round(prompt_tokens: int, calls: int = 1) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "searching",
        "tool_calls": [
            {"id": f"c{i}", "name": "run_python", "arguments": "{}"} for i in range(calls)
        ],
        "usage": {"prompt_tokens": prompt_tokens},
        "response_id": None,
        "raw": {},
    }


def _landing(text: str = "Report.") -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": text,
        "tool_calls": [],
        "usage": {},
        "response_id": None,
        "raw": {},
    }


def _client(rounds: list[Any]) -> tuple[AsyncMock, list[dict[str, Any]]]:
    """A client with a catalog window. It records each call's messages as sent.

    A call with tools off (``tool_choice == "none"``) is the landing call and gets the report.
    Any other call gets the next of ``rounds``, so a test lists only the rounds it expects.
    """
    sent: list[dict[str, Any]] = []
    queued = iter(rounds)

    async def _respond(**kwargs: Any) -> Any:
        sent.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        if kwargs.get("tool_choice") == "none":
            return _landing()
        return next(queued)

    client = AsyncMock()
    client.respond = AsyncMock(side_effect=_respond)
    client.dialect_for_role = MagicMock(return_value=None)
    client.model_def = SimpleNamespace(context_length=CONTEXT_LENGTH, max_tokens=8192)
    return client, sent


async def _run(
    client: AsyncMock, content_chars: int
) -> tuple[SubAgentResult, list[MutableMapping[str, Any]]]:
    with (
        structlog.testing.capture_logs() as logs,
        patch(
            "personal_agent.orchestrator.sub_agent.get_shared_tool_execution_layer",
            return_value=_stub_tool_layer("run_python"),
        ),
        patch(
            "personal_agent.orchestrator.sub_agent.dispatch_tool_call",
            AsyncMock(return_value=_result("c", "run_python", _text(content_chars))),
        ),
    ):
        result = await run_sub_agent(spec=_spec(["run_python"]), llm_client=client, trace_id="t")
    return result, logs


class TestTheLandingCallFitsTheWindow:
    @pytest.mark.asyncio
    async def test_a_replay_of_the_incident_stubs_older_results_before_the_landing_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-1 end to end: the reserve fires on a measured size, and the trim stubs on it too.

        Fails on the old code: the character estimate of this history is far under the window.
        """
        monkeypatch.setattr(settings, "sub_agent_max_tool_iterations", 6)
        monkeypatch.setattr(settings, "sub_agent_context_reserve_tokens", 16_000)
        client, sent = _client([_round(60_000, calls=2), _round(INCIDENT_BASELINE, calls=2)])

        result, logs = await _run(client, content_chars=12_000)

        assert result.stop_reason == "context_reserve"
        assert client.respond.call_count == 3
        trimmed = [e for e in logs if e.get("event") == "sub_agent_landing_trimmed"]
        assert len(trimmed) == 1, "the landing call went out untrimmed"
        landing_messages = sent[-1]["messages"]
        stubs = [m for m in landing_messages if str(m.get("content", "")).startswith("[stubbed: ")]
        assert len(stubs) == trimmed[0]["dropped_results"] > 0

    @pytest.mark.asyncio
    async def test_the_reserve_fires_one_round_early_when_a_round_is_bigger_than_the_reserve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-2. Each round adds 30,000 tokens, and the reserve is 16,000.

        Before the third round the prompt is 90,000 tokens. That is under 131,072 - 16,000, but
        one more round of 30,000 crosses it. Fails if the reserve first fires with the estimate
        already above the window (the old code fires before round four, at 135,000).
        """
        monkeypatch.setattr(settings, "sub_agent_max_tool_iterations", 6)
        monkeypatch.setattr(settings, "sub_agent_context_reserve_tokens", 16_000)
        client, _ = _client([_round(60_000), _round(90_000), _round(135_000)])

        result, logs = await _run(client, content_chars=40)

        reserved = [e for e in logs if e.get("event") == "sub_agent_landing_reserved"]
        assert len(reserved) == 1
        assert reserved[0]["reason"] == "context"
        assert reserved[0]["estimated_prompt_tokens"] < CONTEXT_LENGTH
        assert reserved[0]["largest_round_tokens"] == 30_000
        assert result.stop_reason == "context_reserve"
        assert result.tool_iterations == 2

    @pytest.mark.asyncio
    async def test_a_small_round_does_not_move_the_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seeded negative: rounds of 1,000 tokens leave the reserve where it was."""
        monkeypatch.setattr(settings, "sub_agent_max_tool_iterations", 3)
        monkeypatch.setattr(settings, "sub_agent_context_reserve_tokens", 16_000)
        client, _ = _client([_round(98_000), _round(99_000), _round(100_000)])

        result, logs = await _run(client, content_chars=40)

        assert not [e for e in logs if e.get("event") == "sub_agent_landing_reserved"]
        assert result.stop_reason != "context_reserve"
