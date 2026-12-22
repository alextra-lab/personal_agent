"""A fake OpenAI-compatible model server for the live OpenCode checks (FRE-1934).

It runs *inside* the agent container, on loopback, so no paid model and no broker is involved. The
script uses the standard library only and is mounted into the container by the live test. It is not
imported by the test suite. It runs on the image's Python 3.12, so it uses no newer syntax (the
repository formats for 3.14: write ``except OSError``, never a tuple of exceptions).

The scenario comes from the last user message (the OpenCode prompt) and picks what the model
"does":

``SCENARIO:session``
    First call: one shell tool call that writes a file. Next call (the tool result is in the
    messages): the text ``All done.``. This is the shape of the recorded session fixture.
No marker (for example the text of a background-job wake-up)
    The text ``All done.``.
``SCENARIO:403``, ``SCENARIO:402``
    Every call is refused with that status and the broker's refusal body.
``SCENARIO:429``
    Every call is refused with 429.
``SCENARIO:503-once``
    The first call is a 503. Later calls answer like ``session``.
``SCENARIO:slow``
    The text answer arrives after 6 seconds, in one chunk per second, so an interrupt can hit it.
A request whose last user message is the wake-up of a finished background shell job
    (``<background-result``) answers after 3 seconds, so a test can send a prompt while it runs.
``SCENARIO:shell:<command>``
    First call: one shell call with the command (no timeout argument). Then ``All done.``.
``SCENARIO:say:<text>``
    The text ``<text>``, with no tool call.
``SCENARIO:tool:<name>:<json arguments>``
    First call: one call of any tool with these arguments. Then ``All done.``.
``SCENARIO:shell-timeout:<ms>:<command>``
    First call: one shell call with an explicit ``timeout`` in milliseconds. Then ``All done.``.

Every request is logged as one JSON line on stdout (``path``, ``scenario``, ``prompt``, ``calls``, the
tool names and the request keys). ``calls`` counts the requests of one prompt text. The live
test reads the log with ``docker logs``. The server never reads the ``Authorization`` header.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_LOCK = threading.Lock()
_CALLS: dict[str, int] = {}
_SCENARIO = re.compile(r"SCENARIO:([A-Za-z0-9-]+)(?::(.*))?", re.DOTALL)


def _last_user_text(messages: list[dict[str, object]]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


def _chunk(delta: dict[str, object], finish: str | None = None) -> bytes:
    body = {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "fake",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(body)}\n\n".encode()


class Handler(BaseHTTPRequestHandler):
    """Answers ``POST /v1/chat/completions`` and logs every request."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence the default access log. The JSON line below is the log."""

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        """Answer a model list, so a provider probe does not fail."""
        print(json.dumps({"path": self.path, "method": "GET"}), flush=True)
        self._send_json(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})

    def do_POST(self) -> None:  # noqa: N802
        """Answer a chat completion for the scenario in the prompt."""
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length) or b"{}")
        messages = request.get("messages", [])
        text = _last_user_text(messages)
        found = _SCENARIO.search(text)
        scenario = found.group(1) if found else "plain"
        argument = found.group(2) if found and found.group(2) else ""
        has_tool_result = bool(messages) and messages[-1].get("role") == "tool"
        with _LOCK:
            _CALLS[text] = _CALLS.get(text, 0) + 1
            calls = _CALLS[text]
        raw_body = json.dumps(request)
        print(
            json.dumps({"path": self.path, "method": "POST", "scenario": scenario, "prompt": text[:120], "calls": calls,
                        "tool_result": has_tool_result, "stream": bool(request.get("stream")),
                        "keys": sorted(k for k in request if k not in ("messages", "tools")),
                        "model": request.get("model"), "temperature": request.get("temperature"),
                        "has_ref": "$ref" in raw_body, "raw_bytes": len(raw_body),
                        "tools": sorted(t.get("function", {}).get("name", "?") for t in request.get("tools", []))}),
            flush=True,
        )  # fmt: skip
        if scenario in ("403", "402"):
            self._send_json(
                int(scenario),
                {"error": {"code": "budget_step", "message": "the job is paused"}},
            )
        elif scenario == "429" or (scenario == "503-once" and calls == 1):
            status = 429 if scenario == "429" else 503
            self._send_json(
                status, {"error": {"code": "unavailable", "message": "the job is paused"}}
            )
        else:
            try:
                self._stream(
                    scenario, argument, has_tool_result, woken="<background-result" in text
                )
            except OSError:
                pass  # the client stopped reading: an interrupt, or the end of the test

    def _stream(self, scenario: str, argument: str, has_tool_result: bool, *, woken: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def send(raw: bytes) -> None:
            self.wfile.write(f"{len(raw):x}\r\n".encode() + raw + b"\r\n")
            self.wfile.flush()

        if has_tool_result or scenario in ("slow", "plain", "say"):
            if scenario == "slow":
                for _ in range(6):
                    time.sleep(1)
                    send(_chunk({"content": "."}))
            elif woken:
                time.sleep(3)
            send(
                _chunk(
                    {"role": "assistant", "content": argument if scenario == "say" else "All done."}
                )
            )
            send(_chunk({}, "stop"))
        else:
            command = "echo hi > /workspace/made.txt"
            arguments: dict[str, object] = {"command": command, "description": "write a file"}
            if scenario == "shell":
                arguments["command"] = argument
            elif scenario == "shell-timeout":
                milliseconds, _, command = argument.partition(":")
                arguments = {
                    "command": command,
                    "description": "slow command",
                    "timeout": int(milliseconds),
                }
            tool_name = "shell"
            if scenario == "tool":
                tool_name, _, raw_arguments = argument.partition(":")
                arguments = json.loads(raw_arguments)
            call = {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(arguments)},
            }
            send(_chunk({"role": "assistant", "tool_calls": [call]}))
            send(_chunk({}, "tool_calls"))
        send(
            b'data: {"id":"chatcmpl-fake","object":"chat.completion.chunk","created":0,'
            b'"model":"fake","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,'
            b'"total_tokens":15}}\n\n'
        )
        send(b"data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main() -> None:
    """Serve on ``127.0.0.1:<port>`` (the first argument, default 8700) until the container stops."""
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8700
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
