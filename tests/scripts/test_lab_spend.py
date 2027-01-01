"""Tests for the spend guard of the lab (FRE-2040, stage 2): the shared ledger and the copy gate.

No test reaches Exa or Brave. The ledger is a file in a temporary folder.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from scripts.lab.core.spend import CopyGate, LedgerCorrupt, SpendLedger, SpendRefused

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def _clock() -> datetime:
    return NOW


def _reserve(ledger: SpendLedger, run_id: str = "run-a", price: float = 0.024, **kw: object):
    ledger.init()  # only an explicit step starts a ledger
    args: dict[str, object] = {
        "run_id": run_id,
        "model": "glimmer",
        "phase": "phase1",
        "query": "a query",
        "price_usd": price,
        "hard_limit_usd": 10.0,
        "max_per_model_phase": 50,
    }
    return ledger.reserve(**(args | kw))  # type: ignore[arg-type]


def test_a_reservation_is_written_before_the_call_and_counts_until_it_is_settled(
    tmp_path: Path,
) -> None:
    ledger = SpendLedger(tmp_path / "spend.jsonl", _clock)
    reservation = _reserve(ledger)
    assert ledger.total() == pytest.approx(0.024)
    assert '"t": "intent"' in (tmp_path / "spend.jsonl").read_text()
    total = ledger.settle(reservation.call_id, "run-a", {"exa": 0.0103, "brave": 0.005})
    assert total == pytest.approx(0.0153)  # the real cost replaces the reservation


def test_an_intent_without_a_result_counts_at_its_reserved_price(tmp_path: Path) -> None:
    path = tmp_path / "spend.jsonl"
    _reserve(SpendLedger(path, _clock), price=0.5)  # the process dies after the intent
    fresh = SpendLedger(path, _clock)  # another process reads the file
    assert fresh.total() == pytest.approx(0.5)
    _reserve(fresh, price=0.25)
    assert fresh.total() == pytest.approx(0.75)


def test_a_call_is_refused_when_the_total_plus_the_reservation_passes_the_hard_limit(
    tmp_path: Path,
) -> None:
    ledger = SpendLedger(tmp_path / "spend.jsonl", _clock)
    first = _reserve(ledger, price=9.99)
    ledger.settle(first.call_id, "run-a", {"exa": 9.99})
    before = (tmp_path / "spend.jsonl").read_text()
    with pytest.raises(SpendRefused) as refused:
        _reserve(ledger)
    assert refused.value.reason == "budget"
    assert (tmp_path / "spend.jsonl").read_text() == before  # no intent was written
    _reserve(ledger, price=0.01)  # exactly at the limit is allowed


def test_the_total_is_shared_by_two_runs_of_the_same_scenario(tmp_path: Path) -> None:
    path = tmp_path / "spend.jsonl"
    a, b = SpendLedger(path, _clock), SpendLedger(path, _clock)
    first = _reserve(a, "run-a", price=4.0)
    a.settle(first.call_id, "run-a", {"exa": 4.0})
    second = _reserve(b, "run-b", price=4.0)
    assert second.total_usd == pytest.approx(8.0)  # run B sees the spend of run A
    with pytest.raises(SpendRefused) as refused:
        _reserve(a, "run-a", price=4.0)  # and run A sees the reservation of run B
    assert refused.value.reason == "budget"


def test_the_search_cap_counts_each_run_model_and_phase_apart(tmp_path: Path) -> None:
    ledger = SpendLedger(tmp_path / "spend.jsonl", _clock)
    _reserve(ledger, max_per_model_phase=1)
    with pytest.raises(SpendRefused) as refused:
        _reserve(ledger, max_per_model_phase=1)
    assert refused.value.reason == "cap"
    _reserve(ledger, max_per_model_phase=1, model="qwen4")
    _reserve(ledger, max_per_model_phase=1, phase="phase2")
    _reserve(ledger, "run-b", max_per_model_phase=1)


def test_two_threads_cannot_both_pass_the_limit(tmp_path: Path) -> None:
    path = tmp_path / "spend.jsonl"
    results: list[bool] = []

    def worker() -> None:
        try:
            _reserve(SpendLedger(path, _clock), price=1.0, hard_limit_usd=10.5)
            results.append(True)
        except SpendRefused:
            results.append(False)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(results) == 10
    assert SpendLedger(path, _clock).total() == pytest.approx(10.0)


def test_a_cut_last_line_is_cut_off_and_a_cut_middle_line_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "spend.jsonl"
    ledger = SpendLedger(path, _clock)
    _reserve(ledger)
    with path.open("a") as handle:
        handle.write('{"id": "x", "run_id": "r", "ts": "2027-01-01T12:0')  # a crash in a write
    assert ledger.total() == pytest.approx(0.024)
    _reserve(ledger)  # the next line does not join onto the broken one
    assert all(line.endswith("}") for line in path.read_text().splitlines())
    path.write_text("not json\n" + path.read_text())
    with pytest.raises(SpendRefused) as refused:
        _reserve(ledger)
    assert refused.value.reason == "ledger"
    assert issubclass(LedgerCorrupt, RuntimeError)


def test_an_unwritable_spend_file_refuses_the_call(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    with pytest.raises(SpendRefused) as refused:
        _reserve(SpendLedger(blocker / "spend.jsonl", _clock))  # the parent is a file
    assert refused.value.reason == "ledger"


# --------------------------------------------------------------------------- the copy gate
def _copy(tmp_path: Path, age_s: float | None, text: str = "42") -> CopyGate:
    path = tmp_path / "copy.seq"
    if age_s is not None:
        path.write_text(text)
        stamp = (NOW - timedelta(seconds=age_s)).timestamp()
        os.utime(path, (stamp, stamp))
    return CopyGate(path, 900.0, _clock)


def test_a_fresh_copy_file_lets_a_paid_call_go_ahead(tmp_path: Path) -> None:
    assert _copy(tmp_path, 60).problem() is None
    assert _copy(tmp_path, 899).problem() is None


def test_a_copy_file_older_than_fifteen_minutes_refuses(tmp_path: Path) -> None:
    assert _copy(tmp_path, 901).problem() == "stale"


def test_a_missing_or_unreadable_copy_file_refuses(tmp_path: Path) -> None:
    assert _copy(tmp_path, None).problem() == "missing"
    assert _copy(tmp_path, 1, text="not a number").problem() == "unreadable"
    assert _copy(tmp_path, 1, text="-3").problem() == "unreadable"


def test_a_copy_file_from_the_future_refuses(tmp_path: Path) -> None:
    assert _copy(tmp_path, -3600).problem() == "stale"
