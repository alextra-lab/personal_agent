"""FRE-1990 (PR 2) — the replay of a stored conversation through the real history code.

The conversation is synthetic. The tools run the real orchestrator offline, with a scripted model
and fake tools that return the stored text. The scorer is a fake ``stage1``. No test holds the
content of a real conversation.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from scripts.eval.fre1990 import replay, replay_answers
from scripts.eval.fre1990.fake_model import FakeStage1

from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    REPLAY_HEADER,
    not_kept_line,
)
from personal_agent.orchestrator.untrusted_channel import EARLIER_RESULTS_TOOL, MEMORY_RECALL_TOOL

_WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima"


@pytest.fixture(autouse=True)
def _owner_turn_by_default() -> Iterator[None]:
    """Run each test as an owner turn (FRE-2007): the tools that it uses are the owner's."""
    from personal_agent.owner_context import bind_owner_turn, reset_owner_turn

    token = bind_owner_turn(True)
    try:
        yield
    finally:
        reset_owner_turn(token)


def _text(tag: str, words: int) -> str:
    return f"{tag} " + " ".join(f"{w}{n}" for n in range(words) for w in _WORDS.split()[:1])


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _conversation(words: int = 400) -> dict[str, Any]:
    """Three turns: a page, a file and a log search, then a turn with two parallel calls."""
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Open the first page."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [_call("r01", "fetch_url", {"url": "https://example.org/a"})],
        },
        {"role": "tool", "tool_call_id": "r01", "content": _text("PAGE-A", words)},
        {"role": "assistant", "content": "Page A is open."},
        {"role": "user", "content": "Read the notes file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [_call("r02", "read_file", {"path": "/home/user/notes.txt"})],
        },
        {"role": "tool", "tool_call_id": "r02", "content": _text("NOTES-B", words)},
        {"role": "assistant", "content": "Notes are read."},
        {"role": "user", "content": "Search the logs and the web."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                _call("r03", "search_logs", {"query": "unit=box"}),
                _call("r04", "web_search", {"query": "box price"}),
            ],
        },
        {"role": "tool", "tool_call_id": "r03", "content": _text("LOGS-C", words)},
        {"role": "tool", "tool_call_id": "r04", "content": _text("WEB-D", words)},
        {"role": "assistant", "content": "Both searches are done."},
    ]
    questions = [
        {
            "id": "q1",
            "kind": "value",
            "ask": "What is in page A?",
            "accept": ["PAGE-A"],
            "needs": ["r01"],
        },
        {
            "id": "q2",
            "kind": "value",
            "ask": "What is in the logs?",
            "accept": ["LOGS-C"],
            "needs": ["r03"],
        },
        {"id": "q3", "kind": "absent", "ask": "What is the weather?", "accept": ["x"], "needs": []},
    ]
    return {
        "id": "synthetic",
        "system": "You are a helpful assistant.",
        "messages": messages,
        "questions": questions,
    }


def _tools(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in history if m["role"] == "tool"]


class TestSplit:
    """The stored conversation is cut into turns, and the probe tools map to real ones."""

    def test_the_turns_and_the_mapping(self) -> None:
        """Four calls in three turns, with the real names and arguments."""
        turns = replay.split_turns(_conversation())
        assert [len(t.steps) for t in turns] == [1, 1, 1]
        assert len(turns[2].steps[0]) == 2
        names = [c.name for t in turns for s in t.steps for c in s]
        assert names == ["fetch_url", "read", "search_logs", "web_search"]
        read = turns[1].steps[0][0]
        assert read.arguments == {"path": "/workspace/home/user/notes.txt"}
        logs = turns[2].steps[0][0]
        assert logs.arguments["action"] == "search"
        assert isinstance(logs.arguments["query"], dict)

    def test_a_turn_with_no_answer_is_refused(self) -> None:
        """The last turn needs an answer."""
        conversation = _conversation()
        conversation["messages"] = conversation["messages"][:-1]
        with pytest.raises(ValueError, match="no answer"):
            replay.split_turns(conversation)


class TestArms:
    """Each arm builds the history that the real code builds."""

    @pytest.mark.asyncio
    async def test_today_holds_the_user_and_answer_rows_only(self) -> None:
        """The switch is off: no tool message."""
        built = await replay.build_context(_conversation(), replay.default_arms()["today"])
        assert _tools(built.history) == []
        assert [m["role"] for m in built.history] == ["user", "assistant"] * 3
        assert set(built.coverage.values()) == {"absent"}

    @pytest.mark.asyncio
    async def test_kept_raised_keeps_the_results_of_the_kept_tools_only(self) -> None:
        """``search_logs`` is turn-only by the real filter. The other three results are kept."""
        built = await replay.build_context(_conversation(), replay.default_arms()["kept_raised"])
        assert built.coverage == {
            "r01": "full",
            "r02": "full",
            "r03": "absent",
            "r04": "full",
        }
        tools = _tools(built.history)
        # The three kept results are whole, as they were sent. The log search is one line.
        assert [m["name"] for m in tools] == ["fetch_url", "read", "search_logs", "web_search"]
        assert tools[2]["content"] == not_kept_line("search_logs")
        # A round with a call that is not kept ends the sent form: its sibling is in the plain
        # form, with the header.
        assert [m["content"].startswith(REPLAY_HEADER) for m in tools] == [
            False,
            False,
            False,
            True,
        ]
        assert built.report["stubs_in_history"] == 0

    @pytest.mark.asyncio
    async def test_the_every_tool_arm_keeps_the_log_result_too(self) -> None:
        """The filter is the only difference between this arm and ``kept_raised``."""
        built = await replay.build_context(_conversation(), replay.default_arms()["kept_60k_all"])
        assert built.coverage["r03"] == "full"

    @pytest.mark.asyncio
    async def test_a_low_limit_evicts_the_oldest_results_into_stubs(self) -> None:
        """The oldest result becomes a stub, the newest stays, and the coverage says so."""
        arms = replay.default_arms(production_limit=2_200)
        built = await replay.build_context(_conversation(words=500), arms["kept_60k"])
        assert built.coverage["r01"] == "stub"
        assert built.coverage["r04"] == "full"
        assert any(m["content"].startswith(EVICTED_PREFIX) for m in _tools(built.history))
        assert built.report["marks_made"] >= 1

    @pytest.mark.asyncio
    async def test_the_history_is_in_wire_form(self) -> None:
        """No bookkeeping key reaches the model, and the earlier user messages carry their time."""
        built = await replay.build_context(_conversation(), replay.default_arms()["kept_raised"])
        assert {k for m in built.history for k in m} <= set(replay._WIRE_KEYS)
        # The kept turns go through the real store as they were sent, so the first user message
        # is the one that the model read, with the block of its own turn.
        assert built.history[0]["content"].startswith("<turn_context>")
        assert built.history[0]["content"].endswith("Open the first page.")

    @pytest.mark.asyncio
    async def test_the_global_settings_are_restored(self) -> None:
        """A build leaves the switch and the limit as it found them."""
        from personal_agent.config import settings

        before = (
            settings.conversation_keep_tool_results,
            settings.conversation_history_limit_tokens,
        )
        await replay.build_context(_conversation(), replay.default_arms()["kept_raised"])
        assert (
            settings.conversation_keep_tool_results,
            settings.conversation_history_limit_tokens,
        ) == before


class TestAsk:
    """The questions go through ``stage1.ask`` with the system message of the conversation."""

    @pytest.mark.asyncio
    async def test_each_question_gets_the_history_and_the_need_coverage(self) -> None:
        """The fake scorer is called once per question, and the result carries the coverage."""
        conversation = _conversation()
        seen: list[list[dict[str, Any]]] = []

        class _Spy(FakeStage1):
            @staticmethod
            def ask(
                context: list[dict[str, Any]], question: dict[str, Any], index: Any, can_open: bool
            ) -> dict[str, Any]:
                seen.append(context)
                return FakeStage1.ask(context, question, index, can_open)

        built = await replay.build_context(conversation, replay.default_arms()["kept_raised"])
        results = replay.ask_all(_Spy(), conversation, built)
        assert len(seen) == 3
        assert seen[0][0] == {"role": "system", "content": "You are a helpful assistant."}
        assert results[1].needs == {"r03": "absent"}

    def test_the_review_lists_wrong_answers_and_every_absent_question(self) -> None:
        """A right answer of a value question is not listed. A wrong one and an absent one are."""
        conversation = _conversation()
        base = {"calls": [{"in": 1}], "answer": "x"}
        results = [
            replay.QuestionResult({**base, "id": "q1", "kind": "value", "right": True}, {}),
            replay.QuestionResult(
                {**base, "id": "q2", "kind": "value", "right": False}, {"r03": "absent"}
            ),
            replay.QuestionResult({**base, "id": "q3", "kind": "absent", "right": True}, {}),
        ]
        text = "\n".join(replay.review_lines(conversation, "kept_raised", results, "synthetic"))
        assert "q1" not in text
        assert "q2 (value): WRONG" in text and "{'r03': 'absent'}" in text
        assert "q3 (absent): RIGHT" in text
        assert replay.tally(results)["right"] == 2

    @pytest.mark.asyncio
    async def test_the_questions_that_need_a_log_result_are_counted_apart(self) -> None:
        """q2 needs ``r03``, a ``search_logs`` result. No kept arm can hold it."""
        conversation = _conversation()
        built = await replay.build_context(conversation, replay.default_arms()["kept_raised"])
        results = replay.ask_all(FakeStage1(), conversation, built)
        assert [r.uses_logs for r in results] == [False, True, False]
        tally = replay.tally(results)
        assert (tally["logs_total"], tally["others_total"]) == (1, 2)


class TestTheSearchArm:
    """The arm with the search over the removed results, and the real store for every kept arm."""

    def test_the_arm_exists_and_turns_the_search_on(self) -> None:
        """Five arms, one with the search."""
        arms = replay.default_arms()
        assert arms["kept_60k_search"].search and not arms["kept_60k"].search

    @pytest.mark.asyncio
    async def test_a_low_limit_gives_the_search_a_corpus_of_the_removed_results(self) -> None:
        """The originals of the stubs are what the search looks in."""
        arms = replay.default_arms(production_limit=9_000)
        built = await replay.build_context(_conversation(words=500), arms["kept_60k_search"])
        assert built.search_results
        assert all(r.result_id.startswith("tr_") for r in built.search_results)
        plain = await replay.build_context(_conversation(words=500), arms["kept_60k"])
        assert plain.search_results == ()

    @pytest.mark.asyncio
    async def test_the_exchange_for_a_question_holds_pieces_of_a_removed_result(self) -> None:
        """The call and its result, named ``earlier_results``, with a piece of the page."""
        arms = replay.default_arms(production_limit=9_000)
        built = await replay.build_context(_conversation(words=500), arms["kept_60k_search"])
        exchange = replay.search_exchange(built, "What is in page A? PAGE-A")
        assert [m["role"] for m in exchange] == ["assistant", "tool"]
        assert exchange[1]["name"] == EARLIER_RESULTS_TOOL
        assert "<piece from=" in exchange[1]["content"]
        assert replay.search_exchange(replay.BuiltContext(history=[]), "What is in page A?") == []

    @pytest.mark.asyncio
    async def test_the_exchange_goes_after_the_question_in_the_request(self) -> None:
        """The harness adds it after the user message. ``stage1.ask`` puts the question last."""
        conversation = _conversation(words=500)
        arms = replay.default_arms(production_limit=9_000)
        built = await replay.build_context(conversation, arms["kept_60k_search"])
        requests: list[list[dict[str, Any]]] = []

        class _Spy(FakeStage1):
            def call(self, messages: list[dict[str, Any]], *_a: Any, **_k: Any) -> dict[str, Any]:
                requests.append(messages)
                return {}

            def ask(  # type: ignore[override]
                self,
                context: list[dict[str, Any]],
                question: dict[str, Any],
                index: Any,
                can_open: bool,
            ) -> dict[str, Any]:
                self.call([*context, {"role": "user", "content": question["ask"]}])
                return FakeStage1.ask(context, question, index, can_open)

        stage1 = _Spy()
        original = stage1.call
        replay.ask_all(stage1, conversation, built)
        pieces_requests = [
            r for r in requests if any(m.get("name") == EARLIER_RESULTS_TOOL for m in r)
        ]
        assert pieces_requests, "at least one question finds pieces"
        for request in pieces_requests:
            roles = [m["role"] for m in request[-3:]]
            assert roles == ["user", "assistant", "tool"]
        assert stage1.call == original  # the patch is undone

    @pytest.mark.asyncio
    async def test_the_prediction_says_where_the_accept_pattern_is(self) -> None:
        """A removed result: not whole in the history, but in the pieces of the search."""
        conversation = _conversation(words=500)
        # The search arm keeps 6,000 tokens free for the pieces, so its limit is higher by that.
        plain_arms = replay.default_arms(production_limit=3_000)
        arms = replay.default_arms(production_limit=9_000)
        plain = await replay.build_context(conversation, plain_arms["kept_60k"])
        found = replay.predict_search_recall(conversation, plain)
        assert found["q1"] == {"whole": False, "pieces": False}
        built = await replay.build_context(conversation, arms["kept_60k_search"])
        found = replay.predict_search_recall(conversation, built)
        assert found["q1"]["whole"] is False and found["q1"]["pieces"] is True

    @pytest.mark.asyncio
    async def test_a_memory_turn_is_replayed_through_the_real_store(self) -> None:
        """With memory items, every turn carries its recalled-memory exchange as sent."""
        memory = [{"type": "entity", "name": "Ortiz", "description": "A cannery."}]
        built = await replay.build_context(
            _conversation(), replay.default_arms()["kept_raised"], memory=memory
        )
        names = [m.get("name") for m in built.history if m["role"] == "tool"]
        assert names.count(MEMORY_RECALL_TOOL) == 3
        assert not any(
            str(m.get("content", "")).startswith(REPLAY_HEADER)
            for m in built.history
            if m.get("name") == MEMORY_RECALL_TOOL
        )
        # The history ends before the user message of the question: no memory exchange is left
        # over from the request that built it.
        assert built.history[-1]["role"] == "assistant"


class TestCommandLine:
    """The tool refuses a real run without a slot, and the fake run writes its files."""

    def test_a_real_run_needs_a_slot_and_the_scorer(self) -> None:
        """No slot, no run."""
        args = replay_answers.parse_args(
            ["--conv", "c.json", "--out", "/tmp/o", "--stage1", "s.py"]
        )
        assert replay_answers.main(["--conv", "c.json", "--out", "/tmp/o", "--stage1", "s.py"]) == 2
        assert args.slot_granted is False

    def test_a_fake_run_writes_one_file_per_conversation_and_arm(self, tmp_path: Path) -> None:
        """Files, a review and a summary. The numbers are those of the fake scorer."""
        source = tmp_path / "conv.json"
        source.write_text(json.dumps(_conversation()), encoding="utf-8")
        out = tmp_path / "out"
        code = replay_answers.main(
            ["--fake", "--conv", str(source), "--out", str(out), "--arms", "today", "kept_raised"]
        )
        assert code == 0
        assert sorted(p.name for p in out.glob("conv.*.json")) == [
            "conv.kept_raised.json",
            "conv.today.json",
        ]
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        assert summary["today"]["conv"]["right"] == 0
        assert summary["kept_raised"]["conv"]["right"] == 3
        assert summary["kept_raised"]["conv"]["logs_total"] == 1  # q2 needs the log result
        assert (out / "review.md").exists()

    def test_the_prediction_run_needs_no_slot_and_prints_counts_only(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No model, no guard, no ``--out``. The output holds numbers, no conversation text."""
        source = tmp_path / "conv.json"
        source.write_text(json.dumps(_conversation(words=500)), encoding="utf-8")
        code = replay_answers.main(
            ["--predict-only", "--conv", str(source), "--production-limit", "9000"]
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "TOTAL kept_60k_search" in out and "'pieces':" in out
        assert "PAGE-A" not in out
