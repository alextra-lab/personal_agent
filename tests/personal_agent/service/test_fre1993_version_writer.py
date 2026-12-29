"""FRE-1993: the background writer of the short versions, and the two doors of the service.

The tests fake the model and the database. They run the real task code, the real
``load_turn_history`` and ``save_turn_exchange``, and the real cancel hook. No model call, no
database. The text is synthetic.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.config.model_loader import ActiveDeployment
from personal_agent.llm_client.priority import InferencePriority
from personal_agent.llm_client.types import ModelRole
from personal_agent.orchestrator.result_versions import VersionReply
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    RetainedCall,
    StoredExchange,
    load_history,
    pending_results,
    store_turn,
)
from personal_agent.service import session_exchanges, tool_result_versions
from personal_agent.service.tool_result_versions import (
    cancel_version_writer,
    schedule_version_writer,
)

_LOCAL = ActiveDeployment("local-model", True, 131_072, 16_384)
_PAID = ActiveDeployment("paid-model", False, 200_000, 8_192)
_SESSION = uuid4()


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": f"question {n}", "trace_id": f"t{n}"},
        {"role": "assistant", "content": f"answer {n}", "trace_id": f"t{n}"},
    ]


def _exchange(n: int, words: int = 5_000) -> StoredExchange:
    exchange = store_turn(
        [[RetainedCall("fetch_url", {"url": f"https://example.invalid/{n}"}, "lorem " * words)]],
        f"t{n}",
    )
    assert exchange is not None
    return exchange


@pytest.fixture(autouse=True)
def _switches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Both switches on and a small limit, so a result of 6,000 tokens fills the history."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_short_versions", True)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 8_000)
    yield
    cancel_version_writer()


class _Store:
    """A stand-in for the database: ``_read`` and the guarded write."""

    def __init__(self, rows: list[dict[str, Any]], exchanges: list[StoredExchange]) -> None:
        self.rows, self.exchanges = rows, exchanges
        self.written: list[tuple[str, str, str]] = []

    async def read(self, _session_id: Any) -> tuple[list[dict[str, Any]], list[StoredExchange]]:
        return self.rows, self.exchanges

    def patch(self) -> Any:
        store = self

        class _Repo:
            def __init__(self, _db: Any) -> None:
                pass

            async def add_short_version(
                self, _sid: Any, trace_id: str, call_id: str, version: str
            ) -> bool:
                store.written.append((trace_id, call_id, version))
                return True

        class _Db:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_exc: Any) -> None:
                return None

        patcher = patch.multiple(
            tool_result_versions,
            _read=store.read,
            SessionRepository=_Repo,
            AsyncSessionLocal=lambda: _Db(),
        )
        return patcher


def _catalog_with_sub_agent(deployment: str) -> Any:
    """The real catalog with a local ``reader-model`` added, and ``sub_agent`` bound to ``deployment``."""
    from personal_agent.config.model_loader import load_model_config

    config = load_model_config()
    local_key = next(
        key
        for key, definition in config.models.items()
        if config.placement_of(key).value == "local" and not definition.input_cost_per_token
    )
    models = {**config.models, "reader-model": config.models[local_key]}
    roles = {
        **config.roles,
        "sub_agent": config.roles["sub_agent"].model_copy(update={"deployment": deployment}),
    }
    return config.model_copy(update={"models": models, "roles": roles})


async def _join() -> None:
    task = tool_result_versions._task
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
class TestWriterStarts:
    """The writer starts for a local primary only, with the switches on."""

    async def test_a_paid_primary_never_gets_a_writer_call(self) -> None:
        """No task, no client, no read of the table."""
        store = _Store(_rows(1), [_exchange(1)])
        factory = MagicMock()
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_PAID),
            patch("personal_agent.llm_client.factory.get_llm_client_for_key", factory),
        ):
            schedule_version_writer(_SESSION, "t1")
            assert tool_result_versions._task is None
            await asyncio.sleep(0)
        factory.assert_not_called()
        assert store.written == []

    async def test_a_reader_can_find_the_running_writer_of_a_turn(self) -> None:
        """FRE-2033: the early read waits for the writer of the answer, and only for that one."""
        store = _Store(_rows(1), [_exchange(1)])
        release = asyncio.Event()

        async def _slow(*_a: object, **_k: object) -> VersionReply:
            await release.wait()
            return VersionReply("price: 5", "stop", 20)

        reader = ActiveDeployment("local-reader", True, 131_072, 16_384)
        by_role = {"primary": _LOCAL, "sub_agent": reader}
        with (
            store.patch(),
            patch.object(
                tool_result_versions,
                "resolve_active_deployment",
                side_effect=lambda role="primary", **_kw: by_role[role],
            ),
            patch.object(tool_result_versions, "_model_call", return_value=_slow),
        ):
            assert tool_result_versions.running_version_writer("t1") is None
            schedule_version_writer(_SESSION, "t1")
            task = tool_result_versions.running_version_writer("t1")
            assert task is not None and not task.done()
            assert tool_result_versions.running_version_writer("other-turn") is None
            release.set()
            await _join()
        assert tool_result_versions.running_version_writer("t1") is None

    async def test_the_writer_takes_the_deployment_of_the_sub_agent_role(self) -> None:
        """FRE-2028: a local primary gates the start, and the role ``sub_agent`` names the model."""
        store = _Store(_rows(1), [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        reader = ActiveDeployment("local-reader", True, 131_072, 16_384)
        by_role = {"primary": _LOCAL, "sub_agent": reader}
        with (
            store.patch(),
            patch.object(
                tool_result_versions,
                "resolve_active_deployment",
                side_effect=lambda role="primary", **_kw: by_role[role],
            ),
            patch.object(tool_result_versions, "_model_call", return_value=call) as model_call,
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        model_call.assert_called_once_with("local-reader")
        assert [(t, v) for t, _, v in store.written] == [("t1", "price: 5")]

    @pytest.mark.parametrize(
        "primary,reader",
        [
            (_PAID, _LOCAL),
            (_LOCAL, _PAID),
            (_LOCAL, None),
            (None, _LOCAL),
        ],
        ids=["paid-primary", "paid-reader", "unresolved-reader", "unresolved-primary"],
    )
    async def test_a_paid_or_unresolved_primary_or_reader_starts_nothing(
        self, primary: ActiveDeployment | None, reader: ActiveDeployment | None
    ) -> None:
        """FRE-2028: both deployments must be local. No task, no client."""
        by_role = {"primary": primary, "sub_agent": reader}
        factory = MagicMock()
        with (
            patch.object(
                tool_result_versions,
                "resolve_active_deployment",
                side_effect=lambda role="primary", **_kw: by_role[role],
            ),
            patch("personal_agent.llm_client.factory.get_llm_client_for_key", factory),
        ):
            schedule_version_writer(_SESSION, "t1")
            assert tool_result_versions._task is None
        factory.assert_not_called()

    async def test_with_sub_agent_inherit_the_writer_calls_the_primary(self) -> None:
        """FRE-2028: the real resolver, a catalog whose ``sub_agent`` binds ``inherit``."""
        store = _Store(_rows(1), [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        config = _catalog_with_sub_agent("inherit")
        with (
            store.patch(),
            patch("personal_agent.config.model_loader.load_model_config", return_value=config),
            patch.object(tool_result_versions, "_model_call", return_value=call) as model_call,
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        model_call.assert_called_once_with(config.roles["primary"].deployment)

    async def test_with_sub_agent_bound_the_writer_calls_that_deployment_not_the_primary(
        self,
    ) -> None:
        """FRE-2028: the real resolver. The role names a deployment other than the primary."""
        store = _Store(_rows(1), [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        config = _catalog_with_sub_agent("reader-model")
        assert config.roles["primary"].deployment != "reader-model"
        with (
            store.patch(),
            patch("personal_agent.config.model_loader.load_model_config", return_value=config),
            patch.object(tool_result_versions, "_model_call", return_value=call) as model_call,
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        model_call.assert_called_once_with("reader-model")

    async def test_on_the_shipped_bindings_the_writer_calls_the_deployment_of_the_sub_agent(
        self,
    ) -> None:
        """FRE-2028, no patch on the resolver: the real files give the model of the role."""
        from personal_agent.config.model_loader import resolve_role_target

        store = _Store(_rows(1), [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        reader_key, _ = resolve_role_target("sub_agent")
        primary_key, _ = resolve_role_target("primary")
        with (
            store.patch(),
            patch.object(tool_result_versions, "_model_call", return_value=call) as model_call,
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        model_call.assert_called_once_with(reader_key)
        assert reader_key == "qwen4-35b-a3b" and primary_key == "muse-glimmer-1.5"

    async def test_on_the_shipped_bindings_a_paid_selection_starts_no_writer(self) -> None:
        """FRE-2028, no patch on the resolver: the gate reads the primary of the turn."""
        from personal_agent.config.selection import reset_current_selection, set_current_selection

        factory = MagicMock()
        token = set_current_selection({"primary": "claude_sonnet"})
        try:
            with patch("personal_agent.llm_client.factory.get_llm_client_for_key", factory):
                schedule_version_writer(_SESSION, "t1")
                assert tool_result_versions._task is None
        finally:
            reset_current_selection(token)
        factory.assert_not_called()

    async def test_an_unresolved_deployment_gets_no_writer(self) -> None:
        """A deployment that cannot be resolved reads as paid."""
        with patch.object(tool_result_versions, "resolve_active_deployment", return_value=None):
            schedule_version_writer(_SESSION, "t1")
        assert tool_result_versions._task is None

    @pytest.mark.parametrize("keep,short", [(False, True), (True, False)])
    async def test_a_switch_that_is_off_starts_nothing(
        self, monkeypatch: pytest.MonkeyPatch, keep: bool, short: bool
    ) -> None:
        """Both switches must be on."""
        monkeypatch.setattr(settings, "conversation_keep_tool_results", keep)
        monkeypatch.setattr(settings, "conversation_short_versions", short)
        resolver = MagicMock(return_value=_LOCAL)
        with patch.object(tool_result_versions, "resolve_active_deployment", resolver):
            schedule_version_writer(_SESSION, "t1")
        resolver.assert_not_called()
        assert tool_result_versions._task is None

    async def test_a_local_primary_gets_one_call_for_each_pending_result(self) -> None:
        """The writer reads the table, calls the model, and stores through the guarded write."""
        store = _Store(_rows(1) + _rows(2), [_exchange(1), _exchange(2)])
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call) as model_call,
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        model_call.assert_called_once_with("local-model")
        assert call.await_count == 2
        assert [(t, v) for t, _, v in store.written] == [("t1", "price: 5"), ("t2", "price: 5")]
        assert "question 1" in call.await_args_list[0].args[0]

    async def test_a_history_under_half_of_the_limit_starts_no_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing is evicted soon, so no version is needed yet."""
        monkeypatch.setattr(settings, "conversation_history_limit_tokens", 10**7)
        store = _Store(_rows(1), [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("x", "stop", 1))
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        call.assert_not_awaited()

    async def test_a_result_of_a_turn_that_left_the_history_is_not_written(self) -> None:
        """The writer skips the traces that the history dropped."""
        rows = [r for n in range(1, 121) for r in _rows(n)]
        exchanges = [_exchange(n, 1_000) for n in range(1, 121)]
        loaded = load_history(rows, exchanges, limit_tokens=8_000)
        assert loaded.dropped_traces
        store = _Store(rows, exchanges)
        call = AsyncMock(return_value=VersionReply("x", "stop", 1))
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        assert {t for t, _, _ in store.written}.isdisjoint(loaded.dropped_traces)


@pytest.mark.asyncio
class TestTheWriterSeesTheTurnThatJustEnded:
    """The plan sees a turn only at its answer row, so the writer waits for the row of its turn."""

    async def test_the_exchange_stored_then_the_answer_row_stored_then_the_plan_sees_the_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real order of a turn: exchange, writer start, answer row.

        Before the row, the history is the first turn alone, under half of the limit, and a plan
        would write nothing. The page of the new turn is what fills the history.
        """
        monkeypatch.setattr(tool_result_versions, "_ANSWER_POLL_SECONDS", 0.01)
        first, second = _exchange(1, 1_500), _exchange(2, 5_000)
        rows = _rows(1) + [{"role": "user", "content": "question 2", "trace_id": "t2"}]
        store = _Store(rows, [first, second])
        assert load_history(rows, [first, second], limit_tokens=8_000).estimated_tokens < 4_000
        call = AsyncMock(return_value=VersionReply("price: 5", "stop", 20))
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t2")
            await asyncio.sleep(0.05)
            assert call.await_count == 0, "the writer plans nothing before the answer row"
            rows.append({"role": "assistant", "content": "answer 2", "trace_id": "t2"})
            await _join()
        assert {t for t, _, _ in store.written} == {"t1", "t2"}

    async def test_a_turn_with_no_answer_row_in_time_writes_nothing_and_raises_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The next turn lists the work again."""
        monkeypatch.setattr(tool_result_versions, "_ANSWER_POLL_SECONDS", 0.01)
        monkeypatch.setattr(tool_result_versions, "_ANSWER_WAIT_SECONDS", 0.05)
        store = _Store(_rows(1)[:1], [_exchange(1)])
        call = AsyncMock(return_value=VersionReply("x", "stop", 1))
        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t1")
            await _join()
        call.assert_not_awaited()
        assert store.written == []

    async def test_a_fault_in_the_start_never_reaches_the_turn(self) -> None:
        """The start is an extra: it logs and returns."""
        with patch.object(
            tool_result_versions, "resolve_active_deployment", side_effect=RuntimeError("config")
        ):
            schedule_version_writer(_SESSION, "t1")
        assert tool_result_versions._task is None

    def test_the_save_does_not_start_the_writer_and_both_entries_start_it_at_their_end(
        self,
    ) -> None:
        """One function, called by both entries after the answer row is stored or on its way."""
        from personal_agent.service import app

        assert not hasattr(session_exchanges, "schedule_version_writer")
        stream = inspect.getsource(app._process_chat_stream_background)
        assert stream.index("schedule_version_writer(") > stream.rindex(
            "_append_assistant_directly()"
        )
        assert stream.index("schedule_version_writer(") > stream.index("save_turn_exchange(")
        chat = inspect.getsource(app._chat_impl)
        assert chat.index("schedule_version_writer(") > chat.index(
            "_pending_append_tasks[sid] = task"
        )
        assert chat.index("schedule_version_writer(") > chat.index("save_turn_exchange(")


@pytest.mark.asyncio
class TestNewTurnCancelsTheWriter:
    """A new turn cancels the writer, and the work stays in the table."""

    async def test_a_new_turn_cancels_the_call_and_the_work_stays(self) -> None:
        """The call stops, nothing is stored, and the next run lists the result again."""
        exchange = _exchange(1)
        store = _Store(_rows(1), [exchange])
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def call(_prompt: str) -> VersionReply:
            started.set()
            try:
                await asyncio.sleep(3_600)
            finally:
                stopped.set()
            return VersionReply("never", "stop", 1)

        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t1")
            task = tool_result_versions._task
            assert task is not None
            await asyncio.wait_for(started.wait(), 2)
            assert cancel_version_writer() is True
            await asyncio.wait_for(stopped.wait(), 2)
            with pytest.raises(asyncio.CancelledError):
                await task
        assert store.written == []
        assert [p.call_id for p in pending_results(store.rows, store.exchanges)] != []
        assert cancel_version_writer() is False

    async def test_a_second_schedule_replaces_the_first_writer(self) -> None:
        """One call at a time."""
        store = _Store(_rows(1), [_exchange(1)])
        started = asyncio.Event()

        async def call(_prompt: str) -> VersionReply:
            started.set()
            await asyncio.sleep(3_600)
            return VersionReply("never", "stop", 1)

        with (
            store.patch(),
            patch.object(tool_result_versions, "resolve_active_deployment", return_value=_LOCAL),
            patch.object(tool_result_versions, "_model_call", return_value=call),
        ):
            schedule_version_writer(_SESSION, "t1")
            first = tool_result_versions._task
            await asyncio.wait_for(started.wait(), 2)
            schedule_version_writer(_SESSION, "t1")
            second = tool_result_versions._task
            assert first is not second
            await asyncio.sleep(0)
            assert first is not None
            assert first.cancelled() or first.cancelling() > 0

    def test_both_entries_of_a_turn_cancel_the_writer_before_the_first_model_call(self) -> None:
        """The cancel is the first thing that a turn does, before the gateway runs a model."""
        from personal_agent.service import app

        for function in (app._chat_impl, app._process_chat_stream_background):
            source = inspect.getsource(function)
            assert "cancel_version_writer()" in source
            assert source.index("cancel_version_writer()") < source.index("run_gateway_pipeline")
            assert source.index("cancel_version_writer()") < source.index("handle_user_request")


@pytest.mark.asyncio
class TestTheCallToTheModel:
    """The call is a local call of the deployment of the role sub_agent, in mode worker, at background rank."""

    async def test_the_call_asks_for_the_worker_mode_background_rank_and_no_session(self) -> None:
        """No tool, no session header, no retry, the output limit of 2,000 tokens."""
        client = MagicMock()
        client.respond = AsyncMock(
            return_value={
                "content": "price: 5",
                "finish_reason": "stop",
                "usage": {"completion_tokens": 12},
            }
        )
        factory = MagicMock(return_value=client)
        with patch("personal_agent.llm_client.factory.get_llm_client_for_key", factory):
            call = tool_result_versions._model_call("local-model")
            reply = await call("the prompt")
        factory.assert_called_once_with("local-model", budget_role="main_inference", mode="worker")
        kwargs = client.respond.await_args.kwargs
        assert kwargs["priority"] is InferencePriority.BACKGROUND
        assert kwargs["role"] is ModelRole.SUB_AGENT
        assert kwargs["max_tokens"] == 2_000 and kwargs["max_retries"] == 0
        assert kwargs["tools"] is None and kwargs["system_prompt"] is None
        assert kwargs["messages"] == [{"role": "user", "content": "the prompt"}]
        assert kwargs["trace_ctx"].session_id is None
        assert reply == VersionReply("price: 5", "stop", 12)


# ---------------------------------------------------------------------------
# The doors of the service
# ---------------------------------------------------------------------------


class _FakeRepo:
    """Records what the service asks of the repository."""

    last: _FakeRepo | None = None

    def __init__(self, _db: Any) -> None:
        _FakeRepo.last = self
        self.exchanges: list[StoredExchange] = []
        self.list_args: list[dict[str, Any]] = []
        self.marks: list[dict[str, Any]] = []
        self.added: list[Any] = []

    async def list_tool_exchanges(self, _sid: Any, **kwargs: Any) -> list[StoredExchange]:
        self.list_args.append(kwargs)
        return list(_FakeRepo.supplied)

    supplied: list[StoredExchange] = []

    async def mark_tool_results_evicted(self, _sid: Any, marks: Any, **kwargs: Any) -> None:
        self.marks.append({"marks": tuple(marks), **kwargs})

    async def add_tool_exchange(self, _sid: Any, exchange: Any) -> None:
        self.added.append(exchange)


@pytest_asyncio.fixture
async def fake_db() -> AsyncIterator[type[_FakeRepo]]:
    """The service door with a recording repository and a local primary."""

    class _Db:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    _FakeRepo.supplied = []
    with (
        patch.object(session_exchanges, "SessionRepository", _FakeRepo),
        patch.object(session_exchanges, "AsyncSessionLocal", lambda: _Db()),
        patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL),
    ):
        yield _FakeRepo


@pytest.mark.asyncio
class TestSwitchOffIsToday:
    """With the switch off, no statement names the version column and the text is the old text."""

    async def test_the_load_asks_for_no_version_and_the_marks_name_no_column(
        self, monkeypatch: pytest.MonkeyPatch, fake_db: type[_FakeRepo]
    ) -> None:
        """The text that is sent is byte for byte the text that ``load_history`` builds alone."""
        monkeypatch.setattr(settings, "conversation_short_versions", False)
        monkeypatch.setattr(settings, "conversation_history_limit_tokens", 4_000)
        rows = _rows(1) + _rows(2)
        # The table holds a version, as after a time with the switch on. The switch off never
        # reads it: the repository is asked for the old shape only.
        stored = [_exchange(1), _exchange(2, 800)]
        fake_db.supplied = stored
        loaded = await session_exchanges.load_turn_history(_SESSION, rows, trace_id="t3")
        assert loaded is not None and loaded.newly_evicted
        repo = fake_db.last
        assert repo is not None
        assert repo.list_args == [{"with_versions": False}]
        assert repo.marks[0]["keep_versions"] is None
        alone = load_history(rows, stored, limit_tokens=settings.conversation_history_limit_tokens)
        assert loaded.messages == alone.messages

    async def test_a_save_with_the_switch_off_marks_with_no_version_column(
        self, monkeypatch: pytest.MonkeyPatch, fake_db: type[_FakeRepo]
    ) -> None:
        """The in-turn marks use the old statement."""
        monkeypatch.setattr(settings, "conversation_short_versions", False)
        await session_exchanges.save_turn_exchange(
            _SESSION,
            {
                "tool_rounds": [[RetainedCall("fetch_url", {"url": "u"}, "lorem " * 3_000)]],
                "evicted_results": [("t0", "c0")],
            },
            trace_id="t1",
        )
        repo = fake_db.last
        assert repo is not None and repo.marks == [
            {"marks": (("t0", "c0"),), "keep_versions": None}
        ]


@pytest.mark.asyncio
class TestSwitchOn:
    """With the switch on, the load reads the versions and the marks decide their fate."""

    async def test_the_load_reads_the_versions_and_keeps_the_versions_that_it_showed(
        self, monkeypatch: pytest.MonkeyPatch, fake_db: type[_FakeRepo]
    ) -> None:
        """The mark of a result that showed its version keeps it."""
        monkeypatch.setattr(settings, "conversation_history_limit_tokens", 4_000)
        old = _exchange(1)
        call_id = next(m["tool_call_id"] for m in old.body if m["role"] == "tool")
        with_version = StoredExchange(
            old.trace_id, old.messages, old.tokens, versions={call_id: "price: 5"}
        )
        fake_db.supplied = [with_version, _exchange(2, 800)]
        loaded = await session_exchanges.load_turn_history(
            _SESSION, _rows(1) + _rows(2), trace_id="t3"
        )
        assert loaded is not None
        assert any(
            m["content"].startswith(EVICTED_PREFIX) for m in loaded.messages if m["role"] == "tool"
        )
        repo = fake_db.last
        assert repo is not None
        assert repo.list_args == [{"with_versions": True}]
        assert repo.marks[0]["keep_versions"] == (("t1", call_id),)

    async def test_the_in_turn_marks_drop_the_versions(self, fake_db: type[_FakeRepo]) -> None:
        """The compaction of a turn shows the one line, so its mark keeps no version."""
        await session_exchanges.save_turn_exchange(
            _SESSION, {"evicted_results": [("t0", "c0")]}, trace_id="t1"
        )
        repo = fake_db.last
        assert repo is not None and repo.marks == [{"marks": (("t0", "c0"),), "keep_versions": ()}]
