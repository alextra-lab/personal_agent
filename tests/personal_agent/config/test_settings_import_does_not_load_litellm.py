"""FRE-1982 — reading the settings must not load litellm.

litellm costs about 200 MB of memory and 3 s of import time. A script, the ``agent``
command or the job broker that only reads the settings must not pay for it. Two things
loaded it: the reasoning check of the boot path (``config_guard`` through
``llm_client/reasoning.py``) and the hard import in ``llm_client/types.py``.

The check runs in a fresh interpreter, because the test process has litellm loaded by
other tests.
"""

from __future__ import annotations

import subprocess
import sys

_PROBE = """
import sys
from personal_agent.config import settings  # loads the config and runs the boot checks
import personal_agent.llm_client.types as types
assert "litellm" not in sys.modules, "reading the settings loaded litellm"
# The error test must also hold when litellm is absent: no litellm exception can exist.
assert types.is_context_window_error(RuntimeError("plain")) is False
assert types.is_context_window_error(
    RuntimeError("HTTP 400 context_length_exceeded")  # no status_code attribute
) is False
assert "litellm" not in sys.modules, "is_context_window_error loaded litellm"
print("ok")
"""


def test_reading_the_settings_does_not_load_litellm() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().endswith("ok")


def test_a_litellm_context_window_error_is_still_recognised() -> None:
    """With litellm loaded, its own exception (and a wrapped one) is still found."""
    from litellm.exceptions import ContextWindowExceededError

    from personal_agent.llm_client.types import LLMClientError, is_context_window_error

    origin = ContextWindowExceededError("too big", model="m", llm_provider="openai")
    assert is_context_window_error(origin) is True

    wrapper = LLMClientError("wrapped")
    wrapper.__cause__ = origin
    assert is_context_window_error(wrapper) is True


def test_the_plain_provider_400_shape_is_still_recognised() -> None:
    from personal_agent.llm_client.types import is_context_window_error

    class _Rejected(Exception):
        status_code = 400

    assert is_context_window_error(_Rejected("context_length_exceeded: 9 > 8")) is True
    assert is_context_window_error(_Rejected("some other 400")) is False
