"""FRE-1990 (PR 1, review round) — one test for each point of the review of PR #1743.

Every test fails on the code of the first push of the PR. The text is synthetic. No test holds the
content of a real conversation.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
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
    without_replayed_exchanges,
)
from tests.personal_agent.service.test_fre1990_keep_tool_results import (
    _KEPT_TOOL,
    _TURN_TOOL,
    _exchange,
    _kept_probe,
    _local_qwen_window,
    _registry,
    _replayed_ctx,
    _run_turn,
    _seed,
    _turn_rows,
)

_ROOT = Path(__file__).resolve().parents[3]
_PAID = ActiveDeployment("paid-model", False, 200_000, 8_192)


# ---------------------------------------------------------------------------
# 1. The migration is 0058, applied before the image deploys, with an explicit grant
# ---------------------------------------------------------------------------


class TestMigration:
    """The file, its header, its grant and the fresh-install copy."""

    def test_the_file_is_0058_and_no_second_file_takes_a_number_of_it(self) -> None:
        """The number 0057 belongs to the broker view. This table is 0058."""
        names = sorted(p.name for p in (_ROOT / "docker/postgres/migrations").glob("005[78]_*.sql"))
        assert names == ["0057_broker_override_view.sql", "0058_session_tool_exchanges.sql"]

    def test_the_header_says_apply_before_the_image_deploys_and_the_grant_is_explicit(
        self,
    ) -> None:
        """The sweep names the table with the switch off, so the order matters."""
        text = (_ROOT / "docker/postgres/migrations/0058_session_tool_exchanges.sql").read_text()
        assert "BEFORE the image deploys" in text
        assert "prune_expired" in text
        assert (
            "GRANT SELECT, INSERT, UPDATE, DELETE ON session_tool_exchanges TO seshat_app;" in text
        )

    def test_init_sql_and_the_migration_hold_the_same_columns(self) -> None:
        """A fresh install and a migrated database have one table."""
        columns = re.compile(r"^\s{4}(\w+)\s+(UUID|TEXT|TIMESTAMPTZ|JSONB|INTEGER|TEXT\[\])", re.M)

        def table(path: str) -> list[str]:
            body = (_ROOT / path).read_text()
            start = body.index("CREATE TABLE IF NOT EXISTS session_tool_exchanges")
            block = body[start : body.index(");", start)]
            return columns.findall(block)  # type: ignore[return-value]

        # 0059 (FRE-1993) added one column, after the columns of 0058.
        assert table("docker/postgres/init.sql") == [
            *table("docker/postgres/migrations/0058_session_tool_exchanges.sql"),
            ("short_versions", "JSONB"),
        ]
        assert "evicted_calls" in (_ROOT / "docker/postgres/init.sql").read_text()


# ---------------------------------------------------------------------------
# 2. A paid answering model gets the cut of today, with or without a tool row
# ---------------------------------------------------------------------------


async def _paid_wire(monkeypatch: pytest.MonkeyPatch, *, with_exchange: bool) -> list[Any]:
    """Load 15 turns for the local primary, then answer the next turn from a paid deployment."""
    from personal_agent.orchestrator import Orchestrator

    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_max_history_messages", 20)
    rows = [r for n in range(1, 16) for r in _turn_rows(n)]
    exchanges = [_exchange(8, 30)] if with_exchange else []
    history = load_history(rows, exchanges, limit_tokens=60_000).messages
    assert len(history) >= 30, "the loader read every row up to the limit"
    registry = _registry(**{_KEPT_TOOL: _kept_probe(), _TURN_TOOL: _kept_probe()})
    orchestrator = Orchestrator()
    _seed(orchestrator, history)
    with patch("personal_agent.config.model_loader.resolve_active_deployment", return_value=_PAID):
        _, wires = await _run_turn(orchestrator, "the next question", "fre1990-paid", [], registry)
    return wires[0]


def _questions(wire: list[Any]) -> list[int]:
    """The numbers of the history questions that the wire holds, in order."""
    found = [
        re.search(r"question (\d+)", str(m.get("content", "")))
        for m in wire
        if m.get("role") == "user"
    ]
    return [int(hit.group(1)) for hit in found if hit]


class TestPaidAnsweringModelGetsTheWindowOfToday:
    """The vision role can be paid. The history that the local model read is too wide for it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_exchange", [False, True])
    async def test_the_paid_wire_holds_the_last_twenty_rows(
        self, monkeypatch: pytest.MonkeyPatch, with_exchange: bool
    ) -> None:
        """Ten questions of the fifteen reach it, and no replayed tool message."""
        wire = await _paid_wire(monkeypatch, with_exchange=with_exchange)
        assert _questions(wire) == list(range(6, 16))
        assert not any(REPLAY_HEADER in str(m.get("content", "")) for m in wire)
        assert not any(m["role"] == "tool" and "trace_id" in m for m in wire)

    @pytest.mark.asyncio
    async def test_a_local_answering_model_keeps_every_row_up_to_the_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The control: the cut is for a deployment that is not local."""
        from personal_agent.orchestrator import Orchestrator

        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        rows = [r for n in range(1, 16) for r in _turn_rows(n)]
        orchestrator = Orchestrator()
        _seed(orchestrator, load_history(rows, [], limit_tokens=60_000).messages)
        local = ActiveDeployment("local-model", True, 131_072, 16_384)
        registry = _registry(**{_KEPT_TOOL: _kept_probe(), _TURN_TOOL: _kept_probe()})
        with patch(
            "personal_agent.config.model_loader.resolve_active_deployment", return_value=local
        ):
            _, wires = await _run_turn(orchestrator, "next", "fre1990-local", [], registry)
        assert _questions(wires[0]) == list(range(1, 16))


# ---------------------------------------------------------------------------
# 3. A helper gets what it gets today
# ---------------------------------------------------------------------------


class TestHelpers:
    """The replayed rows are removed before the slice of the helper context."""

    def test_without_replayed_exchanges_keeps_rows_and_drops_replayed_pairs(self) -> None:
        """The user text and the answers stay. The pairs go. The input is not changed."""
        rows = _turn_rows(1) + _turn_rows(2)
        messages = load_history(rows, [_exchange(1, 20), _exchange(2, 20)], limit_tokens=10**9)
        before = list(messages.messages)
        assert [m["role"] for m in without_replayed_exchanges(messages.messages)] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert messages.messages == before

    @pytest.mark.asyncio
    async def test_the_context_of_a_helper_is_the_last_four_messages_of_today(self) -> None:
        """A helper bound to a paid model never sees a replayed page."""
        from personal_agent.orchestrator.expansion_controller import ExpansionController
        from tests.personal_agent.orchestrator.test_planner_digest_threading import (
            _client,
            _plan_json,
            _sub_agent_result,
        )

        rows = [r for n in range(1, 4) for r in _turn_rows(n)]
        history = load_history(
            rows, [_exchange(2, 30), _exchange(3, 30)], limit_tokens=10**9
        ).messages
        messages = [*history, {"role": "user", "content": "now"}]
        captured: list[Any] = []

        async def _capture(*, spec: Any, **_: Any) -> Any:
            captured.append(spec)
            return _sub_agent_result(spec.task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_capture,
        ):
            await ExpansionController().execute(
                query="now",
                strategy="HYBRID",
                llm_client=_client(_plan_json(2)),
                trace_id="fre1990-helper",
                messages=messages,
            )
        assert captured
        today = [m for m in messages if "trace_id" not in m or m["role"] in ("user", "assistant")]
        today = [m for m in today if not m.get("tool_calls")]
        for spec in captured:
            assert spec.context == today[-4:]
            assert "lorem" not in json.dumps(spec.context)


# ---------------------------------------------------------------------------
# 4. The filter
# ---------------------------------------------------------------------------


class TestFilter:
    """The stored form carries the new header, more secret shapes, and no fault marker."""

    def test_the_replay_header_explains_the_redaction_marker(self) -> None:
        """The model learns that a marker is removed text, not file content."""
        assert "[REDACTED:...] stands for text that was removed" in REPLAY_HEADER
        assert "read the file again before you change it" in REPLAY_HEADER

    @pytest.mark.parametrize(
        ("text", "secret"),
        [
            (
                "https://files.example.invalid/a.pdf?sig=Zm9vYmFyYmF6cXV4MTIzNDU2",
                "Zm9vYmFyYmF6cXV4MTIzNDU2",
            ),
            (
                "https://files.example.invalid/a.pdf?x=1&key=abcdef0123456789abcdef",
                "abcdef0123456789abcdef",
            ),
            (
                "https://s3.example.invalid/b?X-Amz-Signature=0123456789abcdef0123456789abcdef",
                "0123456789abcdef0123456789abcdef",
            ),
            (
                "DATABASE_URL=postgres-like://svc:pw@db.example.invalid:5432/app0123456789",
                "postgres-like://svc:pw@db.example.invalid:5432/app0123456789",
            ),
            (
                "SIGNING_B64: dGhpcyBpcyBub3QgYSByZWFsIGtleSBidXQgbG9va3MgbGlrZSBvbmU=",
                "dGhpcyBpcyBub3QgYSByZWFsIGtleSBidXQgbG9va3MgbGlrZSBvbmU=",
            ),
            (
                'export STORAGE_KEY="abcdef0123456789abcdef0123456789"',
                "abcdef0123456789abcdef0123456789",
            ),
        ],
    )
    def test_a_signed_url_or_a_named_secret_does_not_reach_the_store(
        self, text: str, secret: str
    ) -> None:
        """Query signatures and names that end with _URL, _B64 or _KEY lose their value."""
        exchange = store_turn(
            [[RetainedCall("fetch_url", {"url": text}, f"before {text} after")]], "t"
        )
        assert exchange is not None
        stored = json.dumps(exchange.messages)
        assert secret not in stored
        assert "before" in stored and "after" in stored

    def test_a_short_value_after_a_key_name_stays(self) -> None:
        """The rule is for values that look like a secret: 16 characters or more."""
        exchange = store_turn(
            [[RetainedCall("bash", {"command": "echo"}, "MAX_KEY=3 and the_url=short")]], "t"
        )
        assert exchange is not None
        assert "MAX_KEY=3" in json.dumps(exchange.messages)

    @pytest.mark.parametrize(
        ("arguments", "content"),
        [
            ({"command": "ls"}, "some file listing"),  # only the result is scanned
            ({"command": "ls -la /workspace"}, "ok"),  # only the arguments are scanned
        ],
    )
    def test_a_filter_fault_drops_the_call_and_stores_no_fault_marker(
        self, arguments: dict[str, str], content: str
    ) -> None:
        """A detector that raises gives the fault marker. The call goes, the marker is not stored."""
        with patch(
            "personal_agent.telemetry.redaction._apply_detectors", side_effect=RuntimeError("x")
        ):
            kept = store_turn([[RetainedCall("bash", arguments, content)]], "t")
        assert kept is None

    def test_a_fault_in_one_call_leaves_the_other_calls_of_the_turn(self) -> None:
        """Only the call whose filter fails is dropped."""
        real = __import__(
            "personal_agent.telemetry.redaction", fromlist=["redact_text"]
        ).redact_text

        def _flaky(value: str, *, keep_email: bool = False) -> str:
            if "BOOM" in value:
                return "[REDACTED:error]"
            return real(value, keep_email=keep_email)

        with patch("personal_agent.telemetry.redaction.redact_text", side_effect=_flaky):
            kept = store_turn(
                [
                    [
                        RetainedCall("bash", {"command": "ls"}, "fine result text"),
                        RetainedCall("bash", {"command": "BOOM"}, "BOOM result text"),
                    ]
                ],
                "t",
            )
        assert kept is not None
        stored = json.dumps(kept.messages)
        assert "fine result text" in stored and "BOOM" not in stored
        assert "[REDACTED:error]" not in stored


# ---------------------------------------------------------------------------
# 5. The kept tools
# ---------------------------------------------------------------------------


class TestKeptTools:
    """The master's list, and one path test for read, write and edit."""

    @pytest.mark.parametrize("tool_name", ["read", "write", "edit"])
    @pytest.mark.parametrize(
        ("path", "kept"),
        [
            ("/workspace/notes.txt", True),
            ("/workspace/a/b.py", True),
            ("/workspace/../etc/passwd", False),
            ("/app/src/x.py", False),
            ("/tmp/x", False),
            ("relative.txt", False),
        ],
    )
    def test_read_write_and_edit_are_kept_for_the_workspace_only(
        self, tool_name: str, path: str, kept: bool
    ) -> None:
        """The same path test for the three tools."""
        from personal_agent.tools.primitives.edit import edit_tool
        from personal_agent.tools.primitives.read import read_tool
        from personal_agent.tools.primitives.write import write_tool

        tool = {"read": read_tool, "write": write_tool, "edit": edit_tool}[tool_name]
        assert is_retained(tool, tool_name, {"path": path}) is kept

    @pytest.mark.parametrize(
        "module_attr",
        [
            ("personal_agent.tools.linear", "find_linear_issues_tool"),
            ("personal_agent.tools.linear", "list_linear_projects_tool"),
            ("personal_agent.tools.telemetry_query", "search_logs_tool"),
            ("personal_agent.tools.telemetry_query", "measure_model_latency_tool"),
        ],
    )
    def test_the_tools_that_the_owner_did_not_choose_stay_turn(
        self, module_attr: tuple[str, str]
    ) -> None:
        """A Linear read and a log search are not kept."""
        import importlib

        module, attr = module_attr
        assert getattr(importlib.import_module(module), attr).result_retention == "turn"


# ---------------------------------------------------------------------------
# 6. Eviction goes result by result
# ---------------------------------------------------------------------------


def _two_result_exchange(n: int, words: int, second_words: int | None = None) -> StoredExchange:
    exchange = store_turn(
        [
            [
                RetainedCall(
                    "fetch_url", {"url": f"https://example.invalid/{n}/a"}, "lorem " * words
                ),
                RetainedCall(
                    "fetch_url",
                    {"url": f"https://example.invalid/{n}/b"},
                    "ipsum " * (words if second_words is None else second_words),
                ),
            ]
        ],
        f"t{n}",
    )
    assert exchange is not None
    return exchange


class TestEvictionByResult:
    """The unit is a result, oldest first. The newest result of the newest turn stays."""

    def test_one_stub_is_enough_when_one_stub_is_enough(self) -> None:
        """The first result of the oldest turn is large. Its second result stays whole."""
        rows = [r for n in range(1, 3) for r in _turn_rows(n)]
        exchanges = [_two_result_exchange(1, 8000, 300), _two_result_exchange(2, 300)]
        loaded = load_history(rows, exchanges, limit_tokens=9_000)
        assert len(loaded.newly_evicted) == 1
        assert loaded.newly_evicted[0][0] == "t1"
        tools = [m["content"] for m in loaded.messages if m["role"] == "tool"]
        assert [c.startswith(EVICTED_PREFIX) for c in tools] == [True, False, False, False]

    def test_the_newest_result_of_the_newest_turn_is_never_a_stub(self) -> None:
        """A result that is under a quarter of the limit stays whole, over the limit or not."""
        rows = [r for n in (1, 2) for r in _turn_rows(n)]
        exchanges = [_exchange(1, 3_000), _exchange(2, 3_000)]
        whole = load_history(rows, exchanges, limit_tokens=10**9)
        limit = int(whole.estimated_tokens * 0.9)
        loaded = load_history(rows, exchanges, limit_tokens=limit)
        assert len(loaded.newly_evicted) == 1 and loaded.newly_evicted[0][0] == "t1"
        tools = [m["content"] for m in loaded.messages if m["role"] == "tool"]
        assert tools[-1].startswith(REPLAY_HEADER)

    def test_a_result_over_a_quarter_of_the_limit_is_evicted_in_the_turn_after_it(self) -> None:
        """One huge result over the limit becomes a stub, so the next turn has room."""
        rows = _turn_rows(1)
        loaded = load_history(rows, [_exchange(1, 20_000)], limit_tokens=5_000)
        assert len(loaded.newly_evicted) == 1
        tools = [m["content"] for m in loaded.messages if m["role"] == "tool"]
        assert len(tools) == 1 and tools[0].startswith(EVICTED_PREFIX)

    def test_an_earlier_stub_keeps_its_bytes_when_a_later_load_evicts_more(self) -> None:
        """The prefix is stable: the stub of the first load is the stub of the second."""
        rows = [r for n in range(1, 5) for r in _turn_rows(n)]
        exchanges = [_two_result_exchange(n, 3000) for n in range(1, 5)]
        first = load_history(rows, exchanges, limit_tokens=20_000)
        marked = [
            StoredExchange(
                e.trace_id,
                e.messages,
                e.tokens,
                frozenset(c for t, c in first.newly_evicted if t == e.trace_id),
            )
            for e in exchanges
        ]
        second = load_history(rows, marked, limit_tokens=9_000)
        assert second.newly_evicted, "the smaller limit evicts more"
        stubs_first = [
            (m["tool_call_id"], m["content"])
            for m in first.messages
            if m["role"] == "tool" and m["content"].startswith(EVICTED_PREFIX)
        ]
        by_id = {m["tool_call_id"]: m["content"] for m in second.messages if m["role"] == "tool"}
        assert stubs_first
        for call_id, content in stubs_first:
            assert by_id[call_id] == content

    def test_the_in_turn_eviction_stops_after_the_result_that_makes_it_fit(self) -> None:
        """Two results of one replayed turn: the first stub is enough."""
        exchange = _two_result_exchange(1, 400)
        history = load_history(_turn_rows(1), [exchange], limit_tokens=10**9).messages
        messages = [*history, {"role": "user", "content": "now"}]
        done = evict_replayed_results(messages, len(history), fits=lambda: True)
        assert len(done) == 1 and done[0][0] == "t1"
        tools = [m["content"] for m in messages if m["role"] == "tool"]
        assert tools[0].startswith(EVICTED_PREFIX) and tools[1].startswith(REPLAY_HEADER)

    def test_the_in_turn_eviction_keeps_the_newest_replayed_result(self) -> None:
        """Without a fits function, every replayed result but the newest goes."""
        history = load_history(
            _turn_rows(1) + _turn_rows(2),
            [_two_result_exchange(1, 100), _two_result_exchange(2, 100)],
            limit_tokens=10**9,
        ).messages
        messages = [*history, {"role": "user", "content": "now"}]
        done = evict_replayed_results(messages, len(history))
        assert len(done) == 3
        tools = [m["content"] for m in messages if m["role"] == "tool"]
        assert [c.startswith(EVICTED_PREFIX) for c in tools] == [True, True, True, False]


# ---------------------------------------------------------------------------
# 7. The paid limit is a rule, not a setting
# ---------------------------------------------------------------------------


class TestNoPaidLimitSetting:
    """Zero is a rule."""

    def test_the_setting_is_gone_everywhere(self) -> None:
        """No settings field, no registry entry, no menu entry, no inventory row."""
        name = "conversation_history_limit_tokens_paid"
        assert name not in type(settings).model_fields
        for path in (
            "src/personal_agent/config/setting_classes.py",
            "src/personal_agent/service/settings_menu_groups.py",
            "docs/reference/CONFIG_INVENTORY.md",
        ):
            assert name not in (_ROOT / path).read_text(), path

    def test_a_deployment_that_is_not_local_gets_a_limit_of_zero(self) -> None:
        """Local gets the limit, a paid or unknown deployment gets zero."""
        from personal_agent.service import session_exchanges

        local = ActiveDeployment("local-model", True, 131_072, 16_384)
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=local):
            assert (
                session_exchanges.history_limit_tokens()
                == settings.conversation_history_limit_tokens
            )
        for deployment in (_PAID, None):
            with patch.object(
                session_exchanges, "resolve_active_deployment", return_value=deployment
            ):
                assert session_exchanges.history_limit_tokens() == 0


# ---------------------------------------------------------------------------
# 8. The paid compressor reads the history of today
# ---------------------------------------------------------------------------


def _compressor_client() -> Any:
    client = MagicMock()
    client.respond = AsyncMock(return_value={"content": "## Summary\n- ok", "usage": {}})
    return client


class TestPaidCompressorReadsTheHistoryOfToday:
    """The replayed pairs are removed before the compressor, and the history is cut."""

    @pytest.mark.asyncio
    async def test_the_compressor_gets_no_replayed_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A large result of this turn reaches the compressor, a replayed page does not."""
        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        from personal_agent.orchestrator.executor import _compact_within_turn_if_needed

        ctx = _replayed_ctx(turns=15, words=1_500, overhead=50_000, current_words=60_000)
        client = _compressor_client()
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
        assert client.respond.await_count >= 1
        for call in client.respond.await_args_list:
            assert "lorem" not in json.dumps(call.kwargs, default=str)
        history = ctx.messages[: ctx.turn_request_index]
        assert len(history) <= settings.conversation_max_history_messages
        assert not any("trace_id" in m and m["role"] == "tool" for m in history)

    @pytest.mark.asyncio
    async def test_when_the_cut_history_fits_no_compressor_call_is_made(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One replayed page is the newest one and stays. The cut alone brings the prompt down."""
        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        from personal_agent.orchestrator.context_window import estimate_messages_tokens
        from personal_agent.orchestrator.executor import _compact_within_turn_if_needed
        from personal_agent.orchestrator.within_session_compression import (
            hard_compression_trigger,
        )

        ctx = _replayed_ctx(turns=1, words=9_000, overhead=0)
        trigger = hard_compression_trigger(131_072, 16_384)
        ctx.prompt_overhead_tokens = trigger + 500 - estimate_messages_tokens(ctx.messages)
        client = _compressor_client()
        with (
            patch(
                "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
                return_value=client,
            ),
            _local_qwen_window(),
        ):
            await _compact_within_turn_if_needed(ctx)
        assert client.respond.await_count == 0
        assert not any(m["role"] == "tool" for m in ctx.messages)


class TestThePiecesAreNotReadByThePaidCompressor:
    """The pieces of earlier results are stored text. The paid compressor never reads them."""

    @pytest.mark.asyncio
    async def test_the_pieces_stay_verbatim_and_out_of_the_compressor_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The exchange is kept by its id: the compressor request holds no piece text."""
        monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
        from personal_agent.orchestrator.executor import _compact_within_turn_if_needed
        from personal_agent.orchestrator.untrusted_channel import (
            EARLIER_RESULTS_TOOL,
            earlier_results_result,
            harness_call_id,
            harness_tool_exchange,
        )

        ctx = _replayed_ctx(turns=3, words=1_500, overhead=50_000, current_words=60_000)
        assert ctx.turn_request_index is not None
        call_id = harness_call_id("fnd", ctx.trace_id)
        exchange = harness_tool_exchange(
            call_id=call_id,
            tool_name=EARLIER_RESULTS_TOOL,
            content=earlier_results_result("<piece>PIECE-MARK-QX7 of a stored page</piece>"),
        )
        at = ctx.turn_request_index + 1
        ctx.messages = [*ctx.messages[:at], *exchange, *ctx.messages[at:]]
        client = _compressor_client()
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
        assert client.respond.await_count >= 1
        for call in client.respond.await_args_list:
            assert "PIECE-MARK-QX7" not in json.dumps(call.kwargs, default=str)
        assert "PIECE-MARK-QX7" in json.dumps(ctx.messages, default=str)


# ---------------------------------------------------------------------------
# 9. Grounding: what an answer from a replayed page gets (condition for the switch)
# ---------------------------------------------------------------------------


class TestGroundingCondition:
    """Pins the condition that the PR names: a replayed page is in no registry."""

    def test_an_answer_that_rests_on_a_replayed_page_has_no_source_and_gets_the_note(self) -> None:
        """The registry of turn 2 is empty. The restated claim is uncited. The note is built."""
        from personal_agent.grounding.citations import parse_citations
        from personal_agent.grounding.source_registry import SourceRegistry
        from personal_agent.grounding.spans import (
            NonExemptReason,
            Span,
            SpanExtraction,
            SpanLabel,
        )
        from personal_agent.grounding.verification import (
            CheckOutcome,
            classify_turn_shape,
            verify_turn,
        )
        from personal_agent.orchestrator.executor import _unsourced_assertion_disclosure

        # Turn 1 fetched a page, so its registry held it. Turn 2 starts with a new registry.
        registry = SourceRegistry(turn_id="fre1990-turn-2")
        reply = "The page says the fee is 40 euros."
        extraction = SpanExtraction(
            output=reply,
            spans=(
                Span(
                    start=0,
                    end=len(reply),
                    text=reply,
                    label=SpanLabel.CLAIM_NON_EXEMPT,
                    reason=NonExemptReason.CLASSIFIED,
                ),
            ),
        )
        verification = verify_turn(extraction, parse_citations(reply), registry)
        assert [s.outcome for s in verification.spans] == [CheckOutcome.UNCITED]
        shape = classify_turn_shape(
            verification, tool_results_admitted=0, tool_rounds=0, sub_agents_dispatched=0
        )
        note = _unsourced_assertion_disclosure(verification, shape)
        assert note is not None and "not backed by a source" in note


# ---------------------------------------------------------------------------
# 10. Two turns at the same time, and a deleted turn
# ---------------------------------------------------------------------------


def _assert_clean(messages: list[dict[str, Any]]) -> None:
    """Every call has its result right after it, and every pair stands in its own turn."""
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            wanted = sorted(c["id"] for c in message["tool_calls"])
            answered: list[str] = []
            after = index + 1
            while after < len(messages) and messages[after]["role"] == "tool":
                answered.append(messages[after]["tool_call_id"])
                after += 1
            assert sorted(answered) == wanted, "a broken pair"
            before = messages[index - 1]
            assert before["role"] == "user" and before["trace_id"] == message["trace_id"], (
                "a pair stands in the turn of another request"
            )
            index = after
        else:
            assert message["role"] != "tool", "a result without its call"
            index += 1


class TestTwoTurnsAtTheSameTime:
    """Rows of two turns interleave when two requests of one session run together."""

    @pytest.mark.parametrize(
        "order",
        [
            ["uA", "uB", "aA", "aB"],
            ["uA", "uB", "aB", "aA"],
            ["uB", "uA", "aA", "aB"],
            ["uA", "aA", "uB", "aB"],
        ],
    )
    def test_the_history_holds_no_broken_pair_and_no_pair_in_the_wrong_turn(
        self, order: list[str]
    ) -> None:
        """Whatever the order of the rows, a replayed pair is whole and in its own turn."""
        from tests.personal_agent.service.test_fre1990_keep_tool_results import _row

        rows = [
            _row("user" if key[0] == "u" else "assistant", key, f"t{1 if key[1] == 'A' else 2}")
            for key in order
        ]
        loaded = load_history(rows, [_exchange(1, 20), _exchange(2, 20)], limit_tokens=60_000)
        _assert_clean(loaded.messages)
        assert [
            m["content"]
            for m in loaded.messages
            if m["role"] in ("user", "assistant") and not m.get("tool_calls")
        ] == order

    def test_the_sequential_order_still_replays_both_pairs(self) -> None:
        """The control: with no overlap both exchanges are replayed."""
        rows = _turn_rows(1) + _turn_rows(2)
        loaded = load_history(rows, [_exchange(1, 20), _exchange(2, 20)], limit_tokens=60_000)
        assert loaded.exchange_count == 2


class TestADeletedTurn:
    """A PATCH replaces ``messages``. The exchange of a deleted turn stays in the table."""

    def test_the_exchange_of_a_deleted_turn_is_not_replayed(self) -> None:
        """Rows of turn 1 are gone. Turn 2 keeps its pair."""
        rows = _turn_rows(2) + _turn_rows(3)
        loaded = load_history(
            rows, [_exchange(1, 20), _exchange(2, 20), _exchange(3, 20)], limit_tokens=60_000
        )
        _assert_clean(loaded.messages)
        assert loaded.exchange_count == 2
        assert {m["trace_id"] for m in loaded.messages if m["role"] == "tool"} == {"t2", "t3"}

    @pytest.mark.parametrize("gone", ["user", "assistant"])
    def test_a_turn_that_lost_one_of_its_rows_gets_no_pair(self, gone: str) -> None:
        """The user row or the answer row is deleted."""
        rows = _turn_rows(1) + [r for r in _turn_rows(2) if r["role"] != gone] + _turn_rows(3)
        loaded = load_history(
            rows, [_exchange(1, 20), _exchange(2, 20), _exchange(3, 20)], limit_tokens=60_000
        )
        _assert_clean(loaded.messages)
        assert {m["trace_id"] for m in loaded.messages if m["role"] == "tool"} == {"t1", "t3"}
