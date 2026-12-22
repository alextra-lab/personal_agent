"""A fake PWA and gateway on loopback for the browser probe tests (FRE-1919).

One aiohttp application plays both: it serves a small page with the same hooks as the real PWA
(the composer, the send button, the ``Seshat said`` marker) and the three gateway calls of a turn.
It records, for each request, which Cloudflare Access headers and which cookie arrived. It also
plays Cloudflare: a request with both headers gets a ``CF_Authorization`` cookie.

The page does things that a probe must survive: it calls a second origin, follows a redirect to a
host with another name, registers a service worker, and prints what the server saw, secret
included, to the console (the worst case for the redaction).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from aiohttp import web
from aiohttp.test_utils import TestServer

CLIENT_ID = "fake-id-0123.access"
CLIENT_SECRET = "fake-secret-0123456789abcdefABCDEF"
TRACE = "0123456789abcdef0123456789abcdef"
JWT_COOKIE = "fake-cf-authorization-jwt"

PAGE = """<!doctype html><html><body>
<textarea placeholder="Message Seshat..."></textarea>
<button aria-label="Send message" id="send">Send</button>
<div id="out"></div>
<script>
const OTHER = "__OTHER__";
const SIBLING = "__SIBLING__";
if (navigator.serviceWorker) navigator.serviceWorker.register('/sw.js').catch(() => {});
fetch('/api/v1/sessions').then((r) => { if (!r.ok) console.error('sessions ' + r.status); });
document.getElementById('send').onclick = async () => {
  const text = document.querySelector('textarea').value;
  const sid = location.pathname.split('/').pop();
  await fetch('/chat/stream', { method: 'POST', body: new URLSearchParams({ message: text }) });
  fetch(OTHER + '/other', { mode: 'no-cors' }).catch(() => {});
  fetch(SIBLING + '/sibling', { mode: 'no-cors' }).catch(() => {});
  fetch('/redir').catch(() => {});
  const seen = await (await fetch('/echo')).json();
  console.error('server saw ' + seen.id + ' ' + seen.secret + ' ?ticket=ticket-value-123');
  const ws = new WebSocket('ws://' + location.host + '/ws/' + sid + '?ticket=ticket-value-123');
  ws.onmessage = (event) => {
    const frame = JSON.parse(event.data);
    if (frame.type === 'TEXT_DELTA') {
      const draw = (shown) => { document.getElementById('out').innerHTML =
        '<div><span class="sr-only">Seshat said</span><p>' + shown + '</p></div>'; };
      // "slow": the page draws after the DONE frame, in two steps, as the real page can do.
      if (text === 'slow') {
        setTimeout(() => draw('fake'), 1500);
        setTimeout(() => draw(frame.data.text), 1800);
      } else draw(frame.data.text);
    }
  };
};
</script></body></html>"""


@dataclass
class Seen:
    """One recorded request."""

    path: str
    host: str
    has_id: bool
    has_secret: bool
    cookie: str


@dataclass
class FakePwa:
    """Records what each request carried."""

    other_origin: str = ""
    sibling_origin: str = ""
    seen: list[Seen] = field(default_factory=list)

    def _record(self, request: web.Request) -> None:
        self.seen.append(
            Seen(
                path=request.path,
                host=request.host,
                has_id=request.headers.get("CF-Access-Client-Id") == CLIENT_ID,
                has_secret=request.headers.get("CF-Access-Client-Secret") == CLIENT_SECRET,
                cookie=request.headers.get("Cookie", ""),
            )
        )

    @web.middleware
    async def cloudflare(
        self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        """Play Cloudflare: a request with both headers gets the cookie on its answer."""
        both = (
            request.headers.get("CF-Access-Client-Id") == CLIENT_ID
            and request.headers.get("CF-Access-Client-Secret") == CLIENT_SECRET
        )
        try:
            response = await handler(request)
        except web.HTTPRedirection as redirect:  # a 302 raised by a handler is an answer too
            if both:
                redirect.set_cookie("CF_Authorization", JWT_COOKIE, path="/", httponly=True)
            raise
        if both and not isinstance(response, web.WebSocketResponse):
            response.set_cookie("CF_Authorization", JWT_COOKIE, path="/", httponly=True)
        return response

    def for_path(self, path: str) -> list[Seen]:
        """Return the records of one path."""
        return [s for s in self.seen if s.path == path]

    async def root(self, request: web.Request) -> web.Response:
        """Redirect to a conversation URL, as the real PWA does."""
        self._record(request)
        raise web.HTTPFound(f"/c/{uuid.uuid4()}")

    async def page(self, request: web.Request) -> web.Response:
        """Serve the page."""
        self._record(request)
        body = PAGE.replace("__OTHER__", self.other_origin).replace(
            "__SIBLING__", self.sibling_origin
        )
        return web.Response(text=body, content_type="text/html")

    async def chat_stream(self, request: web.Request) -> web.Response:
        """Accept a turn."""
        self._record(request)
        return web.Response(status=200, text="{}", content_type="application/json")

    async def echo(self, request: web.Request) -> web.Response:
        """Return what the request carried, secret included. A leak, on purpose."""
        self._record(request)
        return web.json_response(
            {
                "id": request.headers.get("CF-Access-Client-Id", ""),
                "secret": request.headers.get("CF-Access-Client-Secret", ""),
            }
        )

    async def sessions(self, request: web.Request) -> web.Response:
        """Refuse, as the gateway does for a probe on a route outside its list."""
        self._record(request)
        return web.Response(status=403, text="forbidden")

    async def sw(self, request: web.Request) -> web.Response:
        """Serve a service worker that fetches the same origin."""
        self._record(request)
        return web.Response(
            text="self.addEventListener('fetch', (e) => { e.respondWith(fetch(e.request)); });",
            content_type="application/javascript",
        )

    async def redir(self, request: web.Request) -> web.Response:
        """Redirect to the same port under another host name (``localhost``)."""
        self._record(request)
        raise web.HTTPFound(f"{self.sibling_origin}/seen")

    async def seen_after_redirect(self, request: web.Request) -> web.Response:
        """The redirect target."""
        self._record(request)
        return web.Response(text="ok")

    async def other(self, request: web.Request) -> web.Response:
        """A request to the other origin or to the sibling host name."""
        self._record(request)
        return web.Response(text="ok", headers={"Access-Control-Allow-Origin": "*"})

    async def ws(self, request: web.Request) -> web.StreamResponse:
        """Upgrade, then send one answer and a ``DONE`` frame."""
        self._record(request)
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        await sock.send_str(json.dumps({"type": "TEXT_DELTA", "data": {"text": "fake answer"}}))
        await sock.send_str(json.dumps({"type": "DONE", "trace_id": TRACE}))
        await sock.close()
        return sock

    def app(self) -> web.Application:
        """Build the application."""
        app = web.Application(middlewares=[self.cloudflare])
        app.router.add_get("/", self.root)
        app.router.add_get("/c/{sid}", self.page)
        app.router.add_post("/chat/stream", self.chat_stream)
        app.router.add_get("/echo", self.echo)
        app.router.add_get("/api/v1/sessions", self.sessions)
        app.router.add_get("/sw.js", self.sw)
        app.router.add_get("/redir", self.redir)
        app.router.add_get("/seen", self.seen_after_redirect)
        app.router.add_get("/other", self.other)
        app.router.add_get("/sibling", self.other)
        app.router.add_get("/ws/{sid}", self.ws)
        return app


async def start(fake: FakePwa) -> TestServer:
    """Start the fake on a loopback port."""
    server = TestServer(fake.app(), host="127.0.0.1")
    await server.start_server()
    return server
