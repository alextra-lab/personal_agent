"""The audit payload of one helper ``run_python`` call (FRE-1419).

A helper's ``SubAgentCapture.rounds`` kept only the argument and result sizes of each
tool call, so a helper that claimed "I ran this and measured 3.55 s" and a helper that ran
nothing left the same telemetry. For ``run_python`` the round now also holds the code that
was submitted and the output that came back, so the record alone says what the helper did.

Rules of the payload:

* **Audit record only.** The payload goes into the helper's own capture record. The ledger,
  the digest for the main model, log events and the event bus never see it.
* **Redacted before it is cut.** ``redact_text`` runs over the whole text first, so a cut
  cannot split a secret that the filter would have caught. The tool's own 25 KiB cut per
  stream happens earlier, inside ``run_python``, and a secret split there can pass the
  filter. That limit is known and is not closed here.
* **A cut says so.** Each text field has a ``*_truncated`` flag and a ``*_original_bytes``
  size. The size is the true size before any cut, taken from ``original_bytes`` when the
  tool cut its output.
* **A call that did not run is not a call that ran.** ``outcome`` separates the two.
  An error code that this module does not list counts as ``error`` (unknown), never as
  ``not_run``.
* **Never raises into the loop.** Text is cleaned of lone surrogates first, and the caller
  catches any other failure and writes the round without the audit fields.

Known limits of the redaction:

* The tool's own cut happens before the filter (see above).
* The error text of an out-of-memory or timeout call holds the last 800 characters of the
  output. ``run_python`` takes that tail before this module sees the text, so a secret that
  straddles the start of the tail can pass the filter.
* The detectors are high-precision by design. A secret shape that they do not know passes.

Known limits of the outcome:

* A timeout while docker itself hangs reads as ``stopped``: the tool cannot tell it from a
  script that ran too long.
* A script that exits with 125, 126 or 127 and prints docker's own ``docker run --help``
  pointer reads as ``not_run`` (the sandbox takes it for a failure to start).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, NamedTuple

from personal_agent.telemetry.redaction import redact_text
from personal_agent.tools.primitives.run_python import MAX_OUTPUT_BYTES

__all__ = [
    "RUN_PYTHON",
    "RunPythonAudit",
    "RunPythonOutcome",
    "build_run_python_audit",
    "in_flight_run_python_audit",
]

RUN_PYTHON: Final = "run_python"

#: Each stored text holds at most this many bytes: the output cap of the tool itself.
FIELD_CAP_BYTES: Final = MAX_OUTPUT_BYTES

RunPythonOutcome = Literal["ran", "stopped", "not_run", "error", "interrupted"]
"""How a call ended.

``ran``: the script ran to an exit (any exit code). ``stopped``: the script started and was
stopped (timeout, out of memory). ``not_run``: the call was refused, denied or malformed, or
the sandbox was not available, so the script did not run. ``error``: the call failed in a
way that does not say if the script started. ``interrupted``: the worker was killed while
the call was in flight, so the call may or may not have started.
"""

#: Error codes after which the script had started and was stopped.
_STOPPED_CODES: Final = frozenset({"timeout", "out_of_memory"})

#: Error codes after which the script did not run. Only a code listed here claims that.
_NOT_RUN_CODES: Final = frozenset(
    {
        "sandbox_unavailable",
        "unknown_tool",
        "missing_parameter",
        "invalid_arguments",
        "invalid_json_arguments",
        "mode_refused",
        "path_refused",
        "permission_denied",
        "permission_rules_unavailable",
        "approval_unavailable",
        "denied_by_user",
        "approval_timed_out",
        "not_available_to_worker",
        "tool_not_revealed",
        "loop_blocked",
    }
)

_STDERR_SEPARATOR: Final = "\n[stderr]\n"

#: The output field has room for the separator, so two streams that the tool did not cut
#: (up to 51,200 bytes together) are not cut by the record.
OUTPUT_CAP_BYTES: Final = FIELD_CAP_BYTES + len(_STDERR_SEPARATOR)

#: Error codes that the tool raises itself. Only for these does ``tool_error`` hold the tool's
#: own text. For every other code the call did not reach the tool, and the text is the
#: message that the helper saw.
_TOOL_OWNED_CODES: Final = frozenset({"timeout", "out_of_memory", "sandbox_unavailable"})

#: Keys that only ``contract._bound_content`` writes when it cuts a success result.
_RENDER_CUT_KEYS: Final = ("partial", "result_tokens")


@dataclass(frozen=True)
class RunPythonAudit:
    """The code and output of one ``run_python`` call, ready for the capture record.

    Attributes:
        outcome: How the call ended. See :data:`RunPythonOutcome`.
        error_code: The failure code, or ``None`` for a call that ran.
        exit_code: The script's exit code, or ``None`` when no script ran to an exit.
        code: The submitted script after redaction, cut at the field cap. ``None`` when
            the arguments had no string ``script``.
        code_truncated: True when ``code`` was cut.
        code_original_bytes: UTF-8 size of the submitted script before redaction and cut.
        output: stdout, then stderr after an ``[stderr]`` line, or the error text of a
            failed call. Redacted, then cut at the field cap. ``None`` for an
            interrupted call.
        output_truncated: True when the tool or this module cut ``output``. Always true for
            a ``stopped`` call: the text is an error message, not the script's output.
        output_original_bytes: The size of the output before any cut. For a call that ran,
            the tool's combined stdout and stderr bytes. For a failed call, the UTF-8
            size of the error text. ``None`` for a ``stopped`` call: the true size of the
            script's output is not known (an out-of-memory text keeps the last 800
            characters, and a timeout keeps none).
        output_cut_for_helper: True when the result that went back to the helper was cut
            again after the tool returned (the per-tool result bound). The stored output
            can then be longer than what the helper read.
    """

    outcome: RunPythonOutcome
    error_code: str | None = None
    exit_code: int | None = None
    code: str | None = None
    code_truncated: bool = False
    code_original_bytes: int | None = None
    output: str | None = None
    output_truncated: bool = False
    output_original_bytes: int | None = None
    output_cut_for_helper: bool = False

    def as_round_fields(self) -> dict[str, object]:
        """Return the fields in the shape of a capture round.

        Returns:
            One mapping, to merge into the round of the call.
        """
        return {
            "outcome": self.outcome,
            "error_code": self.error_code,
            "exit_code": self.exit_code,
            "code": self.code,
            "code_truncated": self.code_truncated,
            "code_original_bytes": self.code_original_bytes,
            "output": self.output,
            "output_truncated": self.output_truncated,
            "output_original_bytes": self.output_original_bytes,
            "output_cut_for_helper": self.output_cut_for_helper,
        }


def _utf8_len(text: str) -> int:
    """Return the UTF-8 size of a text. A lone surrogate counts as its three bytes.

    Args:
        text: The text. It can hold a lone surrogate (valid in a JSON string).

    Returns:
        The size in bytes. Never raises.
    """
    return len(text.encode("utf-8", errors="surrogatepass"))


def _clean(text: str) -> str:
    """Replace each lone surrogate with U+FFFD, so the text encodes as UTF-8.

    Args:
        text: The text. It can hold a lone surrogate.

    Returns:
        A text that encodes as UTF-8 and so can be written as UTF-8 JSON.
    """
    return text.encode("utf-8", errors="surrogatepass").decode("utf-8", errors="replace")


def _cut_bytes(text: str, cap: int) -> str:
    """Cut a text to at most ``cap`` UTF-8 bytes, dropping a split character.

    Args:
        text: The text to cut.
        cap: The most bytes to keep.

    Returns:
        ``text`` when it fits, else its longest prefix of at most ``cap`` bytes.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= cap:
        return text
    return encoded[:cap].decode("utf-8", errors="ignore")


def _bound(text: str, cap: int = FIELD_CAP_BYTES) -> tuple[str, bool]:
    """Clean a text, redact it, then cut it at a cap.

    The flag is true only when text is missing from the stored copy: it compares the cut
    with the redacted text, not with the raw text. A secret that the filter shortens can
    bring a text under the cap, and then nothing is missing. A marker that is longer than
    its secret can push a text over the cap, and then the end of the redacted text is cut.

    Args:
        text: The raw text.
        cap: The most bytes to keep.

    Returns:
        The stored text, and whether the cut removed anything.
    """
    redacted = redact_text(_clean(text))
    bounded = _cut_bytes(redacted, cap)
    return bounded, len(bounded) < len(redacted)


def _script_of(raw_arguments: str) -> str | None:
    """Read the script out of the raw argument string of a call.

    Args:
        raw_arguments: The JSON string the model sent. It can be malformed.

    Returns:
        The ``script`` value, or ``None`` when the JSON is malformed, is not an object, or
        holds no string ``script``.
    """
    try:
        arguments = json.loads(raw_arguments)
    except ValueError:
        return None
    if not isinstance(arguments, Mapping):
        return None
    script = arguments.get("script")
    return script if isinstance(script, str) else None


class _Code(NamedTuple):
    """The code fields of an audit."""

    text: str | None
    truncated: bool
    original_bytes: int | None


def _code_of(raw_arguments: str) -> _Code:
    """Build the code fields of the audit from the raw argument string.

    Args:
        raw_arguments: The JSON string the model sent.

    Returns:
        The stored code, whether it was cut, and the size of the submitted script.
    """
    script = _script_of(raw_arguments)
    if script is None:
        return _Code(None, False, None)
    text, truncated = _bound(script)
    return _Code(text, truncated, _utf8_len(script))


def in_flight_run_python_audit(raw_arguments: str) -> RunPythonAudit:
    """Build the audit of a call that has not returned yet.

    A worker killed during the call still writes the code that it submitted.

    Args:
        raw_arguments: The JSON string the model sent.

    Returns:
        An ``interrupted`` audit that holds the code and no output.
    """
    code = _code_of(raw_arguments)
    return RunPythonAudit(
        outcome="interrupted",
        code=code.text,
        code_truncated=code.truncated,
        code_original_bytes=code.original_bytes,
    )


def _parse_content(content: str) -> Mapping[str, object] | None:
    """Parse the tool message content that went back to the helper.

    Args:
        content: The tool-role content.

    Returns:
        The JSON object, or ``None`` when the content is not one.
    """
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _failure(code: str | None, text: str | None, script: _Code) -> RunPythonAudit:
    """Build the audit of a call that failed.

    Args:
        code: The failure code, or ``None`` when the content did not carry one.
        text: The error text, or ``None``.
        script: The code fields of the call.

    Returns:
        The audit, with the outcome that the code supports.
    """
    outcome: RunPythonOutcome = "error"
    if code in _STOPPED_CODES:
        outcome = "stopped"
    elif code in _NOT_RUN_CODES:
        outcome = "not_run"
    output: str | None = None
    truncated = False
    original: int | None = None
    if text is not None:
        output, truncated = _bound(text, OUTPUT_CAP_BYTES)
        original = _utf8_len(text)
    if outcome == "stopped":
        # The script's own output is not here: an out-of-memory text holds the last 800
        # characters of it, and a timeout discards all of it. So the output is cut, and
        # its true size is not known.
        truncated = True
        original = None
    return RunPythonAudit(
        outcome=outcome,
        error_code=code,
        code=script.text,
        code_truncated=script.truncated,
        code_original_bytes=script.original_bytes,
        output=output,
        output_truncated=truncated,
        output_original_bytes=original,
    )


def build_run_python_audit(
    raw_arguments: str,
    content: str,
    tool_output: object,
    tool_error: str | None,
) -> RunPythonAudit:
    """Build the audit of a call that has returned.

    Args:
        raw_arguments: The raw JSON string the model sent. The code comes from here, not
            from the ledger's clipped copy.
        content: The tool-role content that went back to the helper.
        tool_output: The tool's own result payload (``dispatch_tool_call``'s
            ``tool_layer_output``), before the result bound cuts it. ``None`` when the
            call did not reach the tool.
        tool_error: The tool's own error text (``tool_layer_error``), or ``None``.

    Returns:
        The audit of the call.
    """
    script = _code_of(raw_arguments)
    parsed = _parse_content(content)

    if isinstance(tool_output, Mapping) and isinstance(tool_output.get("exit_code"), int):
        stdout = str(tool_output.get("stdout") or "")
        stderr = str(tool_output.get("stderr") or "")
        output, cut_here = _bound(
            stdout + (_STDERR_SEPARATOR + stderr if stderr else ""), OUTPUT_CAP_BYTES
        )
        tool_original = tool_output.get("original_bytes")
        combined = _utf8_len(stdout) + _utf8_len(stderr)
        return RunPythonAudit(
            outcome="ran",
            exit_code=int(tool_output["exit_code"]),
            code=script.text,
            code_truncated=script.truncated,
            code_original_bytes=script.original_bytes,
            output=output,
            output_truncated=isinstance(tool_original, int) or cut_here,
            output_original_bytes=tool_original if isinstance(tool_original, int) else combined,
            output_cut_for_helper=parsed is not None
            and all(key in parsed for key in _RENDER_CUT_KEYS),
        )

    if parsed is not None and parsed.get("ok") is False:
        error = parsed.get("error")
        detail = error if isinstance(error, Mapping) else {}
        raw_code = detail.get("code")
        raw_message = detail.get("message")
        text = raw_message if isinstance(raw_message, str) else None
        if tool_error is not None and raw_code in _TOOL_OWNED_CODES:
            text = tool_error
        return _failure(raw_code if isinstance(raw_code, str) else None, text, script)

    # A success that carried no payload, or content that is not the contract shape. The
    # call is recorded, and its outcome says that it is not known.
    return _failure(None, None, script)
