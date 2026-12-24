# ruff: noqa: D101, D102, D103
"""The job card of a job whose repo the owner deleted (ADR-0159 D8.3, FRE-1976)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from personal_agent.dev_agent.job_card import JOB_CARD_SQL, CardContext, card_payload

CONTEXT = CardContext(cap_usd=Decimal("2.36"), repo_base_url="https://github.com/example-org")
_DELETED = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": uuid4(),
        "session_id": uuid4(),
        "mode": "build",
        "kind": "page",
        "state": "succeeded",
        "failure_reason": None,
        "check_result": None,
        "repo": "page-click-counter-1234abcd",
        "result_artifact_id": uuid4(),
        "main_moved": True,
        "result_commit": "a" * 40,
        "save_problem": None,
        "spend_usd": Decimal("0.5"),
        "repo_deleted_at": None,
    }
    row.update(overrides)
    return row


class TestTheCardOfADeletedRepo:
    def test_the_card_names_the_repo_and_links_it_while_it_exists(self) -> None:
        payload = card_payload(_row(), event="end", step=None, context=CONTEXT)

        assert payload["repo"] == "page-click-counter-1234abcd"
        assert payload["repo_deleted_at"] is None
        assert payload["repo_url"] == "https://github.com/example-org/page-click-counter-1234abcd"
        assert payload["branch_url"] is not None

    def test_a_deleted_repo_shows_the_date_and_no_link(self) -> None:
        row = _row(repo_deleted_at=_DELETED)

        payload = card_payload(row, event="end", step=None, context=CONTEXT)

        assert payload["repo_deleted_at"] == _DELETED.isoformat()
        assert payload["repo_url"] is None
        assert payload["branch_url"] is None
        # The job, its cost and its history stay on the card.
        assert payload["state"] == "succeeded"
        assert payload["spend_usd"] == "0.5"
        assert payload["result_artifact_id"] == str(row["result_artifact_id"])
        json.dumps(payload)

    def test_a_row_from_before_the_column_still_builds_a_card(self) -> None:
        row = _row()
        del row["repo_deleted_at"]

        payload = card_payload(row, event="end", step=None, context=CONTEXT)

        assert payload["repo_deleted_at"] is None

    def test_the_sql_reads_the_column(self) -> None:
        assert "j.repo_deleted_at" in JOB_CARD_SQL


@pytest.mark.parametrize("state", ["running", "queued"])
def test_an_active_job_has_no_deleted_date(state: str) -> None:
    payload = card_payload(_row(state=state), event="state", step=None, context=CONTEXT)
    assert payload["repo_deleted_at"] is None
