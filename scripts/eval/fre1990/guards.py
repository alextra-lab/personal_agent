"""The rules for a real run on the local model (FRE-1990).

The model is shared. The owner of the model gives a slot, the quiet hours are the owner's, and
every request waits while Seshat works. These checks are the same for every tool of this folder.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from pathlib import Path

#: No model run from this time until the owner says that the model is back (owner, 2026-12-24).
QUIET_FROM = time(21, 30)
QUIET_UNTIL = time(6, 0)
REPO_ROOT = Path(__file__).resolve().parents[3]


def real_run_refusal(
    *,
    fake: bool,
    slot_granted: bool,
    wrapper: Path | None,
    qwen_is_back: bool,
    now: datetime | None = None,
) -> str | None:
    """Tell why a real run must not start.

    Args:
        fake: The run uses the fake model and sends nothing.
        slot_granted: The owner of the model gave a slot.
        wrapper: The path of the wrapper that waits while Seshat works, or ``None``.
        qwen_is_back: The owner said that the model is back after the quiet hours.
        now: The time to test, or ``None`` for the current time.

    Returns:
        The reason, or ``None`` when the run may start.
    """
    if fake:
        return None
    if not slot_granted:
        return "a real run needs --slot-granted: ask the owner of the model for a slot first"
    if wrapper is None:
        return "a real run needs the polite wrapper: every request must wait while Seshat works"
    current = (now or datetime.now(timezone.utc)).time()
    if (current >= QUIET_FROM or current < QUIET_UNTIL) and not qwen_is_back:
        return "no model run from 21:30 UTC until the owner says that the model is back"
    return None


def stop_deadline(stop_at: str) -> datetime:
    """Return the next UTC instant with the given ``HH:MM``, today or the day after.

    Args:
        stop_at: The time as ``HH:MM``.

    Returns:
        An aware datetime that lies ahead of now.
    """
    hour, minute = (int(part) for part in stop_at.split(":"))
    now = datetime.now(timezone.utc)
    stop = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return stop if stop > now else stop + timedelta(days=1)


def check_out_path(out: Path) -> None:
    """Refuse an output path inside the repository.

    Args:
        out: The path.

    Raises:
        SystemExit: The path lies inside the repository.
    """
    resolved = out.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise SystemExit("--out must lie outside the repository")
