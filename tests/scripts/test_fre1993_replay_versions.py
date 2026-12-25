"""FRE-1993: the arm ``kept_60k_versions`` of the replay.

The arm runs the real writer loop, work list, rule of acceptance, guard and marks after each turn.
Only the model call is a script here. The conversation is synthetic. No model runs.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from scripts.eval.fre1990 import replay
from scripts.eval.fre1990.fake_model import fake_version_writer

from personal_agent.orchestrator.result_versions import VersionReply
from personal_agent.orchestrator.session_history import EVICTED_PREFIX, VERSION_NOTICE
from tests.scripts.test_fre1990_replay import _conversation

_LIMIT = 14_000


def _arm() -> replay.ArmSpec:
    return replay.default_arms(production_limit=_LIMIT)["kept_60k_versions"]


def _versions(built: replay.BuiltContext) -> list[str]:
    return [
        m["content"]
        for m in built.history
        if m["role"] == "tool" and VERSION_NOTICE in str(m["content"])
    ]


class TestTheArm:
    """The arm is the search arm plus the writer."""

    def test_the_arm_has_the_search_and_the_writer(self) -> None:
        """Six arms. The new one keeps the search, as the ticket says."""
        arms = replay.default_arms()
        assert arms["kept_60k_versions"].search and arms["kept_60k_versions"].versions
        assert not arms["kept_60k_search"].versions

    @pytest.mark.asyncio
    async def test_an_arm_that_writes_versions_needs_a_writer(self) -> None:
        """No writer, no run: the arm never silently falls back to the one line."""
        with pytest.raises(ValueError, match="needs a writer"):
            await replay.build_context(_conversation(words=1_500), _arm())

    @pytest.mark.asyncio
    async def test_an_evicted_result_shows_its_version_in_the_history_of_the_question(self) -> None:
        """A version took the place of a line, and the report counts it."""
        built = await replay.build_context(
            _conversation(words=1_500), _arm(), writer=fake_version_writer
        )
        shown = _versions(built)
        assert shown, "at least one evicted result shows a version"
        assert built.report["versions_in_history"] == len(shown)
        assert built.report["versions_written"] >= len(shown)
        assert "version" in set(built.coverage.values())
        assert all(t.startswith(EVICTED_PREFIX) for t in shown)

    @pytest.mark.asyncio
    async def test_the_writer_gets_the_instruction_with_the_question_of_the_turn(self) -> None:
        """The prompt is the measured text, with the question of the turn of the result."""
        prompts: list[str] = []

        async def spy(prompt: str) -> VersionReply:
            prompts.append(prompt)
            return await fake_version_writer(prompt)

        await replay.build_context(_conversation(words=1_500), _arm(), writer=spy)
        assert prompts
        assert any("<question>\nOpen the first page.\n</question>" in p for p in prompts)
        assert all(p.endswith("At most 450 words.") for p in prompts)

    @pytest.mark.asyncio
    async def test_a_cut_answer_leaves_the_one_line_and_the_history_of_the_search_arm(self) -> None:
        """Nothing is stored, so the history is the one of the arm with no versions."""

        async def cut(_prompt: str) -> VersionReply:
            return VersionReply("half a sentence", "length", 2_000)

        plain_arm = replay.default_arms(production_limit=_LIMIT)["kept_60k_search"]
        plain = await replay.build_context(_conversation(words=1_500), plain_arm)
        built = await replay.build_context(_conversation(words=1_500), _arm(), writer=cut)
        assert built.report["versions_written"] == 0 and _versions(built) == []

        def tools(context: replay.BuiltContext) -> list[str]:
            # The arm name is in the trace id, so the ids and the sizes of the lines differ.
            return [
                re.sub(r"[\d,]+ tokens, id tr_\w+", "N tokens, id tr_X", str(m["content"]))
                for m in context.history
                if m["role"] == "tool"
            ]

        assert tools(built) == tools(plain)

    @pytest.mark.asyncio
    async def test_a_version_is_fixed_when_the_result_is_marked(self) -> None:
        """A writer that answers too late changes no line: the history equals the one with no writer."""
        calls: list[Any] = []

        async def late(prompt: str) -> VersionReply:
            calls.append(prompt)
            return VersionReply("", "stop", 0)

        built = await replay.build_context(_conversation(words=1_500), _arm(), writer=late)
        assert calls and _versions(built) == []
