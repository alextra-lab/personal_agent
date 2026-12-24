# ruff: noqa: D103
"""The update script of the EUR to USD rate and its age warning (FRE-1927, pull request 2).

No test reaches the network. The fetch is replaced by a function that returns a CSV text. The
age warning runs with a fake `curl` first on PATH, as in ``test_disk_space_check.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.config.fx import load_eur_usd

_ROOT = repo_root()
_SCRIPT = _ROOT / "scripts" / "fx" / "update_eur_usd.py"
_AGE_SCRIPT = _ROOT / "scripts" / "fx" / "eur-usd-age-check.sh"
_SERVICE = _ROOT / "infrastructure" / "systemd" / "seshat-fx-age-check.service"
_TIMER = _ROOT / "infrastructure" / "systemd" / "seshat-fx-age-check.timer"
_FILE = _ROOT / "config" / "fx" / "eur_usd.yaml"
_URL = (
    "https://data-api.ecb.europa.eu/service/data/EXR/M.USD.EUR.SP00.A"
    "?lastNObservations=3&format=csvdata"
)
_HEADER = "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE,OBS_STATUS"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("update_eur_usd", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def script() -> ModuleType:
    return _load_script()


def _csv(*rows: tuple[str, str]) -> str:
    lines = [_HEADER]
    lines += [f"EXR.M.USD.EUR.SP00.A,M,USD,EUR,SP00,A,{month},{value},A" for month, value in rows]
    return "\n".join(lines) + "\n"


@pytest.fixture
def fx_file(tmp_path: Path) -> Path:
    target = tmp_path / "eur_usd.yaml"
    shutil.copy(_FILE, target)
    return target


def _run(
    script: ModuleType,
    fx_file: Path,
    *flags: str,
    body: str | Exception,
    today: str = "2026-12-24",
) -> tuple[int, str, str]:
    """Run ``main`` with a fake fetch. Returns the exit code, stdout and stderr."""
    import contextlib
    import io

    def _fetch(url: str) -> str:
        assert url == _URL
        if isinstance(body, Exception):
            raise body
        return body

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = script.main(["--file", str(fx_file), *flags], fetch=_fetch, today=today)
    return code, out.getvalue(), err.getvalue()


# ── The fetch ──────────────────────────────────────────────────────────────────────────────────


def test_the_url_is_the_one_of_the_brief_and_needs_no_key(script: ModuleType) -> None:
    assert script.ECB_URL == _URL


def test_the_last_complete_month_is_taken_and_the_running_month_is_not(script: ModuleType) -> None:
    body = _csv(("2026-10", "1.12016"), ("2026-11", "1.10635"), ("2026-12", "1.09000"))
    month, rate = script.last_complete_month(body, today="2026-12-24")
    assert (month, rate) == ("2026-11", Decimal("1.10635"))


def test_the_long_average_of_the_ecb_is_rounded_to_five_decimals(script: ModuleType) -> None:
    """The real series answers with 16 digits (read on 2026-12-24: 1.1063523809523812)."""
    body = _csv(("2026-11", "1.1063523809523812"))
    assert script.last_complete_month(body, today="2026-12-24") == ("2026-11", Decimal("1.10635"))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        _HEADER + "\n",
        _csv(("2026-12", "1.09")),  # only the running month
        _csv(("2026-11", "abc")),
        _csv(("2026-11", "0")),
        _csv(("2026-11", "-1.1")),
        _csv(("2026-11", "NaN")),
        _csv(("Nov 2026", "1.1")),
        "<html>not a csv</html>",
    ],
)
def test_a_wrong_answer_is_refused(script: ModuleType, bad: str) -> None:
    with pytest.raises(script.FxUpdateError):
        script.last_complete_month(bad, today="2026-12-24")


def test_a_row_of_another_series_is_not_read(script: ModuleType) -> None:
    body = _csv(("2026-11", "1.10635")).replace("EXR.M.USD.EUR.SP00.A,M", "EXR.M.GBP.EUR.SP00.A,M")
    with pytest.raises(script.FxUpdateError):
        script.last_complete_month(body, today="2026-12-24")


# ── --check ────────────────────────────────────────────────────────────────────────────────────


def test_check_prints_json_and_changes_nothing(script: ModuleType, fx_file: Path) -> None:
    before = fx_file.read_bytes()
    code, out, _ = _run(
        script,
        fx_file,
        "--check",
        body=_csv(("2026-11", "1.10635"), ("2026-12", "1.20")),
        today="2027-01-03",
    )
    # The newest complete month is 2026-12 at 1.20.
    assert code == 0
    assert fx_file.read_bytes() == before
    report = json.loads(out)
    assert report["old"] == {"rate": "1.10635", "month": "2026-11"}
    assert report["new"] == {"rate": "1.2", "month": "2026-12"}
    assert report["difference_percent"] == pytest.approx((1.20 - 1.10635) / 1.10635 * 100, abs=1e-3)
    assert report["changed"] is True
    assert report["refused"] is False
    limits = {item["name"]: item for item in report["limits"]}
    month_cap = limits["dev broker month limit (EUR 30.00)"]
    assert month_cap["unit"] == "USD"
    assert Decimal(month_cap["old"]) == Decimal("33.1905")
    assert Decimal(month_cap["new"]) == Decimal("36.00")
    assert any(name.startswith("price glm-5.3-scaleway input") for name in limits)


def test_check_reports_a_refusal_but_still_changes_nothing(
    script: ModuleType, fx_file: Path
) -> None:
    before = fx_file.read_bytes()
    code, out, _ = _run(
        script, fx_file, "--check", body=_csv(("2026-12", "1.50")), today="2027-01-03"
    )
    assert code == 0
    assert fx_file.read_bytes() == before
    report = json.loads(out)
    assert report["refused"] is True
    assert "10 percent" in report["reason"]


def test_check_with_the_same_value_reports_no_change(script: ModuleType, fx_file: Path) -> None:
    code, out, _ = _run(script, fx_file, "--check", body=_csv(("2026-11", "1.10635")))
    assert code == 0
    report = json.loads(out)
    assert report["changed"] is False
    assert report["limits"] == []


def test_check_with_a_source_that_does_not_answer_says_so_in_json(
    script: ModuleType, fx_file: Path
) -> None:
    code, out, _ = _run(script, fx_file, "--check", body=OSError("down"))
    assert code == 2
    report = json.loads(out)
    assert report["error"]
    assert report["old"]["rate"] == "1.10635"


# ── the write ──────────────────────────────────────────────────────────────────────────────────


def test_the_written_file_keeps_its_mode_so_the_image_can_read_it(
    script: ModuleType, fx_file: Path
) -> None:
    fx_file.chmod(0o644)
    code, _, _ = _run(script, fx_file, body=_csv(("2026-12", "1.15")), today="2027-01-03")
    assert code == 0
    assert fx_file.stat().st_mode & 0o777 == 0o644


def test_it_writes_the_file_and_prints_old_new_and_the_limits(
    script: ModuleType, fx_file: Path
) -> None:
    code, out, _ = _run(
        script, fx_file, body=_csv(("2026-11", "1.10635"), ("2026-12", "1.15")), today="2027-01-03"
    )
    assert code == 0
    text = fx_file.read_text()
    assert 'rate: "1.15"' in text
    assert 'month: "2026-12"' in text
    assert "series: EXR.M.USD.EUR.SP00.A" in text
    assert text.startswith("# The one EUR to USD rate of Seshat")  # the comment stays
    loaded = load_eur_usd(fx_file)
    assert (loaded.rate, loaded.month) == (Decimal("1.15"), "2026-12")
    assert "1.10635" in out and "1.15" in out
    assert "dev broker month limit" in out
    assert "33.1905" in out and "34.5" in out
    assert "git commit" in out  # it tells the owner the change is a reviewed commit


def test_a_change_above_ten_percent_is_refused_without_the_flag(
    script: ModuleType, fx_file: Path
) -> None:
    before = fx_file.read_bytes()
    code, _, err = _run(script, fx_file, body=_csv(("2026-12", "1.25")), today="2027-01-03")
    assert code == 1
    assert fx_file.read_bytes() == before
    assert "--allow-large-change" in err


def test_the_flag_lets_a_large_change_through(script: ModuleType, fx_file: Path) -> None:
    code, _, _ = _run(
        script, fx_file, "--allow-large-change", body=_csv(("2026-12", "1.25")), today="2027-01-03"
    )
    assert code == 0
    assert load_eur_usd(fx_file).rate == Decimal("1.25")


def test_exactly_ten_percent_passes(script: ModuleType, fx_file: Path) -> None:
    code, _, _ = _run(script, fx_file, body=_csv(("2026-12", "1.2169")), today="2027-01-03")
    assert code == 0  # 9.99 percent


def test_the_same_value_changes_nothing(script: ModuleType, fx_file: Path) -> None:
    before = fx_file.read_bytes()
    code, out, _ = _run(script, fx_file, body=_csv(("2026-11", "1.10635")))
    assert code == 0
    assert fx_file.read_bytes() == before
    assert "no change" in out


def test_an_older_month_than_the_file_is_refused(script: ModuleType, fx_file: Path) -> None:
    before = fx_file.read_bytes()
    code, _, err = _run(script, fx_file, body=_csv(("2026-09", "1.15132")), today="2026-10-20")
    assert code == 1
    assert fx_file.read_bytes() == before
    assert "older" in err


def test_a_source_that_does_not_answer_leaves_the_last_rate(
    script: ModuleType, fx_file: Path
) -> None:
    before = fx_file.read_bytes()
    code, _, err = _run(script, fx_file, body=TimeoutError("timed out"))
    assert code == 2
    assert fx_file.read_bytes() == before
    assert "last rate stays" in err


def test_a_bad_answer_leaves_the_file(script: ModuleType, fx_file: Path) -> None:
    before = fx_file.read_bytes()
    code, _, _ = _run(script, fx_file, body="<html>captive portal</html>")
    assert code == 2
    assert fx_file.read_bytes() == before


def test_the_script_commits_nothing() -> None:
    source = _SCRIPT.read_text()
    assert "subprocess" not in source
    assert "os.system" not in source


def test_the_script_is_executable_in_git() -> None:
    assert _SCRIPT.stat().st_mode & stat.S_IXUSR


# ── the age warning ────────────────────────────────────────────────────────────────────────────

_FAKE_URL = "https://push.example.invalid/fake-topic"
_FAKE_CURL = """#!/usr/bin/env bash
cat >> "$FAKE_LOG_DIR/curl.log"
echo "----" >> "$FAKE_LOG_DIR/curl.log"
[ "${FAKE_CURL_FAIL:-0}" = "1" ] && exit 22
exit 0
"""


@pytest.fixture
def rig(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(_FAKE_CURL)
    curl.chmod(0o755)
    (tmp_path / "logs").mkdir()
    (tmp_path / "state").mkdir()
    return tmp_path


def _age(
    rig: Path, *, today: str, month: str = "2026-11", fail: bool = False, url: bool = True
) -> subprocess.CompletedProcess[str]:
    fx = rig / "eur_usd.yaml"
    fx.write_text(f'rate: "1.10635"\nmonth: "{month}"\nseries: EXR.M.USD.EUR.SP00.A\n')
    env = {
        "PATH": f"{rig / 'bin'}:{os.environ['PATH']}",
        "HOME": str(rig),
        "FAKE_LOG_DIR": str(rig / "logs"),
        "FAKE_CURL_FAIL": "1" if fail else "0",
        "FX_CHECK_FILE": str(fx),
        "FX_CHECK_STATE_DIR": str(rig / "state"),
        "FX_CHECK_TODAY": today,
    }
    if url:
        env["SESHAT_BACKUP_NTFY_URL"] = _FAKE_URL
    return subprocess.run(
        ["bash", str(_AGE_SCRIPT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def _sent(rig: Path) -> list[str]:
    log = rig / "logs" / "curl.log"
    return [m for m in log.read_text().split("----\n") if m] if log.exists() else []


def test_the_age_script_is_executable() -> None:
    assert _AGE_SCRIPT.stat().st_mode & stat.S_IXUSR


def test_a_fresh_rate_sends_nothing(rig: Path) -> None:
    # 2026-11 ends on 2026-11-30. 45 days later is 2027-01-14: that day is not older than 45 days.
    result = _age(rig, today="2027-01-14")
    assert result.returncode == 0, result.stderr
    assert _sent(rig) == []


def test_a_rate_older_than_45_days_after_its_month_sends_one_push(rig: Path) -> None:
    result = _age(rig, today="2027-01-15")
    assert result.returncode == 0, result.stderr
    [message] = _sent(rig)
    assert "2026-11" in message
    assert "45" in message
    assert "update_eur_usd.py" in message
    assert _FAKE_URL in message  # the URL goes to curl on standard input only
    assert _FAKE_URL not in result.stdout + result.stderr


def test_at_most_one_push_per_week(rig: Path) -> None:
    _age(rig, today="2027-01-15")
    _age(rig, today="2027-01-16")
    _age(rig, today="2027-01-21")  # six days after the push
    assert len(_sent(rig)) == 1
    _age(rig, today="2027-01-22")  # seven days after
    assert len(_sent(rig)) == 2


def test_a_failed_send_leaves_no_marker_so_the_next_run_tries_again(rig: Path) -> None:
    failed = _age(rig, today="2027-01-15", fail=True)
    assert failed.returncode != 0
    assert not (rig / "state" / "last-alert-date").exists()
    _age(rig, today="2027-01-16")
    assert len(_sent(rig)) == 2  # one failed attempt, one success


def test_without_a_url_it_fails_and_says_so(rig: Path) -> None:
    result = _age(rig, today="2027-01-15", url=False)
    assert result.returncode != 0
    assert "no ntfy URL" in result.stdout + result.stderr
    assert _sent(rig) == []


def test_a_broken_file_is_an_error_not_silence(rig: Path) -> None:
    result = _age(rig, today="2027-01-15", month="soon")
    assert result.returncode != 0


def test_the_committed_file_is_checked_by_default() -> None:
    text = _AGE_SCRIPT.read_text()
    assert "config/fx/eur_usd.yaml" in text


def test_the_unit_runs_the_script_and_the_timer_runs_the_unit() -> None:
    service = _SERVICE.read_text()
    timer = _TIMER.read_text()
    assert "ExecStart=/opt/seshat/scripts/fx/eur-usd-age-check.sh" in service
    assert "EnvironmentFile=-/etc/seshat-backup/ntfy.env" in service
    assert "StateDirectory=seshat-fx-age-check" in service
    assert "Unit=seshat-fx-age-check.service" in timer
    assert "OnCalendar=" in timer
    assert "Persistent=true" in timer
