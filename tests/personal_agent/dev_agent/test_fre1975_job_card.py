# ruff: noqa: D101, D102, D103
"""The job card of a Rust job that has a program to download (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).

No database is needed. The row is what ``JOB_CARD_SQL`` returns: the programs come as one JSON array.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from personal_agent.dev_agent.job_card import JOB_CARD_SQL, CardContext, card_payload
from personal_agent.dev_agent.jobs import JobState

CONTEXT = CardContext(cap_usd=Decimal("2.36"), repo_base_url="https://github.com/example-org")
SHA = "ab" * 32
PROGRAM = {
    "system": "linux-x86_64",
    "file_name": "prog-linux-x86_64",
    "size_bytes": 1500000,
    "sha256": SHA,
    "libc_floor": "2.34",
}


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": uuid4(),
        "session_id": uuid4(),
        "mode": "build",
        "kind": "rust",
        "state": "succeeded",
        "failure_reason": None,
        "check_result": json.dumps({"passed": True, "steps": []}),
        "repo": "lib-prog-1234abcd",
        "result_artifact_id": None,
        "main_moved": True,
        "result_commit": "a" * 40,
        "save_problem": None,
        "spend_usd": Decimal("0.5"),
        "repo_deleted_at": None,
        "programs": [PROGRAM],
    }
    row.update(overrides)
    return row


def _card(**overrides: object) -> dict[str, object]:
    return card_payload(_row(**overrides), event="end", step=None, context=CONTEXT)


class TestThePrograms:
    def test_a_job_that_succeeded_lists_its_program_with_what_the_card_shows(self) -> None:
        assert _card()["programs"] == [PROGRAM]

    def test_the_pool_gives_the_array_as_text_and_the_card_reads_it(self) -> None:
        assert _card(programs=json.dumps([PROGRAM]))["programs"] == [PROGRAM]

    def test_only_the_five_fields_reach_the_card_and_no_storage_key(self) -> None:
        wire = {**PROGRAM, "r2_key": "dev-programs/u/j/linux-x86_64", "job_id": "x"}
        (shown,) = _card(programs=[wire])["programs"]  # type: ignore[misc]
        assert set(shown) == {"system", "file_name", "size_bytes", "sha256", "libc_floor"}
        assert "r2_key" not in json.dumps(_card(programs=[wire]))

    @pytest.mark.parametrize(
        "state",
        [
            "queued",
            "running",
            "awaiting_budget",
            "checking",
            "delivering",
            "failed",
            "failed_check",
            "cap_reached",
            "cost_unknown",
            "timed_out",
            "cancelled",
            "stopped_by_owner",
        ],
    )
    def test_a_job_that_did_not_succeed_shows_no_download_whatever_its_rows_say(
        self, state: str
    ) -> None:
        assert JobState(state) is not JobState.SUCCEEDED
        payload = _card(state=state, programs=[PROGRAM])
        assert payload["programs"] == []
        assert payload["program_note"] is None

    def test_a_deleted_repo_shows_no_download(self) -> None:
        deleted = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)
        assert _card(repo_deleted_at=deleted, programs=[PROGRAM])["programs"] == []

    def test_an_old_row_with_no_programs_column_builds_a_card_with_none(self) -> None:
        row = _row()
        del row["programs"]
        payload = card_payload(row, event="end", step=None, context=CONTEXT)
        assert payload["programs"] == [] and payload["program_note"] is None

    @pytest.mark.parametrize("bad", [None, "not json", "{}", 5, [None, "x", 7]])
    def test_a_damaged_value_gives_an_empty_list_and_no_crash(self, bad: object) -> None:
        assert _card(programs=bad)["programs"] == []

    def test_a_python_job_and_a_page_job_have_the_same_card_as_before_plus_empty_fields(
        self,
    ) -> None:
        for kind in ("page", "python"):
            payload = _card(kind=kind, programs=[], check_result=None)
            assert payload["programs"] == [] and payload["program_note"] is None
            assert payload["kind"] == kind


class TestTheNote:
    def _note(self, state: str = "succeeded", note: str | None = "too_large") -> object:
        check = {"passed": True, "steps": [], **({"program_note": note} if note else {})}
        return _card(state=state, programs=[], check_result=json.dumps(check))["program_note"]

    def test_a_job_that_succeeded_without_a_program_carries_the_reason(self) -> None:
        assert self._note() == "too_large"

    def test_no_note_without_a_reason(self) -> None:
        assert self._note(note=None) is None

    def test_a_job_that_failed_carries_no_note(self) -> None:
        assert self._note(state="failed_check") is None

    def test_the_note_does_not_widen_the_check_result_of_the_card(self) -> None:
        check = {"passed": True, "steps": [], "program_note": "too_large"}
        payload = _card(programs=[], check_result=json.dumps(check))
        assert payload["check_result"] == {"passed": True, "steps": []}


class TestTheQuery:
    def test_the_query_reads_one_json_array_with_no_join_that_could_double_the_row(self) -> None:
        assert "jsonb_agg" in JOB_CARD_SQL
        assert "FROM dev_job_programs" in JOB_CARD_SQL
        assert "JOIN dev_job_programs" not in JOB_CARD_SQL

    def test_the_query_never_reads_a_storage_key(self) -> None:
        assert "r2_key" not in JOB_CARD_SQL
