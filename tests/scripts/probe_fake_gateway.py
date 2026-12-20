"""A fake gateway for the probe runner tests (FRE-1888). It listens on a loopback port only.

It speaks the part of the PWA protocol that the runner uses: ``POST /chat/stream``,
``POST /api/ws-ticket`` and ``GET /ws/{session_id}``. It records every request.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

CLIENT_ID = "fake-client-id.access"
CLIENT_SECRET = "fake-client-secret-0123456789abcdef"
TICKET = "fake-ticket-abcdefghijklmnopqrstuvwxyz0123456789"


@dataclass
class FakeGateway:
    """Scripted behaviour and a record of what the runner sent."""

    frames: list[dict[str, Any]] = field(default_factory=list)
    frame_delay_s: float = 0.0
    known_sessions: set[str] = field(default_factory=set)
    ticket_404_times: int = 0
    chat_status: int = 200
    #: A fixed body for ``POST /chat/stream``. ``None`` makes the fake answer like the gateway:
    #: it echoes ``primary_selection`` and ``selection_provenance``.
    chat_body: str | None = None
    #: What the fake reports as ``selection_provenance`` when a model was requested.
    selection_provenance: str = "adopted"
    #: When set, the fake reports this key as ``primary_selection`` instead of the requested one.
    selection_key: str | None = None
    chat_headers: dict[str, str] = field(default_factory=dict)
    ticket_status: int = 200
    ticket_body: str | None = None
    ws_close_code_after: int | None = None
    ws_redirect: bool = False
    ping_deadline_s: float | None = None
    lost_turn: bool = False
    in_flight_on_attach: bool = False
    attach_prelude: list[dict[str, Any]] = field(default_factory=list)
    replayed_after: list[int] = field(default_factory=list)
    close_ws_before_frames: int | None = None
    # record
    events: list[str] = field(default_factory=list)
    headers: dict[str, dict[str, str]] = field(default_factory=dict)
    form: dict[str, str] = field(default_factory=dict)
    ticket_json: dict[str, Any] = field(default_factory=dict)
    ws_query: dict[str, str] = field(default_factory=dict)
    ws_origin: str | None = None
    ws_messages: list[dict[str, Any]] = field(default_factory=list)
    requested_paths: list[str] = field(default_factory=list)
    _posted: asyncio.Event = field(default_factory=asyncio.Event)
    _tickets_refused: int = 0

    def _record(self, request: web.Request, label: str) -> None:
        self.requested_paths.append(request.path)
        self.events.append(label)
        self.headers[label] = dict(request.headers)

    @staticmethod
    def _authorised(request: web.Request) -> bool:
        return (
            request.headers.get("CF-Access-Client-Id") == CLIENT_ID
            and request.headers.get("CF-Access-Client-Secret") == CLIENT_SECRET
        )

    async def chat_stream(self, request: web.Request) -> web.Response:
        """Handle ``POST /chat/stream``."""
        self._record(request, "post_chat")
        if not self._authorised(request):
            return web.Response(status=401, text="denied")
        self.form = {k: str(v) for k, v in (await request.post()).items()}
        if self.chat_status != 200:
            return web.Response(
                status=self.chat_status, text=self.chat_body or "", headers=self.chat_headers
            )
        self.known_sessions.add(self.form["session_id"])
        self._posted.set()
        return web.Response(text=self._chat_text(), content_type="application/json")

    def _chat_text(self) -> str:
        if self.chat_body is not None:
            return self.chat_body
        requested = self.form.get("primary_selection")
        body: dict[str, Any] = {"session_id": self.form["session_id"], "status": "streaming"}
        body["primary_selection"] = self.selection_key or requested or "default-key"
        body["selection_provenance"] = self.selection_provenance if requested else "default"
        return json.dumps(body)

    async def ws_ticket(self, request: web.Request) -> web.Response:
        """Handle ``POST /api/ws-ticket``."""
        self._record(request, "ticket")
        if not self._authorised(request):
            return web.Response(status=401, text="denied")
        self.ticket_json = await request.json()
        if self.ticket_status != 200:
            return web.Response(status=self.ticket_status, text=self.ticket_body or "boom")
        if self.ticket_json["session_id"] not in self.known_sessions:
            return web.Response(status=404, text="no session")
        if self._tickets_refused < self.ticket_404_times:
            self._tickets_refused += 1
            return web.Response(status=404, text="no session yet")
        return web.json_response({"ticket": TICKET, "expires_in": 30})

    async def ws(self, request: web.Request) -> web.StreamResponse:
        """Handle ``GET /ws/{session_id}``, like the gateway does for attach and for replay."""
        self._record(request, "ws_upgrade")
        self.ws_query = dict(request.query)
        self.ws_origin = request.headers.get("Origin")
        if self.ws_redirect:
            raise web.HTTPFound("/elsewhere")
        if request.query.get("ticket") != TICKET:
            return web.Response(status=403)
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        connect = await sock.receive_json()
        self.ws_messages.append(connect)
        self.events.append("ws_connect")
        if self.close_ws_before_frames is not None:
            await sock.close(code=self.close_ws_before_frames)
            return sock
        attach = connect.get("attach") is True
        last_seq = int(connect.get("last_seq", 0))
        await sock.send_json({"type": "STATE_DELTA", "data": {"key": "x"}, "seq": None})
        for frame in self.attach_prelude:
            await sock.send_json(frame)
        replayed_all = await (self._attach(sock) if attach else self._replay(sock, last_seq))
        if not self._posted.is_set():
            await self._posted.wait()
        if not replayed_all:
            await self._live(sock)
        if self.ws_close_code_after is not None:
            await sock.close(code=self.ws_close_code_after)
            return sock
        # Keep the socket open until the client leaves, and note pings.
        async for msg in sock:
            if msg.type == WSMsgType.TEXT:
                self.ws_messages.append(json.loads(msg.data))
        return sock

    async def _attach(self, sock: web.WebSocketResponse) -> bool:
        """Attach: replay the turn in flight, then ``REPLAY_COMPLETE`` with ``turn_in_flight``.

        Returns:
            Whether the frames of the turn were all sent already.
        """
        if self.lost_turn:
            # The turn ended before the attach: the queue is drained and nothing is replayed.
            await sock.send_json(
                {"type": "REPLAY_COMPLETE", "seq": None, "last_seq": 9, "turn_in_flight": False}
            )
            return True
        if self._posted.is_set():
            # A new session: the turn is already running, so attach replays it from its start.
            for frame in self.frames:
                await sock.send_str(json.dumps(frame))
            in_flight = not any(f.get("type") == "DONE" for f in self.frames)
            await sock.send_json(
                {"type": "REPLAY_COMPLETE", "seq": None, "last_seq": 9, "turn_in_flight": in_flight}
            )
            return True
        await sock.send_json(
            {
                "type": "REPLAY_COMPLETE",
                "seq": None,
                "last_seq": 0,
                "turn_in_flight": self.in_flight_on_attach,
            }
        )
        return False

    async def _replay(self, sock: web.WebSocketResponse, last_seq: int) -> bool:
        """A plain reconnect: replay the persisted events after ``last_seq``."""
        self.replayed_after.append(last_seq)
        for frame in self.frames:
            seq = frame.get("seq")
            if isinstance(seq, int) and seq <= last_seq:
                continue
            await sock.send_str(json.dumps(frame))
        await sock.send_json({"type": "REPLAY_COMPLETE", "seq": None})
        return True

    async def _live(self, sock: web.WebSocketResponse) -> None:
        """Send the frames live. Close the socket when the client stops sending (idle close)."""
        last_client = time.monotonic()

        async def listen() -> None:
            nonlocal last_client
            async for msg in sock:
                if msg.type == WSMsgType.TEXT:
                    last_client = time.monotonic()
                    self.ws_messages.append(json.loads(msg.data))

        listener = asyncio.create_task(listen()) if self.ping_deadline_s else None
        try:
            for frame in self.frames:
                await asyncio.sleep(self.frame_delay_s)
                if self.ping_deadline_s and time.monotonic() - last_client > self.ping_deadline_s:
                    await sock.close(code=1001)  # the gateway's idle close
                    return
                await sock.send_str(json.dumps(frame))
        finally:
            if listener:
                listener.cancel()

    async def elsewhere(self, request: web.Request) -> web.Response:
        """A redirect target. The runner must never reach it."""
        self._record(request, "elsewhere")
        return web.Response(text="reached")

    def app(self) -> web.Application:
        """Build the application."""
        app = web.Application()
        app.router.add_post("/chat/stream", self.chat_stream)
        app.router.add_post("/api/ws-ticket", self.ws_ticket)
        app.router.add_get("/ws/{session_id}", self.ws)
        app.router.add_get("/elsewhere", self.elsewhere)
        return app


def done_script(
    text_parts: tuple[str, ...] = ("Hello ", "world"), trace: str = "t-1"
) -> list[dict[str, Any]]:
    """Return a normal turn: some text deltas, then ``DONE`` with a trace id."""
    frames: list[dict[str, Any]] = [
        {"type": "PHASE_START", "data": {"phase": "x"}, "seq": 1},
    ]
    for i, text in enumerate(text_parts, start=2):
        frames.append({"type": "TEXT_DELTA", "data": {"text": text}, "seq": i})
    frames.append({"type": "DONE", "seq": None, "trace_id": trace})
    return frames


async def start(gateway: FakeGateway) -> TestServer:
    """Start the fake gateway on a loopback port."""
    server = TestServer(gateway.app(), host="127.0.0.1")
    await server.start_server()
    return server
