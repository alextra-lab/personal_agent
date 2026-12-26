"""FRE-2011: the live-fixtures script runs against a fake client and prints only the verdicts that differ."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from personal_agent.fact_check.rule import Reading
from tests.personal_agent.fact_check.fixtures_data import FIXTURES

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "eval" / "fact_check_live_fixtures.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("fact_check_live_fixtures", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _file(tmp_path: Path, *, wrong_expectation: str | None = None) -> Path:
    rows = []
    for fx in FIXTURES:
        expected = {"wrong": "red"}.get(str(fx["at_09"]), str(fx["at_09"]))
        if wrong_expectation and fx["id"] == "w02.1":
            expected = wrong_expectation
        rows.append(
            {
                "id": fx["id"],
                "statement": fx["statement"],
                "query": fx["query"],
                "expected_first_three": expected,
                "passages": [
                    {"n": n, "url": "https://x.example", "text": f"[{fx['id']}:p{n}]"}
                    for n in range(1, 7)
                ],
            }
        )
    path = tmp_path / "fixtures.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


class _Fake:
    def __init__(self) -> None:
        self._send_today = True
        self.sent_today: list[bool] = []

    async def decide(self, passage: str, statement: str, today: str) -> Reading:
        self.sent_today.append(self._send_today)
        key = passage.strip("[]").split(":")
        fx = next(f for f in FIXTURES if f["id"] == key[0])
        return Reading(*fx["probs"][int(key[1][1:]) - 1])  # type: ignore[index]

    async def private(self, statement: str) -> float:
        return (
            0.9
            if any(w in statement for w in ("sister", "voisine", "quit my job", "frère"))
            else 0.05
        )


@pytest.mark.asyncio
async def test_both_arms_run_and_a_matching_run_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load()
    fake = _Fake()
    monkeypatch.setattr(script, "SlmClient", lambda: fake)
    code = await script.main([str(_file(tmp_path)), "--study-limits", "--guard"])
    out = capsys.readouterr().out
    assert code == 0
    assert (
        "with today: 20 of 20 as expected" in out and "without today: 20 of 20 as expected" in out
    )
    assert fake.sent_today[:60] == [True] * 60 and fake.sent_today[60:] == [False] * 60
    assert "BAD" not in out and "ok  p=0.90 private" in out


@pytest.mark.asyncio
async def test_a_verdict_that_differs_is_printed_and_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load()
    monkeypatch.setattr(script, "SlmClient", lambda: _Fake())
    code = await script.main(
        [str(_file(tmp_path, wrong_expectation="confirmed")), "--study-limits"]
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "w02.1: expected confirmed, got wrong" in out
