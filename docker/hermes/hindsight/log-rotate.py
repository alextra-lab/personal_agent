"""Copy the output of the Hindsight server to stdout and to a rotating file (FRE-1856, AC8).

The server (hindsight-api 1.3.0) writes its log to stdout only, in this shape:

    2026-12-15 07:08:41,271 - INFO - hindsight_api.config - message

and it has no option for a file (hindsight_api/config.py: only ENV_LOG_LEVEL and ENV_LOG_FORMAT). The shipper
`filebeat-hermes` reads files. This script sits behind the server's stdout (run.sh) and does three things:

  1. it copies every byte to its own stdout, so `docker logs` still works;
  2. it strips colour codes and rewrites each line into the shape of the Hermes log,
     `<date> <time> <LEVEL> <logger>: <message>`, which the filter of filebeat-hermes already parses and redacts;
  3. it appends the result to a file that rotates at 5 MB (three old files), so the folder stays bounded.

What is not a dated server line gets a date and a level, so that a start-up failure leaves a trace in the file and
in Elasticsearch (the filter drops an event that has no level):

  - a line before the first dated line (the output of start-all.sh, a failure before the server logs) becomes
    `<now> <LEVEL> hindsight_api.startup: <line>`. The banner art (block characters only) is dropped;
  - a plain undated line later (a print, an access line `INFO:     ...`) becomes
    `<now> <LEVEL> hindsight_api.stdout: <line>`. LEVEL is the `LEVEL:` prefix of the line, or INFO;
  - a traceback is kept as it is, as a continuation of the line before it (the shipper joins it to that event).
    A traceback with no line before it gets one synthetic ERROR line first.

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
_MAX_BYTES = 5_000_000
_BACKUPS = 3


def _utc_stamp() -> str:
    """Return the current UTC time as `YYYY-MM-DD HH:MM:SS,mmm`, the date shape of the Hermes log."""
    now = datetime.now(UTC)
    return f"{now:%Y-%m-%d %H:%M:%S},{now.microsecond // 1000:03d}"


def convert(line: str) -> str:
    """Rewrite one dated server line into the Hermes log shape. Any other line is returned as it is."""
    match = _LINE.match(line)
    if match is None:
        return line
    when, level, name, text = match.groups()
    return f"{when} {level} {name}: {text}"


class LineFilter:
    """Turn the lines of the server into lines that the shipper keeps. Holds the state of the stream."""

    def __init__(self, clock: Callable[[], str] = _utc_stamp) -> None:
        """Start before the first dated line.

        Args:
            clock: Returns the date text for a synthetic line (a test passes a fixed one).
        """
        self._clock = clock
        self._started = False  # a dated server line has passed
        self._emitted = False  # some line has been written, so a continuation has an event to join
        self._in_traceback = False

    def feed(self, raw: str) -> list[str]:
        """Return the lines to write for one input line (none for banner art or an empty line)."""
        out = self._convert(_ANSI.sub("", raw.rstrip("\r\n")))
        self._emitted = self._emitted or bool(out)
        return out

    def _convert(self, line: str) -> list[str]:
        if _LINE.match(line):
            self._started = True
            self._in_traceback = False
            return [convert(line)]
        if _ART.match(line):
            return []
        if line.startswith(_TRACEBACK):
            self._in_traceback = True
            if self._emitted:
                return [line]
            header = f"{self._clock()} ERROR hindsight_api.startup: a traceback before the first log line"
            return [header, line]
        if self._emitted and (self._in_traceback or line.startswith(_TB_LINK)):
            # Indented frames, the chain markers and the final `ExceptionType: message` line stay in the event.
            if not line.startswith((" ", "\t")) and not line.startswith(_TB_LINK):
                self._in_traceback = False
            return [line]
        match = _LEVEL_PREFIX.match(line)
        level, text = (match.group(1), match.group(2)) if match else ("INFO", line)
        logger = "hindsight_api.stdout" if self._started else "hindsight_api.startup"
        return [f"{self._clock()} {level} {logger}: {text}"]


def convert_stream(lines: Iterable[str], clock: Callable[[], str] = _utc_stamp) -> Iterator[str]:
    """Yield the lines for the file, as `LineFilter` decides."""
    gate = LineFilter(clock)
    for raw in lines:
        yield from gate.feed(raw)


def main(path: str) -> None:
    """Read stdin until it closes. Copy to stdout, and write the converted lines to the rotating file."""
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
