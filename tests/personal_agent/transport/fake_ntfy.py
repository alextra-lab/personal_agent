"""A small fake ntfy server for the tests of FRE-1998. It listens on 127.0.0.1 only.

It does what the gateway needs from ntfy and nothing more:

- ``POST /<topic>`` stores the body as a message and sends it to every open stream of the topic.
  The request headers are kept, so a test can read the ``Actions`` header of a push.
- ``GET /<topic>/json?since=<unix time or message id>`` answers with a stream of JSON lines: an
  ``open`` event, the cached messages that are not older than ``since``, then every new message.
- ``mode`` can be ``"ok"``, ``"error"`` (HTTP 500), ``"silent"`` (a stream with an ``open`` event
  and nothing else, the way an idle topic looks) or ``"no_newline"`` (endless data with no newline).

A test never uses a real topic of the owner.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse


@dataclass
class Post:
    """One message that a client posted."""

    topic: str
    headers: dict[str, str]
    body: str


@dataclass
class FakeNtfy:
    """The fake server. Use it as ``async with FakeNtfy() as server``."""

    mode: str = "ok"
    posts: list[Post] = field(default_factory=list)
    gets: list[str] = field(default_factory=list)
    _cache: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    _streams: dict[str, list[asyncio.Queue[dict[str, object] | None]]] = field(default_factory=dict)
    _server: asyncio.Server | None = None
    _serials: int = 0

    @property
    def port(self) -> int:
        """Return the port of the running server."""
        assert self._server is not None
        return int(self._server.sockets[0].getsockname()[1])

    def url(self, topic: str) -> str:
        """Return the URL of a topic, as the owner's setting would hold it."""
        return f"http://127.0.0.1:{self.port}/{topic}"

    @property
    def open_streams(self) -> int:
        """Return the number of open subscriptions."""
        return sum(len(queues) for queues in self._streams.values())

    async def __aenter__(self) -> FakeNtfy:
        """Start the server."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close every stream and stop the server."""
        assert self._server is not None
        for queues in self._streams.values():
            for queue in queues:
                queue.put_nowait(None)
        self._server.close()
        await self._server.wait_closed()

    def inject(self, topic: str, message: str, *, at: int | None = None) -> None:
        """Add a message to a topic, as if a client had posted it, with a chosen time."""
        self._serials += 1
        event: dict[str, object] = {
            "id": f"msg{self._serials}",
            "time": int(time.time()) if at is None else at,
            "event": "message",
            "topic": topic,
            "message": message,
        }
        self._cache.setdefault(topic, []).append(event)
        for queue in self._streams.get(topic, []):
            queue.put_nowait(event)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _version = lines[0].split(" ")
            headers = {}
            for line in lines[1:]:
                if ": " in line:
                    key, value = line.split(": ", 1)
                    headers[key.title()] = value
            parsed = urlparse(target)
            if method == "POST":
                length = int(headers.get("Content-Length", "0"))
                body = (await reader.readexactly(length)).decode("utf-8") if length else ""
                topic = parsed.path.strip("/")
                self.posts.append(Post(topic, headers, body))
                self.inject(topic, body)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                await writer.drain()
            elif method == "GET" and parsed.path.endswith("/json"):
                self.gets.append(target)
                await self._stream(parsed.path, parse_qs(parsed.query), reader, writer)
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    async def _stream(
        self,
        path: str,
        query: dict[str, list[str]],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self.mode == "error":
            writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        topic = path.removesuffix("/json").strip("/")
        since = query.get("since", ["0"])[0]
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\n\r\n")
        queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._streams.setdefault(topic, []).append(queue)
        try:
            await self._send(writer, {"id": "open1", "event": "open", "topic": topic})
            if self.mode == "no_newline":
                # Data with no newline, for as long as the client reads: it must drop us.
                while True:
                    writer.write(b"x" * 16384)
                    await writer.drain()
            if self.mode == "silent":
                await reader.read(1)  # returns when the client closes the connection
                return
            cached = self._cache.get(topic, [])
            if since.isdigit():
                replay = [e for e in cached if int(str(e["time"])) >= int(since)]
            else:
                ids = [e["id"] for e in cached]
                replay = cached[ids.index(since) + 1 :] if since in ids else list(cached)
            for event in replay:
                await self._send(writer, event)
            gone = asyncio.create_task(reader.read(1))
            try:
                while True:
                    nxt = asyncio.create_task(queue.get())
                    await asyncio.wait({nxt, gone}, return_when=asyncio.FIRST_COMPLETED)
                    if gone.done() or not nxt.done():
                        nxt.cancel()
                        return
                    event = nxt.result()
                    if event is None:
                        return
                    await self._send(writer, event)
            finally:
                gone.cancel()
        except ConnectionError:
            pass
        finally:
            self._streams[topic].remove(queue)

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, event: dict[str, object]) -> None:
        writer.write(json.dumps(event).encode("utf-8") + b"\n")
        await writer.drain()
