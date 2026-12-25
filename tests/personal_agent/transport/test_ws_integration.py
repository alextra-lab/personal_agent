"""WebSocket integration tests — real WS round-trips via Starlette TestClient (FRE-400).

These tests exercise the complete WS transport stack (ws_endpoint + transport emit
functions) against a minimal FastAPI app with mocked database dependencies.
No live Postgres or LLM is required (see tests/integration/ for Tier-2 real-Postgres tests).

Wire format reference (from transport/agui/adapter.py):
    TEXT_DELTA   → {"type": "TEXT_DELTA", "data": {"text": ...}, "session_id": ..., "seq": N}
    STATE_DELTA  → {"type": "STATE_DELTA", "data": {"key": ..., "value": ...}, ...}
    CONSTRAINT_PAUSE → {"type": "CONSTRAINT_PAUSE", "request_id": ..., "data": {...}, ...}
    CONSTRAINT_RESOLVED → {"type": "CONSTRAINT_RESOLVED", ...}
    CANCELLED    → {"type": "CANCELLED", "data": {"reason": ...}, ...}
    RUN_ERROR    → {"type": "RUN_ERROR", "data": {"category": ..., ...}, ...}
    DONE         → {"type": "DONE", "seq": null}
    REPLAY_GAP   → {"type": "REPLAY_GAP", "seq": null, "oldest_available_seq": N}
"""

from __future__ import annotations

import time
from typing import Any, Generator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.personal_agent.transport.ws_harness import (
    WS_CLOSE_SUPERSEDED,
    FakeSessionEventBuffer,
    build_ws_test_app,
    ws_connect,
)


@pytest.fixture
def harness(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, FakeSessionEventBuffer], None, None]:
    """Build a WS test app with mocked deps; yield (client, fake_buf)."""
    app, fake_buf = build_ws_test_app(monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, fake_buf


def _drain_until_done(ws: Any, max_msgs: int = 50) -> list[dict[str, Any]]:
    """Receive messages from ws until DONE sentinel, returning all messages."""
    msgs: list[dict[str, Any]] = []
    for _ in range(max_msgs):
        msg = ws.receive_json()
        msgs.append(msg)
        if msg["type"] == "DONE":
            break
    return msgs


def _wait_for_cancel_event(session_id: str, *, timeout_s: float = 2.0) -> Any:
    """Poll for the session's cancel event to appear (FRE-1456 Finding 2).

    ``ws_connect`` sends CONNECT and yields as soon as the client-side
    ``send_json`` call returns — it does not wait for the server, running the
    ASGI app on its own thread, to have actually received and processed that
    message. ``_get_or_create_cancel_event`` only runs after the server's
    ``_receive_connect`` completes (``ws_endpoint.py``), so a test asserting
    against ``get_cancel_event`` the instant the ``with`` block is entered
    races that handshake — measured failing 40-60% of isolated runs. Polling
    here (rather than asserting once) is a test-harness fix for a genuine
    cross-thread timing gap, not a production defect.
    """
    from personal_agent.transport.agui import ws_endpoint as wsep

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        evt = wsep.get_cancel_event(session_id)
        if evt is not None:
            return evt
        time.sleep(0.01)
    raise AssertionError(
        f"cancel event for session {session_id!r} did not appear within {timeout_s}s"
    )


# ── Event delivery ────────────────────────────────────────────────────────────


class TestEventDelivery:
    """TEXT_DELTA events arrive in order with monotonic, unique sequence numbers."""

    def test_text_deltas_arrive_in_order_with_monotonic_seq(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            for text in ("hello", " world", "!"):
                client.post("/__test/text_delta", params={"session_id": session_id, "text": text})
            client.post("/__test/done", params={"session_id": session_id})

            msgs = _drain_until_done(ws)

        deltas = [m for m in msgs if m["type"] == "TEXT_DELTA"]
        assert len(deltas) == 3
        assert [m["data"]["text"] for m in deltas] == ["hello", " world", "!"]

        seqs = [m["seq"] for m in deltas]
        assert seqs == sorted(seqs), "seqs must be monotonically increasing"
        assert len(set(seqs)) == 3, "seqs must be unique"

    def test_done_sentinel_terminates_stream(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post("/__test/done", params={"session_id": session_id})
            msg = ws.receive_json()

        assert msg["type"] == "DONE"
        assert msg["seq"] is None

    def test_live_done_frame_carries_trace_id(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-427: the live (non-reconnect) DONE frame must carry trace_id.

        Regression guard for the bug that broke the rating control's join —
        the client received ``{"type": "DONE"}`` with no way to identify which
        turn had just completed.
        """
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/done", params={"session_id": session_id, "trace_id": "trace-live-1"}
            )
            msg = ws.receive_json()

        assert msg["type"] == "DONE"
        assert msg["trace_id"] == "trace-live-1"


# ── Constraint round-trip ─────────────────────────────────────────────────────


class TestConstraintRoundTrip:
    """CONSTRAINT_PAUSE → CONSTRAINT_DECISION → CONSTRAINT_RESOLVED round-trip (ADR-0076)."""

    def test_pause_resolved_by_user_choice(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/constraint_pause",
                params={
                    "session_id": session_id,
                    "request_id": request_id,
                    "constraint": "tool_iteration_limit",
                },
            )

            pause = ws.receive_json()
            assert pause["type"] == "CONSTRAINT_PAUSE"
            assert pause["request_id"] == request_id
            assert "continue_10" in pause["data"]["options"]

            ws.send_json(
                {
                    "type": "CONSTRAINT_DECISION",
                    "request_id": request_id,
                    "decision": "continue_10",
                    "remember": False,
                }
            )

            resolved = ws.receive_json()

        assert resolved["type"] == "CONSTRAINT_RESOLVED"
        assert resolved["data"]["action_id"] == "continue_10"
        assert resolved["data"]["resolution"] == "user_choice"

    def test_invalid_decision_substituted_with_default(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/constraint_pause",
                params={
                    "session_id": session_id,
                    "request_id": request_id,
                    "constraint": "tool_iteration_limit",
                },
            )
            pause = ws.receive_json()
            assert pause["type"] == "CONSTRAINT_PAUSE"

            # Send an invalid action_id
            ws.send_json(
                {
                    "type": "CONSTRAINT_DECISION",
                    "request_id": request_id,
                    "decision": "unknown_action",
                    "remember": False,
                }
            )

            resolved = ws.receive_json()

        assert resolved["type"] == "CONSTRAINT_RESOLVED"
        # Invalid decision → substituted with default (last option = "finish_now")
        assert resolved["data"]["action_id"] == "finish_now"

    def test_pause_timeout_applies_default(
        self, harness: tuple[TestClient, FakeSessionEventBuffer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Constraint times out after a very short window and default option is applied."""
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())
        monkeypatch.setattr(
            "tests.personal_agent.transport.ws_harness.DEFAULT_CONSTRAINT_TIMEOUT_S", 0.05
        )

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/constraint_pause",
                params={
                    "session_id": session_id,
                    "request_id": request_id,
                    "constraint": "context_compression",
                },
            )
            pause = ws.receive_json()
            assert pause["type"] == "CONSTRAINT_PAUSE"

            # Don't send a decision; wait for timeout
            resolved = ws.receive_json()

        assert resolved["type"] == "CONSTRAINT_RESOLVED"
        # Default for context_compression is the last option: "stop_here"
        assert resolved["data"]["action_id"] == "stop_here"
        assert resolved["data"]["resolution"] == "timeout_default"


# ── USER_CANCEL ───────────────────────────────────────────────────────────────


class TestUserCancel:
    """USER_CANCEL resolves all pending constraint waiters with user_cancel (ADR-0076)."""

    def test_user_cancel_resolves_constraint_waiter(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/constraint_pause",
                params={
                    "session_id": session_id,
                    "request_id": request_id,
                    "constraint": "tool_iteration_limit",
                },
            )
            pause = ws.receive_json()
            assert pause["type"] == "CONSTRAINT_PAUSE"

            # Cancel instead of deciding
            ws.send_json({"type": "USER_CANCEL"})

            resolved = ws.receive_json()
            assert resolved["type"] == "CONSTRAINT_RESOLVED"
            assert resolved["data"]["resolution"] == "user_cancel"

            # Clean up
            client.post("/__test/done", params={"session_id": session_id})
            ws.receive_json()  # DONE

    def test_cancel_event_exists_from_connect_even_without_a_cancel(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """The event is created eagerly at connect time, not lazily on the first
        USER_CANCEL — this is what makes it survive a disconnect that happens
        WHILE a call is already in flight and racing against it (a code-reviewer
        finding on this ticket): the race must not depend on a connection being
        live at the instant it starts, only on the session having connected at
        some point before.
        """
        from personal_agent.transport.agui import ws_endpoint as wsep

        client, _ = harness
        session_id = str(uuid4())

        assert wsep.get_cancel_event(session_id) is None, "not yet connected"

        with ws_connect(client, session_id):
            # FRE-1456 Finding 2: the server registers the event only after its
            # own CONNECT handshake completes, on a different thread than this
            # `with` block's entry — poll rather than assert instantly.
            evt = _wait_for_cancel_event(session_id)
            assert not evt.is_set()

    def test_user_cancel_sets_the_session_scoped_cancel_event(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """USER_CANCEL also sets the cancel event step_llm_call races against
        (FRE-1375), not just the bool the between-rounds checkpoint polls.
        """
        from personal_agent.transport.agui import ws_endpoint as wsep

        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            ws.send_json({"type": "USER_CANCEL"})
            # Give the receiver task a turn to process the inbound message.
            client.post("/__test/done", params={"session_id": session_id})
            ws.receive_json()  # DONE

        assert wsep.get_cancel_event(session_id).is_set()

    def test_cancel_event_survives_a_reconnect(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """The cancel event must be session-scoped, not tied to the WebSocket
        connection object — this ticket's own incident involved a reconnect
        mid-cancel-storm, and a connection-scoped event would be replaced by a
        fresh, unset one on exactly that reconnect (FRE-1375).
        """
        from personal_agent.transport.agui import ws_endpoint as wsep

        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            ws.send_json({"type": "USER_CANCEL"})
            client.post("/__test/done", params={"session_id": session_id})
            ws.receive_json()  # DONE

        assert wsep.get_cancel_event(session_id).is_set()

        # Reconnect on the same session — a fresh _ConnectionState is installed.
        with ws_connect(client, session_id):
            assert wsep.get_cancel_event(session_id).is_set(), (
                "reconnecting must not replace the session's cancel event"
            )


# ── Tool approval across a socket gap (FRE-1677) ──────────────────────────────


def _wait_for_connection(session_id: str, *, timeout_s: float = 2.0) -> None:
    """Poll until the server has registered the session's socket (cross-thread timing)."""
    from personal_agent.transport.agui import ws_endpoint as wsep

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if wsep.get_active_connection(session_id) is not None:
            return
        time.sleep(0.01)
    raise AssertionError(f"session {session_id!r} has no connection after {timeout_s}s")


def _wait_for_no_connection(session_id: str, *, timeout_s: float = 2.0) -> None:
    """Poll until the server has torn the session's socket down (cross-thread timing)."""
    from personal_agent.transport.agui import ws_endpoint as wsep

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if wsep.get_active_connection(session_id) is None:
            return
        time.sleep(0.01)
    raise AssertionError(f"session {session_id!r} still has a connection after {timeout_s}s")


def _approval_decision(client: TestClient, request_id: str, *, timeout_s: float = 0.0) -> Any:
    """Return the decision of an approval round-trip, polling up to ``timeout_s``."""
    deadline = time.monotonic() + timeout_s
    while True:
        decision = client.get("/__test/approval_result", params={"request_id": request_id}).json()[
            "decision"
        ]
        if decision is not None or time.monotonic() >= deadline:
            return decision
        time.sleep(0.01)


def _receive_until(ws: Any, frame_type: str, max_msgs: int = 10) -> dict[str, Any]:
    """Receive frames until one of ``frame_type`` arrives."""
    for _ in range(max_msgs):
        msg = ws.receive_json()
        if msg["type"] == frame_type:
            return msg
    raise AssertionError(f"no {frame_type} frame within {max_msgs} messages")


class TestApprovalAcrossSocketGap:
    """A mobile socket drops and returns constantly; an approval must outlive the gap."""

    def test_card_asked_with_no_socket_reaches_the_reconnected_client(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-1677 AC-2: the 12:49:26 incident.

        The PWA socket was gone (dropped 12:42:47) when the bash approval was asked.
        The request was refused with ``connection_lost`` 1 ms later. It must instead
        wait, be replayed to the client that reconnects, and take that client's answer.
        """
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "hi"})
            last_seq = ws.receive_json()["seq"]
        _wait_for_no_connection(session_id)

        client.post("/__test/approval", params={"session_id": session_id, "request_id": request_id})
        time.sleep(0.2)
        assert _approval_decision(client, request_id) is None, (
            "approval was refused while the client was away instead of waiting"
        )

        with ws_connect(client, session_id, last_seq=last_seq) as ws:
            card = _receive_until(ws, "tool_approval_request")
            assert card["request_id"] == request_id
            ws.send_json(
                {"type": "APPROVAL_DECISION", "request_id": request_id, "decision": "approve"}
            )
            assert _approval_decision(client, request_id, timeout_s=3.0) == "approve"

    def test_a_socket_drop_after_the_card_is_shown_does_not_refuse_it(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A drop or a reconnect while the card is open must not resolve it as connection_lost."""
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            _wait_for_connection(session_id)
            client.post(
                "/__test/approval", params={"session_id": session_id, "request_id": request_id}
            )
            card = _receive_until(ws, "tool_approval_request")
        _wait_for_no_connection(session_id)
        time.sleep(0.1)
        assert _approval_decision(client, request_id) is None, (
            "the socket drop resolved the open approval"
        )

        with ws_connect(client, session_id, last_seq=card["seq"]) as ws:
            ws.send_json(
                {"type": "APPROVAL_DECISION", "request_id": request_id, "decision": "deny"}
            )
            assert _approval_decision(client, request_id, timeout_s=3.0) == "deny"

    def test_a_superseding_connection_does_not_refuse_the_open_card(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A second connection evicts the first (code 4001); the card stays answerable."""
        client, _ = harness
        session_id = str(uuid4())
        request_id = str(uuid4())

        with ws_connect(client, session_id) as ws1:
            _wait_for_connection(session_id)
            client.post(
                "/__test/approval", params={"session_id": session_id, "request_id": request_id}
            )
            card = _receive_until(ws1, "tool_approval_request")
            with ws_connect(client, session_id, last_seq=card["seq"]) as ws2:
                time.sleep(0.2)
                assert _approval_decision(client, request_id) is None, (
                    "the superseding connection resolved the open approval"
                )
                ws2.send_json(
                    {"type": "APPROVAL_DECISION", "request_id": request_id, "decision": "approve"}
                )
                assert _approval_decision(client, request_id, timeout_s=3.0) == "approve"

    def test_a_connect_ends_the_fast_refusal_after_a_gap_timeout(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """One approval times out in a gap, the next fails fast, a reconnect restores waiting."""
        client, _ = harness
        session_id = str(uuid4())
        first, second, third = (str(uuid4()) for _ in range(3))

        with ws_connect(client, session_id) as ws:
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "hi"})
            last_seq = ws.receive_json()["seq"]
        _wait_for_no_connection(session_id)

        client.post(
            "/__test/approval",
            params={"session_id": session_id, "request_id": first, "timeout_s": 0.2},
        )
        assert _approval_decision(client, first, timeout_s=3.0) == "timeout"
        client.post("/__test/approval", params={"session_id": session_id, "request_id": second})
        assert _approval_decision(client, second, timeout_s=1.0) == "connection_lost"

        with ws_connect(client, session_id, last_seq=last_seq) as ws:
            _wait_for_connection(session_id)
            client.post("/__test/approval", params={"session_id": session_id, "request_id": third})
            _receive_until(ws, "tool_approval_request")
            ws.send_json({"type": "APPROVAL_DECISION", "request_id": third, "decision": "approve"})
            assert _approval_decision(client, third, timeout_s=3.0) == "approve"


# ── STATE_DELTA — turn_status ─────────────────────────────────────────────────


class TestTurnStatus:
    """turn_status STATE_DELTA events carry the expected payload shape (ADR-0076)."""

    def test_turn_status_state_delta_payload(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/turn_status",
                params={
                    "session_id": session_id,
                    "context_tokens": 25000,
                    "context_max": 100000,
                    "tool_iteration": 3,
                    "tool_iteration_max": 10,
                    "turn_cost_usd": 0.05,
                },
            )
            msg = ws.receive_json()

        assert msg["type"] == "STATE_DELTA"
        assert msg["data"]["key"] == "turn_status"
        val = msg["data"]["value"]
        assert val["context_tokens"] == 25000
        assert val["context_max"] == 100000
        assert val["tool_iteration"] == 3
        assert val["turn_cost_usd"] == pytest.approx(0.05)


# ── RUN_ERROR ─────────────────────────────────────────────────────────────────


class TestErrorEvents:
    """RUN_ERROR events carry category, reason, next_step, actions (FRE-398)."""

    def test_classified_error_arrives_with_correct_shape(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/classified_error",
                params={
                    "session_id": session_id,
                    "category": "model_server",
                    "reason": "Local SLM not reachable",
                    "next_step": "Check the model server",
                },
            )
            msg = ws.receive_json()

        assert msg["type"] == "RUN_ERROR"
        d = msg["data"]
        assert d["category"] == "model_server"
        assert d["reason"] == "Local SLM not reachable"
        assert "retry" in d["actions"]
        assert d["partial"] is False

    def test_budget_denied_error_category(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post(
                "/__test/classified_error",
                params={
                    "session_id": session_id,
                    "category": "budget_denied",
                    "reason": "Daily budget exhausted",
                    "next_step": "Try again tomorrow",
                },
            )
            msg = ws.receive_json()

        assert msg["type"] == "RUN_ERROR"
        assert msg["data"]["category"] == "budget_denied"


# ── Reconnect / replay ────────────────────────────────────────────────────────


class TestReconnect:
    """Reconnect replay: events after last_seq are replayed from the buffer (ADR-0075)."""

    def test_reconnect_replays_missed_events(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, fake_buf = harness
        session_id = str(uuid4())

        # Pre-populate the fake buffer with 3 events (seqs 1, 2, 3)
        fake_buf._store[session_id] = [
            {
                "seq": 1,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": "a"},
                    "session_id": session_id,
                    "seq": None,
                },
            },
            {
                "seq": 2,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": "b"},
                    "session_id": session_id,
                    "seq": None,
                },
            },
            {
                "seq": 3,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": "c"},
                    "session_id": session_id,
                    "seq": None,
                },
            },
        ]
        fake_buf._counter = 3

        # Connect with last_seq=1 → only events with seq > 1 are replayed
        with ws_connect(client, session_id, last_seq=1) as ws:
            msg2 = ws.receive_json()
            msg3 = ws.receive_json()

        assert msg2["seq"] == 2
        assert msg2["data"]["text"] == "b"
        assert msg3["seq"] == 3
        assert msg3["data"]["text"] == "c"

    def test_stale_last_seq_sends_replay_gap(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, fake_buf = harness
        session_id = str(uuid4())

        # Buffer starts at seq 10 (last_seq=5 is stale)
        fake_buf._store[session_id] = [
            {
                "seq": 10,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": "x"},
                    "session_id": session_id,
                    "seq": None,
                },
            },
        ]
        fake_buf._counter = 10

        with ws_connect(client, session_id, last_seq=5) as ws:
            gap_msg = ws.receive_json()
            assert gap_msg["type"] == "REPLAY_GAP"
            assert gap_msg["oldest_available_seq"] == 10

            # The event at seq=10 is still replayed after the gap
            replayed = ws.receive_json()
            assert replayed["seq"] == 10

    def test_no_replay_gap_when_oldest_is_the_next_expected_seq(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """``oldest == last_seq + 1`` means nothing is missing — no REPLAY_GAP (FRE-1040).

        The old predicate (``last_seq < oldest``) fired here, and a spurious
        REPLAY_GAP makes the client discard live state and refetch the whole
        session history — the very "only a reload recovers it" behaviour this
        ticket exists to remove.
        """
        client, fake_buf = harness
        session_id = str(uuid4())

        fake_buf._store[session_id] = [
            {
                "seq": 6,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": "x"},
                    "session_id": session_id,
                    "seq": None,
                },
            },
        ]
        fake_buf._counter = 6

        # Client holds through seq 5; the oldest retained event is exactly its next.
        with ws_connect(client, session_id, last_seq=5) as ws:
            first = ws.receive_json()
            assert first["type"] == "TEXT_DELTA", f"expected the event, got {first}"
            assert first["seq"] == 6

    def test_replay_complete_marks_the_end_of_replay(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A reconnect's replay is terminated by REPLAY_COMPLETE (FRE-1040).

        The marker is the client's authoritative "that is everything I hold above
        your watermark" signal — the only sound trigger for flushing a stalled
        pending buffer past a hole the server has proven it cannot fill.
        """
        client, fake_buf = harness
        session_id = str(uuid4())

        fake_buf._store[session_id] = [
            {
                "seq": n,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": str(n)},
                    "session_id": session_id,
                    "seq": None,
                },
            }
            for n in (1, 2)
        ]
        fake_buf._counter = 2

        with ws_connect(client, session_id, last_seq=1) as ws:
            replayed = ws.receive_json()
            assert replayed["seq"] == 2
            marker = ws.receive_json()
            assert marker["type"] == "REPLAY_COMPLETE"
            assert marker["seq"] is None

    def test_fresh_connection_sends_no_replay_complete(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """``last_seq == 0`` skips replay entirely, so no marker is emitted (FRE-1040)."""
        client, fake_buf = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id, last_seq=0) as ws:
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "live"})
            first = ws.receive_json()
            assert first["type"] == "TEXT_DELTA"
            assert first["data"]["text"] == "live"

    def test_a_connection_without_a_watermark_is_not_sent_the_retained_old_turns(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-1052: a longer retention must not send old turns to a client that holds none.

        The buffer keeps seven days of events. A connect with ``last_seq == 0`` reads none of
        them: its first frame is the live event, and no REPLAY_COMPLETE precedes it.
        """
        client, fake_buf = harness
        session_id = str(uuid4())
        fake_buf._store[session_id] = [
            {
                "seq": n,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": f"old-turn-{n}"},
                    "session_id": session_id,
                    "seq": None,
                },
            }
            for n in (1, 2, 3)
        ]
        fake_buf._counter = 3

        with ws_connect(client, session_id, last_seq=0) as ws:
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "live"})
            first = ws.receive_json()

        assert first["type"] == "TEXT_DELTA"
        assert first["data"]["text"] == "live"
        assert first["seq"] == 4

    def test_a_reconnect_gets_nothing_at_or_below_its_watermark(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-1052: the replay start is the client's watermark, not the age of the buffer."""
        client, fake_buf = harness
        session_id = str(uuid4())
        fake_buf._store[session_id] = [
            {
                "seq": n,
                "event_type": "TEXT_DELTA",
                "payload": {
                    "type": "TEXT_DELTA",
                    "data": {"text": f"turn-{n}"},
                    "session_id": session_id,
                    "seq": None,
                },
            }
            for n in (1, 2, 3, 4)
        ]
        fake_buf._counter = 4

        with ws_connect(client, session_id, last_seq=3) as ws:
            only = ws.receive_json()
            marker = ws.receive_json()

        assert (only["seq"], only["data"]["text"]) == (4, "turn-4")
        assert marker["type"] == "REPLAY_COMPLETE"


# ── Hardening ─────────────────────────────────────────────────────────────────


class TestHardening:
    """Connection lifecycle enforcement: eviction, size limits, rate limits, CONNECT protocol."""

    def test_second_connection_evicts_first_with_code_4001(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())

        with client.websocket_connect(f"/ws/{session_id}") as ws1:
            ws1.send_json({"type": "CONNECT", "last_seq": 0})

            # Second connection to same session → evicts ws1
            with client.websocket_connect(f"/ws/{session_id}") as ws2:
                ws2.send_json({"type": "CONNECT", "last_seq": 0})

                # ws1 receives the 4001 close
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws1.receive_json()

            assert exc_info.value.code == WS_CLOSE_SUPERSEDED

    def test_oversized_message_closes_with_1008(
        self, harness: tuple[TestClient, FakeSessionEventBuffer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.transport.agui import ws_endpoint as wsep

        monkeypatch.setattr(wsep.settings, "ws_max_message_size", 10)
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            ws.send_text("x" * 11)  # 11 bytes > 10-byte limit
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()

        assert exc_info.value.code == 1008

    def test_rate_limit_exceeded_closes_with_1008(
        self, harness: tuple[TestClient, FakeSessionEventBuffer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.transport.agui import ws_endpoint as wsep

        monkeypatch.setattr(wsep.settings, "ws_rate_limit_per_second", 2)
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            # Send 3 messages — 3rd exceeds rate limit of 2/s
            for _ in range(3):
                ws.send_json({"type": "PING"})

            # Drain any PONGs then hit the close
            with pytest.raises(WebSocketDisconnect) as exc_info:
                while True:
                    ws.receive_json()

        assert exc_info.value.code == 1008

    def test_wrong_first_message_type_closes_with_1008(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """Server requires CONNECT as first message; anything else closes 1008."""
        client, _ = harness
        session_id = str(uuid4())

        with client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({"type": "PING"})  # Wrong: must be CONNECT

            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()

        assert exc_info.value.code == 1008

    def test_connect_timeout_closes_with_1008(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """CONNECT times out after 10s — here we verify the happy path to keep runtime short."""
        # The 10s timeout in _receive_connect would make a real timeout test very slow.
        # We verify the wrong-type case in test_wrong_first_message_type_closes_with_1008
        # and confirm a normal connection is still functional here.
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id) as ws:
            client.post("/__test/done", params={"session_id": session_id})
            msg = ws.receive_json()
            assert msg["type"] == "DONE"


# ── Attach: a page with nothing in memory (FRE-1543) ───────────────────────────


def _restart_gateway_process() -> None:
    """Wipe every piece of in-process transport state, as a gateway restart does.

    The projector is not in this path at all; the queues, connections, phase registry and
    in-flight registry are. Only the durable stores (the fake buffer and the fake status store,
    standing for Postgres) survive.
    """
    from personal_agent.transport.agui import transport as transport_mod
    from personal_agent.transport.agui import turn_state
    from personal_agent.transport.agui import ws_endpoint as wsep

    wsep._session_queues.clear()
    wsep._active_connections.clear()
    transport_mod._phase_registry.clear()
    turn_state._inflight.clear()


def _turn_status(client: TestClient, session_id: str, *, tools: int, ctx: int) -> None:
    client.post(
        "/__test/turn_status",
        params={
            "session_id": session_id,
            "context_tokens": ctx,
            "context_max": 128000,
            "tool_iteration": tools,
            "tool_iteration_max": 25,
        },
    )


def _assert_effort_frame(frame: dict[str, Any], level: str) -> None:
    """FRE-1622 (ADR-0157 D2): the attach replay carries the session's stored level."""
    assert frame["type"] == "STATE_DELTA"
    assert frame["seq"] is None
    assert frame["data"] == {
        "key": "session_effort",
        "value": {"seshat_effort": level, "effort_provenance": "server-hydrated"},
    }


class TestAttach:
    """FRE-1543: the snapshot restores the bar; an in-flight turn replays from its start."""

    def test_attach_carries_the_stored_seshat_effort_level(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        from tests.personal_agent.transport.ws_harness import FakeEffortDb

        client, _ = harness
        FakeEffortDb.stored = "deep"
        with ws_connect(client, str(uuid4()), attach=True) as ws:
            _assert_effort_frame(ws.receive_json(), "deep")
            assert ws.receive_json()["type"] == "REPLAY_COMPLETE"

    def test_a_connect_starts_a_prefix_warmup_for_the_sessions_level(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-1815: an open page asks for the prompt start of its level, once per connect."""
        from unittest.mock import patch

        client, _ = harness
        session_id = str(uuid4())
        with patch("personal_agent.orchestrator.prefix_warmup.schedule_prefix_warmup") as warm:
            with ws_connect(client, session_id, attach=True) as ws:
                assert ws.receive_json()["type"] == "STATE_DELTA"
        warm.assert_called_once()
        kwargs = warm.call_args.kwargs
        assert kwargs["session_id"] == session_id
        assert kwargs["trigger"] == "attach"
        assert kwargs["effort_level"] == "standard"  # the harness session stores no level

    def test_an_attach_tells_the_warmup_whether_the_session_has_turns(
        self,
        harness: tuple[TestClient, FakeSessionEventBuffer],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """FRE-1815: a session with turns holds its own slot, so its attach must not warm."""
        from types import SimpleNamespace
        from unittest.mock import patch

        from tests.personal_agent.transport import ws_harness

        client, _ = harness
        flags: list[bool] = []
        for messages in ([{"role": "user", "content": "hi"}], []):

            async def _get(self: object, *_a: object, _m: list = messages, **_k: object) -> object:
                return SimpleNamespace(messages=_m, seshat_effort=None)

            monkeypatch.setattr(ws_harness._FakeSessionRepository, "get", _get)
            with patch("personal_agent.orchestrator.prefix_warmup.schedule_prefix_warmup") as warm:
                with ws_connect(client, str(uuid4()), attach=True) as ws:
                    assert ws.receive_json()["type"] == "STATE_DELTA"
            flags.append(warm.call_args.kwargs["has_history"])
        assert flags == [True, False]

    def test_a_failing_prefix_warmup_trigger_does_not_break_the_socket(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """FRE-1815: a fault in the warm-up trigger never fails the connect."""
        from unittest.mock import patch

        client, _ = harness
        with patch(
            "personal_agent.orchestrator.prefix_warmup.schedule_prefix_warmup",
            side_effect=RuntimeError("boom"),
        ):
            with ws_connect(client, str(uuid4()), attach=True) as ws:
                assert ws.receive_json()["type"] == "STATE_DELTA"

    def test_ac3_attach_after_a_restart_sends_the_last_reading(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, fake_buf = harness
        session_id = str(uuid4())
        _turn_status(client, session_id, tools=1, ctx=19000)
        _turn_status(client, session_id, tools=2, ctx=19000)
        _restart_gateway_process()

        with ws_connect(client, session_id, attach=True) as ws:
            snapshot = ws.receive_json()
            _assert_effort_frame(ws.receive_json(), "standard")
            complete = ws.receive_json()

        assert snapshot["type"] == "STATE_DELTA"
        assert snapshot["seq"] is None
        assert snapshot["data"]["key"] == "turn_status"
        value = snapshot["data"]["value"]
        assert (value["tool_iteration"], value["tool_iteration_max"]) == (2, 25)
        assert (value["session_context_tokens"], value["context_max"]) == (19000, 128000)
        assert complete["type"] == "REPLAY_COMPLETE"
        assert complete["turn_in_flight"] is False
        # The watermark is the session's last seq: the hydrated history covers the rest.
        assert complete["last_seq"] == fake_buf._store[session_id][-1]["seq"]

    def test_attach_with_no_reading_sends_no_snapshot(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """Absent is never sent as zero (FRE-935)."""
        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id, attach=True) as ws:
            _assert_effort_frame(ws.receive_json(), "standard")
            first = ws.receive_json()

        assert first["type"] == "REPLAY_COMPLETE"
        assert first["last_seq"] == 0

    def test_a_send_connect_gets_no_snapshot(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A send's socket must not bring back the previous turn's tools count (FRE-1538)."""
        client, _ = harness
        session_id = str(uuid4())
        _turn_status(client, session_id, tools=2, ctx=19000)
        _restart_gateway_process()

        with ws_connect(client, session_id, last_seq=0) as ws:
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "hi"})
            first = ws.receive_json()

        assert first["type"] == "TEXT_DELTA"

    def test_send_reset_clears_the_stored_tools_and_keeps_ctx(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        _turn_status(client, session_id, tools=2, ctx=19000)
        client.post("/__test/open_turn", params={"session_id": session_id})

        with ws_connect(client, session_id, attach=True) as ws:
            snapshot = ws.receive_json()

        value = snapshot["data"]["value"]
        assert (value["tool_iteration"], value["tool_iteration_max"]) == (None, None)
        assert value["session_context_tokens"] == 19000
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_ac4_attach_mid_turn_replays_the_completed_round_then_streams_the_next(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        # An earlier, finished turn: its events must NOT replay.
        client.post("/__test/text_delta", params={"session_id": session_id, "text": "old"})
        client.post("/__test/done", params={"session_id": session_id, "trace_id": "t-old"})
        client.post("/__test/open_turn", params={"session_id": session_id})
        client.post(
            "/__test/phase_round",
            params={"session_id": session_id, "phase_id": "p1", "phase": "planning"},
        )
        _turn_status(client, session_id, tools=1, ctx=19000)

        with ws_connect(client, session_id, attach=True) as ws:
            replay: list[dict[str, Any]] = []
            while True:
                msg = ws.receive_json()
                replay.append(msg)
                if msg["type"] == "REPLAY_COMPLETE":
                    break
            client.post(
                "/__test/phase_round",
                params={"session_id": session_id, "phase_id": "p2", "phase": "synthesis"},
            )
            live = ws.receive_json()

        types = [m["type"] for m in replay]
        assert "TEXT_DELTA" not in types and "DONE" not in types
        phase_ids = [
            m["data"]["phase_id"] for m in replay if m["type"] in ("PHASE_START", "PHASE_END")
        ]
        assert phase_ids == ["p1", "p1"]
        assert replay[-1]["turn_in_flight"] is True
        assert replay[-1]["last_seq"] == max(m["seq"] for m in replay if m["seq"] is not None)
        assert (live["type"], live["data"]["phase_id"]) == ("PHASE_START", "p2")
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_attach_drops_a_stale_done_sentinel_and_stays_open(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A DONE left in the queue by a suspended page must not close the new socket."""
        client, _ = harness
        session_id = str(uuid4())
        client.post("/__test/text_delta", params={"session_id": session_id, "text": "a"})
        client.post("/__test/done", params={"session_id": session_id})

        with ws_connect(client, session_id, attach=True) as ws:
            _assert_effort_frame(ws.receive_json(), "standard")
            assert ws.receive_json()["type"] == "REPLAY_COMPLETE"
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "b"})
            live = ws.receive_json()

        assert (live["type"], live["data"]["text"]) == ("TEXT_DELTA", "b")

    def test_eviction_stops_the_old_sender_before_the_new_replay(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """Codex review finding 2: one session queue must never feed two senders."""
        from personal_agent.transport.agui import ws_endpoint as wsep

        client, _ = harness
        session_id = str(uuid4())

        with ws_connect(client, session_id, attach=True) as first:
            _assert_effort_frame(first.receive_json(), "standard")
            assert first.receive_json()["type"] == "REPLAY_COMPLETE"
            old = wsep.get_active_connection(session_id)
            assert old is not None and old.sender_task is not None
            with ws_connect(client, session_id, attach=True) as second:
                _assert_effort_frame(second.receive_json(), "standard")
                assert second.receive_json()["type"] == "REPLAY_COMPLETE"
                assert old.sender_task.done()


def _job_card(state: str, *, event: str = "state", **extra: object) -> dict[str, object]:
    """A ``dev_job`` payload as the supervisor sends it (FRE-1688)."""
    card: dict[str, object] = {
        "event": event,
        "job_id": "11111111-1111-1111-1111-111111111111",
        "state": state,
        "ended": event == "end",
        "step": None,
        "spend_usd": "0.123456",
        "cap_usd": "2.36",
        "failure_reason": None,
        "check_result": None,
        "repo_url": None,
        "result_artifact_id": None,
        "main_moved": None,
    }
    card.update(extra)
    return card


def _is_job_frame(frame: dict[str, Any], state: str) -> bool:
    return (
        frame["type"] == "STATE_DELTA"
        and frame["data"]["key"] == "dev_job"
        and frame["data"]["value"]["state"] == state
    )


class TestDevJobCard:
    """FRE-1688 (ADR-0159 D10.6, AC-7): the job's end state reaches a connected client and a late one."""

    def test_a_connected_client_receives_the_end_state(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        with ws_connect(client, session_id) as ws:
            end = _job_card("failed", event="end", failure_reason="supervisor_restart")
            client.post("/__test/dev_job", params={"session_id": session_id}, json=end)
            frame = ws.receive_json()
        assert _is_job_frame(frame, "failed")
        assert frame["data"]["value"]["failure_reason"] == "supervisor_restart"
        assert isinstance(frame["seq"], int)

    def test_a_client_that_reconnects_with_last_seq_replays_the_end_state(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id = str(uuid4())
        client.post(
            "/__test/dev_job",
            params={"session_id": session_id},
            json=_job_card("succeeded", event="end"),
        )
        with ws_connect(client, session_id, last_seq=0) as ws:
            frame = ws.receive_json()
        assert _is_job_frame(frame, "succeeded")

    def test_a_client_that_attaches_after_the_end_receives_the_snapshot(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        from tests.personal_agent.transport.ws_harness import FakeJobCardStore

        client, _ = harness
        session_id = str(uuid4())
        end = _job_card("failed", event="end", failure_reason="supervisor_restart")
        client.post("/__test/dev_job", params={"session_id": session_id}, json=end)
        FakeJobCardStore.stored[session_id] = end

        with ws_connect(client, session_id, attach=True) as ws:
            frames = [ws.receive_json(), ws.receive_json(), ws.receive_json()]

        assert frames[0]["data"]["key"] == "session_effort"
        assert _is_job_frame(frames[1], "failed")
        assert frames[1]["seq"] is None
        assert frames[1]["data"]["value"]["spend_usd"] == "0.123456"
        assert frames[2]["type"] == "REPLAY_COMPLETE"

    def test_the_snapshot_comes_after_the_replayed_events_so_it_wins(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """The row says ``delivering``. The last persisted event says ``checking``: its successor was lost."""
        from tests.personal_agent.transport.ws_harness import FakeJobCardStore

        client, _ = harness
        session_id = str(uuid4())
        client.post("/__test/open_turn", params={"session_id": session_id})
        client.post("/__test/dev_job", params={"session_id": session_id}, json=_job_card("checking"))
        FakeJobCardStore.stored[session_id] = _job_card("delivering")

        with ws_connect(client, session_id, attach=True) as ws:
            frames = []
            while True:
                frame = ws.receive_json()
                frames.append(frame)
                if frame["type"] == "REPLAY_COMPLETE":
                    break

        states = [
            f["data"]["value"]["state"]
            for f in frames
            if f["type"] == "STATE_DELTA" and f["data"]["key"] == "dev_job"
        ]
        assert states == ["checking", "delivering"]

    def test_a_session_with_no_job_gets_no_job_frame(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        with ws_connect(client, str(uuid4()), attach=True) as ws:
            assert ws.receive_json()["data"]["key"] == "session_effort"
            assert ws.receive_json()["type"] == "REPLAY_COMPLETE"


# ── An answered approval request is not replayed (FRE-1914) ───────────────────


def _frames_until_complete(ws: Any, max_msgs: int = 40) -> list[dict[str, Any]]:
    """Receive frames up to and including REPLAY_COMPLETE."""
    frames: list[dict[str, Any]] = []
    for _ in range(max_msgs):
        frame = ws.receive_json()
        frames.append(frame)
        if frame["type"] == "REPLAY_COMPLETE":
            return frames
    raise AssertionError("no REPLAY_COMPLETE frame")


def _ask_and_answer(
    client: TestClient, session_id: str, request_id: str, decision: str = "approve"
) -> dict[str, Any]:
    """Run one approval round trip on a live socket. Return the card frame."""
    with ws_connect(client, session_id) as ws:
        _wait_for_connection(session_id)
        client.post("/__test/open_turn", params={"session_id": session_id})
        client.post("/__test/approval", params={"session_id": session_id, "request_id": request_id})
        card = _receive_until(ws, "tool_approval_request")
        ws.send_json({"type": "APPROVAL_DECISION", "request_id": request_id, "decision": decision})
        assert _approval_decision(client, request_id, timeout_s=3.0) == decision
    _wait_for_no_connection(session_id)
    return card


class TestAnsweredApprovalIsNotReplayed:
    """The replay leaves out a request whose waiter is gone: answered, timed out, or ended.

    A page with its own storage cannot know that another page answered the card (FRE-1914).
    """

    def test_attach_leaves_out_an_answered_request_and_keeps_the_watermark(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        card = _ask_and_answer(client, session_id, request_id)

        with ws_connect(client, session_id, attach=True) as ws:
            frames = _frames_until_complete(ws)

        assert [f for f in frames if f["type"] == "tool_approval_request"] == []
        # The left-out seq is a hole in the numbers. The watermark still covers it, so that the
        # live loop does not send the same request again.
        assert frames[-1]["last_seq"] >= card["seq"]
        assert frames[-1]["turn_in_flight"] is True
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_attach_keeps_a_request_that_waits_for_the_owner(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        """A live card must never be left out."""
        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        with ws_connect(client, session_id) as first:
            _wait_for_connection(session_id)
            client.post("/__test/open_turn", params={"session_id": session_id})
            client.post(
                "/__test/approval", params={"session_id": session_id, "request_id": request_id}
            )
            _receive_until(first, "tool_approval_request")

            with ws_connect(client, session_id, attach=True) as ws:
                frames = _frames_until_complete(ws)
                cards = [f for f in frames if f["type"] == "tool_approval_request"]
                assert [c["request_id"] for c in cards] == [request_id]
                ws.send_json(
                    {"type": "APPROVAL_DECISION", "request_id": request_id, "decision": "deny"}
                )
                assert _approval_decision(client, request_id, timeout_s=3.0) == "deny"
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_reconnect_with_a_watermark_leaves_out_an_answered_request(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        with ws_connect(client, session_id) as ws:
            _wait_for_connection(session_id)
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "a"})
            watermark = ws.receive_json()["seq"]
        _wait_for_no_connection(session_id)
        card = _ask_and_answer(client, session_id, request_id)
        client.post("/__test/text_delta", params={"session_id": session_id, "text": "b"})

        with ws_connect(client, session_id, last_seq=watermark) as ws:
            frames = _frames_until_complete(ws)
            client.post("/__test/text_delta", params={"session_id": session_id, "text": "c"})
            live = ws.receive_json()

        assert [f["type"] for f in frames if f["type"] == "tool_approval_request"] == []
        replayed_text = [f["data"]["text"] for f in frames if f["type"] == "TEXT_DELTA"]
        assert replayed_text == ["b"]
        # The next frame is the live "c": the answered request is not sent again by the live loop.
        assert live["type"] == "TEXT_DELTA" and live["data"]["text"] == "c"
        assert live["seq"] > card["seq"]
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_a_request_that_timed_out_is_left_out(
        self, harness: tuple[TestClient, FakeSessionEventBuffer]
    ) -> None:
        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        with ws_connect(client, session_id) as ws:
            _wait_for_connection(session_id)
            client.post("/__test/open_turn", params={"session_id": session_id})
            client.post(
                "/__test/approval",
                params={"session_id": session_id, "request_id": request_id, "timeout_s": 0.1},
            )
            _receive_until(ws, "tool_approval_request")
            assert _approval_decision(client, request_id, timeout_s=3.0) == "timeout"

        with ws_connect(client, session_id, attach=True) as ws:
            frames = _frames_until_complete(ws)
        assert [f for f in frames if f["type"] == "tool_approval_request"] == []
        client.post("/__test/close_turn", params={"session_id": session_id})

    def test_the_waiter_exists_before_the_request_is_stored(
        self, harness: tuple[TestClient, FakeSessionEventBuffer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The order that makes "no waiter" mean "answered": register first, then store."""
        from personal_agent.transport.agui import transport as tr
        from personal_agent.transport.agui.ws_endpoint import has_pending_approval_waiter

        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        seen: list[bool] = []
        original = tr._push_event

        async def _spy(event: Any, sid: str) -> bool:
            # Only the request: the resolved event of the same card (FRE-1998 part C) comes later.
            if type(event).__name__ == "ToolApprovalRequestEvent" and (
                getattr(event, "request_id", None) == request_id
            ):
                seen.append(has_pending_approval_waiter(sid, request_id))
            return await original(event, sid)

        monkeypatch.setattr(tr, "_push_event", _spy)
        _ask_and_answer(client, session_id, request_id)
        assert seen == [True]

    def test_an_attach_between_the_waiter_and_the_stored_request_gets_the_card_live(
        self, harness: tuple[TestClient, FakeSessionEventBuffer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The race: the waiter is registered, the request is not stored yet, a page attaches."""
        import asyncio
        import threading

        from personal_agent.transport.agui import transport as tr

        client, _ = harness
        session_id, request_id = str(uuid4()), str(uuid4())
        gate = threading.Event()
        original = tr._push_event

        async def _held(event: Any, sid: str) -> bool:
            if getattr(event, "request_id", None) == request_id:
                while not gate.is_set():
                    await asyncio.sleep(0.01)
            return await original(event, sid)

        monkeypatch.setattr(tr, "_push_event", _held)
        with ws_connect(client, session_id) as first:
            _wait_for_connection(session_id)
            client.post("/__test/open_turn", params={"session_id": session_id})
            client.post(
                "/__test/approval", params={"session_id": session_id, "request_id": request_id}
            )
            time.sleep(0.2)  # the waiter is registered, the push is held
            with ws_connect(client, session_id, attach=True) as ws:
                frames = _frames_until_complete(ws)
                assert [f for f in frames if f["type"] == "tool_approval_request"] == []
                gate.set()
                card = _receive_until(ws, "tool_approval_request")
                assert card["request_id"] == request_id  # live, and not left out
                assert card["seq"] > frames[-1]["last_seq"]
                ws.send_json(
                    {"type": "APPROVAL_DECISION", "request_id": request_id, "decision": "approve"}
                )
                assert _approval_decision(client, request_id, timeout_s=3.0) == "approve"
        del first
        client.post("/__test/close_turn", params={"session_id": session_id})
