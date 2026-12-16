"""Pin the primary deployment of a test to a paid one (FRE-1863).

The shipped catalog binds the primary to a local deployment, and since FRE-1863 a local primary
has a tool-iteration cap of 50 and no spend card. A test of the paid limits (25 rounds, the card
at round 6) selects a priced deployment the way a session does.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from personal_agent.config.selection import set_current_selection

PAID_PRIMARY = "claude_sonnet"


@contextmanager
def paid_primary() -> Iterator[None]:
    """Select a priced primary deployment for the duration of the block."""
    set_current_selection({"primary": PAID_PRIMARY})
    try:
        yield
    finally:
        set_current_selection({})
