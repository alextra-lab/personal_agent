# ruff: noqa: D103
"""Tests of the probe turn runner (FRE-1888).

A fake gateway on a loopback port stands in for the live service. No test sends a request to a
real host.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
import structlog
from scripts.probe import live_turn
from scripts.probe.credentials import (
    ProbeConfigError,
    ProbeCredentials,
    Redactor,
    load_credentials,
)

from tests.scripts.probe_fake_gateway import (
    CLIENT_ID,
    CLIENT_SECRET,
    TICKET,
    FakeGateway,
    done_script,
    start,
)

TRACE = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def _isolated_structlog() -> Iterator[None]:
    """Restore the global structlog configuration after a test that changes it."""
    was_configured = structlog.is_configured()
    saved = structlog.get_config()
    yield
    if was_configured:
        structlog.configure(**saved)
    else:
        structlog.reset_defaults()


@pytest_asyncio.fixture
async def served() -> AsyncIterator[tuple[FakeGateway, ProbeCredentials]]:
    gateway = FakeGateway(frames=done_script(trace=TRACE))
    server = await start(gateway)
    base = f"http://127.0.0.1:{server.port}"
    creds = ProbeCredentials(
        base_url=base, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, ws_origin=base
    )
    try:
        yield gateway, creds
    finally:
        await server.close()


def _write_credentials(path: Path, base_url: str, mode: int = 0o600) -> Path:
    path.write_text(
        f"# probe\nPROBE_BASE_URL={base_url}\nCF_PROBE_CLIENT_ID={CLIENT_ID}\n"
        f"CF_PROBE_CLIENT_SECRET={CLIENT_SECRET}\n"
    )
    path.chmod(mode)
    return path


# -- parsing and the five fields ------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_session_turn_returns_the_five_fields(served) -> None:
    gateway, creds = served
    position = live_turn.parse_position("48.5,2.25,30")
    result = await live_turn.run_probe_turn(
        creds,
        message="where am I",
        model="some-deployment",
        timezone="Europe/Example",
        position_json=position,
        ticket_poll_s=0.01,
    )
    uuid.UUID(result.session_id)
    assert result.trace_id == TRACE
    assert result.answer == "Hello world"
    assert result.time_to_first_token_s is not None
    assert 0 <= result.time_to_first_token_s <= result.total_time_s
    assert result.ttft_basis == "client+connect"
    text = live_turn.format_result(result)
    for key in ("session_id:", "trace_id:", "time_to_first_token_s:", "total_time_s:", "answer:"):
        assert key in text
    assert text.endswith("Hello world")
    # PWA field names, from sendChatMessage.
    assert gateway.form["message"] == "where am I"
    assert gateway.form["session_id"] == result.session_id
    assert gateway.form["primary_selection"] == "some-deployment"
    assert gateway.form["client_timezone"] == "Europe/Example"
    assert '"latitude": 48.5' in gateway.form["client_position"]
    assert '"accuracy_m": 30.0' in gateway.form["client_position"]
    assert "captured_at" in gateway.form["client_position"]
    uuid.UUID(gateway.form["client_msg_id"])
    # New session: post first, then ticket, then attach.
    assert gateway.events[:4] == ["post_chat", "ticket", "ws_upgrade", "ws_connect"]
    assert gateway.ws_messages[0] == {"type": "CONNECT", "last_seq": 0, "attach": True}


@pytest.mark.asyncio
async def test_every_request_carries_the_access_headers_and_ws_origin(served) -> None:
    gateway, creds = served
    await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    for label in ("post_chat", "ticket", "ws_upgrade"):
        assert gateway.headers[label]["CF-Access-Client-Id"] == CLIENT_ID
        assert gateway.headers[label]["CF-Access-Client-Secret"] == CLIENT_SECRET
    assert gateway.ws_origin == creds.ws_origin
    assert gateway.ws_query == {"ticket": TICKET}
    # Optional fields are absent when not asked for.
    assert "primary_selection" not in gateway.form
    assert "client_timezone" not in gateway.form
    assert "client_position" not in gateway.form


@pytest.mark.asyncio
async def test_existing_session_attaches_before_the_post(served) -> None:
    gateway, creds = served
    sid = str(uuid.uuid4())
    gateway.known_sessions.add(sid)
    result = await live_turn.run_probe_turn(creds, message="again", session_id=sid)
    assert result.session_id == sid
    assert result.ttft_basis == "client"
    assert gateway.events == ["ticket", "ws_upgrade", "ws_connect", "post_chat"]


@pytest.mark.asyncio
async def test_model_with_existing_session_is_refused(served) -> None:
    _, creds = served
    with pytest.raises(ValueError, match="new session"):
        await live_turn.run_probe_turn(creds, message="x", session_id=str(uuid.uuid4()), model="m")


@pytest.mark.asyncio
async def test_new_session_ticket_is_retried_until_the_row_exists(served) -> None:
    gateway, creds = served
    gateway.ticket_404_times = 2
    result = await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert result.trace_id == TRACE
    assert gateway.events.count("ticket") == 3


@pytest.mark.asyncio
async def test_duplicate_sequence_numbers_are_dropped(served) -> None:
    gateway, creds = served
    gateway.frames = [
        {"type": "TEXT_DELTA", "data": {"text": "a"}, "seq": 5},
        {"type": "TEXT_DELTA", "data": {"text": "a"}, "seq": 5},
        {"type": "TEXT_DELTA", "data": {"text": "b"}, "seq": 6},
        {"type": "DONE", "seq": None, "trace_id": TRACE},
    ]
    result = await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert result.answer == "ab"


@pytest.mark.asyncio
async def test_a_busy_socket_still_gets_pings_on_a_timer(served, monkeypatch) -> None:
    """The gateway closes after a quiet period of client messages, whatever it sends.

    The ratio is the real one, scaled down: ping every 0.3 s against an idle close at 1.0 s
    (the real values are 20 s and 60 s). A frame every 0.2 s means the socket is never quiet
    for a ping that waits for silence.
    """
    gateway, creds = served
    monkeypatch.setattr(live_turn, "_PING_EVERY_S", 0.3)
    gateway.ping_deadline_s = 1.0
    gateway.frame_delay_s = 0.2
    gateway.frames = [
        {"type": "TEXT_DELTA", "data": {"text": "x"}, "seq": i} for i in range(1, 16)
    ] + [{"type": "DONE", "seq": None, "trace_id": TRACE}]
    sid = str(uuid.uuid4())
    gateway.known_sessions.add(sid)
    result = await live_turn.run_probe_turn(creds, message="hi", session_id=sid)
    assert result.answer == "x" * 15
    pings = [m for m in gateway.ws_messages if m == {"type": "PING"}]
    assert len(pings) >= 5  # about one every 0.3 s over 3 s


@pytest.mark.asyncio
async def test_a_turn_that_ended_before_the_attach_is_recovered_by_replay(served) -> None:
    gateway, creds = served
    gateway.lost_turn = True
    result = await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert result.trace_id == TRACE
    assert result.answer == "Hello world"
    assert gateway.replayed_after == [1]
    assert gateway.events.count("ws_upgrade") == 2
    assert any("replay" in n for n in result.notes)
    assert result.time_to_first_token_s is None
    assert result.ttft_basis == "replayed"


@pytest.mark.asyncio
async def test_a_lost_turn_that_cannot_be_recovered_names_the_session(served) -> None:
    gateway, creds = served
    gateway.lost_turn = True
    gateway.frames = [{"type": "STATE_DELTA", "data": {"key": "k"}, "seq": 2}]
    with pytest.raises(live_turn.ProbeTurnError, match="timed out") as info:
        await live_turn.run_probe_turn(creds, message="hi", timeout_s=0.5, ticket_poll_s=0.01)
    assert info.value.session_id
    assert info.value.session_id in str(info.value)


@pytest.mark.asyncio
async def test_a_turn_still_running_in_the_session_is_refused_before_the_post(served) -> None:
    gateway, creds = served
    gateway.in_flight_on_attach = True
    sid = str(uuid.uuid4())
    gateway.known_sessions.add(sid)
    with pytest.raises(live_turn.ProbeTurnError, match="still running") as info:
        await live_turn.run_probe_turn(creds, message="hi", session_id=sid)
    assert info.value.session_id == sid
    assert "post_chat" not in gateway.events


@pytest.mark.asyncio
async def test_a_done_of_an_earlier_turn_is_not_taken_for_the_new_one(served) -> None:
    gateway, creds = served
    sid = str(uuid.uuid4())
    gateway.known_sessions.add(sid)
    gateway.attach_prelude = [
        {"type": "STATE_DELTA", "data": {"key": "turn_status", "value": {"trace_id": "old"}}}
    ]
    gateway.frames = [
        {"type": "DONE", "seq": None, "trace_id": "old"},
        {"type": "TEXT_DELTA", "data": {"text": "new"}, "seq": 5},
        {"type": "DONE", "seq": None, "trace_id": TRACE},
    ]
    result = await live_turn.run_probe_turn(creds, message="hi", session_id=sid)
    assert result.trace_id == TRACE
    assert result.answer == "new"


@pytest.mark.asyncio
async def test_a_secret_that_straddles_the_body_cut_is_not_leaked(served) -> None:
    gateway, creds = served
    gateway.chat_status = 500
    gateway.chat_body = "x" * 190 + CLIENT_SECRET + " tail"
    with pytest.raises(live_turn.ProbeTurnError) as info:
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert CLIENT_SECRET[:6] not in str(info.value)
    assert "HTTP 500" in str(info.value)


@pytest.mark.asyncio
async def test_pause_frame_is_reported_as_a_note(served) -> None:
    gateway, creds = served
    gateway.frames = [
        {"type": "CONSTRAINT_PAUSE", "seq": 1},
        {"type": "TEXT_DELTA", "data": {"text": "ok"}, "seq": 2},
        {"type": "DONE", "seq": None, "trace_id": TRACE},
    ]
    result = await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert any("CONSTRAINT_PAUSE" in n for n in result.notes)


# -- error paths -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrong_credentials_are_refused_with_no_websocket(served) -> None:
    gateway, creds = served
    bad = ProbeCredentials(
        base_url=creds.base_url,
        client_id="other",
        client_secret="other-secret",
        ws_origin=creds.ws_origin,
    )
    with pytest.raises(live_turn.ProbeTurnError, match="authentication refused"):
        await live_turn.run_probe_turn(bad, message="hi", ticket_poll_s=0.01)
    assert "ws_upgrade" not in gateway.events


@pytest.mark.asyncio
async def test_redirect_is_not_followed(served) -> None:
    gateway, creds = served
    gateway.chat_status = 302
    gateway.chat_headers = {"Location": "/login"}
    with pytest.raises(live_turn.ProbeTurnError, match="authentication refused"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert "/login" not in gateway.requested_paths


@pytest.mark.asyncio
async def test_websocket_redirect_is_not_followed(served) -> None:
    gateway, creds = served
    gateway.ws_redirect = True
    with pytest.raises(live_turn.ProbeTurnError, match="redirect refused"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert "elsewhere" not in gateway.events


@pytest.mark.asyncio
async def test_cost_cap_429_is_named(served) -> None:
    gateway, creds = served
    gateway.chat_status = 429
    with pytest.raises(live_turn.ProbeTurnError, match="HTTP 429"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_budget_denied_503_is_named(served) -> None:
    gateway, creds = served
    gateway.chat_status = 503
    gateway.chat_body = '{"error": "budget_denied", "role": "primary", "time_window": "daily", "cap": "1", "spend": "2"}'
    with pytest.raises(live_turn.ProbeTurnError, match="budget denied .*role=primary"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_other_server_error_names_the_status(served) -> None:
    gateway, creds = served
    gateway.chat_status = 500
    gateway.chat_body = "internal"
    with pytest.raises(live_turn.ProbeTurnError, match="HTTP 500: internal"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_unknown_existing_session_is_a_clear_error(served) -> None:
    _, creds = served
    with pytest.raises(live_turn.ProbeTurnError, match="does not exist"):
        await live_turn.run_probe_turn(creds, message="hi", session_id=str(uuid.uuid4()))


@pytest.mark.asyncio
async def test_run_error_frame_fails_and_keeps_the_trace(served) -> None:
    gateway, creds = served
    gateway.frames = [
        {
            "type": "RUN_ERROR",
            "seq": 1,
            "trace_id": TRACE,
            "data": {"category": "model_unavailable", "reason": "down"},
        }
    ]
    with pytest.raises(
        live_turn.ProbeTurnError, match="RUN_ERROR category=model_unavailable"
    ) as info:
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert info.value.trace_id == TRACE
    uuid.UUID(info.value.session_id or "")


@pytest.mark.asyncio
async def test_cancelled_frame_fails(served) -> None:
    gateway, creds = served
    gateway.frames = [
        {"type": "CANCELLED", "seq": 1, "trace_id": TRACE, "data": {"reason": "user"}}
    ]
    with pytest.raises(live_turn.ProbeTurnError, match="CANCELLED"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_websocket_close_1008_fails_with_the_code(served) -> None:
    gateway, creds = served
    gateway.close_ws_before_frames = 1008
    with pytest.raises(live_turn.ProbeTurnError, match="1008"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_close_in_the_middle_of_the_turn_fails(served) -> None:
    gateway, creds = served
    gateway.frames = [{"type": "TEXT_DELTA", "data": {"text": "a"}, "seq": 1}]
    gateway.ws_close_code_after = 1011
    with pytest.raises(live_turn.ProbeTurnError, match="1011"):
        await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)


@pytest.mark.asyncio
async def test_no_done_frame_times_out(served) -> None:
    gateway, creds = served
    gateway.frames = [{"type": "TEXT_DELTA", "data": {"text": "a"}, "seq": 1}]
    with pytest.raises(live_turn.ProbeTurnError, match="timed out"):
        await live_turn.run_probe_turn(creds, message="hi", timeout_s=0.4, ticket_poll_s=0.01)


# -- model selection (FRE-1910) ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_adopted_selection_is_reported_with_requested_and_adopted(served) -> None:
    gateway, creds = served
    result = await live_turn.run_probe_turn(
        creds, message="hi", model="deployment-a", ticket_poll_s=0.01
    )
    assert result.selection_requested == "deployment-a"
    assert result.selection_adopted == "deployment-a"
    assert result.selection_provenance == "adopted"
    text = live_turn.format_result(result)
    assert "model_requested: deployment-a" in text
    assert "model_adopted: deployment-a (adopted)" in text


@pytest.mark.asyncio
async def test_a_refused_selection_raises_before_the_websocket_opens(served) -> None:
    gateway, creds = served
    gateway.selection_provenance = "default"
    gateway.selection_key = "default-key"
    with pytest.raises(live_turn.ModelNotAdoptedError) as info:
        await live_turn.run_probe_turn(
            creds, message="hi", model="deployment-a", ticket_poll_s=0.01
        )
    assert info.value.requested == "deployment-a"
    assert info.value.adopted == "default-key"
    assert info.value.provenance == "default"
    assert "deployment-a" in str(info.value) and "default-key" in str(info.value)
    assert gateway.events == ["post_chat"]  # no ticket, no socket, no wait for a wrong-model turn


@pytest.mark.asyncio
async def test_a_substituted_selection_raises_even_when_provenance_says_adopted(served) -> None:
    gateway, creds = served
    gateway.selection_key = "another-deployment"
    with pytest.raises(live_turn.ModelNotAdoptedError, match="another-deployment"):
        await live_turn.run_probe_turn(
            creds, message="hi", model="deployment-a", ticket_poll_s=0.01
        )


@pytest.mark.asyncio
async def test_a_gateway_that_reports_no_selection_is_not_trusted(served) -> None:
    gateway, creds = served
    gateway.chat_body = '{"status": "streaming"}'
    with pytest.raises(live_turn.ModelNotAdoptedError, match="reported no selection"):
        await live_turn.run_probe_turn(
            creds, message="hi", model="deployment-a", ticket_poll_s=0.01
        )


@pytest.mark.asyncio
async def test_without_a_model_the_output_is_unchanged(served) -> None:
    gateway, creds = served
    gateway.chat_body = '{"status": "streaming"}'  # no selection fields: nothing to check
    result = await live_turn.run_probe_turn(creds, message="hi", ticket_poll_s=0.01)
    assert result.selection_requested is None
    text = live_turn.format_result(result)
    assert "model_requested" not in text and "model_adopted" not in text
    assert [line.split(":")[0] for line in text.splitlines()[:5]] == [
        "session_id",
        "trace_id",
        "time_to_first_token_s",
        "total_time_s",
        "answer",
    ]


@pytest.mark.asyncio
async def test_main_exits_1_on_a_refused_selection_and_prints_requested_and_adopted(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway, creds = served
    gateway.selection_provenance = "default"
    gateway.selection_key = "default-key"
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    code = await _run_main(
        ["--message", "x", "--model", "deployment-a", "--credentials", str(path)]
    )
    out = capsys.readouterr()
    assert code == 1
    assert "model_requested: deployment-a" in out.out
    assert "model_adopted: default-key (default)" in out.out
    assert "not adopted" in out.err
    assert CLIENT_SECRET not in out.out + out.err


@pytest.mark.asyncio
async def test_main_exits_0_and_prints_both_keys_when_adopted(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway, creds = served
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    code = await _run_main(
        ["--message", "x", "--model", "deployment-a", "--credentials", str(path)]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "model_requested: deployment-a" in out
    assert "model_adopted: deployment-a (adopted)" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argv", "expected"), [([], live_turn.DEFAULT_TURN_TIMEOUT_S), (["--timeout", "600"], 600.0)]
)
async def test_the_timeout_reaches_the_turn_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], expected: float
) -> None:
    seen: dict[str, float] = {}

    async def fake_run(creds, **kwargs):  # noqa: ANN001, ANN003, ANN202
        seen["timeout_s"] = kwargs["timeout_s"]
        return live_turn.TurnResult("s", None, "", None, 0.0, "client")

    monkeypatch.setattr(live_turn, "run_probe_turn", fake_run)
    path = _write_credentials(tmp_path / "creds", "https://gateway.example.invalid")
    code = await _run_main(["--message", "x", "--credentials", str(path), *argv])
    assert code == 0
    assert seen["timeout_s"] == expected
    assert live_turn.DEFAULT_TURN_TIMEOUT_S == 240.0


@pytest.mark.asyncio
async def test_the_timeout_sets_how_long_the_websocket_wait_lasts(served) -> None:
    gateway, creds = served
    gateway.frames = [{"type": "TEXT_DELTA", "data": {"text": "a"}, "seq": 1}]
    started = time.monotonic()
    with pytest.raises(live_turn.ProbeTurnError, match="timed out"):
        await live_turn.run_probe_turn(creds, message="hi", timeout_s=0.7, ticket_poll_s=0.01)
    assert 0.6 <= time.monotonic() - started < 5


# -- secrets ---------------------------------------------------------------------------------


def test_the_parser_offers_no_option_for_a_secret() -> None:
    options = [o for a in live_turn._build_parser()._actions for o in a.option_strings]
    assert options  # the parser is not empty
    for option in options:
        for word in ("secret", "password", "token", "client-id", "key"):
            assert word not in option


def test_the_credentials_file_must_be_0600_or_narrower(tmp_path: Path) -> None:
    path = _write_credentials(tmp_path / "creds", "https://gateway.example.invalid", mode=0o644)
    with pytest.raises(ProbeConfigError, match="0644"):
        load_credentials(path)
    path.chmod(0o640)
    with pytest.raises(ProbeConfigError, match="0640"):
        load_credentials(path)
    path.chmod(0o400)
    assert load_credentials(path).client_id == CLIENT_ID
    path.chmod(0o600)
    creds = load_credentials(path)
    assert creds.ws_origin == "https://gateway.example.invalid"
    assert CLIENT_SECRET not in repr(creds)


def test_a_wide_file_error_does_not_print_the_secret(tmp_path: Path) -> None:
    path = _write_credentials(tmp_path / "creds", "https://gateway.example.invalid", mode=0o666)
    with pytest.raises(ProbeConfigError) as info:
        load_credentials(path)
    assert CLIENT_SECRET not in str(info.value)
    assert CLIENT_ID not in str(info.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://gateway.example.invalid",
        "https://user:pw@gateway.example.invalid",
        "https://gateway.example.invalid/path",
        "ftp://gateway.example.invalid",
    ],
)
def test_unsafe_base_urls_are_refused(tmp_path: Path, url: str) -> None:
    with pytest.raises(ProbeConfigError):
        load_credentials(_write_credentials(tmp_path / "creds", url))


def test_missing_keys_are_named_without_values(tmp_path: Path) -> None:
    path = tmp_path / "creds"
    path.write_text("PROBE_BASE_URL=https://gateway.example.invalid\n")
    path.chmod(0o600)
    with pytest.raises(ProbeConfigError, match="CF_PROBE_CLIENT_ID, CF_PROBE_CLIENT_SECRET"):
        load_credentials(path)


def test_redactor_hides_secrets_and_tickets() -> None:
    redact = Redactor(["abc123", ""])
    redact.add("tick-value")
    out = redact("x abc123 y wss://h/ws/s?ticket=whatever&a=1 tick-value")
    assert "abc123" not in out
    assert "whatever" not in out
    assert "tick-value" not in out
    assert "a=1" in out


def test_position_is_validated() -> None:
    for bad in ("1,2", "a,b,c", "95,0,10", "0,200,10", "0,0,-1"):
        with pytest.raises(ValueError):
            live_turn.parse_position(bad)


@pytest.mark.asyncio
async def test_main_prints_five_fields_and_no_secret_anywhere(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str], _isolated_structlog
) -> None:
    live_turn._configure_logging(live_turn._LOG_REDACTOR)  # as the __main__ block does
    gateway, creds = served
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    code = await _run_main(
        ["--message", "hello", "--credentials", str(path), "--timezone", "Europe/Example"]
    )
    out = capsys.readouterr()
    assert code == 0
    for key in (
        "session_id:",
        "trace_id: " + TRACE,
        "time_to_first_token_s:",
        "total_time_s:",
        "answer:",
    ):
        assert key in out.out
    for secret in (CLIENT_ID, CLIENT_SECRET, TICKET):
        assert secret not in out.out
        assert secret not in out.err
    assert "probe_turn_started" in out.err  # the log line exists, and it is clean


@pytest.mark.asyncio
async def test_main_redacts_a_secret_that_the_server_echoes(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str], _isolated_structlog
) -> None:
    live_turn._configure_logging(live_turn._LOG_REDACTOR)  # as the __main__ block does
    gateway, creds = served
    gateway.chat_status = 500
    gateway.chat_body = f"oops {CLIENT_SECRET} and ticket={TICKET} and {CLIENT_ID}"
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    code = await _run_main(["--message", "hello", "--credentials", str(path)])
    out = capsys.readouterr()
    assert code == 1
    assert "HTTP 500" in out.err
    for secret in (CLIENT_ID, CLIENT_SECRET, TICKET):
        assert secret not in out.out
        assert secret not in out.err


@pytest.mark.asyncio
async def test_main_leaves_the_global_logging_unchanged(served, tmp_path: Path) -> None:
    """Calling ``main()`` in-process must not reconfigure structlog or the stdlib root logger."""
    import logging

    gateway, creds = served
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    root = logging.getLogger()
    before = (
        structlog.get_config(),
        structlog.is_configured(),
        list(root.handlers),
        root.level,
    )
    assert await _run_main(["--message", "hello", "--credentials", str(path)]) == 0
    after = (structlog.get_config(), structlog.is_configured(), list(root.handlers), root.level)
    assert after == before
    assert after[0]["processors"] is before[0]["processors"]


def test_only_the_main_block_configures_logging() -> None:
    source = Path(live_turn.__file__).read_text()
    assert source.count("_configure_logging(") == 2  # the definition and the __main__ call
    tail = source.split('if __name__ == "__main__":')[1]
    assert "_configure_logging(_LOG_REDACTOR)" in tail


@pytest.mark.asyncio
async def test_main_refuses_a_wide_credentials_file(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway, creds = served
    path = _write_credentials(tmp_path / "creds", creds.base_url, mode=0o644)
    code = await _run_main(["--message", "hello", "--credentials", str(path)])
    out = capsys.readouterr()
    assert code == 2
    assert "0644" in out.err
    assert gateway.events == []  # no request left the runner
    assert CLIENT_SECRET not in out.err


@pytest.mark.asyncio
async def test_main_failure_still_prints_the_session_and_trace(
    served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway, creds = served
    gateway.frames = [
        {"type": "RUN_ERROR", "seq": 1, "trace_id": TRACE, "data": {"category": "c", "reason": "r"}}
    ]
    path = _write_credentials(tmp_path / "creds", creds.base_url)
    code = await _run_main(["--message", "hello", "--credentials", str(path)])
    out = capsys.readouterr()
    assert code == 1
    assert f"trace_id: {TRACE}" in out.out
    assert "session_id:" in out.out


@pytest.mark.asyncio
async def test_main_rejects_model_with_session(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _write_credentials(tmp_path / "creds", "https://gateway.example.invalid")
    code = await _run_main(
        [
            "--message",
            "x",
            "--session",
            str(uuid.uuid4()),
            "--model",
            "m",
            "--credentials",
            str(path),
        ]
    )
    assert code == 2
    assert "new session only" in capsys.readouterr().err


async def _run_main(argv: list[str]) -> int:
    """Run the blocking CLI in a worker thread, so the fake server's loop keeps serving."""
    import asyncio

    return await asyncio.to_thread(live_turn.main, argv)


def test_log_lines_redact_a_secret_that_reaches_a_field(
    capsys: pytest.CaptureFixture[str], _isolated_structlog
) -> None:
    redact = Redactor([CLIENT_SECRET])
    live_turn._configure_logging(redact)
    live_turn._log().info("probe_check", detail=f"x {CLIENT_SECRET} y", count=3)
    err = capsys.readouterr().err
    assert "probe_check" in err
    assert CLIENT_SECRET not in err
    assert "***" in err


def test_env_is_not_read_for_secrets() -> None:
    """The runner takes its secret from the file only: an environment value changes nothing."""
    source = Path(live_turn.__file__).read_text()
    assert "os.environ" not in source
    assert "getenv" not in source
