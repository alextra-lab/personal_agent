"""Answer an approval card from the owner's phone notification (FRE-1998).

The owner push of a pending card (FRE-1817, FRE-1821) can carry three buttons: "Allow once",
"Deny" and "Open". "Open" opens the app. The two others are ntfy ``http`` actions: the ntfy app on
the phone posts a one-time code to a **second** ntfy topic (``settings.owner_ntfy_reply_url``).
The gateway reads that topic and resolves the card. No address is new, and nothing changes at
Cloudflare.

**Trust model.** The reply topic is on a public server, so every message on it is untrusted. A
message counts only when its whole body equals one live code. The codes are random (192 bits),
held in memory only, and bound to a session, a request and a decision. There is one code for
"allow" and one for "deny". Both codes go at the first use, and when the card ends. A wrong, a
replayed and a late code changes nothing. The match runs over every live code with
:func:`hmac.compare_digest`, so its time does not tell which code is close.

**The push topic reveals the codes.** The push holds the codes in its ``Actions`` header and
names the reply topic there. Whoever can read the push topic can answer a card. The topic names
are the secret, and the docs say so (``docs/reference/OWNER_PHONE_APPROVAL.md``). No log line
holds a code, a topic or a URL.

**Which tools get buttons.** Only a tool on :data:`_TOOL_NOTES` with ``phone=True``. Any other tool
gets "Open" only, so a new tool gets no answer buttons until a person adds it here. The push holds
the tool name and a fixed reason from the same table. It never holds an argument, a path, an
address or the card's own reason text, which can hold the command.

**"Allow once" is ``approve``.** Never ``approve_session``.

**The stream.** The gateway holds a connection to the reply topic only while a card with codes is
open. It starts at the first code and ends at the last one, so an idle gateway reads nothing and
a gateway with no reply topic starts nothing. A lost connection comes back after a pause that
doubles up to a limit. A tap during the pause is not lost: the new request asks for the messages
since the last one that the gateway saw. Only the process that issued a code can match it, so only
one gateway process answers a card.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

import httpx
import structlog

from personal_agent.config import settings
from personal_agent.security import LOG_HOST_ONLY_EXTENSION, create_guarded_http_client
from personal_agent.transport.agui.ws_endpoint import resolve_approval_from_phone

log = structlog.get_logger(__name__)

Decision = Literal["approve", "deny"]

#: The reply message must be exactly one code. A longer body is junk and is dropped unread.
_MAX_BODY_CHARS = 128
#: A stream line (one ntfy event as JSON) longer than this is junk.
_MAX_LINE_CHARS = 4096
#: Seconds of clock difference between ntfy and the gateway that a message may show.
_CLOCK_SLACK_S = 30
#: The first pause after a lost connection, and the limit that the pause doubles up to.
_PAUSE_FIRST_S = 1.0
_PAUSE_LIMIT_S = 60.0
#: A connection that stayed open this long was good, so the next pause starts again at the first.
_GOOD_CONNECTION_S = 30.0
#: The read limit is above the keepalive of ntfy (a line every 45 s by default), so a silent
#: connection is a dead one.
_READ_TIMEOUT_S = 120.0
#: At most one log line for ignored messages in this many seconds. A flood on the public topic
#: must not become a flood in the log.
_IGNORED_LOG_EVERY_S = 10.0
_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOOL_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
#: A header value or a URL with one of these could split an action or inject a header.
_UNSAFE_URL_CHARS = re.compile(r"[\s,;\"'\\<>]")


@dataclass(frozen=True)
class ToolNote:
    """What the owner push may say about a tool.

    Attributes:
        reason: A fixed plain sentence. It is the only reason text that a push holds.
        phone: Whether the push offers "Allow once" and "Deny" for this tool. ``False`` means
            "Open" only: the owner must see the card.
    """

    reason: str
    phone: bool


#: The table of tools. A tool that is not here gets :data:`_UNKNOWN_NOTE`: "Open" only.
#:
#: ``phone=True`` is the allow list for the phone. The push cannot hold the arguments, so the owner
#: answers without them. A tool goes on the list only when its worst call is something that the
#: owner accepts blind. The reasons for the ones that stay "Open" only:
#:
#: - ``bash``: any shell command. ``run_python`` with a network: reaches the data stores.
#: - ``write``, ``edit``: the path is outside the session workspace when the card asks.
#: - ``artifact_write``, ``artifact_draft``, ``workspace_publish``: each puts content at a public
#:   address, so a blind yes could publish what the owner never saw.
#: - ``start_dev_job``: spends money and starts a container. The same for the budget question.
#: - ``calendar_update``, ``calendar_delete``: change or delete the owner's data.
#: - ``ask_owner``: a question, not an approval.
_TOOL_NOTES: Mapping[str, ToolNote] = {
    "artifact_write": ToolNote("It publishes content at a public address.", phone=False),
    "artifact_draft": ToolNote("It builds and publishes a page at a public address.", phone=False),
    "workspace_publish": ToolNote("It publishes workspace files at a public address.", phone=False),
    "create_linear_issue": ToolNote("It creates one Linear issue.", phone=True),
    "create_linear_project": ToolNote("It creates one Linear project.", phone=True),
    "bash": ToolNote("It runs a shell command.", phone=False),
    "run_python": ToolNote("It runs code in the sandbox.", phone=False),
    "write": ToolNote("It writes a file.", phone=False),
    "edit": ToolNote("It changes a file.", phone=False),
    "start_dev_job": ToolNote("It starts a coding job that spends money.", phone=False),
    "calendar_update": ToolNote("It changes an event in your calendar.", phone=False),
    "calendar_delete": ToolNote("It deletes an event from your calendar.", phone=False),
    "ask_owner": ToolNote("Open the app to answer it.", phone=False),
}
_UNKNOWN_NOTE = ToolNote("This tool has no entry for the phone. Open the card.", phone=False)


def tool_note(tool: str) -> ToolNote:
    """Return the note of a tool, or the fail-closed note for a tool that has none.

    Args:
        tool: The tool name.

    Returns:
        The table entry, or ``phone=False`` with a generic reason.
    """
    return _TOOL_NOTES.get(tool, _UNKNOWN_NOTE)


def safe_tool_name(tool: str) -> str:
    """Return the tool name for a push line, or ``a tool`` when the name is not a plain word.

    Args:
        tool: The tool name.

    Returns:
        The name when it is 1 to 64 letters, digits, ``_``, ``.`` or ``-``. Otherwise ``a tool``.
    """
    return tool if _TOOL_NAME_PATTERN.fullmatch(tool) else "a tool"


def usable_reply_url() -> str | None:
    """Return the reply topic URL when buttons are on and the URL is safe to put in a header.

    The URL must be http or https, with no space, comma, semicolon, quote or other character that
    could split an action. It must differ from the push topic: a reply that lands in the push topic
    would be a push.

    Returns:
        The URL without a trailing slash, or ``None`` when the buttons are off or the URL is bad.
        The URL is never logged.
    """
    url = settings.owner_ntfy_reply_url
    if not url:
        return None
    url = url.strip().rstrip("/")
    if not re.fullmatch(r"https?://[^/\s]+(/[^\s]*)?", url) or _UNSAFE_URL_CHARS.search(url):
        log.warning("phone_approval_reply_url_unusable", cause="bad_url")
        return None
    push_url = (settings.owner_ntfy_url or "").strip().rstrip("/")
    if url == push_url:
        log.warning("phone_approval_reply_url_unusable", cause="same_as_push_topic")
        return None
    return url


@dataclass(frozen=True)
class IssuedCodes:
    """The two one-time codes of one card. A code is a secret: it is never logged.

    Attributes:
        allow: The code that the "Allow once" button posts.
        deny: The code that the "Deny" button posts.
    """

    allow: str
    deny: str


@dataclass
class _Entry:
    session_id: str
    request_id: str
    allow: str
    deny: str
    issued_at: float


def build_actions(*, reply_url: str, codes: IssuedCodes | None, open_link: str) -> str | None:
    """Build the value of the ntfy ``Actions`` header (the simple format).

    Args:
        reply_url: The reply topic URL, from :func:`usable_reply_url`.
        codes: The codes of the card, or ``None`` for an "Open" only push.
        open_link: The link of the "Open" button (the session page).

    Returns:
        The header value, or ``None`` when ``open_link`` is not safe to put in it.
    """
    if _UNSAFE_URL_CHARS.search(open_link) or not open_link.startswith(("http://", "https://")):
        return None
    view = f"view, Open, {open_link}"
    if codes is None:
        return view
    allow = f"http, Allow once, {reply_url}, method=POST, body={codes.allow}, clear=true"
    deny = f"http, Deny, {reply_url}, method=POST, body={codes.deny}, clear=true"
    return "; ".join((allow, deny, view))


class PhoneApprovalRegistry:
    """The live codes of the open cards, and the stream that reads the reply topic.

    One instance lives for the process (:data:`phone_approvals`). A test makes its own.
    """

    def __init__(
        self,
        *,
        resolver: Callable[[str, str, Decision], bool] = resolve_approval_from_phone,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Create an empty registry.

        Args:
            resolver: Resolves a card: ``(session_id, request_id, decision)`` to whether it did.
            clock: Wall-clock seconds, to compare with the ntfy ``time`` of a message.
            monotonic: Monotonic seconds, for the pause logic and the log limit.
            sleep: The pause between two connections (a seam for tests).
        """
        self._resolver = resolver
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._started_at = clock()
        self._entries: list[_Entry] = []
        self._url: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._since: str | None = None
        self._ignored = 0
        self._last_ignored_log: float | None = None

    # ── codes ────────────────────────────────────────────────────────────────

    def issue(self, session_id: str, request_id: str, reply_url: str) -> IssuedCodes:
        """Make the two codes of a card, and start the stream when it is not running.

        Args:
            session_id: The session of the card.
            request_id: The card's request id.
            reply_url: The reply topic URL, from :func:`usable_reply_url`.

        Returns:
            The codes. The caller puts them in the push and nowhere else.
        """
        self.revoke(session_id, request_id)
        codes = IssuedCodes(allow=secrets.token_hex(24), deny=secrets.token_hex(24))
        self._entries.append(
            _Entry(session_id, request_id, codes.allow, codes.deny, issued_at=self._clock())
        )
        self._url = reply_url
        if self._task is None or self._task.done() or self._task.cancelling():
            self._since = None
            self._task = asyncio.create_task(self._run())
        return codes

    def revoke(self, session_id: str, request_id: str) -> None:
        """Remove both codes of a card. It ends the stream when no code is left.

        Args:
            session_id: The session of the card.
            request_id: The card's request id.
        """
        self._entries = [
            e for e in self._entries if (e.session_id, e.request_id) != (session_id, request_id)
        ]
        task = self._task
        # The stream task ends itself when it handles the last code: it must not cancel itself.
        if not self._entries and task is not None and not task.done():
            if task is not asyncio.current_task():
                task.cancel()

    @property
    def live_codes(self) -> int:
        """Return the number of cards that hold codes."""
        return len(self._entries)

    async def stop(self) -> None:
        """Drop every code and end the stream. It returns at once: the stream is cancelled."""
        self._entries = []
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # ── messages ─────────────────────────────────────────────────────────────

    def _note_ignored(self, reason: str) -> None:
        """Log an ignored message as one fixed word. The message itself is never logged."""
        self._ignored += 1
        now = self._monotonic()
        if (
            self._last_ignored_log is not None
            and now - self._last_ignored_log < _IGNORED_LOG_EVERY_S
        ):
            return
        self._last_ignored_log = now
        log.warning(
            "phone_approval_message_ignored",
            reason=reason,
            ignored_since_last_log=self._ignored,
        )
        self._ignored = 0

    def _match(self, body: str) -> tuple[_Entry, Decision] | None:
        """Find the live code that equals ``body``. It compares against every code, with no early exit."""
        candidate = body.encode("utf-8")
        found: tuple[_Entry, Decision] | None = None
        for entry in self._entries:
            if hmac.compare_digest(candidate, entry.allow.encode("ascii")):
                found = (entry, "approve")
            if hmac.compare_digest(candidate, entry.deny.encode("ascii")):
                found = (entry, "deny")
        return found

    def handle_line(self, line: str) -> str | None:
        """Handle one line of the stream.

        Args:
            line: One ntfy event as JSON.

        Returns:
            The id of the event when it is a message with a plain id, so a reconnect can ask for
            the messages after it. ``None`` for any other line.
        """
        if not line.strip():
            return None
        if len(line) > _MAX_LINE_CHARS:
            self._note_ignored("malformed")
            return None
        try:
            event = json.loads(line)
        except ValueError:
            self._note_ignored("malformed")
            return None
        if not isinstance(event, dict):
            self._note_ignored("malformed")
            return None
        if event.get("event") != "message":
            return None  # open and keepalive
        event_id = event.get("id")
        seen = event_id if isinstance(event_id, str) and _ID_PATTERN.fullmatch(event_id) else None
        body = event.get("message")
        sent_at = event.get("time")
        if (
            not isinstance(body, str)
            or len(body) > _MAX_BODY_CHARS
            or isinstance(sent_at, bool)
            or not isinstance(sent_at, int)
        ):
            self._note_ignored("malformed")
            return seen
        found = self._match(body)
        if found is None:
            # A wrong code, a replayed one and a late one look the same: no live code equals them.
            self._note_ignored("unknown_code")
            return seen
        entry, decision = found
        if sent_at < max(self._started_at, entry.issued_at) - _CLOCK_SLACK_S:
            self._note_ignored("stale")
            return seen
        # First use: both codes go before anything else, so a second message finds nothing.
        self.revoke(entry.session_id, entry.request_id)
        if self._resolver(entry.session_id, entry.request_id, decision):
            log.info(
                "phone_approval_applied",
                decision=decision,
                session_id=entry.session_id,
                request_id=entry.request_id,
            )
        else:
            self._note_ignored("card_ended")
        return seen

    # ── stream ───────────────────────────────────────────────────────────────

    def _since_param(self) -> str:
        if self._since is not None:
            return self._since
        first = min((e.issued_at for e in self._entries), default=self._clock())
        return str(int(first) - _CLOCK_SLACK_S)

    async def _run(self) -> None:
        """Read the reply topic while a card holds codes. Reconnect with a growing pause."""
        # httpx logs the request URL at INFO, and the URL holds the topic name.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        pause = _PAUSE_FIRST_S
        while self._entries and self._url is not None:
            opened = self._monotonic()
            failure = "stream_closed"
            try:
                await self._read_once(self._url)
                if not self._entries:
                    return
            except Exception as exc:
                failure = type(exc).__name__
            if self._monotonic() - opened >= _GOOD_CONNECTION_S:
                pause = _PAUSE_FIRST_S
            log.warning("phone_approval_stream_lost", failure=failure, pause_seconds=pause)
            await self._sleep(pause)
            pause = min(pause * 2, _PAUSE_LIMIT_S)

    async def _read_once(self, url: str) -> None:
        """Open one connection and handle its lines until it ends or the last code goes."""
        timeout = httpx.Timeout(connect=10.0, read=_READ_TIMEOUT_S, write=10.0, pool=10.0)
        # local_address 0.0.0.0 makes the connection IPv4 only (FRE-1632, as owner_ntfy does).
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")  # noqa: S104
        async with create_guarded_http_client(transport=transport, timeout=timeout) as client:
            async with client.stream(
                "GET",
                f"{url}/json",
                params={"since": self._since_param()},
                # The topic name is in the URL: a refused request logs the host alone.
                extensions={LOG_HOST_ONLY_EXTENSION: True},
            ) as response:
                if response.status_code != 200:
                    # A message id that the server no longer knows would fail for ever: start again.
                    self._since = None
                    raise _BadStatusError(str(response.status_code))
                async for line in response.aiter_lines():
                    seen = self.handle_line(line)
                    if seen is not None:
                        self._since = seen
                    if not self._entries:
                        return


class _BadStatusError(Exception):
    """The reply topic answered with a status other than 200. The type name goes in the log."""


#: The registry of this process.
phone_approvals = PhoneApprovalRegistry()
