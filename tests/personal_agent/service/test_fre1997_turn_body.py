"""FRE-1997 (stage 1) — the chat turn body, for a turn that the server started with waiting messages.

The body is run through the request-task registry with its collaborators replaced (the pattern of
``tests/test_service/test_chat_stream_request_completed.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from personal_agent.config import settings
from personal_agent.events.bus import NoOpBus, get_event_bus, set_global_event_bus
from personal_agent.service import app as app_module
from tests._helpers.request_tasks import run_turn, spawn_turn

_USER_ID = uuid4()


@asynccontextmanager
async def _fake_db(_db: MagicMock) -> AsyncIterator[MagicMock]:
    yield _db


@pytest.fixture(autouse=True)
def _isolation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    original = get_event_bus()
    set_global_event_bus(NoOpBus())
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )
    yield
    set_global_event_bus(original)


def _orchestrator(reply: dict[str, Any]) -> MagicMock:
    session_manager = MagicMock()
    session_manager.get_session.return_value = None
    orchestrator = MagicMock()
    orchestrator.session_manager = session_manager
    orchestrator.handle_user_request = AsyncMock(return_value=reply)
    return orchestrator


class _Harness:
    """Patches around one run of the turn body, and what they saw."""

    def __init__(self, reply: dict[str, Any], append_error: Exception | None = None) -> None:
        self.reply = reply
        self.append_error = append_error
        self.announce = AsyncMock()
        self.revert = AsyncMock(return_value=2)
        self.snapshot = AsyncMock()
        self.settle = AsyncMock()
        self.repo = MagicMock()

    async def run(self, **kwargs: Any) -> None:
        """Run."""
        session_id = uuid4()
        session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
        self.repo.get = AsyncMock(return_value=session)

        async def append(_sid: Any, message: dict[str, Any]) -> None:
            """Append."""
            if self.append_error is not None and message.get("role") == "user":
                raise self.append_error

        self.repo.append_message = AsyncMock(side_effect=append)
        with (
            patch(
                "personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])
            ),
            patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
            patch("personal_agent.transport.agui.transport._push_event", new=AsyncMock()),
            patch("personal_agent.transport.agui.transport.emit_queue_turn_started", self.announce),
            patch(
                "personal_agent.orchestrator.Orchestrator", return_value=_orchestrator(self.reply)
            ),
            patch("personal_agent.service.app.SessionRepository", return_value=self.repo),
            patch("personal_agent.service.app.AsyncSessionLocal") as local,
            patch.object(app_module, "list_open", AsyncMock(return_value=[])),
            patch.object(app_module, "revert_claim", self.revert),
            patch.object(app_module, "snapshot_to_client", self.snapshot),
            patch.object(app_module, "_settle_queue_at_turn_end", self.settle),
        ):
            local.side_effect = lambda: _fake_db(MagicMock())
            await run_turn(
                session_id=str(session_id),
                user_id=_USER_ID,
                trace_id=uuid4().hex,
                **kwargs,
            )


@pytest.mark.asyncio
async def test_a_queued_turn_tells_the_client_its_user_message_and_the_ids_it_took() -> None:
    """A queued turn tells the client its user message and the ids it took."""
    harness = _Harness({"reply": "done"})
    await harness.run(message="first\n\nsecond", queued_message_ids=("m1", "m2"))
    harness.announce.assert_awaited_once()
    kwargs = harness.announce.await_args.kwargs
    assert kwargs["text"] == "first\n\nsecond"
    assert list(kwargs["message_ids"]) == ["m1", "m2"]
    harness.revert.assert_not_awaited()  # the message was stored, so nothing goes back to drafts


@pytest.mark.asyncio
async def test_an_ordinary_turn_announces_nothing() -> None:
    """An ordinary turn announces nothing."""
    harness = _Harness({"reply": "done"})
    await harness.run(message="hello")
    harness.announce.assert_not_awaited()
    harness.revert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_queued_turn_that_cannot_store_its_message_gives_the_rows_back_as_drafts() -> None:
    """A queued turn that cannot store its message gives the rows back as drafts."""
    harness = _Harness({"reply": "done"}, append_error=RuntimeError("database down"))
    await harness.run(message="lost?", queued_message_ids=("m1",))
    harness.revert.assert_awaited_once()
    harness.snapshot.assert_awaited_once()  # the client is told, so that it shows the drafts
    harness.announce.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_end_of_every_turn_hands_its_facts_to_the_queue() -> None:
    """The end of every turn hands its facts to the queue."""
    harness = _Harness({"reply": "sorry", "error_category": "provider_error"})
    await harness.run(message="hello")
    harness.settle.assert_awaited_once()
    kwargs = harness.settle.await_args.kwargs
    assert kwargs["error_category"] == "provider_error"
    assert kwargs["launch"].user_id == _USER_ID
    assert kwargs["launch"].client_timezone is None  # a position or a zone is never invented


@pytest.mark.asyncio
async def test_a_turn_that_failed_hands_over_an_unclean_outcome() -> None:
    """A turn that failed hands over an unclean outcome."""
    harness = _Harness({"reply": "x"})
    harness.append_error = RuntimeError("boom")
    await harness.run(message="hello")
    assert harness.settle.await_args.kwargs["outcome_clean"] is False


def test_the_switch_is_off_by_default() -> None:
    """The switch is off by default."""
    assert type(settings).model_fields["queued_messages_enabled"].default is False


# ── The whole chain with the real registry: turn, settle, start, second turn ─────────────


@pytest.mark.asyncio
async def test_a_turn_that_ends_well_starts_the_next_turn_through_the_real_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real turn body, real settle, real starter, real registry. Only the store and the model are fake."""
    import asyncio

    import structlog.contextvars
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider

    from personal_agent.service import queued_messages as queue
    from personal_agent.service.request_tasks import get_request_task_registry
    from personal_agent.transport.agui.live_stream import current_answer_stream

    tracer = TracerProvider().get_tracer("test")
    monkeypatch.setattr("personal_agent.telemetry.spans.get_tracer", lambda: tracer)
    monkeypatch.setattr(settings, "queued_messages_enabled", True)
    queue._open_marks.clear()

    session_id = uuid4()
    sid = str(session_id)
    waiting = [
        queue.QueuedMessage(
            id=f"m{n}",
            seq=n,
            client_msg_id=f"client-{n}",
            content=f"thought {n}",
            attachments=(),
            state="waiting",
            created_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
        for n in (1, 2)
    ]
    store = {"waiting": list(waiting), "claims": []}

    async def count_waiting(_s: Any, _u: Any) -> int:
        """Count waiting."""
        return len(store["waiting"])

    async def claim_waiting(_s: Any, _u: Any, trace_id: str) -> list[Any]:
        """Claim waiting."""
        taken, store["waiting"] = list(store["waiting"]), []
        store["claims"].append(trace_id)
        return taken

    async def no_pending(_s: Any) -> bool:
        """No pending."""
        return False

    async def no_items(_s: Any, _u: Any) -> list[Any]:
        """No items."""
        return []

    monkeypatch.setattr(queue, "count_waiting", count_waiting)
    monkeypatch.setattr(queue, "has_pending_state", no_pending)
    monkeypatch.setattr(queue, "list_open", no_items)
    monkeypatch.setattr(app_module, "list_open", no_items)
    monkeypatch.setattr(app_module, "claim_waiting", claim_waiting)
    monkeypatch.setattr(
        app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_effort", AsyncMock(return_value=("standard", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_visibility", AsyncMock(return_value="private")
    )

    seen: list[dict[str, Any]] = []

    async def handle_user_request(**kwargs: Any) -> dict[str, Any]:
        """Handle user request."""
        seen.append(
            {
                "span_trace": format(
                    otel_trace.get_current_span().get_span_context().trace_id, "032x"
                ),
                "log_context": dict(structlog.contextvars.get_contextvars()),
                "answer_stream": current_answer_stream(),
                "message": kwargs.get("user_message") or kwargs.get("message"),
            }
        )
        return {"reply": "done"}

    orchestrator = _orchestrator({"reply": "done"})
    orchestrator.handle_user_request = AsyncMock(side_effect=handle_user_request)
    repo = MagicMock()
    repo.get = AsyncMock(
        return_value=SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    )
    appended: list[dict[str, Any]] = []

    async def append(_sid: Any, message: dict[str, Any]) -> None:
        """Append."""
        appended.append(message)

    repo.append_message = AsyncMock(side_effect=append)

    first_trace = uuid4().hex
    queue.mark_open(sid, first_trace)  # what /chat/stream does before it spawns the first turn
    with (
        patch("personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])),
        patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
        patch("personal_agent.transport.agui.transport._push_event", new=AsyncMock()),
        patch("personal_agent.transport.agui.transport.emit_queue_turn_started", new=AsyncMock()),
        patch("personal_agent.orchestrator.Orchestrator", return_value=orchestrator),
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch("personal_agent.service.app.AsyncSessionLocal") as local,
    ):
        local.side_effect = lambda: _fake_db(MagicMock())
        # The first turn runs under the span of its request, as a real turn does.
        with tracer.start_as_current_span("old request"):
            first = await run_turn(
                session_id=sid, user_id=_USER_ID, trace_id=first_trace, message="first request"
            )
        registry = get_request_task_registry()
        second = next(
            r for r in registry.records() if r.session_id == sid and r.trace_id != first_trace
        )
        assert second.task is not None
        await second.task
        await asyncio.sleep(0)  # let the second turn's own end settle

    assert first.outcome is None  # the first turn ended clean
    assert second.trace_id != first_trace
    assert store["claims"] == [second.trace_id]  # one claim, under the id of the second turn
    # The second turn ran with the joined text, under its own trace id, as its own user message.
    assert [m["content"] for m in appended if m["role"] == "user"] == [
        "first request",
        "thought 1\n\nthought 2",
    ]
    assert (
        appended[-2]["trace_id"] == second.trace_id or appended[-1]["trace_id"] == second.trace_id
    )
    assert len(seen) == 2
    first_seen, second_seen = seen
    assert second_seen["span_trace"] == second.trace_id  # its own span, not the first turn's
    assert first_seen["span_trace"] != second_seen["span_trace"]
    # The second turn does not inherit what the first bound.
    assert second_seen["log_context"].get("trace_id") != first_trace
    assert (
        second_seen["answer_stream"] is None
        or second_seen["answer_stream"] is not first_seen["answer_stream"]
    )
    # Nothing waited when the second turn ended: it did not chain, and the session is closed.
    assert len(seen) == 2
    assert not [r for r in registry.records() if r.session_id == sid]
    assert sid not in queue._open_marks


# ── A turn that is cancelled does not count as "ended well" ──────────────────────────────


class _Blocked:
    """A turn that waits inside the model call until the test cancels it, with two waiting messages."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        from personal_agent.service import queued_messages as queue

        self.queue = queue
        self.sid = str(uuid4())
        self.entered = asyncio.Event()
        self.waiting = 2
        self.held = 0
        self.claims: list[str] = []
        self.notified: list[int] = []
        monkeypatch.setattr(settings, "queued_messages_enabled", True)
        queue._open_marks.clear()

        async def count_waiting(_s: Any, _u: Any) -> int:
            """Count waiting."""
            return self.waiting

        async def hold_waiting(_s: Any, _u: Any) -> int:
            """Hold waiting."""
            self.held, self.waiting = self.waiting, 0
            return self.held

        async def list_open(_s: Any, _u: Any) -> list[Any]:
            """List open."""
            return [object()] * self.held

        async def claim_waiting(_s: Any, _u: Any, trace_id: str) -> list[Any]:
            """Claim waiting."""
            self.claims.append(trace_id)
            return []

        async def no_pending(_s: Any) -> bool:
            """No pending."""
            return False

        async def notify(_sid: str, items: Any) -> None:
            """Notify."""
            self.notified.append(len(items))

        monkeypatch.setattr(queue, "count_waiting", count_waiting)
        monkeypatch.setattr(queue, "hold_waiting", hold_waiting)
        monkeypatch.setattr(queue, "list_open", list_open)
        monkeypatch.setattr(queue, "has_pending_state", no_pending)
        monkeypatch.setattr(queue, "snapshot_to_client", notify)
        monkeypatch.setattr(
            queue.end_of_turn,
            "__kwdefaults__",
            {**(queue.end_of_turn.__kwdefaults__ or {}), "notify": notify},
        )
        monkeypatch.setattr(app_module, "claim_waiting", claim_waiting)
        monkeypatch.setattr(
            app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
        )
        monkeypatch.setattr(
            app_module, "_resolve_session_effort", AsyncMock(return_value=("standard", "default"))
        )
        monkeypatch.setattr(
            app_module, "_resolve_session_visibility", AsyncMock(return_value="private")
        )

        async def model_call(**_kwargs: Any) -> dict[str, Any]:
            """Model call."""
            self.entered.set()
            await asyncio.Event().wait()  # never ends by itself
            return {"reply": "unreachable"}

        orchestrator = _orchestrator({"reply": "x"})
        orchestrator.handle_user_request = AsyncMock(side_effect=model_call)
        repo = MagicMock()
        repo.get = AsyncMock(
            return_value=SimpleNamespace(
                session_id=UUID(self.sid), messages=[], execution_profile="local"
            )
        )
        repo.append_message = AsyncMock(return_value=None)
        self.patches = (
            patch(
                "personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])
            ),
            patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
            patch("personal_agent.transport.agui.transport._push_event", new=AsyncMock()),
            patch("personal_agent.orchestrator.Orchestrator", return_value=orchestrator),
            patch("personal_agent.service.app.SessionRepository", return_value=repo),
            patch("personal_agent.service.app.AsyncSessionLocal"),
        )

    def __enter__(self) -> "_Blocked":
        entered = [p.__enter__() for p in self.patches]
        entered[-1].side_effect = lambda: _fake_db(MagicMock())
        return self

    def __exit__(self, *exc: object) -> None:
        for p in reversed(self.patches):
            p.__exit__(None, None, None)

    def assert_gave_drafts(self) -> None:
        """Assert gave drafts."""
        from personal_agent.service.request_tasks import get_request_task_registry

        assert self.held == 2, "the two waiting messages become drafts"
        assert self.claims == [], "no turn was started"
        assert self.notified == [2], "the client is told, so that it shows the drafts"
        assert self.sid not in self.queue._open_marks
        assert not [r for r in get_request_task_registry().records() if r.session_id == self.sid]


@pytest.mark.asyncio
async def test_a_cancelled_turn_gives_the_waiting_messages_back_as_drafts_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop and a cancel leave no stamp on the record. They still must not start the next turn."""
    import asyncio
    import contextlib

    blocked = _Blocked(monkeypatch)
    with blocked:
        first_trace = uuid4().hex
        blocked.queue.mark_open(blocked.sid, first_trace)
        record = spawn_turn(
            session_id=blocked.sid, user_id=_USER_ID, trace_id=first_trace, message="long task"
        )
        await asyncio.wait_for(blocked.entered.wait(), 5)
        assert record.task is not None
        record.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await record.task
        await asyncio.sleep(0)
    assert record.outcome is None or record.outcome == "cancelled"  # no "failed" stamp: the trap
    blocked.assert_gave_drafts()


@pytest.mark.asyncio
async def test_a_gateway_shutdown_gives_the_waiting_messages_back_as_drafts_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shutdown of the registry cancels the live turns. None of them may start a turn."""
    import asyncio

    from personal_agent.service.request_tasks import get_request_task_registry

    blocked = _Blocked(monkeypatch)
    with blocked:
        first_trace = uuid4().hex
        blocked.queue.mark_open(blocked.sid, first_trace)
        spawn_turn(
            session_id=blocked.sid, user_id=_USER_ID, trace_id=first_trace, message="long task"
        )
        await asyncio.wait_for(blocked.entered.wait(), 5)
        await get_request_task_registry().shutdown()
        await asyncio.sleep(0)
    blocked.assert_gave_drafts()
