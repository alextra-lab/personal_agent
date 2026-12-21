# ruff: noqa: D103
"""FRE-1490 — the text of migration 0049 and its init.sql mirror. Source-only, no database.

The behaviour is proven on the test stack in ``test_fre1490_diag_readonly_live.py``. These checks
guard the text in CI, where no test stack runs: the mirror drifting from the migration, a write
privilege or a password creeping in, and the per-creator default privileges (the FOR ROLE
sysgraph_role line is the defect that migration 0025 predicted in writing).
"""

from __future__ import annotations

import re

from tests.scripts.fre1490_diag_support import MIGRATION_PATH, REPO

INIT_SQL = REPO / "docker" / "postgres" / "init.sql"


def _code() -> str:
    """The migration text between BEGIN and COMMIT, as it is mirrored."""
    text = MIGRATION_PATH.read_text()
    return text[text.index("\nBEGIN;\n") + len("\nBEGIN;\n") : text.index("\nCOMMIT;\n")].strip(
        "\n"
    )


def _statements() -> list[str]:
    no_comments = "\n".join(
        line for line in _code().splitlines() if not line.lstrip().startswith("--")
    )
    return [s.strip() for s in re.split(r";\s*\n", no_comments) if s.strip()]


def test_init_sql_mirrors_the_migration() -> None:
    assert _code() in INIT_SQL.read_text()


def test_the_role_gets_no_write_privilege_and_no_password() -> None:
    grants = [s for s in _statements() if s.upper().startswith(("GRANT", "ALTER DEFAULT"))]
    assert grants
    for statement in grants:
        for verb in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "ALL", "CREATE", "REFERENCES"):
            assert not re.search(rf"\b{verb}\b", statement.upper().split(" ON ")[0]), statement
    text = "\n".join(_statements())
    assert not re.search(r"PASSWORD\s+'", text, re.IGNORECASE)
    assert "PASSWORD NULL" in text
    assert "SET default_transaction_read_only = on" in text
    assert "NOSUPERUSER" in text and "NOBYPASSRLS" in text


def test_future_tables_are_covered_for_every_creating_role_in_both_schemas() -> None:
    text = "\n".join(_statements())
    for creator, schemas in {
        "agent": ("public", "sysgraph"),
        "seshat_app": ("public",),
        "sysgraph_role": ("sysgraph",),
    }.items():
        for schema in schemas:
            pattern = rf"FOR ROLE {creator}\s+IN SCHEMA {schema}\s+GRANT SELECT ON TABLES"
            assert re.search(pattern, text), (creator, schema)


def test_the_large_object_creators_are_revoked_from_public() -> None:
    text = "\n".join(_statements())
    for fn in ("lo_create(oid)", "lo_creat(integer)", "lo_from_bytea(oid, bytea)"):
        assert re.search(
            rf"REVOKE EXECUTE ON FUNCTION pg_catalog\.{re.escape(fn)}\s+FROM PUBLIC", text
        )
