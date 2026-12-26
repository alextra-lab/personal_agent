"""FRE-1997 (stage 1) — the rules of the queue for messages sent while a turn runs, with no database.

The store is replaced by fakes where a test needs it. The same rules run on real rows in
``test_fre1997_queue_db.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from personal_agent.config import settings
from personal_agent.service import app as app_module
from personal_agent.service import queued_messages as queue
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.transport.agui import turn_hold

_USER = RequestUser(user_id=uuid4(), email="test@example.com")
_NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def _msg(seq: int, text: str, attachments: Sequence[dict[str, object]] = ()) -> queue.QueuedMessage:
    return queue.QueuedMessage(
        id=str(uuid4()),
        seq=seq,
        client_msg_id=f"client-{seq}",
        content=text,
        attachments=tuple(attachments),
        state="waiting",
        created_at=_NOW,
    )


@pytest.fixture(autouse=True)
def _clean_marks() -> Iterator[None]:
    queue._open_marks.clear()
    yield
    queue._open_marks.clear()


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enabled."""
    monkeypatch.setattr(settings, "queued_messages_enabled", True)


# ── The decision at the end of a turn ───────────────────────────────────────

_GOOD = queue.TurnEnd(
    outcome_clean=True,
    error_category=None,
    event_types=frozenset({"TEXT_DELTA", "DONE"}),
    stopped=False,
    card_unanswered=False,
)


def test_a_turn_that_ended_well_allows_the_next_turn() -> None:
    """A turn that ended well allows the next turn."""
    assert queue.auto_start_allowed(_GOOD)


@pytest.mark.parametrize(
    "end",
    [
        replace(_GOOD, outcome_clean=False),
        replace(_GOOD, error_category="provider_error"),
        replace(_GOOD, event_types=frozenset({"CANCELLED"})),
        replace(_GOOD, event_types=frozenset({"RUN_ERROR"})),
        replace(_GOOD, event_types=frozenset({"INTERRUPT"})),
        replace(_GOOD, stopped=True),
        replace(_GOOD, card_unanswered=True),
        replace(_GOOD, pending_state=True),
    ],
    ids=[
        "failed_or_timed_out",
        "classified_error",
        "cancelled_event",
        "run_error_event",
        "interrupt_event",
        "stop_pressed",
        "card_unanswered",
        "pending_question_stored",
    ],
)
def test_every_other_ending_keeps_the_messages_as_drafts(end: queue.TurnEnd) -> None:
    """Every other ending keeps the messages as drafts."""
    assert not queue.auto_start_allowed(end)


@pytest.mark.asyncio
async def test_a_stop_pressed_during_the_turn_is_seen_at_its_end_and_not_after_it() -> None:
    """A stop pressed during the turn is seen at its end and not after it."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    turn_hold.note_stop("s-stop")
    assert turn_hold.stopped_since("s-stop", started)
    # A later turn starts after the Stop: the Stop of the earlier turn does not hold it.
    await asyncio.sleep(0.01)
    assert not turn_hold.stopped_since("s-stop", loop.time())
    assert not turn_hold.stopped_since("never-stopped", started)


@pytest.mark.asyncio
async def test_an_unanswered_card_is_a_fact_of_its_turn_only() -> None:
    """An unanswered card is a fact of its turn only."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    turn_hold.note_card_unanswered("s-card")
    assert turn_hold.card_unanswered_since("s-card", started)
    await asyncio.sleep(0.01)
    assert not turn_hold.card_unanswered_since("s-card", loop.time())


# ── One user message for all waiting messages ───────────────────────────────


def test_waiting_messages_join_oldest_first_with_a_blank_line() -> None:
    """Waiting messages join oldest first with a blank line."""
    newer, older = _msg(7, "second thought"), _msg(3, "first thought")
    assert queue.joined_text([newer, older]) == "first thought\n\nsecond thought"


def test_attachments_join_in_order_and_an_upload_appears_once() -> None:
    """Attachments join in order and an upload appears once."""
    a = {"artifact_id": "a1", "content_type": "text/plain", "title": "a"}
    b = {"artifact_id": "b1", "content_type": "text/plain", "title": "b"}
    merged = queue.merged_attachments([_msg(2, "x", [b, a]), _msg(1, "y", [a])])
    assert [m["artifact_id"] for m in merged] == ["a1", "b1"]


# ── The mark that says a turn holds the session ─────────────────────────────


def test_a_second_turn_cannot_take_a_session_that_a_live_turn_holds() -> None:
    """A second turn cannot take a session that a live turn holds."""
    live = {"t1"}
    assert queue.try_open("s", "t1", alive=live.__contains__)
    assert not queue.try_open(
        "s", "t2", alive=live.__contains__
    )  # two turns on one session: refused
    assert queue.is_open("s", alive=live.__contains__)


def test_a_mark_of_a_turn_with_no_record_is_stale_and_does_not_lock_the_session() -> None:
    """A mark of a turn with no record is stale and does not lock the session."""
    assert queue.try_open("s", "dead", alive=lambda _t: False) is True
    assert queue.is_open("s", alive=lambda _t: False) is False
    assert queue.try_open("s", "t2", alive=lambda _t: True)


def test_close_mark_clears_only_the_mark_of_the_turn_that_gives_up() -> None:
    """Close mark clears only the mark of the turn that gives up."""
    queue.try_open("s", "t1", alive=lambda _t: True)
    queue.mark_open("s", "t2")  # the mark moved to the turn that the first one started
    queue.close_mark("s", "t1")
    assert queue.is_open("s", alive=lambda _t: True)
    queue.close_mark("s", "t2")
    assert not queue.is_open("s", alive=lambda _t: True)


def test_a_reserve_holds_the_session_until_it_is_closed() -> None:
    """A reserve holds the session until it is closed."""
    token = queue.reserve("s")
    assert token is not None
    assert queue.reserve("s") is None
    assert queue.is_open("s")  # a reserve needs no registry record
    queue.close_mark("s", token)
    assert queue.reserve("s") is not None


# ── The end of a turn, with the store replaced ──────────────────────────────


class _Store:
    """Records what the end of a turn did to the rows."""

    def __init__(self, waiting: int, pending: bool = False) -> None:
        self.waiting = waiting
        self.pending = pending
        self.held = 0
        self.notified: list[int] = []
        self.starts = 0

    def apply(self, mp: pytest.MonkeyPatch) -> None:
        """Apply."""

        async def count_waiting(_s: UUID, _u: UUID) -> int:
            """Count waiting."""
            return self.waiting

        async def hold_waiting(_s: UUID, _u: UUID) -> int:
            """Hold waiting."""
            self.held, self.waiting = self.waiting, 0
            return self.held

        async def list_open(_s: UUID, _u: UUID) -> list[queue.QueuedMessage]:
            """List open."""
            return [_msg(i, "x") for i in range(self.held)]

        async def has_pending_state(_s: UUID) -> bool:
            """Has pending state."""
            return self.pending

        mp.setattr(queue, "count_waiting", count_waiting)
        mp.setattr(queue, "hold_waiting", hold_waiting)
        mp.setattr(queue, "list_open", list_open)
        mp.setattr(queue, "has_pending_state", has_pending_state)

    async def notify(self, _sid: str, items: Sequence[queue.QueuedMessage]) -> None:
        """Notify."""
        self.notified.append(len(items))

    async def starter(self, _launch: queue.TurnLaunch) -> str | None:
        """Starter."""
        self.starts += 1
        return "next-turn" if self.waiting else None


def _launch(session_id: str) -> queue.TurnLaunch:
    return queue.TurnLaunch(
        session_id=session_id,
        user_id=_USER.user_id,
        user_email=_USER.email,
        user_display_name=None,
        probe_turn=False,
        client_timezone=None,
    )


async def _end(
    store: _Store, mp: pytest.MonkeyPatch, end: queue.TurnEnd, sid: str | None = None
) -> tuple[queue.EndOfTurn, str]:
    sid = sid or str(uuid4())
    store.apply(mp)
    queue.try_open(sid, "old", alive=lambda _t: True)
    result = await queue.end_of_turn(
        launch=_launch(sid), trace_id="old", end=end, starter=store.starter, notify=store.notify
    )
    return result, sid


@pytest.mark.asyncio
async def test_a_turn_that_ended_well_starts_the_next_one_and_keeps_the_session_open(
    enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that ended well starts the next one and keeps the session open."""
    store = _Store(waiting=2)
    result, sid = await _end(store, monkeypatch, _GOOD)
    assert result == queue.EndOfTurn("started", trace_id="next-turn")
    assert store.starts == 1 and store.held == 0
    assert queue._open_marks[sid] == "next-turn"  # a send now queues. It does not start a turn.


@pytest.mark.asyncio
async def test_with_nothing_waiting_the_session_closes_and_no_turn_starts(
    enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing waiting the session closes and no turn starts."""
    store = _Store(waiting=0)
    result, sid = await _end(store, monkeypatch, _GOOD)
    assert result.action == "idle" and store.starts == 0
    assert sid not in queue._open_marks  # the next send is an ordinary send


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end",
    [
        replace(_GOOD, stopped=True),
        replace(_GOOD, outcome_clean=False),
        replace(_GOOD, error_category="provider_error"),
        replace(_GOOD, card_unanswered=True),
        replace(_GOOD, event_types=frozenset({"CANCELLED"})),
    ],
    ids=["stop", "failed", "error", "card", "cancelled"],
)
async def test_after_stop_error_or_open_card_the_messages_become_drafts_and_no_turn_starts(
    enabled: None, monkeypatch: pytest.MonkeyPatch, end: queue.TurnEnd
) -> None:
    """After stop error or open card the messages become drafts and no turn starts."""
    store = _Store(waiting=3)
    result, sid = await _end(store, monkeypatch, end)
    assert result.action == "held" and result.held == 3
    assert store.starts == 0
    assert store.notified == [3]  # the client is told, so that it shows the button
    assert sid not in queue._open_marks


@pytest.mark.asyncio
async def test_a_stored_question_turns_waiting_messages_into_drafts(
    enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting message must never answer a question (a pending confirmation of the session)."""
    store = _Store(waiting=1, pending=True)
    result, _ = await _end(store, monkeypatch, _GOOD)
    assert result.action == "held" and store.starts == 0


@pytest.mark.asyncio
async def test_a_start_that_fails_gives_the_messages_back_as_drafts(
    enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that fails gives the messages back as drafts."""
    store = _Store(waiting=2)

    async def broken(_launch: queue.TurnLaunch) -> str | None:
        """Broken."""
        raise RuntimeError("spawn failed")

    store.apply(monkeypatch)
    sid = str(uuid4())
    queue.try_open(sid, "old", alive=lambda _t: True)
    result = await queue.end_of_turn(
        launch=_launch(sid), trace_id="old", end=_GOOD, starter=broken, notify=store.notify
    )
    assert result.action == "failed" and result.held == 2
    assert sid not in queue._open_marks


@pytest.mark.asyncio
async def test_with_the_switch_off_nothing_is_read_and_the_mark_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the switch off nothing is read and the mark is cleared."""
    monkeypatch.setattr(settings, "queued_messages_enabled", False)
    store = _Store(waiting=5)
    result, sid = await _end(store, monkeypatch, _GOOD)
    assert result.action == "off" and store.starts == 0 and store.held == 0
    assert sid not in queue._open_marks


# ── The route /chat/stream: two turns on one session ────────────────────────


def _client() -> TestClient:
    return TestClient(app_module.app, raise_server_exceptions=False)


@pytest.fixture
def stream_stubs() -> Iterator[dict[str, Any]]:
    """Stub everything behind the guard of /chat/stream and count the turns it spawns."""
    spawned: list[str] = []
    registry = MagicMock()

    def _spawn(_coro: Any, *, trace_id: str, session_id: str) -> None:
        _coro.close()
        spawned.append(trace_id)
        registry.live.add(trace_id)

    registry.live = set()
    registry.spawn = _spawn
    registry.get = lambda trace_id: trace_id if trace_id in registry.live else None
    dedup = MagicMock()
    dedup.check_and_record.return_value = SimpleNamespace(is_duplicate=False)
    app_module.app.dependency_overrides[get_request_user] = lambda: _USER
    with (
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(queue, "get_request_task_registry", return_value=registry),
        patch.object(app_module, "get_deduplicator", return_value=dedup),
        patch.object(
            app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
        ),
        patch.object(
            app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
        ),
        patch.object(app_module, "_resolve_session_visibility", AsyncMock(return_value="private")),
    ):
        yield {"spawned": spawned, "dedup": dedup, "registry": registry}
    app_module.app.dependency_overrides.pop(get_request_user, None)


def test_with_the_queue_on_a_second_send_during_a_turn_is_refused_with_409(
    enabled: None, stream_stubs: dict[str, Any]
) -> None:
    """With the queue on a second send during a turn is refused with 409."""
    sid = str(uuid4())
    first = _client().post("/chat/stream", data={"message": "one", "session_id": sid})
    second = _client().post("/chat/stream", data={"message": "two", "session_id": sid})
    assert first.status_code == 200
    assert second.status_code == 409 and second.json()["detail"] == "turn_running"
    assert len(stream_stubs["spawned"]) == 1  # exactly one turn on the session
    stream_stubs["dedup"].release.assert_called()  # the refused send leaves no dedup entry behind


def test_a_send_after_the_turn_closed_the_session_starts_a_turn(
    enabled: None, stream_stubs: dict[str, Any]
) -> None:
    """A send after the turn closed the session starts a turn."""
    sid = str(uuid4())
    assert (
        _client().post("/chat/stream", data={"message": "one", "session_id": sid}).status_code
        == 200
    )
    queue.close_mark(sid, stream_stubs["spawned"][0])  # the end of the turn
    assert (
        _client().post("/chat/stream", data={"message": "two", "session_id": sid}).status_code
        == 200
    )
    assert len(stream_stubs["spawned"]) == 2


def test_with_the_queue_off_two_sends_both_start_a_turn_as_before(
    monkeypatch: pytest.MonkeyPatch, stream_stubs: dict[str, Any]
) -> None:
    """With the queue off two sends both start a turn as before."""
    monkeypatch.setattr(settings, "queued_messages_enabled", False)
    sid = str(uuid4())
    for text in ("one", "two"):
        assert (
            _client().post("/chat/stream", data={"message": text, "session_id": sid}).status_code
            == 200
        )
    assert len(stream_stubs["spawned"]) == 2
    assert queue._open_marks == {}


# ── The turn that the server starts: its own trace id and span ──────────────


@pytest.mark.asyncio
async def test_the_started_turn_has_its_own_trace_id_in_the_claim_the_record_and_the_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The span, the registry record and the claim carry one id, and it is not the old turn's."""
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider()
    tracer = provider.get_tracer("test")
    monkeypatch.setattr("personal_agent.telemetry.spans.get_tracer", lambda: tracer)

    claimed: dict[str, str] = {}
    seen: dict[str, str] = {}
    spawned: dict[str, str] = {}

    async def claim(_s: UUID, _u: UUID, trace_id: str) -> list[queue.QueuedMessage]:
        """Claim."""
        claimed["trace"] = trace_id
        return [_msg(1, "a"), _msg(2, "b")]

    async def body(**kwargs: Any) -> None:
        """Body."""
        span_ctx = otel_trace.get_current_span().get_span_context()
        seen["span_trace"] = format(span_ctx.trace_id, "032x")
        seen["message"] = kwargs["message"]
        seen["ids"] = ",".join(kwargs["queued_message_ids"])

    registry = MagicMock()
    registry.spawn = lambda coro, *, trace_id, session_id: (
        spawned.update(trace=trace_id) or (asyncio.get_running_loop().create_task(coro))
    )
    monkeypatch.setattr(app_module, "claim_waiting", claim)
    monkeypatch.setattr(app_module, "_process_chat_stream_background", body)
    monkeypatch.setattr(app_module, "get_request_task_registry", lambda: registry)
    monkeypatch.setattr(
        app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_visibility", AsyncMock(return_value="private")
    )

    # The ending turn runs inside a span of its own request. The new turn must not inherit it.
    with tracer.start_as_current_span("old request") as old:
        old_trace = format(old.get_span_context().trace_id, "032x")
        new_trace = await app_module._start_queued_turn(_launch(str(uuid4())))
    await asyncio.sleep(0)

    assert new_trace is not None and new_trace != old_trace
    assert claimed["trace"] == spawned["trace"] == new_trace == seen["span_trace"]
    assert seen["message"] == "a\n\nb"  # one user message for all waiting messages
    assert len(seen["ids"].split(",")) == 2


@pytest.mark.asyncio
async def test_two_sends_at_the_same_moment_start_one_turn_even_when_the_selection_lookup_waits(
    enabled: None, stream_stubs: dict[str, Any]
) -> None:
    """The guard and the spawn have no await between them, so two requests cannot both pass."""
    import httpx

    async def slow_selection(*_a: Any, **_k: Any) -> tuple[str, str]:
        """Slow selection."""
        await asyncio.sleep(0.05)
        return ("sel", "default")

    sid = str(uuid4())
    with patch.object(app_module, "_resolve_session_selection", slow_selection):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_module.app), base_url="http://test"
        ) as client:
            answers = await asyncio.gather(
                *(
                    client.post("/chat/stream", data={"message": f"m{n}", "session_id": sid})
                    for n in range(3)
                )
            )
    assert sorted(a.status_code for a in answers) == [200, 409, 409]
    assert len(stream_stubs["spawned"]) == 1


# ── The place of a queued message (FRE-1997, the owner's rule: every turn knows its place) ──────


def _placed(seq: int, zone: str | None, position: str | None) -> queue.QueuedMessage:
    meta = {
        k: v for k, v in (("client_timezone", zone), ("client_position", position)) if v is not None
    }
    return replace(_msg(seq, f"m{seq}"), meta=meta)


def test_the_place_of_the_newest_message_that_carries_one_wins() -> None:
    """The place of the newest message that carries one wins."""
    older = _placed(1, "Europe/Paris", '{"latitude": 1}')
    newer = _placed(5, "America/New_York", '{"latitude": 2}')
    assert queue.newest_place([newer, older]) == ("America/New_York", '{"latitude": 2}')


def test_a_zone_is_never_paired_with_the_position_of_another_send() -> None:
    """A zone is never paired with the position of another send."""
    older = _placed(1, "Europe/Paris", '{"latitude": 1}')
    newer = _placed(5, "America/New_York", None)  # no consent at this send: no position
    assert queue.newest_place([older, newer]) == ("America/New_York", None)


def test_a_message_without_a_place_gives_no_place() -> None:
    """A message without a place gives no place."""
    assert queue.newest_place([_msg(1, "x"), _msg(2, "y")]) == (None, None)
    assert queue.newest_place([]) == (None, None)


def test_the_meta_column_gives_back_only_the_two_place_keys() -> None:
    """The meta column gives back only the two place keys."""
    assert queue._place_meta(
        '{"client_timezone": "Europe/Paris", "other": "x", "client_position": 3}'
    ) == {"client_timezone": "Europe/Paris"}
    assert queue._place_meta(None) == {}
    assert queue._place_meta({"client_position": "p"}) == {"client_position": "p"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("batch", "expected_zone", "expected_position"),
    [
        (
            [_placed(1, "Europe/Paris", "old"), _placed(2, "America/New_York", "new")],
            "America/New_York",
            "new",
        ),
        ([_placed(1, None, None), _placed(2, None, None)], "Asia/Tokyo", None),
    ],
    ids=["newest_send_wins", "no_place_falls_back_to_the_zone_of_the_turn_that_ended"],
)
async def test_the_started_turn_gets_the_place_of_the_newest_send(
    monkeypatch: pytest.MonkeyPatch,
    batch: list[queue.QueuedMessage],
    expected_zone: str,
    expected_position: str | None,
) -> None:
    """The place goes to the turn body, which runs the same consent check as for an ordinary send."""
    got: dict[str, Any] = {}

    async def claim(_s: UUID, _u: UUID, _t: str) -> list[queue.QueuedMessage]:
        """Claim."""
        return batch

    async def body(**kwargs: Any) -> None:
        """Body."""
        got.update(kwargs)

    registry = MagicMock()
    registry.spawn = lambda coro, **_k: asyncio.get_running_loop().create_task(coro)
    monkeypatch.setattr(app_module, "claim_waiting", claim)
    monkeypatch.setattr(app_module, "_process_chat_stream_background", body)
    monkeypatch.setattr(app_module, "get_request_task_registry", lambda: registry)
    monkeypatch.setattr(
        app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_effort", AsyncMock(return_value=("standard", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_visibility", AsyncMock(return_value="private")
    )
    launch = replace(_launch(str(uuid4())), client_timezone="Asia/Tokyo")
    assert await app_module._start_queued_turn(launch) is not None
    await asyncio.sleep(0)
    assert got["client_timezone"] == expected_zone
    assert got["client_position"] == expected_position
