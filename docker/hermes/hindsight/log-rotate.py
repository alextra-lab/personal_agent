"""Copy the output of the Hindsight server to stdout and to a rotating file (FRE-1856, AC8).

The server (hindsight-api 1.3.0) writes its log to stdout only, in this shape:

    2026-12-15 07:08:41,271 - INFO - hindsight_api.config - message

and it has no option for a file (hindsight_api/config.py: only ENV_LOG_LEVEL and ENV_LOG_FORMAT). The shipper
`filebeat-hermes` reads files. This script sits behind the server's stdout (run.sh) and does three things:

  1. it copies every byte to its own stdout, so `docker logs` still works;
  2. it strips colour codes, drops the start banner (every line before the first dated line), and rewrites a
     dated line into the shape of the Hermes log, `<date> <time> <LEVEL> <logger>: <message>`, which the
     filter of filebeat-hermes already parses and redacts;
  3. it appends the result to a file that rotates at 5 MB (three old files), so the folder stays bounded.

A line that does not start with a date (a traceback line) is kept as it is: the shipper joins it to the event
before it. A failure to write the file never stops the server: the copy to stdout goes on.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
from collections.abc import Iterable, Iterator

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) - ([A-Z]+) - (\S+) - (.*)$")
_MAX_BYTES = 5_000_000
_BACKUPS = 3


def convert(line: str) -> str:
    """Rewrite one dated server line into the Hermes log shape. Any other line is returned as it is."""
    match = _LINE.match(line)
    if match is None:
        return line
    when, level, name, text = match.groups()
    return f"{when} {level} {name}: {text}"


class LineFilter:
    """Hold the one bit of state of the stream: whether the first dated line has passed."""

    def __init__(self) -> None:
        """Start before the banner."""
        self._started = False

    def feed(self, raw: str) -> str | None:
        """Return the line for the file, or None for a banner line."""
        line = _ANSI.sub("", raw.rstrip("\r\n"))
        if not self._started:
            if _LINE.match(line) is None:
                return None
            self._started = True
        return convert(line)


def convert_stream(lines: Iterable[str]) -> Iterator[str]:
    """Yield the lines for the file: no colour codes, nothing before the first dated line."""
    gate = LineFilter()
    for raw in lines:
        out = gate.feed(raw)
        if out is not None:
            yield out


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
        out = gate.feed(raw)
        if out is None:
            continue
        record = logging.makeLogRecord({"msg": out, "levelno": logging.INFO, "levelname": "INFO"})
        # emit() reports a write error on stderr and goes on: the copy to stdout is never cut.
        handler.emit(record)


if __name__ == "__main__":
    main(sys.argv[1])
