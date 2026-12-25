# ruff: noqa: D101, D102, D103
"""Migration 0051 and its init.sql mirror: the owner's stop (ADR-0159 Amendment 2, A6; FRE-1948).

The state CHECK must hold every state of the code, and the stop-reason CHECK must hold every
reason that the supervisor maps to an end state. A state that the code writes and the CHECK
refuses ends a job in a rolled-back transaction, so the job never ends. No database is needed.
"""

from __future__ import annotations

import re

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.dev_agent.jobs import JobState
from personal_agent.dev_agent.owner_stop import OWNER_STOP_REASON
from personal_agent.dev_agent.supervisor import _STOP_STATES

_MIGRATION = "docker/postgres/migrations/0051_dev_job_owner_stop.sql"
_FILES = [_MIGRATION, "docker/postgres/init.sql"]


def _sql(name: str) -> str:
    text = (repo_root() / name).read_text()
    sql = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    # init.sql holds other tables with a ``state`` CHECK (FRE-1997): read from dev_jobs on.
    start = sql.find("CREATE TABLE IF NOT EXISTS dev_jobs")
    return sql[start:] if start >= 0 else sql


def _values(text: str, pattern: str) -> set[str]:
    match = re.search(pattern, text, flags=re.S)
    assert match is not None, pattern
    return set(re.findall(r"'([a-z_]+)'", match.group(1)))


@pytest.mark.parametrize("name", _FILES)
def test_the_state_check_holds_every_state_of_the_code(name: str) -> None:
    states = _values(_sql(name), r"CHECK \(state IN \((.*?)\)\)")
    assert states == {state.value for state in JobState}
    assert JobState.STOPPED_BY_OWNER.value in states


@pytest.mark.parametrize("name", _FILES)
def test_the_stop_reason_check_holds_every_reason_of_the_supervisor(name: str) -> None:
    reasons = _values(_sql(name), r"stop_reason IN \((.*?)\)\)")
    assert set(_STOP_STATES) <= reasons
    assert OWNER_STOP_REASON in reasons
    assert _STOP_STATES[OWNER_STOP_REASON] is JobState.STOPPED_BY_OWNER


def test_the_owners_stop_does_not_hold_the_one_job_slot() -> None:
    from personal_agent.dev_agent.jobs import ACTIVE_STATES  # noqa: PLC0415

    assert JobState.STOPPED_BY_OWNER not in ACTIVE_STATES


def test_the_migration_is_one_transaction_and_idempotent_and_names_its_credential() -> None:
    text = (repo_root() / _MIGRATION).read_text()
    assert "\nBEGIN;\n" in text
    assert text.rstrip().endswith("COMMIT;")
    assert text.count("DROP CONSTRAINT IF EXISTS") == 2
    assert "AGENT_DATABASE_ADMIN_URL" in text
    assert "DEPLOY ORDER" in text
