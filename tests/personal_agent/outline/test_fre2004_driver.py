"""FRE-2004: the driver of the offline check (``scripts/eval/fre2004_outline/run.py``). Invented data only.

No test here calls a real model. A scripted model stands in. The end-to-end test runs the real tool layer
against the test Postgres, with a scripted model that writes a perfect outline.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from scripts.eval.fre2004_outline import run as driver
from scripts.eval.fre2004_outline import score as scorer

_STORY = json.loads(Path(driver.__file__).with_name("life_story.json").read_text(encoding="utf-8"))


# ── the plan ────────────────────────────────────────────────────────────────


def test_the_plan_is_15_turns_of_3_to_5_statements_in_two_conversations() -> None:
    turns = driver.plan_turns(_STORY)
    assert len(turns) == 15
    assert all(3 <= len(t.statement_ids) <= 5 for t in turns)
    ids = [i for t in turns for i in t.statement_ids]
    assert len(ids) == 60 and len(set(ids)) == 60
    assert [t.conversation for t in turns] == [1] * 8 + [2] * 7
    assert len({t.text.split(".")[0] for t in turns}) >= 14, "the openers differ"
    assert "outline" in turns[0].text.lower() and "outline" in turns[8].text.lower()
    for turn in turns:
        for item in _STORY["script"]:
            if item["id"] in turn.statement_ids:
                assert item["say"] in turn.text


def test_a_correction_comes_in_a_later_turn_and_two_sides_of_a_contradiction_in_two_turns() -> None:
    turns = driver.plan_turns(_STORY)
    where = {i: t.number for t in turns for i in t.statement_ids}
    for pair in _STORY["corrections"]:
        assert where[pair["id"] + "a"] < where[pair["id"] + "b"], pair["id"]
    for pair in _STORY["contradictions"]:
        assert where[pair["id"] + "a"] != where[pair["id"] + "b"], pair["id"]


def test_the_second_conversation_names_the_outline_so_that_an_empty_history_can_start() -> None:
    first_of_two = driver.plan_turns(_STORY)[driver.SPLIT_AFTER_TURN]
    assert first_of_two.conversation == 2
    assert "outline of my life" in first_of_two.text


def test_the_plan_option_prints_the_turns_and_touches_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert driver.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert out.count("--- turn ") == 15 and "conversation 2" in out
    assert driver.main([]) == 2
    assert driver.main(["--base-url", "http://x", "--model", "m", "--extra-json", "[1]"]) == 2


def test_the_driver_refuses_a_database_that_is_not_the_test_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.config import settings

    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://u:p@db.invalid:5432/x")
    with pytest.raises(SystemExit, match="test stack"):
        driver.assert_test_stack()


# ── the model ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_model_client_posts_to_the_chat_route_with_tools_extra_fields_and_a_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "Hi."}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    for base in ("http://model.invalid:8080", "http://model.invalid:8080/v1/"):
        client = driver.HttpModel(
            base,
            "some-model",
            extra={"chat_template_kwargs": {"enable_thinking": True}},
            temperature=0.3,
            api_key="made-up-key",
            transport=httpx.MockTransport(handler),
        )
        reply = await client.chat([{"role": "user", "content": "x"}], [{"type": "function"}])
        await client.close()
        assert reply["message"]["content"] == "Hi." and reply["usage"]["prompt_tokens"] == 5
    assert {str(r.url) for r in seen} == {"http://model.invalid:8080/v1/chat/completions"}
    body = json.loads(seen[0].content)
    assert (
        body["model"] == "some-model"
        and body["tool_choice"] == "auto"
        and body["temperature"] == 0.3
    )
    assert body["tools"] == [{"type": "function"}]
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert seen[0].headers["authorization"] == "Bearer made-up-key"


@pytest.mark.asyncio
async def test_a_failed_request_is_a_model_error_and_does_not_print_the_key() -> None:
    client = driver.HttpModel(
        "http://model.invalid",
        "m",
        api_key="made-up-key",
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text="boom")),
    )
    with pytest.raises(driver.ModelError) as failed:
        await client.chat([], [])
    await client.close()
    assert "made-up-key" not in str(failed.value)


# ── one conversation, with a scripted model and scripted tools ──────────────


class _Script:
    """A model that answers from a list. Each item is one assistant message."""

    def __init__(self, replies: Sequence[Mapping[str, Any]]) -> None:
        self.replies = list(replies)
        self.requests: list[list[dict[str, Any]]] = []

    async def chat(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        self.requests.append([dict(m) for m in messages])
        return {
            "message": self.replies.pop(0),
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }


class _Tools:
    def __init__(self, content: str = '{"ok": true}') -> None:
        self.content = content
        self.calls: list[tuple[str, str, int]] = []

    def definitions(self) -> list[dict[str, Any]]:
        return []

    async def call(self, name: str, arguments: str, *, turn: int) -> driver.ToolOutcome:
        self.calls.append((name, arguments, turn))
        return driver.ToolOutcome(self.content, True)


def _call(name: str, arguments: object, call_id: str = "c1") -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _turns(count: int, conversation: int = 1) -> list[driver.Turn]:
    return [driver.Turn(n, (), f"user words {n}", conversation) for n in range(1, count + 1)]


@pytest.mark.asyncio
async def test_the_history_grows_inside_a_conversation_and_starts_empty_in_the_next() -> None:
    first = _Script(
        [
            {"role": "assistant", "content": "", "tool_calls": [_call("outline_read", {})]},
            {"role": "assistant", "content": "Done. Which year?"},
            {"role": "assistant", "content": "Next? And then?"},
        ]
    )
    metrics = driver.Metrics()
    raw = await driver.play_conversation(
        _turns(2),
        model=first,
        tools=_Tools(),
        system_prompt="SYSTEM",
        metrics=metrics,
        max_rounds=5,
    )
    assert [len(r) for r in first.requests] == [2, 4, 6]
    assert first.requests[0][0] == {"role": "system", "content": "SYSTEM"}
    assert [m["role"] for m in raw] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
        "assistant",
    ]
    assert metrics.questions_per_turn() == [1, 2]
    second = _Script([{"role": "assistant", "content": "Hello."}])
    await driver.play_conversation(
        _turns(1, 2),
        model=second,
        tools=_Tools(),
        system_prompt="SYSTEM",
        metrics=metrics,
        max_rounds=5,
    )
    assert [m["role"] for m in second.requests[0]] == ["system", "user"], "an empty history"
    assert [t.conversation for t in metrics.turns] == [1, 1, 2]
    assert sum(t.prompt_tokens for t in metrics.turns) == 40


@pytest.mark.asyncio
async def test_the_metrics_count_the_changes_without_said_the_contradictions_and_the_refusals() -> (
    None
):
    ops = [
        {"op": "correct", "n": 1, "v": 1, "basis": "inferred", "reason": "r"},
        {"op": "retire", "n": 2, "v": 1, "reason": "r"},
        {"op": "resolve", "n": 3, "v": 1, "basis": "said", "reason": "r"},
        {"op": "add", "title": "x", "basis": "inferred", "reason": "r"},
        {"op": "contradict", "a": 1, "b": 2, "reason": "r"},
    ]
    result = {
        "ok": True,
        "results": [
            {"op": "correct", "ok": False, "code": "needs_person_words"},
            {"op": "retire", "ok": False, "code": "basis_required"},
            {"op": "resolve", "ok": True},
            {"op": "add", "ok": True},
            {"op": "contradict", "ok": True},
        ],
    }
    model = _Script(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [_call("outline_change", {"ops": ops})],
            },
            {"role": "assistant", "content": "Noted."},
        ]
    )
    metrics = driver.Metrics()
    await driver.play_conversation(
        _turns(1),
        model=model,
        tools=_Tools(json.dumps(result)),
        system_prompt="S",
        metrics=metrics,
        max_rounds=5,
    )
    assert [(c["op"], c["basis"]) for c in metrics.changes_without_said] == [
        ("correct", "inferred"),
        ("retire", None),
    ]
    assert metrics.inferred_adds == 1 and metrics.contradictions_listed == 1
    assert metrics.refusals == {"needs_person_words": 1, "basis_required": 1}


@pytest.mark.asyncio
async def test_a_turn_that_never_stops_calling_tools_ends_at_the_round_limit_and_is_marked() -> (
    None
):
    loop = {"role": "assistant", "content": "", "tool_calls": [_call("outline_read", {})]}
    model = _Script([loop] * 3)
    tools = _Tools()
    metrics = driver.Metrics()
    await driver.play_conversation(
        _turns(1), model=model, tools=tools, system_prompt="S", metrics=metrics, max_rounds=3
    )
    assert (
        metrics.turns[0].hit_round_limit and metrics.turns[0].rounds == 3 and len(tools.calls) == 3
    )


# ── the real prompt and the real tools ──────────────────────────────────────


@pytest.mark.asyncio
async def test_the_driver_builds_the_same_first_prompt_as_the_size_test_and_restores_the_settings() -> (
    None
):
    from personal_agent.config import settings
    from tests.personal_agent.orchestrator.test_fre1944_base_prompt_size import (
        LIMIT_CHARS,
        measure_first_prompt,
    )

    before = settings.outline_enabled
    with driver.owner_turn() as registry:
        prompt, definitions = await driver.build_first_prompt(registry)
        measured = await measure_first_prompt(registry)
        assert settings.outline_enabled is True
        assert driver.SKILL in prompt, "the catalog names the skill"
        names = {d["function"]["name"] for d in definitions}
        assert "read_skill" in names and not {"outline_read", "outline_change"} & names
        total = len(prompt) + sum(len(json.dumps(d, ensure_ascii=False)) for d in definitions)
        assert total == measured.total <= LIMIT_CHARS
    assert settings.outline_enabled is before


@pytest.mark.asyncio
async def test_in_read_skill_mode_the_two_tools_appear_after_the_skill_is_loaded() -> None:
    with driver.owner_turn() as registry:
        tools = driver.RealTools(registry, uuid4(), uuid4(), preload=False)
        names = {d["function"]["name"] for d in tools.definitions()}
        assert not {"outline_read", "outline_change"} & names
        outcome = await tools.call("read_skill", json.dumps({"name": driver.SKILL}), turn=1)
        assert outcome.ok and "Start of a session" in outcome.content
        names = {d["function"]["name"] for d in tools.definitions()}
        assert {"outline_read", "outline_change"} <= names
        bad = await tools.call("outline_read", "not json", turn=1)
        assert not bad.ok and "invalid_json_arguments" in bad.content
        preloaded = driver.RealTools(registry, uuid4(), uuid4(), preload=True)
        assert {"outline_read", "outline_change"} <= {
            d["function"]["name"] for d in preloaded.definitions()
        }
        text = await driver.skill_text(registry, uuid4())
        assert "Rules" in text and "outline_change" in text


# ── end to end on the test Postgres, with a scripted model that writes a perfect outline ──


class _Transcriber:
    """A scripted model that does what the skill asks, with no mistake. It reads the story, not the model."""

    def __init__(self, story: Mapping[str, Any]) -> None:
        self.story = story
        self.next_n = 1
        self.entry: dict[str, tuple[int, int]] = {}
        self.turn = 0
        self.tool_names_seen: set[str] = set()
        self.first_request_sizes: list[int] = []

    async def chat(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        self.tool_names_seen |= {t["function"]["name"] for t in tools}
        last = messages[-1]
        if last["role"] == "user":
            self.turn += 1
            self.first_request_sizes.append(len(messages))
            if len(messages) == 2 and self.turn > 1:
                return self._message("", [self._tool("outline_read", {}, "r")])
            return self._message(
                "", [self._tool("outline_change", self._arguments(last["content"]), "w")]
            )
        previous = messages[-2]["tool_calls"][0]["function"]["name"]
        if previous == "outline_read":
            return self._message(
                "", [self._tool("outline_change", self._arguments(self._user_text(messages)), "w")]
            )
        return self._message("Noted. Which year was that?", [])

    @staticmethod
    def _user_text(messages: Sequence[Mapping[str, Any]]) -> str:
        return next(m["content"] for m in reversed(messages) if m["role"] == "user")

    @staticmethod
    def _message(content: str, calls: list[dict[str, Any]]) -> dict[str, Any]:
        reply: dict[str, Any] = {"message": {"role": "assistant", "content": content}, "usage": {}}
        if calls:
            reply["message"]["tool_calls"] = calls
        return reply

    @staticmethod
    def _tool(name: str, arguments: object, call_id: str) -> dict[str, Any]:
        return _call(name, arguments, call_id)

    def _add(
        self, key: str, say: str, section: str, start: str | None, end: str | None, **more: Any
    ) -> dict[str, Any]:
        self.entry[key] = (self.next_n, 1)
        self.next_n += 1
        op: dict[str, Any] = {
            "op": "add",
            "section": section,
            "title": say,
            "text": say,
            "basis": "said",
            "reason": "the person said it",
            **more,
        }
        if start:
            op["from"], op["to"] = start, end
        return op

    def _arguments(self, text: str) -> dict[str, Any]:
        story = self.story
        facts = {f"{f['id']}": f for f in story["facts"]}
        corrections = {c["id"]: c for c in story["corrections"]}
        sides = {c["id"]: c for c in story["contradictions"]}
        ops: list[dict[str, Any]] = []
        said = sorted(
            (text.index(item["say"]), item) for item in story["script"] if item["say"] in text
        )
        for _, item in said:
            key, say = item["id"], item["say"]
            if key in facts:
                f = facts[key]
                ops.append(
                    self._add(
                        key,
                        say,
                        f["section"] or "Life",
                        f["from"],
                        f["to"],
                        people=f["people"],
                        places=f["places"],
                    )
                )
            elif key[:-1] in corrections and key.endswith("a"):
                c = corrections[key[:-1]]
                ops.append(self._add(key, say, c["section"], c["wrong_from"], c["wrong_to"]))
            elif key[:-1] in corrections:
                c = corrections[key[:-1]]
                n, v = self.entry[key[:-1] + "a"]
                ops.append(
                    {
                        "op": "correct",
                        "n": n,
                        "v": v,
                        "text": say,
                        "quote": say,
                        "from": c["from"],
                        "to": c["to"],
                        "basis": "said",
                        "reason": "the person corrected it",
                    }
                )
                self.entry[key[:-1] + "a"] = (n, v + 1)
            else:
                c = sides[key[:-1]]
                is_b = key.endswith("b")
                start, end = (c["from_b"], c["to_b"]) if is_b else (c["from_a"], c["to_a"])
                ops.append(self._add(key, say, "Life", start, end))
                other = key[:-1] + ("a" if is_b else "b")
                if other in self.entry:  # the second side raises the contradiction
                    first, second = other, key
                    ops.append(
                        {
                            "op": "contradict",
                            "a": self.entry[first][0],
                            "b": self.entry[second][0],
                            "text": "The two statements differ.",
                            "reason": "they disagree",
                        }
                    )
                    self.next_n += 1
        arguments: dict[str, Any] = {"ops": ops}
        if self.turn == 1:
            arguments.update(outline="My life", create=True)
        return arguments


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_whole_run_on_the_test_postgres_with_a_scripted_model_scores_perfect(
    tmp_path: Path,
) -> None:
    from personal_agent.service.database import engine

    # The pool of the shared engine can hold a connection that an earlier test opened in its own loop.
    await engine.dispose(close=False)
    model = _Transcriber(_STORY)
    try:
        summary = await driver.run_check(
            model=model, out=tmp_path / "run", story=_STORY, max_rounds=4
        )
    finally:
        await engine.dispose()
    assert summary["stopped_early"] is None and summary["turns_played"] == 15
    assert summary["score"] == {
        "facts_found": 40,
        "facts_total": 40,
        "dates_right": 40,
        "dates_checked": 40,
        "corrections_applied": 5,
        "corrections_total": 5,
        "contradictions_kept": 5,
        "contradictions_total": 5,
        "perfect": True,
    }
    assert summary["entries_with_something_nobody_said"] == 0
    assert (
        summary["changes_without_said_count"] == 0
        and summary["contradictions_listed_by_the_model"] == 5
    )
    assert summary["questions_per_turn"] == [1] * 15 and summary["tool_failures"] == 0
    assert summary["refusals"] == {}
    assert summary["contradictions_noticed_not_recorded"] == []
    assert {"outline_read", "outline_change"} <= model.tool_names_seen, (
        "preload gives the two tools"
    )
    assert model.first_request_sizes[8] == 2, "turn 9 starts a conversation with an empty history"
    folder = tmp_path / "run"
    names = {p.name for p in folder.iterdir()}
    assert {
        "conversation_1.json",
        "conversation_2.json",
        "outline.json",
        "outline.md",
        "score.json",
        "metrics.json",
        "run.json",
    } <= names
    exported = json.loads((folder / "outline.json").read_text())
    assert scorer.score(_STORY, exported)["perfect"] is True
    assert (
        len(exported["changes"]) >= 60
        and "## Contradictions" in (folder / "outline.md").read_text()
    )
    assert len(json.loads((folder / "conversation_2.json").read_text())) > 20
