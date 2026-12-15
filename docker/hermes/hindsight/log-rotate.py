"""Copy the output of the Hindsight server to stdout and to a rotating file (FRE-1856, AC8).

The server (hindsight-api 1.3.0) writes its log to stdout only, in this shape:

    2026-12-15 07:08:41,271 - INFO - hindsight_api.config - message

and it has no option for a file (hindsight_api/config.py: only ENV_LOG_LEVEL and ENV_LOG_FORMAT). The shipper
`filebeat-hermes` reads files. This script sits behind the server's stdout (run.sh) and does three things:

  1. it copies every byte to its own stdout, so `docker logs` still works;
  2. it strips colour codes and rewrites each line into the shape of the Hermes log,
     `<date> <time> <LEVEL> <logger>: <message>`, which the filter of filebeat-hermes already parses and redacts;
  3. it appends the result to a file that rotates at 5 MB (three old files), so the folder stays bounded.

Every record in the file starts with a date and a level (the filter drops an event that has no level), and its
logger name starts with `hindsight_api`, so that one filter on `hindsight_api.*` finds every Hindsight line:

  - a dated server line keeps its logger when the logger is `hindsight_api` or below it. A logger outside it
    (`httpx`, `uvicorn.error`, `alembic.runtime.migration`, ...) gets the prefix `hindsight_api.ext.`, so that
    it cannot pass for a Hermes event;
  - a line before the first dated line (the output of start-all.sh, a failure before the server logs) becomes
    `<now> <LEVEL> hindsight_api.startup: <line>`. The banner art (block characters only) is dropped;
  - after the first dated line, an undated line that starts with `LEVEL:` (the access lines `INFO:     ...` of
    uvicorn) becomes `<now> <LEVEL> hindsight_api.stdout: <text>`;
  - every other undated line is a continuation of the record before it, and it is written as it is (the shipper
    joins any line that does not start with a date to the event before it): the later lines of a multi-line
    message or of an exception message, a traceback, an ExceptionGroup traceback (`  + Exception Group
    Traceback`, `  | ...`, `  +-+---`). A traceback with no line before it gets one synthetic ERROR line first.

A failure to write the file never stops the server: the copy to stdout goes on.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) - ([A-Z]+) - (\S+) - (.*)$")
_LEVEL_PREFIX = re.compile(r"^(CRITICAL|ERROR|WARNING|INFO|DEBUG):\s+(.*)$")
_ART = re.compile(r"^[\s─-▟]*$")  # box drawing and block characters: the banner
_TRACEBACK = "Traceback (most recent call last):"
_TB_LINK = ("During handling of the above exception", "The above exception was the direct cause")
_OWN = "hindsight_api"
_EXT = f"{_OWN}.ext."
_MAX_BYTES = 5_000_000
_BACKUPS = 3


def _utc_stamp() -> str:
    """Return the current UTC time as `YYYY-MM-DD HH:MM:SS,mmm`, the date shape of the Hermes log."""
    now = datetime.now(UTC)
    return f"{now:%Y-%m-%d %H:%M:%S},{now.microsecond // 1000:03d}"


def _own_logger(name: str) -> str:
    """Return the logger name, with the prefix `hindsight_api.ext.` when it is outside `hindsight_api`."""
    return name if name == _OWN or name.startswith(f"{_OWN}.") else f"{_EXT}{name}"


def convert(line: str) -> str:
    """Rewrite one dated server line into the Hermes log shape.

    Args:
        line: One line of the server output, with no colour codes.

    Returns:
        `<date> <time> <LEVEL> <logger>: <message>`, where a logger outside `hindsight_api` is prefixed with
        `hindsight_api.ext.`. A line that is not a dated server line is returned as it is.
    """
    match = _LINE.match(line)
    if match is None:
        return line
    when, level, name, text = match.groups()
    return f"{when} {level} {_own_logger(name)}: {text}"


class LineFilter:
    """Turn the lines of the server into lines that the shipper keeps. Holds the state of the stream."""

    def __init__(self, clock: Callable[[], str] = _utc_stamp) -> None:
        """Start before the first dated line.

        Args:
            clock: Returns the date text for a synthetic line (a test passes a fixed one).
        """
        self._clock = clock
        self._started = False  # a dated server line has passed
        self._emitted = False  # some line has been written, so a continuation has a record to join
        self._in_traceback = False

    def feed(self, raw: str) -> list[str]:
        """Convert one line of the server output.

        Args:
            raw: One line as read from the server, with or without the line end and colour codes.

        Returns:
            The lines to write to the file for it: none for banner art or an empty line before the first
            record, one for most lines, two when a synthetic header is added.
        """
        out = self._convert(_ANSI.sub("", raw.rstrip("\r\n")))
        self._emitted = self._emitted or bool(out)
        return out

    def _convert(self, line: str) -> list[str]:
        if _LINE.match(line):
            self._started = True
            self._in_traceback = False
            return [convert(line)]
        if self._started:
            # After the first record, only a `LEVEL:` line starts a new one. Everything else belongs to the record
            # before it, and stays as it is (an empty line too: it is a line of a multi-line message).
            match = _LEVEL_PREFIX.match(line)
            if match is None:
                return [line]
            return [f"{self._clock()} {match.group(1)} {_OWN}.stdout: {match.group(2)}"]
        if _ART.match(line):
            return []
        if line.startswith(_TRACEBACK):
            self._in_traceback = True
            if self._emitted:
                return [line]
            header = f"{self._clock()} ERROR {_OWN}.startup: a traceback before the first log line"
            return [header, line]
        if self._emitted and (
            self._in_traceback or line.startswith((" ", "\t", "+", "|") + _TB_LINK)
        ):
            # Before the first record: indented frames, the chain markers and the last line of a traceback.
            if not line.startswith((" ", "\t", "+", "|") + _TB_LINK):
                self._in_traceback = False
            return [line]
        match = _LEVEL_PREFIX.match(line)
        level, text = (match.group(1), match.group(2)) if match else ("INFO", line)
        return [f"{self._clock()} {level} {_OWN}.startup: {text}"]


def convert_stream(lines: Iterable[str], clock: Callable[[], str] = _utc_stamp) -> Iterator[str]:
    """Convert a whole stream of server lines.

    Args:
        lines: The lines of the server output, in order.
        clock: Returns the date text for a synthetic line.

    Yields:
        The lines for the file, as `LineFilter` decides.
    """
    gate = LineFilter(clock)
    for raw in lines:
        yield from gate.feed(raw)


def main(path: str) -> None:
    """Read stdin until it closes. Copy it to stdout, and write the converted lines to a rotating file.

    A write error of the file is reported on stderr by the log handler, and the copy to stdout goes on.

    Args:
        path: The file to write (it rotates at 5 MB and keeps three old files).
    """
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    gate = LineFilter()
    for raw in sys.stdin:
        sys.stdout.write(raw)
        sys.stdout.flush()
        for out in gate.feed(raw):
            record = logging.makeLogRecord(
                {"msg": out, "levelno": logging.INFO, "levelname": "INFO"}
            )
            # emit() reports a write error on stderr and goes on: the copy to stdout is never cut.
            handler.emit(record)


if __name__ == "__main__":
    main(sys.argv[1])
