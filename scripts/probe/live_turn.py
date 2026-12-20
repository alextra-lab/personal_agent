"""Send one test turn to the gateway as the probe user and print the result (FRE-1888).

Run it as ``make probe-turn MSG="..."``. It talks to the **public** hostname with the
Cloudflare Access service-token headers. Cloudflare checks the token and signs the JWT that the
gateway verifies (ADR-0153 D11). It never talks to the loopback port of the gateway.

The wire protocol is the one of the PWA (``docs/guides/AGUI_STREAMING_REFERENCE.md``):

1. ``POST /chat/stream`` (form) returns at once. The answer comes over a WebSocket.
2. ``POST /api/ws-ticket`` (JSON) mints a single-use ticket for the session.
3. ``GET /ws/{session_id}?ticket=...`` upgrades. The first frame is ``CONNECT``.
4. ``TEXT_DELTA`` frames carry the answer. ``DONE`` carries the ``trace_id`` and ends the turn.

Order of calls:

* **New session** (no ``--session``). The runner makes a UUID and posts the turn first, as the
  PWA does, so the model choice (``--model``) is adopted for the new session. The WebSocket
  attaches after that and the server replays the turn from its start. The time to first token
  then includes the time to connect. The server-side value is in the ``route_traces`` row
  (``make probe-read``).
* **Existing session** (``--session``). The WebSocket attaches first, then the turn is posted.
  The time to first token is then a true client-side value. The server ignores a model choice
  for an existing session, so ``--model`` is refused there.

Secrets: the client id and secret travel only in HTTP headers. The WebSocket ticket is in the
URL query. None of them is in argv, in a log line or in an error message. Every message passes
through :class:`scripts.probe.credentials.Redactor`.

Model selection (FRE-1910): the answer of ``POST /chat/stream`` holds the selection that the
gateway resolved (``primary_selection``) and its provenance (``selection_provenance``: ``adopted``,
``default`` or ``stored``). The runner reads the model that was adopted from that answer, never from
what it requested. With ``--model``, a selection that is not adopted, or that names another key,
ends the run with exit code 1 at once, before the WebSocket opens. The turn is already posted and
runs on the gateway on the model it chose, so its result is not valid for the requested model.

Exit codes: 0 the turn finished; 1 the turn failed (auth, budget, error event, timeout, model not
adopted); 2 bad arguments or credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlsplit

import aiohttp
import structlog

from scripts.probe.credentials import (
    DEFAULT_CREDENTIALS_PATH,
    ProbeConfigError,
    ProbeCredentials,
    Redactor,
    load_credentials,
)


def _refuse_redirects() -> aiohttp.TraceConfig:
    """Build a trace config that aborts on a redirect.

    ``ws_connect`` follows redirects, and the session holds the Access headers. A redirect would
    carry them, and the ticket, to another host.
    """

    async def on_redirect(
        _session: aiohttp.ClientSession, _ctx: Any, params: aiohttp.TraceRequestRedirectParams
    ) -> None:
        raise aiohttp.ClientError(f"redirect refused (HTTP {params.response.status})")

    config = aiohttp.TraceConfig()
    config.on_request_redirect.append(on_redirect)
    return config


def _log() -> Any:
    """Return a fresh logger, so the CLI's own configuration always applies."""
    return structlog.get_logger(__name__)


DEFAULT_TURN_TIMEOUT_S: Final = 240.0
_HTTP_TIMEOUT_S: Final = 30.0
_ATTACH_TIMEOUT_S: Final = 20.0
_TICKET_WAIT_NEW_SESSION_S: Final = 30.0
_PING_EVERY_S: Final = 20.0
_BODY_EXCERPT_CHARS: Final = 200
_PAUSE_FRAMES: Final = frozenset({"tool_approval_request", "CONSTRAINT_PAUSE", "INTERRUPT"})
_ERROR_FRAMES: Final = frozenset({"RUN_ERROR", "CANCELLED"})


class ProbeTurnError(Exception):
    """The turn failed. The message is already redacted.

    Attributes:
        session_id: The session of the turn, when known.
        trace_id: The trace of the turn, when a frame carried it.
    """

    def __init__(
        self, message: str, *, session_id: str | None = None, trace_id: str | None = None
    ) -> None:
        """Create the error.

        Args:
            message: What failed. It must hold no secret.
            session_id: The session of the turn, when known.
            trace_id: The trace of the turn, when known.
        """
        super().__init__(message)
        self.session_id = session_id
        self.trace_id = trace_id


class ModelNotAdoptedError(ProbeTurnError):
    """The gateway did not adopt the requested model. The turn runs on another one.

    Attributes:
        requested: The key that ``--model`` asked for.
        adopted: The key that the gateway resolved, or ``None`` when it reported none.
        provenance: The ``selection_provenance`` of the answer, or ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        requested: str,
        adopted: str | None,
        provenance: str | None,
        session_id: str | None = None,
    ) -> None:
        """Create the error.

        Args:
            message: What failed. It must hold no secret.
            requested: The key that ``--model`` asked for.
            adopted: The key that the gateway resolved, or ``None``.
            provenance: The ``selection_provenance`` of the answer, or ``None``.
            session_id: The session of the turn.
        """
        super().__init__(message, session_id=session_id)
        self.requested = requested
        self.adopted = adopted
        self.provenance = provenance


@dataclass(frozen=True)
class TurnResult:
    """What one probe turn returned.

    Attributes:
        session_id: The session of the turn.
        trace_id: The trace of the turn, from the ``DONE`` frame.
        answer: The answer text, the ``TEXT_DELTA`` frames joined.
        time_to_first_token_s: Seconds from the post to the first text, or ``None``.
        total_time_s: Seconds from the post to ``DONE``.
        ttft_basis: ``client`` for an existing session, ``client+connect`` for a new one.
        notes: Remarks for the reader, for example a pause that the probe could not answer.
        selection_requested: The ``--model`` key, or ``None`` when none was given.
        selection_adopted: The ``primary_selection`` that the gateway reported, when a model was
            requested.
        selection_provenance: The ``selection_provenance`` that the gateway reported, when a
            model was requested.
    """

    session_id: str
    trace_id: str | None
    answer: str
    time_to_first_token_s: float | None
    total_time_s: float
    ttft_basis: str
    notes: tuple[str, ...] = ()
    selection_requested: str | None = None
    selection_adopted: str | None = None
    selection_provenance: str | None = None


@dataclass
class _TurnState:
    """Mutable state while frames arrive."""

    session_id: str
    started: float = 0.0
    first_token: float | None = None
    trace_id: str | None = None
    parts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    seen_seq: set[int] = field(default_factory=set)
    #: Trace ids seen before the post. A terminal frame that names one belongs to an earlier turn.
    prior_traces: set[str] = field(default_factory=set)
    #: The newest ``REPLAY_COMPLETE`` frame, for the run loop.
    replay_complete: dict[str, Any] | None = None
    recovered: bool = False


def check_selection(
    answer: dict[str, Any], requested: str, *, session_id: str, redact: Redactor
) -> tuple[str, str]:
    """Check that the gateway adopted the requested model.

    The values come from the answer of ``POST /chat/stream``: the selection that the gateway
    resolved and applies to the turn. A gateway that reports neither is not trusted.

    Args:
        answer: The JSON answer of the post.
        requested: The key that ``--model`` asked for.
        session_id: The session of the turn, for the error.
        redact: Redactor for the message.

    Returns:
        ``(adopted_key, provenance)``.

    Raises:
        ModelNotAdoptedError: The provenance is not ``adopted``, or the key is not the requested one.
    """
    adopted = answer.get("primary_selection")
    provenance = answer.get("selection_provenance")
    adopted = adopted if isinstance(adopted, str) else None
    provenance = provenance if isinstance(provenance, str) else None
    if adopted is None or provenance is None:
        detail = "the gateway reported no selection"
    elif provenance != "adopted" or adopted != requested:
        detail = f"the gateway chose {adopted} (provenance {provenance})"
    else:
        return adopted, provenance
    raise ModelNotAdoptedError(
        redact(
            f"model not adopted: requested {requested}; {detail}. The turn runs on another "
            f"model; its result is not valid for {requested} (session_id={session_id})"
        ),
        requested=requested,
        adopted=redact(adopted) if adopted else None,
        provenance=redact(provenance) if provenance else None,
        session_id=session_id,
    )


def parse_position(text: str, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> str:
    """Turn ``lat,lon,accuracy`` into the ``client_position`` JSON of the PWA.

    Args:
        text: Latitude, longitude and accuracy in metres, separated by commas.
        now: Clock for ``captured_at``.

    Returns:
        JSON with ``latitude``, ``longitude``, ``accuracy_m`` and ``captured_at``.

    Raises:
        ValueError: The text is not three numbers in range.
    """
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 3:
        raise ValueError("position must be lat,lon,accuracy")
    try:
        latitude, longitude, accuracy = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError("position must be three numbers: lat,lon,accuracy") from exc
    if not -90.0 <= latitude <= 90.0 or not -180.0 <= longitude <= 180.0 or accuracy < 0:
        raise ValueError("position out of range")
    return json.dumps(
        {
            "latitude": latitude,
            "longitude": longitude,
            "accuracy_m": accuracy,
            "captured_at": now().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
    )


def build_form(
    *,
    message: str,
    session_id: str,
    client_msg_id: str,
    model: str | None,
    timezone: str | None,
    position_json: str | None,
) -> dict[str, str]:
    """Build the form body of ``POST /chat/stream`` with the PWA's field names.

    Args:
        message: The user message.
        session_id: The session UUID.
        client_msg_id: Idempotency key.
        model: Deployment key for ``primary_selection``, or ``None``.
        timezone: IANA time zone for ``client_timezone``, or ``None``.
        position_json: ``client_position`` JSON, or ``None``.

    Returns:
        The form fields. A field with no value is left out.
    """
    form = {"message": message, "session_id": session_id, "client_msg_id": client_msg_id}
    if model:
        form["primary_selection"] = model
    if timezone:
        form["client_timezone"] = timezone
    if position_json:
        form["client_position"] = position_json
    return form


def _ws_url(base_url: str, session_id: str, ticket: str) -> str:
    parts = urlsplit(base_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}/ws/{quote(session_id, safe='')}?ticket={quote(ticket)}"


class _Gateway:
    """The HTTP and WebSocket calls to the gateway, with redacted errors."""

    def __init__(
        self,
        creds: ProbeCredentials,
        http: aiohttp.ClientSession,
        redact: Redactor,
        session_id: str,
    ) -> None:
        self._creds = creds
        self._http = http
        self._redact = redact
        self._session_id = session_id

    @property
    def session_id(self) -> str:
        """The session of the turn."""
        return self._session_id

    def fail(self, message: str, *, trace_id: str | None = None) -> ProbeTurnError:
        """Build a redacted error that carries the session id."""
        return ProbeTurnError(self._redact(message), session_id=self._session_id, trace_id=trace_id)

    async def _request(
        self, path: str, *, data: dict[str, str] | None = None, json_body: Any = None
    ) -> tuple[int, Any, str]:
        """POST to ``path``. Return the status, the parsed JSON (or ``None``) and the text."""
        try:
            async with self._http.post(
                self._creds.base_url + path,
                data=data,
                json=json_body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S),
            ) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise self.fail(f"request to {path} failed: {type(exc).__name__}: {exc}") from exc
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return status, parsed, text

    def _raise_for_status(self, path: str, status: int, parsed: Any, text: str) -> None:
        if 300 <= status < 400 or status in (401, 403):
            raise self.fail(
                f"{path}: authentication refused (HTTP {status}). Check the probe token and "
                "that the gateway maps it to the probe user."
            )
        if status == 429:
            raise self.fail(
                f"{path}: HTTP 429. The probe daily cost cap or a rate limit stopped it."
            )
        if status == 503 and isinstance(parsed, dict) and parsed.get("error") == "budget_denied":
            detail = ", ".join(
                f"{k}={parsed.get(k)}"
                for k in ("role", "time_window", "cap", "spend", "reset_time")
            )
            raise self.fail(f"{path}: budget denied ({detail})")
        if not 200 <= status < 300:
            excerpt = self._redact(text)[:_BODY_EXCERPT_CHARS].replace("\n", " ")
            raise self.fail(f"{path}: HTTP {status}: {excerpt}")

    async def post_chat(self, form: dict[str, str]) -> dict[str, Any]:
        """Post the turn. It returns at once; the answer comes over the WebSocket.

        Returns:
            The JSON answer of the post, which holds the selection that the gateway resolved.
            An empty dict when the answer is not a JSON object.
        """
        status, parsed, text = await self._request("/chat/stream", data=form)
        self._raise_for_status("/chat/stream", status, parsed, text)
        return parsed if isinstance(parsed, dict) else {}

    async def mint_ticket(self, *, wait_s: float, poll_s: float, clock: Callable[[], float]) -> str:
        """Mint a WebSocket ticket. A new session has no row yet, so retry on 404 up to ``wait_s``."""
        deadline = clock() + wait_s
        while True:
            status, parsed, text = await self._request(
                "/api/ws-ticket", json_body={"session_id": self._session_id}
            )
            if status == 404 and clock() < deadline:
                await asyncio.sleep(poll_s)
                continue
            if status == 404:
                raise self.fail(
                    "/api/ws-ticket: HTTP 404. The session does not exist for the probe user."
                )
            self._raise_for_status("/api/ws-ticket", status, parsed, text)
            ticket = parsed.get("ticket") if isinstance(parsed, dict) else None
            if not isinstance(ticket, str) or not ticket:
                raise self.fail("/api/ws-ticket: the response holds no ticket")
            self._redact.add(ticket)
            return ticket

    async def connect(
        self, ticket: str, *, attach: bool = True, last_seq: int = 0
    ) -> aiohttp.ClientWebSocketResponse:
        """Open the WebSocket and send the ``CONNECT`` frame.

        Args:
            ticket: A fresh single-use ticket.
            attach: ``True`` to attach (replay the turn in flight). ``False`` to replay the
                persisted events after ``last_seq``.
            last_seq: The watermark of a plain reconnect.
        """
        url = _ws_url(self._creds.base_url, self._session_id, ticket)
        try:
            ws = await self._http.ws_connect(
                url, origin=self._creds.ws_origin, timeout=aiohttp.ClientWSTimeout(ws_close=10.0)
            )
            connect: dict[str, Any] = {"type": "CONNECT", "last_seq": last_seq}
            if attach:
                connect["attach"] = True
            await ws.send_json(connect)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise self.fail(f"WebSocket upgrade failed: {type(exc).__name__}: {exc}") from exc
        return ws


class _Pinger:
    """Send the application ``PING`` on a fixed timer.

    The gateway closes a socket after 60 s without a client message, however many frames it sends
    itself. So a ping must not wait for a quiet receive: a streaming turn is never quiet.
    """

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, clock: Callable[[], float]) -> None:
        self._ws = ws
        self._clock = clock
        self._last = clock()

    def until_next(self) -> float:
        """Return the seconds until the next ping is due (never negative)."""
        return max(0.0, self._last + _PING_EVERY_S - self._clock())

    async def send_if_due(self) -> None:
        """Send a ``PING`` when the interval has passed since the last client message."""
        if self.until_next() <= 0:
            await self._ws.send_json({"type": "PING"})
            self._last = self._clock()


async def _next_frame(
    ws: aiohttp.ClientWebSocketResponse,
    pinger: _Pinger,
    *,
    deadline: float,
    clock: Callable[[], float],
    gw: _Gateway,
) -> dict[str, Any]:
    """Return the next JSON frame. Ping on the timer while waiting, as the PWA does."""
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise gw.fail(f"timed out waiting for the turn to finish (session_id={gw.session_id})")
        await pinger.send_if_due()
        try:
            msg = await ws.receive(timeout=min(remaining, pinger.until_next()))
        except TimeoutError:
            continue
        if msg.type == aiohttp.WSMsgType.TEXT:
            try:
                frame = json.loads(msg.data)
            except ValueError:
                continue
            if isinstance(frame, dict):
                return frame
            continue
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        ):
            raise gw.fail(f"WebSocket closed before the turn finished (code {ws.close_code})")
        if msg.type == aiohttp.WSMsgType.ERROR:
            raise gw.fail(f"WebSocket error: {type(ws.exception()).__name__}")


def _trace_ids_in(value: Any) -> set[str]:
    """Collect every ``trace_id`` string in a frame, however deep."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "trace_id" and isinstance(item, str) and item:
                found.add(item)
            else:
                found |= _trace_ids_in(item)
    elif isinstance(value, list):
        for item in value:
            found |= _trace_ids_in(item)
    return found


async def _await_attach(
    ws: aiohttp.ClientWebSocketResponse,
    pinger: _Pinger,
    state: _TurnState,
    *,
    clock: Callable[[], float],
    gw: _Gateway,
) -> None:
    """Read frames until ``REPLAY_COMPLETE``, so the next frames belong to the new turn.

    Raises:
        ProbeTurnError: A turn of an earlier message still runs in the session. Its frames and
            its ``DONE`` would be read as the new turn's.
    """
    deadline = clock() + _ATTACH_TIMEOUT_S
    while True:
        frame = await _next_frame(ws, pinger, deadline=deadline, clock=clock, gw=gw)
        state.prior_traces |= _trace_ids_in(frame)
        if frame.get("type") == "REPLAY_COMPLETE":
            if frame.get("turn_in_flight") is True:
                raise gw.fail(
                    "a turn of this session is still running; refusing to send a second one "
                    f"(session_id={gw.session_id})"
                )
            return


def _handle_frame(
    frame: dict[str, Any], state: _TurnState, clock: Callable[[], float]
) -> str | None:
    """Fold one frame into ``state``.

    Returns:
        ``"done"`` or ``"error"`` on a terminal frame, ``"replay_complete"`` at the end of a
        replay, otherwise ``None``.
    """
    seq = frame.get("seq")
    if isinstance(seq, int):
        if seq in state.seen_seq:
            return None
        state.seen_seq.add(seq)
    ftype = frame.get("type")
    if ftype == "REPLAY_COMPLETE":
        state.replay_complete = frame
        return "replay_complete"
    trace = frame.get("trace_id")
    if isinstance(trace, str) and trace in state.prior_traces:
        return None  # a frame of an earlier turn
    if isinstance(trace, str) and trace and state.trace_id is None:
        state.trace_id = trace
    if ftype == "TEXT_DELTA":
        data = frame.get("data")
        text = data.get("text") if isinstance(data, dict) else None
        if isinstance(text, str) and text:
            if state.first_token is None:
                state.first_token = clock()
            state.parts.append(text)
        return None
    if ftype == "DONE":
        return "done"
    if ftype in _ERROR_FRAMES:
        return "error"
    if isinstance(ftype, str) and ftype in _PAUSE_FRAMES:
        note = f"the turn paused for a decision ({ftype}); the probe cannot answer it"
        if note not in state.notes:
            state.notes.append(note)
    return None


def _error_text(frame: dict[str, Any]) -> str:
    data = frame.get("data")
    if frame.get("type") == "RUN_ERROR" and isinstance(data, dict):
        return f"RUN_ERROR category={data.get('category')} reason={data.get('reason')}"
    reason = data.get("reason") if isinstance(data, dict) else None
    return f"{frame.get('type')} reason={reason}"


def _turn_missed(state: _TurnState, is_new: bool) -> bool:
    """Return whether an attach reports no turn in flight and no ``DONE`` was seen.

    Only a new session can be in this state: an existing session attaches before the post.
    """
    frame = state.replay_complete
    return (
        is_new
        and not state.recovered
        and frame is not None
        and frame.get("turn_in_flight") is False
    )


async def run_probe_turn(
    creds: ProbeCredentials,
    *,
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    timezone: str | None = None,
    position_json: str | None = None,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    redact: Redactor | None = None,
    clock: Callable[[], float] = time.monotonic,
    ticket_poll_s: float = 0.5,
) -> TurnResult:
    """Send one turn and wait for its ``DONE`` frame.

    Args:
        creds: The probe credentials.
        message: The user message.
        session_id: An existing session to continue, or ``None`` for a new one.
        model: Deployment key for a new session (``primary_selection``).
        timezone: IANA time zone (``client_timezone``).
        position_json: ``client_position`` JSON from :func:`parse_position`.
        timeout_s: Seconds to wait for the turn after the post.
        redact: Redactor that holds the secrets. A new one is made when ``None``.
        clock: Monotonic clock, injectable for tests.
        ticket_poll_s: Pause between ticket retries for a new session.

    Returns:
        The result of the turn.

    Raises:
        ProbeTurnError: Authentication, budget, ticket, upgrade, error frame or timeout.
        ValueError: ``model`` is set together with ``session_id``.
    """
    if model and session_id:
        raise ValueError(
            "--model applies to a new session only; the server keeps the stored choice"
        )
    redact = redact or Redactor(creds.secret_values())
    is_new = session_id is None
    sid = session_id or str(uuid.uuid4())
    form = build_form(
        message=message,
        session_id=sid,
        client_msg_id=str(uuid.uuid4()),
        model=model,
        timezone=timezone,
        position_json=position_json,
    )
    state = _TurnState(session_id=sid)
    adopted_key: str | None = None
    provenance: str | None = None
    _log().info("probe_turn_started", session_id=sid, new_session=is_new, model=model or None)
    async with aiohttp.ClientSession(
        headers=creds.headers(), trace_configs=[_refuse_redirects()]
    ) as http:
        gw = _Gateway(creds, http, redact, sid)
        if is_new:
            state.started = clock()
            deadline = state.started + timeout_s
            answer = await gw.post_chat(form)
            if model:
                adopted_key, provenance = check_selection(
                    answer, model, session_id=sid, redact=redact
                )
            ticket = await gw.mint_ticket(
                wait_s=_TICKET_WAIT_NEW_SESSION_S, poll_s=ticket_poll_s, clock=clock
            )
            ws = await gw.connect(ticket)
            pinger = _Pinger(ws, clock)
        else:
            ticket = await gw.mint_ticket(wait_s=0.0, poll_s=ticket_poll_s, clock=clock)
            ws = await gw.connect(ticket)
            pinger = _Pinger(ws, clock)
            await _await_attach(ws, pinger, state, clock=clock, gw=gw)
            state.started = clock()
            deadline = state.started + timeout_s
            await gw.post_chat(form)
        try:
            while True:
                frame = await _next_frame(ws, pinger, deadline=deadline, clock=clock, gw=gw)
                outcome = _handle_frame(frame, state, clock)
                if outcome == "error":
                    raise gw.fail(_error_text(frame), trace_id=state.trace_id)
                if outcome == "done":
                    break
                if outcome == "replay_complete" and _turn_missed(state, is_new):
                    # The turn ended before the attach: the server drained its queue and
                    # replays nothing. Reconnect without attach and replay the persisted
                    # events (the series of a new session starts at 1; the event with seq 1
                    # is not replayed).
                    await ws.close()
                    state.recovered = True
                    state.notes.append(
                        "the attach found no turn in flight; the result was read by replay "
                        "from the stored events (seq 1 is not replayed)"
                    )
                    ticket = await gw.mint_ticket(wait_s=0.0, poll_s=ticket_poll_s, clock=clock)
                    ws = await gw.connect(ticket, attach=False, last_seq=1)
                    pinger = _Pinger(ws, clock)
        except ProbeTurnError as exc:
            exc.trace_id = exc.trace_id or state.trace_id
            raise
        finally:
            await ws.close()
    total = clock() - state.started
    ttft = (
        None if state.first_token is None or state.recovered else state.first_token - state.started
    )
    basis = "replayed" if state.recovered else ("client+connect" if is_new else "client")
    _log().info("probe_turn_done", session_id=sid, trace_id=state.trace_id, total_s=round(total, 3))
    return TurnResult(
        session_id=sid,
        trace_id=state.trace_id,
        answer="".join(state.parts),
        time_to_first_token_s=ttft,
        total_time_s=total,
        ttft_basis=basis,
        notes=tuple(state.notes),
        selection_requested=model or None,
        selection_adopted=adopted_key,
        selection_provenance=provenance,
    )


def _selection_lines(
    requested: str | None, adopted: str | None, provenance: str | None
) -> list[str]:
    """Return the ``model_requested`` and ``model_adopted`` lines, or none when no model was asked."""
    if requested is None:
        return []
    return [
        f"model_requested: {requested}",
        f"model_adopted: {adopted or 'none'} ({provenance or 'none'})",
    ]


def format_result(result: TurnResult) -> str:
    """Render a result as ``key: value`` lines, the answer last.

    Args:
        result: The turn result.

    Returns:
        The text to print.
    """
    ttft = "none" if result.time_to_first_token_s is None else f"{result.time_to_first_token_s:.3f}"
    lines = [
        f"session_id: {result.session_id}",
        f"trace_id: {result.trace_id or 'none'}",
        f"time_to_first_token_s: {ttft} ({result.ttft_basis})",
        f"total_time_s: {result.total_time_s:.3f}",
        *(
            _selection_lines(
                result.selection_requested, result.selection_adopted, result.selection_provenance
            )
        ),
        *(f"note: {note}" for note in result.notes),
        "answer:",
        result.answer,
    ]
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe-turn", description="Send one test turn as the probe user (FRE-1888)."
    )
    parser.add_argument("--message", required=True, help="The user message.")
    parser.add_argument("--session", help="UUID of an existing session to continue.")
    parser.add_argument("--model", help="Deployment key for a new session (primary_selection).")
    parser.add_argument("--timezone", help="IANA time zone for client_timezone.")
    parser.add_argument("--position", help="lat,lon,accuracy_m for client_position.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TURN_TIMEOUT_S,
        help="Seconds to wait for the turn after the post (default 240).",
    )
    parser.add_argument(
        "--credentials", type=Path, default=DEFAULT_CREDENTIALS_PATH, help="Mode 0600 file."
    )
    return parser


#: The redactor of the log processor. :func:`main` adds the secrets to it after it has read them.
_LOG_REDACTOR: Final = Redactor()


def _configure_logging(redact: Redactor) -> None:
    """Send log lines to stderr, with every value redacted.

    This changes the global structlog configuration. Only the ``__main__`` block calls it, so
    that importing the module, or calling :func:`main` in-process, changes nothing global.
    """

    def scrub(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
        return {k: redact(v) if isinstance(v, str) else v for k, v in event_dict.items()}

    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            scrub,
            structlog.processors.KeyValueRenderer(key_order=["timestamp", "level", "event"]),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments without the program name. ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 ok, 1 the turn failed, 2 bad arguments or credentials.
    """
    args = _build_parser().parse_args(argv)
    try:
        creds = load_credentials(args.credentials)
    except ProbeConfigError as exc:
        print(f"probe-turn: {exc}", file=sys.stderr)
        return 2
    redact = _LOG_REDACTOR
    for secret in creds.secret_values():
        redact.add(secret)
    try:
        if args.session:
            uuid.UUID(args.session)
        position_json = parse_position(args.position) if args.position else None
        if args.model and args.session:
            raise ValueError("--model applies to a new session only")
    except ValueError as exc:
        print(f"probe-turn: {exc}", file=sys.stderr)
        return 2
    try:
        result = asyncio.run(
            run_probe_turn(
                creds,
                message=args.message,
                session_id=args.session,
                model=args.model,
                timezone=args.timezone,
                position_json=position_json,
                timeout_s=args.timeout,
                redact=redact,
            )
        )
    except ProbeTurnError as exc:
        if exc.session_id:
            print(f"session_id: {exc.session_id}")
        if exc.trace_id:
            print(f"trace_id: {exc.trace_id}")
        if isinstance(exc, ModelNotAdoptedError):
            print("\n".join(_selection_lines(exc.requested, exc.adopted, exc.provenance)))
        print(f"probe-turn: {exc}", file=sys.stderr)
        return 1
    print(format_result(result))
    return 0


if __name__ == "__main__":
    _configure_logging(_LOG_REDACTOR)
    sys.exit(main())
