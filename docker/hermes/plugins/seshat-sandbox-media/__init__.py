# mypy: disable-error-code="import-not-found"
"""Seshat sandbox media plugin (FRE-1848).

Hermes runs every model command in a sandbox container. A file that the model writes there, such as a
chart or an HTML widget, is not visible to the Webapp: its file routes read the `hermes` container. Signal
works because the messaging gateway copies the file out with `gateway.media_fetch.fetch_remote_media`.
The Webapp chat (`tui_gateway`) has no such step.

This plugin fills the gap on the `transform_llm_output` hook. For each `MEDIA:<path>` and
`::preview{file="<path>"}` in the final answer of a Webapp turn whose path is in the sandbox workspace, it
copies the file with Hermes's own `fetch_remote_media` and rewrites the path to the copy. The copy lands in
`cache/documents`, which the Webapp file routes read. The Webapp replaces the streamed text with the
rewritten final text (`response_transformed`).

Rules:
- Only paths under `/workspace` are copied. A path with a `..` part is refused as written, and the real
  path (symlinks resolved in the sandbox) must be under `/workspace` too.
- Hermes's own deny list, 50 MB cap and delivery check apply (inside `fetch_remote_media`). The copy then
  passes the outbound file guard (secret scan, executable and type check).
- Nothing is copied for a path that fails a rule, and the path stays as the model wrote it.
- The hook never raises. A failure leaves the answer unchanged. The plugin does not set `hold_stream`, so the
  Webapp keeps streaming.

The logic imports nothing from Hermes at module level, so a test can run it without Hermes. The code that
needs Hermes imports it inside the functions. `docker/hermes/check-bump.py` (check 12) pins every Hermes
name that this file uses.

Remove this plugin when upstream copies sandbox files for the Webapp.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

HOOK = "transform_llm_output"
# The sandbox workspace: the `seshat_hermes_scratch` volume (config.yaml `terminal.docker_volumes`).
WORKSPACE = "/workspace"
# Distinct sandbox files that one answer may copy. A chart or two is normal. A bound keeps the hook short.
MAX_FILES = 8

CopyOut = Callable[[str], str | None]
Mask = Callable[[str], str]

# `MEDIA:/path` or `MEDIA:"/path with spaces"` (also ' and `). The path of the unquoted form has no space.
_MEDIA_RE = re.compile(
    r"""MEDIA:[ \t]*(?:(?P<q>[`"'])(?P<qpath>[^`"'\n]+)(?P=q)|(?P<path>/[^\s`"']+))""",
    re.IGNORECASE,
)
# A sentence mark after an unquoted path is not part of the path.
_TRAILING_MARKS = ".,;:!?)]}*_"
# `::preview{file="path"}`: a directive starts a word, as the Webapp reads it.
_PREVIEW_RE = re.compile(r"(?<![^\s])::preview\{(?P<body>[^{}\n]{0,2048})\}")
_FILE_ATTR_RE = re.compile(r"""(?<![\w-])file\s*=\s*(?P<q>["'])(?P<value>[^"'\n]+)(?P=q)""")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def sandbox_path(raw: str, *, allow_relative: bool = False) -> str | None:
    """The normalized sandbox path for `raw`, or None when it is not a file under `/workspace`.

    Args:
        raw: The path as the model wrote it.
        allow_relative: Read a relative path as relative to `/workspace` (only for `::preview`, whose
            prompt hint shows `file="path.html"`).

    Returns:
        An absolute path that starts with `/workspace/`, or None.
    """
    if not raw or "\x00" in raw or "\\" in raw:
        return None
    if raw.startswith("/"):
        candidate = raw
    elif allow_relative and not raw.startswith("~") and not _URL_SCHEME_RE.match(raw):
        candidate = f"{WORKSPACE}/{raw}"
    else:
        return None
    if ".." in candidate.split("/"):
        return None
    normal = posixpath.normpath(candidate)
    return normal if normal.startswith(f"{WORKSPACE}/") else None


def _identity(text: str) -> str:
    return text


def _references(masked: str) -> list[tuple[int, int, str, bool]]:
    """Each path in `masked` as `(start, end, raw_path, allow_relative)`, in text order."""
    found: list[tuple[int, int, str, bool]] = []
    for match in _MEDIA_RE.finditer(masked):
        if match.group("qpath") is not None:
            start, end = match.span("qpath")
            found.append((start, end, match.group("qpath"), False))
            continue
        raw = match.group("path")
        core = raw.rstrip(_TRAILING_MARKS)
        if core:
            start = match.start("path")
            found.append((start, start + len(core), core, False))
    for match in _PREVIEW_RE.finditer(masked):
        attr = _FILE_ATTR_RE.search(match.group("body"))
        if attr is not None:
            offset = match.start("body")
            found.append(
                (
                    offset + attr.start("value"),
                    offset + attr.end("value"),
                    attr.group("value"),
                    True,
                )
            )
    return sorted(found)


def rewrite_reply(text: str, copy_out: CopyOut, *, mask: Mask = _identity) -> str:
    """Rewrite each sandbox path in `text` to the host copy that `copy_out` returns.

    Args:
        text: The final answer.
        copy_out: Copies one sandbox path to the host and returns the host path, or None to refuse.
            It is called only for a path that passes `sandbox_path`, once for each distinct path, and at most
            `MAX_FILES` times.
        mask: Returns `text` with the spans blanked that must not count (code, quotes), the same length as
            its input. The default masks nothing.

    Returns:
        `text` with every copied path replaced. A path that was refused stays as written.
    """
    masked = mask(text)
    if len(masked) != len(text):
        return text
    results: dict[str, str | None] = {}
    edits: list[tuple[int, int, str]] = []
    for start, end, raw, allow_relative in _references(masked):
        path = sandbox_path(raw, allow_relative=allow_relative)
        if path is None:
            continue
        if path not in results:
            results[path] = copy_out(path) if len(results) < MAX_FILES else None
        host_path = results[path]
        if host_path:
            edits.append((start, end, host_path))
    for start, end, host_path in reversed(edits):
        text = text[:start] + host_path + text[end:]
    return text


def _copy_out(path: str) -> str | None:
    """Copy one sandbox file to the host cache with Hermes's own code, or return None."""
    from gateway.media_fetch import _active_remote_env, fetch_remote_media
    from gateway.session_context import get_session_env, scoped_current_session_id

    # `fetch_remote_media` finds the sandbox through HERMES_SESSION_ID. The Webapp registers the sandbox
    # under the session key (the task id of the turn), and the session id leaves the key when the context
    # is compressed. So the lookup is bound to the key. The change lasts for this call only.
    with scoped_current_session_id(get_session_env("HERMES_SESSION_KEY") or None):
        env = _active_remote_env()
        if env is None:
            logger.warning("sandbox media: no live sandbox for this turn, nothing copied")
            return None
        resolved = env.fetch_realpath(path)
        if not resolved or sandbox_path(resolved) is None:
            return None
        copy = fetch_remote_media(resolved)
    if not copy:
        return None
    try:
        from agent.outbound_files import scan_outbound_file

        scan_outbound_file(copy)
    except Exception as exc:  # the guard refuses by raising; a missing guard also refuses
        logger.warning("sandbox media: the copy was refused (%s)", type(exc).__name__)
        Path(copy).unlink(missing_ok=True)
        return None
    return copy


def transform_llm_output(response_text: str = "", platform: str = "", **_: object) -> str | None:
    """Hook for `transform_llm_output`: the rewritten answer, or None to leave it as it is."""
    try:
        from agent.session_source import UI_TRANSPORT_SOURCES

        if platform not in UI_TRANSPORT_SOURCES:
            return None
        if not isinstance(response_text, str) or not (
            "MEDIA:" in response_text or "::preview" in response_text
        ):
            return None
        from gateway.platforms.base import _mask_media_scan_text

        rewritten = rewrite_reply(response_text, _copy_out, mask=_mask_media_scan_text)
    except Exception:  # never fail a turn: the answer stays as the model wrote it
        logger.warning("sandbox media: the rewrite failed, answer left unchanged", exc_info=True)
        return None
    return rewritten if rewritten != response_text else None


def register(ctx: object) -> None:
    """Hermes plugin entry point."""
    ctx.register_hook(HOOK, transform_llm_output)  # type: ignore[attr-defined]
