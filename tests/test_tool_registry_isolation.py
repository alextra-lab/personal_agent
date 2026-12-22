"""FRE-1931: a test that leaves a mock in a tool registry cache does not reach the next test.

The two tests run in file order. The first leaks on purpose, in every cache. Without the autouse
fixture ``_tool_registry_caches_are_restored`` the second one fails.
"""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock

from tests.conftest import _TOOL_REGISTRY_CACHES

_LEAKED = MagicMock(name="leaked registry")


def test_a_leaks_a_mock_into_every_cache() -> None:
    """Assign a mock to each cache and do not restore it."""
    for name, attribute in _TOOL_REGISTRY_CACHES:
        module = importlib.import_module(name)
        assert hasattr(module, attribute), f"{name}.{attribute} no longer exists"
        setattr(module, attribute, _LEAKED)


def test_b_does_not_see_the_leaked_mock() -> None:
    """Every cache is clean again."""
    for name, attribute in _TOOL_REGISTRY_CACHES:
        assert getattr(importlib.import_module(name), attribute) is not _LEAKED
