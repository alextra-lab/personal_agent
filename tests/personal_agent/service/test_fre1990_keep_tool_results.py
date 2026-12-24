"""FRE-1990 (PR 1) — the tool results of earlier turns stay in the conversation.

The tests run the real orchestrator with a scripted model, the real ``store_turn`` and the real
``load_history``. Only the database is left out: ``test_fre1990_session_exchanges_db.py`` covers
the rows. The text is synthetic. No test holds the content of a real conversation.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import settings
from personal_agent.config.model_loader import ActiveDeployment
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    REPLAY_HEADER,
    RetainedCall,
    StoredExchange,
    evict_replayed_results,
    is_retained,
    load_history,
    store_turn,
)
from personal_agent.tools.types import ToolDefinition
from tests.personal_agent.orchestrator.test_fre1600_stored_history_channel import (
    _assert_only_in_tool_results,
    _gateway,
)

_SESSION = "fre-1990-session"
_KEPT_TOOL = "fre1990_kept"
_TURN_TOOL = "fre1990_turn_only"
_KEPT_MARKER = "FRE1990-KEPT-RESULT-MARKER-Q4"
_TURN_MARKER = "FRE1990-TURN-RESULT-MARKER-Z9"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _definition(name: str, retention: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description="FRE-1990 probe tool",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
        result_retention=retention,  # type: ignore[arg-type]
    )


def _registry(**executors: Any) -> Any:
    """A registry with one kept tool and one turn-only tool."""
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(_definition(_KEPT_TOOL, "session"), executors[_KEPT_TOOL])
    registry.register(_definition(_TURN_TOOL, "turn"), executors[_TURN_TOOL])
    return registry


async def _run_turn(
    orchestrator: Any,
    user_message: str,
    trace_id: str,
    script: Sequence[Sequence[tuple[str, dict[str, Any]]]],
    registry: Any,
) -> tuple[dict[str, Any], list[list[dict[str, Any]]]]:
    """One real orchestrator turn. Model call ``i`` makes the tool calls of ``script[i]``.

    Returns:
        The orchestrator result, and the wire form of every model call of the turn.
    """
    from personal_agent.governance.models import Mode
    from personal_agent.governance.permissions import PermissionRules, parse_rule
    from personal_agent.orchestrator import Channel
    from personal_agent.orchestrator.executor import build_wire_messages
    from personal_agent.tools.executor import ToolExecutionLayer
    from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

    wires: list[list[dict[str, Any]]] = []

    async def _respond(**kwargs: Any) -> dict[str, Any]:
        wires.append(
            build_wire_messages(list(kwargs["messages"]), kwargs.get("system_prompt"), "t")
        )
        index = len(wires) - 1
        round_ = script[index] if index < len(script) else ()
        calls = [
            {"id": f"raw_{index}_{n}", "name": name, "arguments": json.dumps(arguments)}
            for n, (name, arguments) in enumerate(round_)
        ]
        return {
            "role": "assistant",
            "content": "" if calls else f"Answer to {user_message}.",
            "tool_calls": calls,
            "reasoning_trace": "private reasoning" if calls else None,
            "usage": {"total_tokens": 10},
            "raw": {},
        }

    client = AsyncMock()
    client.respond = AsyncMock(side_effect=_respond)
    configure_mock_llm_client_model_configs(client)
    allow = tuple(parse_rule(name) for name in (_KEPT_TOOL, _TURN_TOOL))
    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor._get_tool_execution_layer",
            return_value=ToolExecutionLayer(registry),
        ),
        patch(
            "personal_agent.governance.permissions.load_permission_rules",
            return_value=PermissionRules(allow=allow),
        ),
    ):
        result = await orchestrator.handle_user_request(
            session_id=_SESSION,
            user_message=user_message,
            mode=Mode.NORMAL,
            channel=Channel.CHAT,
            trace_id=trace_id,
            gateway_output=_gateway(user_message, [], trace_id),
            probe_turn=False,
        )
    return dict(result), wires


def _row(role: str, content: str, trace_id: str) -> dict[str, Any]:
    return {
        "role": role,
        "content": content,
        "trace_id": trace_id,
        "timestamp": datetime(2026, 12, 1, 10, 0, tzinfo=UTC).isoformat(),
        "metadata": {"source": "service.app"},
    }


def _seed(orchestrator: Any, messages: Sequence[dict[str, Any]]) -> None:
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator import Channel

    manager = orchestrator.session_manager
    if manager.get_session(_SESSION) is None:
        manager.create_session(Mode.NORMAL, Channel.CHAT, session_id=_SESSION)
    manager.update_session(_SESSION, messages=list(messages))


def _kept_probe(text: str = _KEPT_MARKER) -> Any:
    async def _probe(**_kwargs: object) -> dict[str, str]:
        return {"text": text}

    return _probe


async def _two_turns(
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep: bool,
    second_turn: AbstractContextManager[Any] | None = None,
) -> tuple[dict[str, Any], list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Turn 1 calls both tools. Turn 2 is a plain question on the stored session.

    Returns:
        The result of turn 1, the wire of every model call of turn 2, and the history of turn 2.
    """
    from personal_agent.orchestrator import Orchestrator

    monkeypatch.setattr(settings, "conversation_keep_tool_results", keep)
    registry = _registry(
        **{
            _KEPT_TOOL: _kept_probe(),
            _TURN_TOOL: _kept_probe(f"result {_TURN_MARKER}"),
        }
    )
    orchestrator = Orchestrator()
    _seed(orchestrator, [])
    first = "Look at the first file."
    result, _ = await _run_turn(
        orchestrator,
        first,
        "fre1990-turn-1",
        [[(_KEPT_TOOL, {"path": "/workspace/a.txt"}), (_TURN_TOOL, {})]],
        registry,
    )
    rows = [
        _row("user", first, "fre1990-turn-1"),
        _row("assistant", result["reply"], "fre1990-turn-1"),
    ]
    exchange = store_turn(result.get("tool_rounds", ()), "fre1990-turn-1")
    history = load_history(rows, [exchange] if exchange else [], limit_tokens=60_000).messages
    _seed(orchestrator, history)
    with second_turn or nullcontext():
        _, wires_2 = await _run_turn(
            orchestrator, "What was on line 40?", "fre1990-turn-2", [], registry
        )
    return result, wires_2, history


# ---------------------------------------------------------------------------
# AC: a later turn reads the result of an earlier turn, as a tool result
# ---------------------------------------------------------------------------


class TestReplay:
    """A kept result reaches the next turn in the form of a tool message."""

    @pytest.mark.asyncio
    async def test_the_next_request_holds_the_result_of_the_earlier_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The marker is in a tool message that answers an assistant call, ahead of the request."""
        _, wires_2, _ = await _two_turns(monkeypatch, keep=True)
        wire = wires_2[0]
        assert _assert_only_in_tool_results(wire, _KEPT_MARKER) == 1
        holder = next(m for m in wire if _KEPT_MARKER in str(m.get("content")))
        assert str(holder["content"]).startswith(REPLAY_HEADER)
        roles = [m["role"] for m in wire]
        # system, user, assistant call, the kept result and the line of the result that the
        # turn-only tool did not keep, answer, then the new request.
        assert roles[:7] == ["system", "user", "assistant", "tool", "tool", "assistant", "user"]
        assert wire[2]["tool_calls"][0]["id"] == holder["tool_call_id"]

    @pytest.mark.asyncio
    async def test_a_turn_only_tool_result_is_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Retention ``turn`` is the default: the result lives for its own turn only."""
        result, wires_2, _ = await _two_turns(monkeypatch, keep=True)
        assert all(_TURN_MARKER not in json.dumps(w) for w in wires_2)
        kept = [call.name for round_ in result["tool_rounds"] for call in round_ if call.kept]
        assert kept == [_KEPT_TOOL]
        # The call stays, with one line in place of the result (FRE-1990).
        line = next(m for m in wires_2[0] if m.get("name") == _TURN_TOOL)
        assert line["content"] == f"[{_TURN_TOOL} result not kept; call it again if you need it]"

    @pytest.mark.asyncio
    async def test_the_executor_marks_leave_the_stored_form(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No reasoning, no citation marker, no gate advice, no note text in the stored pair."""
        _, _, history = await _two_turns(monkeypatch, keep=True)
        text = json.dumps(history)
        assert "private reasoning" not in text
        assert "reasoning_content" not in text
        assert "_citation" not in text
        assert "_gate_warning" not in text

    @pytest.mark.asyncio
    async def test_with_the_switch_off_nothing_is_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Off: the result carries no exchange, and the next request holds no tool result."""
        result, wires_2, _ = await _two_turns(monkeypatch, keep=False)
        assert "tool_rounds" not in result
        assert "evicted_trace_ids" not in result
        assert all(_KEPT_MARKER not in json.dumps(w) for w in wires_2)

    @pytest.mark.asyncio
    async def test_the_ids_of_two_turns_never_collide(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The executor ids repeat in each turn (``call_t1_0_...``). The stored ids do not."""
        from personal_agent.orchestrator import Orchestrator

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        registry = _registry(**{_KEPT_TOOL: _kept_probe(), _TURN_TOOL: _kept_probe()})
        orchestrator = Orchestrator()
        _seed(orchestrator, [])
        rows: list[dict[str, Any]] = []
        exchanges: list[StoredExchange] = []
        for n in (1, 2, 3):
            trace = f"fre1990-id-{n}"
            result, _ = await _run_turn(
                orchestrator,
                f"question {n}",
                trace,
                [[(_KEPT_TOOL, {"path": "/workspace/x"})]],
                registry,
            )
            rows += [
                _row("user", f"question {n}", trace),
                _row("assistant", result["reply"], trace),
            ]
            exchange = store_turn(result["tool_rounds"], trace)
            assert exchange is not None
            exchanges.append(exchange)
            _seed(orchestrator, load_history(rows, exchanges, limit_tokens=60_000).messages)
        _, wires = await _run_turn(orchestrator, "and now?", "fre1990-id-4", [], registry)
        ids = [
            call["id"]
            for message in wires[0]
            if message["role"] == "assistant"
            for call in message.get("tool_calls") or []
            if not call["id"].startswith("call_mem_")
        ]
        assert len(ids) == 3
        assert len(set(ids)) == 3


# ---------------------------------------------------------------------------
# Retention classes
# ---------------------------------------------------------------------------

_SESSION_TOOLS = frozenset(
    {
        "bash",
        "run_python",
        "read",
        "write",
        "edit",
        "web_search",
        "fetch_url",
        "get_library_docs",
        "perplexity_query",
    }
)


class TestRetentionClasses:
    """The class of each tool is the one that the owner chose, and a new tool fails closed."""

    def test_a_tool_that_declares_nothing_is_turn(self) -> None:
        """A tool that declares nothing is turn."""
        assert _definition("anything", "turn").result_retention == "turn"
        plain = ToolDefinition(
            name="plain",
            description="d",
            category="read_only",
            risk_level="low",
            allowed_modes=["NORMAL"],
        )
        assert plain.result_retention == "turn"

    def test_the_registry_holds_exactly_the_chosen_session_tools(self) -> None:
        """The registry holds exactly the chosen session tools."""
        from personal_agent.governance.models import Mode
        from personal_agent.tools import get_default_registry

        registry = get_default_registry()
        definitions = [
            d
            for mode in Mode
            for d in registry.list_tools(mode, include_worker_only=True, revealed=None)
        ]
        by_name = {d.name: d.result_retention for d in definitions}
        # The primitives register only with the sandbox settings on: read them directly.
        from personal_agent.tools.primitives.bash import bash_tool
        from personal_agent.tools.primitives.edit import edit_tool
        from personal_agent.tools.primitives.read import read_tool
        from personal_agent.tools.primitives.run_python import run_python_tool
        from personal_agent.tools.primitives.write import write_tool

        for primitive in (bash_tool, edit_tool, read_tool, run_python_tool, write_tool):
            by_name[primitive.name] = primitive.result_retention
        assert {name for name, kind in by_name.items() if kind == "session"} == _SESSION_TOOLS
        for name in (
            "calendar_list",
            "get_location",
            "search_memory",
            "recall_personal_history",
            "notes_search",
            "artifact_read",
            "ask_owner",
            "read_skill",
            "weather",
        ):
            assert by_name.get(name, "turn") == "turn", name

    @pytest.mark.parametrize(
        ("path", "kept"),
        [
            ("/workspace/notes.txt", True),
            ("/workspace/sub/dir/file.py", True),
            ("/workspace/../app/.env", False),
            ("/workspace", False),
            ("/workspacefoo/x", False),
            ("/app/config/governance/tools.yaml", False),
            ("~/.ssh/id_ed25519", False),
            ("relative/path.txt", False),
        ],
    )
    def test_read_is_kept_for_the_workspace_only(self, path: str, kept: bool) -> None:
        """Read is kept for the workspace only."""
        from personal_agent.tools.primitives.read import read_tool

        assert is_retained(read_tool, "read", {"path": path}) is kept

    def test_a_missing_definition_or_a_missing_path_is_not_kept(self) -> None:
        """A missing definition or a missing path is not kept."""
        from personal_agent.tools.primitives.read import read_tool

        assert is_retained(None, "bash", {}) is False
        assert is_retained(read_tool, "read", {}) is False
        assert is_retained(read_tool, "read", {"path": 7}) is False

    @pytest.mark.asyncio
    async def test_a_read_outside_the_workspace_is_not_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The executor drops the call before the store sees it."""
        from personal_agent.orchestrator import Orchestrator
        from personal_agent.tools.primitives.read import read_tool
        from personal_agent.tools.registry import ToolRegistry

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        registry = ToolRegistry()
        registry.register(read_tool.model_copy(update={"name": "read"}), _kept_probe())
        orchestrator = Orchestrator()
        _seed(orchestrator, [])
        from personal_agent.governance.models import Mode
        from personal_agent.governance.permissions import PermissionRules, parse_rule
        from personal_agent.orchestrator import Channel
        from personal_agent.tools.executor import ToolExecutionLayer
        from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

        calls = iter(
            [
                [{"id": "r1", "name": "read", "arguments": json.dumps({"path": "/app/x.py"})}],
                [{"id": "r2", "name": "read", "arguments": json.dumps({"path": "/workspace/y"})}],
                [],
            ]
        )

        async def _respond(**_kwargs: Any) -> dict[str, Any]:
            tool_calls = next(calls)
            return {
                "role": "assistant",
                "content": "" if tool_calls else "Done.",
                "tool_calls": tool_calls,
                "reasoning_trace": None,
                "usage": {"total_tokens": 1},
                "raw": {},
            }

        client = AsyncMock()
        client.respond = AsyncMock(side_effect=_respond)
        configure_mock_llm_client_model_configs(client)
        with (
            patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
            patch(
                "personal_agent.orchestrator.executor._get_tool_execution_layer",
                return_value=ToolExecutionLayer(registry),
            ),
            patch(
                "personal_agent.governance.permissions.load_permission_rules",
                return_value=PermissionRules(allow=(parse_rule("read"),)),
            ),
        ):
            result = await orchestrator.handle_user_request(
                session_id=_SESSION,
                user_message="read two files",
                mode=Mode.NORMAL,
                channel=Channel.CHAT,
                trace_id="fre1990-read",
                gateway_output=_gateway("read two files", [], "fre1990-read"),
                probe_turn=False,
            )
        kept = [(c.name, dict(c.arguments)) for r in result["tool_rounds"] for c in r if c.kept]
        assert kept == [("read", {"path": "/workspace/y"})]


# ---------------------------------------------------------------------------
# The stored form
# ---------------------------------------------------------------------------


class TestStoreTurn:
    """``store_turn`` builds whole pairs with new ids, and filters secrets."""

    def test_pairs_are_whole_and_ids_are_per_turn(self) -> None:
        """Pairs are whole and ids are per turn."""
        calls = [
            [
                RetainedCall("bash", {"command": "ls"}, "a\nb"),
                RetainedCall("bash", {"command": "pwd"}, "/"),
            ],
            [RetainedCall("web_search", {"query": "x"}, "hit")],
        ]
        one = store_turn(calls, "trace-one")
        two = store_turn(calls, "trace-two")
        assert one is not None and two is not None
        roles = [m["role"] for m in one.messages]
        assert roles == ["assistant", "tool", "tool", "assistant", "tool"]
        ids_one = {
            c["id"] for m in one.messages if m["role"] == "assistant" for c in m["tool_calls"]
        }
        ids_two = {
            c["id"] for m in two.messages if m["role"] == "assistant" for c in m["tool_calls"]
        }
        assert len(ids_one) == 3 and ids_one.isdisjoint(ids_two)
        for message in one.messages:
            if message["role"] == "tool":
                assert message["tool_call_id"] in ids_one
        assert one.tokens > 0

    def test_a_turn_without_a_call_stores_nothing(self) -> None:
        """A turn without a call stores nothing."""
        assert store_turn([], "t") is None

    def test_the_secret_filter_runs_over_arguments_and_results(self) -> None:
        """The secret filter runs over arguments and results."""
        secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0"
        exchange = store_turn(
            [
                [
                    RetainedCall(
                        "bash",
                        {"command": f"curl -H 'Authorization: Bearer {secret}' https://x.invalid"},
                        f"token is {secret} and the rest",
                    )
                ]
            ],
            "t",
        )
        assert exchange is not None
        assert secret not in json.dumps(exchange.messages)

    def test_a_filter_fault_drops_the_call_and_never_stores_the_raw_text(self) -> None:
        """A filter fault drops the call and never stores the raw text."""
        with patch(
            "personal_agent.orchestrator.session_history._redact_text",
            side_effect=RuntimeError("boom"),
        ):
            assert (
                store_turn([[RetainedCall("bash", {"command": "ls"}, "secret text")]], "t") is None
            )


# ---------------------------------------------------------------------------
# Loading: order, validation, limit
# ---------------------------------------------------------------------------


def _turn_rows(n: int, *, answer: str = "ok") -> list[dict[str, Any]]:
    return [_row("user", f"question {n}", f"t{n}"), _row("assistant", f"{answer} {n}", f"t{n}")]


def _exchange(n: int, words: int, *, evicted: frozenset[str] = frozenset()) -> StoredExchange:
    exchange = store_turn(
        [[RetainedCall("fetch_url", {"url": f"https://example.invalid/{n}"}, "lorem " * words)]],
        f"t{n}",
    )
    assert exchange is not None
    return StoredExchange(exchange.trace_id, exchange.messages, exchange.tokens, evicted)


class TestLoadHistory:
    """The loader places, validates and bounds the exchanges."""

    def test_an_exchange_sits_between_its_user_row_and_its_answer_row(self) -> None:
        """An exchange sits between its user row and its answer row."""
        rows = _turn_rows(1) + _turn_rows(2)
        loaded = load_history(rows, [_exchange(1, 50)], limit_tokens=60_000)
        assert [m["role"] for m in loaded.messages] == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "user",
            "assistant",
        ]
        assert loaded.exchange_count == 1
        assert loaded.dropped_rows == 0
        assert loaded.messages[2]["content"].startswith(REPLAY_HEADER)

    def test_a_session_without_rows_loads_as_the_stored_rows(self) -> None:
        """A session without rows loads as the stored rows."""
        rows = _turn_rows(1) + _turn_rows(2)
        loaded = load_history(rows, [], limit_tokens=60_000)
        assert loaded.messages == rows

    def test_a_pair_without_a_result_drops_with_its_exchange(self) -> None:
        """A pair without a result drops with its exchange."""
        good = _exchange(1, 20)
        torn = _exchange(2, 20)
        torn = StoredExchange(torn.trace_id, torn.messages[:1], torn.tokens)  # call, no result
        rows = _turn_rows(1) + _turn_rows(2)
        loaded = load_history(rows, [good, torn], limit_tokens=60_000)
        assert loaded.exchange_count == 1
        roles = [m["role"] for m in loaded.messages]
        assert roles.count("tool") == 1 and roles.count("assistant") == 3

    def test_an_id_that_an_earlier_exchange_used_drops_the_later_exchange(self) -> None:
        """An id that an earlier exchange used drops the later exchange."""
        first = _exchange(1, 20)
        second = _exchange(2, 20)
        clash = StoredExchange(second.trace_id, first.messages, second.tokens)
        loaded = load_history(_turn_rows(1) + _turn_rows(2), [first, clash], limit_tokens=60_000)
        assert loaded.exchange_count == 1

    def test_arguments_that_are_not_a_json_object_drop_the_exchange(self) -> None:
        """Arguments that are not a json object drop the exchange."""
        exchange = _exchange(1, 20)
        broken = json.loads(json.dumps(exchange.messages))
        broken[0]["tool_calls"][0]["function"]["arguments"] = "[1, 2"
        loaded = load_history(
            _turn_rows(1),
            [StoredExchange(exchange.trace_id, tuple(broken), exchange.tokens)],
            limit_tokens=60_000,
        )
        assert loaded.exchange_count == 0

    def test_an_exchange_whose_turn_has_no_answer_row_is_left_out(self) -> None:
        """An exchange whose turn has no answer row is left out."""
        rows = [_row("user", "question 1", "t1")]
        assert load_history(rows, [_exchange(1, 20)], limit_tokens=60_000).exchange_count == 0

    def test_over_the_limit_the_oldest_results_become_stubs_down_to_seventy_percent(self) -> None:
        """Over the limit the oldest results become stubs down to seventy percent."""
        rows = [r for n in range(1, 6) for r in _turn_rows(n)]
        exchanges = [_exchange(n, 4000) for n in range(1, 6)]
        whole = load_history(rows, exchanges, limit_tokens=10**9)
        limit = int(whole.estimated_tokens * 0.8)
        loaded = load_history(rows, exchanges, limit_tokens=limit)
        assert loaded.estimated_tokens <= int(limit * 0.7) or len(loaded.newly_evicted) == 5
        assert [trace for trace, _ in loaded.newly_evicted] == [
            f"t{n}" for n in range(1, len(loaded.newly_evicted) + 1)
        ]
        tools = [m["content"] for m in loaded.messages if m["role"] == "tool"]
        stubs = [c for c in tools if c.startswith(EVICTED_PREFIX)]
        assert len(stubs) == len(loaded.newly_evicted) >= 1
        assert "fetch_url" in stubs[0] and "tr_" in stubs[0]
        assert tools[-1].startswith(REPLAY_HEADER), "the newest result stays whole"

    def test_a_stored_eviction_builds_the_same_bytes_again(self) -> None:
        """A stored eviction builds the same bytes again."""
        rows = [r for n in range(1, 4) for r in _turn_rows(n)]
        exchanges = [_exchange(n, 4000) for n in range(1, 4)]
        first = load_history(rows, exchanges, limit_tokens=9_000)
        marked = [
            StoredExchange(
                e.trace_id,
                e.messages,
                e.tokens,
                frozenset(call for trace, call in first.newly_evicted if trace == e.trace_id),
            )
            for e in exchanges
        ]
        second = load_history(rows, marked, limit_tokens=9_000)
        assert second.messages == first.messages
        assert second.newly_evicted == ()

    def test_when_stubs_are_not_enough_whole_old_turns_go_and_the_newest_stays(self) -> None:
        """When stubs are not enough whole old turns go and the newest stays."""
        rows = [r for n in range(1, 6) for r in _turn_rows(n, answer="word " * 400)]
        loaded = load_history(rows, [], limit_tokens=2_000)
        assert loaded.dropped_rows > 0
        assert loaded.messages[0]["role"] == "user"
        assert loaded.messages[-1]["trace_id"] == "t5"
        tiny = load_history(rows, [], limit_tokens=10)
        assert [m["trace_id"] for m in tiny.messages] == ["t5", "t5"]

    def test_the_history_that_the_next_turn_starts_from_survives_the_anthropic_converter(
        self,
    ) -> None:
        """The pairs a local model read go through litellm's Anthropic form without a gap."""
        from litellm.litellm_core_utils.prompt_templates.factory import anthropic_messages_pt

        rows = [r for n in range(1, 4) for r in _turn_rows(n)]
        loaded = load_history(rows, [_exchange(1, 30), _exchange(3, 30)], limit_tokens=60_000)
        wire = [
            {k: v for k, v in m.items() if k not in ("trace_id", "timestamp", "metadata")}
            for m in loaded.messages
        ] + [{"role": "user", "content": "next"}]
        converted = anthropic_messages_pt(wire, model="claude-sonnet-4-5", llm_provider="anthropic")
        uses = [
            b["id"]
            for m in converted
            for b in (m["content"] if isinstance(m["content"], list) else [])
            if b.get("type") == "tool_use"
        ]
        results = [
            b["tool_use_id"]
            for m in converted
            for b in (m["content"] if isinstance(m["content"], list) else [])
            if b.get("type") == "tool_result"
        ]
        assert len(uses) == 2 and sorted(uses) == sorted(results)


# ---------------------------------------------------------------------------
# The paid model reads no stored exchange (history limit zero)
# ---------------------------------------------------------------------------


class TestPaidModelLimit:
    """A result that a local model read never reaches a paid model."""

    @pytest.mark.asyncio
    async def test_a_paid_deployment_gets_no_stored_exchange(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A paid deployment gets no stored exchange."""
        from personal_agent.service import session_exchanges

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        monkeypatch.setattr(settings, "conversation_history_limit_tokens", 60_000)
        repo = MagicMock()
        repo.list_tool_exchanges = AsyncMock(return_value=[_exchange(1, 50)])
        repo.mark_tool_results_evicted = AsyncMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=False)
        rows = _turn_rows(1)
        local = ActiveDeployment("local-model", True, 131_072, 16_384)
        paid = ActiveDeployment("paid-model", False, 200_000, 8_192)

        with (
            patch.object(session_exchanges, "AsyncSessionLocal", return_value=context),
            patch.object(session_exchanges, "SessionRepository", return_value=repo),
        ):
            with patch.object(session_exchanges, "resolve_active_deployment", return_value=local):
                on_local = await session_exchanges.load_turn_history(_uuid(), rows, trace_id="t")
            with patch.object(session_exchanges, "resolve_active_deployment", return_value=paid):
                on_paid = await session_exchanges.load_turn_history(_uuid(), rows, trace_id="t")
            with patch.object(session_exchanges, "resolve_active_deployment", return_value=None):
                unknown = await session_exchanges.load_turn_history(_uuid(), rows, trace_id="t")
        assert on_local is not None and on_local.exchange_count == 1
        assert on_paid is None, "the caller keeps today's history for a paid model"
        assert unknown is None, "an unresolved deployment is read as paid"

    @pytest.mark.asyncio
    async def test_a_turn_that_answers_from_a_paid_deployment_sends_no_replayed_exchange(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An image turn answers from the vision role. The history was loaded for the local one.

        The answering deployment is patched to an explicit paid one, and the wire of the call holds
        no replayed tool message, no replayed call, and still the user text and the answer.
        """
        paid = ActiveDeployment("paid-model", False, 200_000, 8_192)
        with_paid = patch(
            "personal_agent.config.model_loader.resolve_active_deployment", return_value=paid
        )
        _, wires, history = await _two_turns(monkeypatch, keep=True, second_turn=with_paid)
        assert any(m["role"] == "tool" for m in history), "the history held the exchange"
        wire = wires[0]
        assert all(_KEPT_MARKER not in json.dumps(m) for m in wire)
        assert not any(m["role"] == "tool" and "trace_id" in m for m in wire)
        assert not any(m.get("tool_calls") and "trace_id" in m for m in wire)
        texts = [str(m.get("content")) for m in wire]
        assert any("Look at the first file." in t for t in texts)
        assert any("Answer to Look at the first file." in t for t in texts)

    @pytest.mark.asyncio
    async def test_a_deployment_that_cannot_be_resolved_is_read_as_paid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed: no deployment, no replayed exchange."""
        with_none = patch(
            "personal_agent.config.model_loader.resolve_active_deployment", return_value=None
        )
        _, wires, _ = await _two_turns(monkeypatch, keep=True, second_turn=with_none)
        assert all(_KEPT_MARKER not in json.dumps(m) for m in wires[0])

    @pytest.mark.asyncio
    async def test_the_service_history_of_a_paid_model_equals_the_window_of_today(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The service history of a paid model equals the window of today."""
        from personal_agent.service import app, session_exchanges

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        rows = [r for n in range(1, 30) for r in _turn_rows(n)]
        window, dropped = app._apply_history_window(rows, 20)
        with patch.object(
            session_exchanges,
            "resolve_active_deployment",
            return_value=ActiveDeployment("paid-model", False, 200_000, 8_192),
        ):
            history, history_dropped, pieces = await app._history_for_orchestrator(
                _uuid(), rows, window, dropped, trace_id="t"
            )
        assert pieces is None
        assert history == window
        assert history_dropped == dropped


def _uuid() -> Any:
    from uuid import uuid4

    return uuid4()


# ---------------------------------------------------------------------------
# In-turn: stubs go before the paid compressor
# ---------------------------------------------------------------------------


# The window is an explicit input, not the bound primary (tests/CLAUDE.md, FRE-1920): the property
# under test is the order "stubs, then compressor" on a 131,072-token local window.
def _local_qwen_window() -> Any:
    return patch(
        "personal_agent.orchestrator.executor._resolve_answering_deployment",
        return_value=ActiveDeployment("local-model", True, 131_072, 16_384),
    )


def _replayed_ctx(*, turns: int, words: int, overhead: int, current_words: int = 0) -> Any:
    """A context that holds ``turns`` replayed exchanges, then the request of this turn."""
    from personal_agent.governance.models import Mode
    from personal_agent.orchestrator.channels import Channel
    from personal_agent.orchestrator.types import ExecutionContext

    rows = [r for n in range(1, turns + 1) for r in _turn_rows(n)]
    history = load_history(
        rows, [_exchange(n, words) for n in range(1, turns + 1)], limit_tokens=10**9
    ).messages
    messages = [*history, {"role": "user", "content": "the request of this turn"}]
    if current_words:
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "cur_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command": "cat big"}'},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "cur_1",
                    "name": "bash",
                    "content": "x " * current_words,
                },
            ]
        )
    ctx = ExecutionContext(
        session_id="s",
        trace_id="in-turn",
        user_message="the request of this turn",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=messages,
    )
    ctx.turn_request_index = len(history)
    ctx.prompt_overhead_tokens = overhead
    return ctx


class TestStubsBeforeCompressor:
    """The in-turn compaction sends no kept page to the paid compressor when stubs are enough."""

    @pytest.mark.asyncio
    async def test_a_long_history_is_stubbed_and_the_compressor_is_not_called(self) -> None:
        """A long history is stubbed and the compressor is not called."""
        from personal_agent.orchestrator.executor import _compact_within_turn_if_needed
        from personal_agent.orchestrator.session_history import REPLAY_HEADER as _H

        # Six replayed results of about 9,000 tokens each, and a 50,000-token overhead.
        ctx = _replayed_ctx(turns=6, words=9_000, overhead=50_000)
        client = MagicMock()
        client.respond = AsyncMock(return_value={"content": "summary", "usage": {}})
        with (
            patch(
                "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
                return_value=client,
            ),
            _local_qwen_window(),
        ):
            await _compact_within_turn_if_needed(ctx)
        assert client.respond.await_count == 0
        assert ctx.evicted_results, "the stubs went first"
        tools = [m["content"] for m in ctx.messages if m["role"] == "tool"]
        assert any(c.startswith(EVICTED_PREFIX) for c in tools)
        assert not all(c.startswith(EVICTED_PREFIX) for c in tools) or len(tools) == 6
        assert _H not in "".join(c for c in tools if c.startswith(EVICTED_PREFIX))

    @pytest.mark.asyncio
    async def test_a_large_result_of_this_turn_still_reaches_the_compactor(self) -> None:
        """A large result of this turn still reaches the compactor."""
        from personal_agent.orchestrator.executor import _compact_within_turn_if_needed

        ctx = _replayed_ctx(turns=6, words=9_000, overhead=50_000, current_words=60_000)
        client = MagicMock()
        client.respond = AsyncMock(return_value={"content": "## Summary\n- ok", "usage": {}})
        with (
            patch(
                "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
                return_value=client,
            ),
            patch(
                "personal_agent.orchestrator.within_session_compression.record_compression",
                AsyncMock(),
            ),
            _local_qwen_window(),
        ):
            await _compact_within_turn_if_needed(ctx)
        assert ctx.evicted_results, "the stubs still went first"
        assert client.respond.await_count >= 1

    def test_the_eviction_touches_nothing_at_or_after_the_request(self) -> None:
        """The eviction touches nothing at or after the request."""
        ctx = _replayed_ctx(turns=2, words=500, overhead=0, current_words=500)
        before = list(ctx.messages[ctx.turn_request_index :])
        done = evict_replayed_results(ctx.messages, ctx.turn_request_index)
        assert [trace for trace, _ in done] == ["t1"], "the newest replayed result stays whole"
        assert ctx.messages[ctx.turn_request_index :] == before

    def test_the_in_turn_stub_equals_the_stub_of_a_later_load(self) -> None:
        """The in turn stub equals the stub of a later load."""
        rows = _turn_rows(1) + _turn_rows(2)
        exchanges = [_exchange(1, 800), _exchange(2, 800)]
        history = load_history(rows, exchanges, limit_tokens=10**9).messages
        messages = [*history, {"role": "user", "content": "now"}]
        done = evict_replayed_results(messages, len(history))
        marked = [
            StoredExchange(
                exchanges[0].trace_id,
                exchanges[0].messages,
                exchanges[0].tokens,
                frozenset(call for _, call in done),
            ),
            exchanges[1],
        ]
        later = load_history(rows, marked, limit_tokens=10**9).messages
        assert messages[:-1] == later


# ---------------------------------------------------------------------------
# Switch off: save does nothing
# ---------------------------------------------------------------------------


class TestSwitchOff:
    """With the switch off, or with the database down, the turn runs as it always did."""

    @pytest.mark.asyncio
    async def test_with_the_switch_off_the_service_loads_and_saves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the switch off the service loads and saves nothing."""
        from personal_agent.service import session_exchanges

        monkeypatch.setattr(settings, "conversation_keep_tool_results", False)
        with patch.object(session_exchanges, "AsyncSessionLocal", side_effect=AssertionError("db")):
            assert await session_exchanges.load_turn_history(_uuid(), [], trace_id="t") is None
            await session_exchanges.save_turn_exchange(
                _uuid(), {"tool_rounds": [[RetainedCall("bash", {}, "x")]]}, trace_id="t"
            )

    @pytest.mark.asyncio
    async def test_a_database_fault_leaves_today_history_and_no_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A database fault leaves today history and no error."""
        from personal_agent.service import session_exchanges

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        with (
            patch.object(
                session_exchanges,
                "resolve_active_deployment",
                return_value=ActiveDeployment("local-model", True, 131_072, 16_384),
            ),
            patch.object(session_exchanges, "AsyncSessionLocal", side_effect=OSError("down")),
        ):
            assert await session_exchanges.load_turn_history(_uuid(), [], trace_id="t") is None
            await session_exchanges.save_turn_exchange(
                _uuid(), {"tool_rounds": [[RetainedCall("bash", {}, "x")]]}, trace_id="t"
            )
