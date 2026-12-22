"""Unit tests for resolve_role_model_key (ADR-0099 D1 stage 2, FRE-650; ADR-0145 D4).

Cache-bleed note: the matrix loader is cached by resolved root path
(mirrors ``_load_model_config_at_path``'s pattern), so every test that
points ``root`` at a fixture calls ``.cache_clear()`` in an autouse
fixture to avoid one test's cached matrix leaking into another.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from personal_agent.config.model_loader import (
    ModelRoleError,
    _load_role_matrix,
    load_model_config,
    resolve_role_model_key,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_CATALOG = _REPO_ROOT / "config" / "models.yaml"


@pytest.fixture(autouse=True)
def _clear_matrix_cache():
    yield
    _load_role_matrix.cache_clear()


class TestConfigPathDefaultsToTheSingleCatalog:
    def test_config_path_none_uses_the_catalog_constant(self) -> None:
        """No settings monkeypatch: the catalog is a module constant since
        FRE-916 phase 2 deleted settings.model_config_path.

        Every production call site passes no path, and the golden snapshot passes the
        catalog explicitly, so this is the one check that the default path is that catalog.
        """
        assert resolve_role_model_key("entity_extraction") == resolve_role_model_key(
            "entity_extraction", config_path=_CATALOG
        )


class TestUndeclaredRole:
    def test_raises_for_unknown_role(self) -> None:
        with pytest.raises(ModelRoleError, match="not declared"):
            resolve_role_model_key("totally_made_up_role", config_path=_CATALOG)


class TestPreviouslyBindingOnlyRolesNowResolve:
    """ADR-0145 D4 — folding `roles:` into `bindings:` makes every bound role reachable.

    Before D4, `artifact_builder`, `sub_agent` and `vision` had no `roles:`
    matrix entry (ADR-0119 §2/AC-8, FRE-879; ADR-0121 T5, FRE-920) and raised
    ``ModelRoleError`` from ``resolve_role_model_key``. There is now one table
    — `bindings:` — and all three are declared in it, so this function
    resolves them the same as any other role. No production call site relies
    on the old raising behaviour (grep-verified), so this is the intended
    shape of the fold, not a regression.
    """

    @pytest.mark.parametrize("role", ["artifact_builder", "sub_agent", "vision"])
    def test_resolves_via_bindings(self, role: str) -> None:
        """The role resolves, and to a deployment that the catalog defines.

        Which deployment it is belongs to ``catalog_snapshot_golden.json`` (FRE-1920).
        """
        key = resolve_role_model_key(role, config_path=_CATALOG)
        assert key in load_model_config(_CATALOG).models


class TestMatrixMissing:
    """AC-2(b), helper level — the consumer-level case lives in the golden test."""

    def test_raises_when_matrix_missing(self) -> None:
        fixture_root = _FIXTURES / "no_matrix"
        with pytest.raises(ModelRoleError, match="model_roles.yaml"):
            resolve_role_model_key(
                "entity_extraction",
                config_path=fixture_root / "config" / "models.yaml",
                root=fixture_root,
            )


class TestDanglingRoleReference:
    """Mirrors AC-9, but at the runtime-consumer resolution layer."""

    def test_raises_when_resolved_key_absent_from_models(self) -> None:
        fixture_root = _FIXTURES / "role_dangling_key"
        with pytest.raises(ModelRoleError, match="gpt-9-ghost"):
            resolve_role_model_key(
                "entity_extraction",
                config_path=fixture_root / "config" / "models.yaml",
                root=fixture_root,
            )
