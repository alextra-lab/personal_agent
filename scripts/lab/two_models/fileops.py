"""Run the file operations that a model asked for in one reply (FRE-2040).

A reply may hold a ``file_ops`` list. The script runs each operation inside the folder of the
model, and the results go into the next prompt of that model. An operation never raises: a
refusal is a result line, and a record for the event log.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal

from pydantic import JsonValue

from scripts.lab.core.files import FileBox, FileRefused
from scripts.lab.two_models import texts

MAX_FILE_OPS = 10
MAX_READ_CHARS_PER_REPLY = 30_000

Recorder = Callable[[Literal["write", "read"], str, bool, str], None]


def run_file_ops(box: FileBox, ops: Sequence[JsonValue], record: Recorder) -> list[str]:
    """Run the operations of one reply and return one result line for each.

    Args:
        box: The folder of the model.
        ops: The ``file_ops`` list of the reply. Items that are not objects are skipped.
        record: Called for each write or read with (operation, path, ok, reason).

    Returns:
        The result lines, in order. The text of all reads together is at most
        ``MAX_READ_CHARS_PER_REPLY`` characters.
    """
    results: list[str] = []
    read_left = MAX_READ_CHARS_PER_REPLY
    for op in ops[:MAX_FILE_OPS]:
        if not isinstance(op, dict):
            continue
        kind, path = str(op.get("op", "")), str(op.get("path", ""))
        if kind not in ("write_file", "read_file"):
            results.append(texts.FILE_UNKNOWN_OP.format(op=kind[:40]))
            continue
        short: Literal["write", "read"] = "write" if kind == "write_file" else "read"
        try:
            if short == "write":
                chars = box.write(path, str(op.get("text", "")))
                results.append(texts.FILE_DONE_WRITE.format(chars=chars, path=path[:120]))
            else:
                content = box.read(path)
                shown = content[:read_left]
                read_left -= len(shown)
                line = texts.FILE_DONE_READ.format(path=path[:120], text=shown)
                if len(shown) < len(content):
                    line += "\n" + texts.FILE_READ_CUT.format(limit=MAX_READ_CHARS_PER_REPLY)
                results.append(line)
            ok, reason = True, ""
        except FileRefused as exc:
            ok, reason = False, str(exc)
            results.append(texts.FILE_REFUSED.format(problem=reason))
        record(short, path[:200], ok, reason)
    return results
