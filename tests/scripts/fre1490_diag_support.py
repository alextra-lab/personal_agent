"""Shared loader for the FRE-1490 diagnostic wrapper tests.

The wrapper is an executable without a ``.py`` suffix, so a plain import cannot find it.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[2]
WRAPPER_PATH = REPO / "scripts" / "diag" / "seshat-diag"
MIGRATION_PATH = REPO / "docker" / "postgres" / "migrations" / "0050_diag_readonly_role.sql"


def load_wrapper() -> ModuleType:
    """Load ``scripts/diag/seshat-diag`` as a module, fresh on each call.

    Returns:
        The wrapper module.
    """
    loader = importlib.machinery.SourceFileLoader("seshat_diag_under_test", str(WRAPPER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # dataclasses looks its own module up here
    loader.exec_module(module)
    return module
