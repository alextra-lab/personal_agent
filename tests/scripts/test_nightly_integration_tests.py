# ruff: noqa: D103
"""FRE-1156: the nightly run of the integration tests tells the owner what is wrong, in its own words.

No test starts Docker, clones the real repository or sends a push. Each step is replaced by a fake.
The push goes to a fake `curl` that records its arguments and its standard input.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
from scripts import nightly_integration_tests as nightly

REPO = Path(__file__).resolve().parents[2]
SECRET_URL = "https://ntfy.example.invalid/secret-topic-1234"


def _junit(path: Path, failed: int, skipped: int = 0, passed: int = 2, reason: str = "x") -> Path:
    cases = [f'<testcase classname="tests.db.test_f" name="test_ok{i}"/>' for i in range(passed)]
    cases += [
        f'<testcase classname="tests.db.test_f" name="test_bad{i}"><failure message="x"/></testcase>'
        for i in range(failed)
    ]
    cases += [
        f'<testcase classname="tests.db.test_f" name="test_skip{i}">'
        f'<skipped type="pytest.skip" message="{reason}"/></testcase>'
        for i in range(skipped)
    ]
    path.write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>")
    return path


def _cfg(tmp_path: Path, **extra: object) -> nightly.Config:
    return nightly.Config(work_dir=tmp_path / "work", lock=tmp_path / "lock", uv="uv", **extra)  # type: ignore[arg-type]


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Replace every step with a fake that logs its name. Individual tests override one."""
    log: list[str] = []

    def clone(cfg: nightly.Config) -> tuple[Path, str]:
        log.append("clone")
        return tmp_path, "abc1234"

    def run(cmd: list[str], cwd: Path, step: str, **kw: object) -> str:
        log.append(step)
        return ""

    def tests(cfg: nightly.Config, checkout: Path) -> tuple[int, Path]:
        log.append("pytest")
        return 0, _junit(tmp_path / "j.xml", failed=0)

    monkeypatch.setattr(nightly, "disk_used_pct", lambda _path: 50)
    monkeypatch.setattr(nightly, "fresh_checkout", clone)
    monkeypatch.setattr(nightly, "_run", run)
    monkeypatch.setattr(nightly, "run_tests", tests)
    return log


def test_the_junit_file_gives_the_counts_and_the_failed_names(tmp_path: Path) -> None:
    out = nightly.read_junit(_junit(tmp_path / "j.xml", failed=2, skipped=1, passed=3))
    assert (out.total, out.skipped) == (6, 1)
    assert out.failed == ["test_f::test_bad0", "test_f::test_bad1"]


def test_the_failure_text_has_the_count_and_the_first_three_names() -> None:
    out = nightly.Outcome(total=40, skipped=0, failed=[f"f::t{i}" for i in range(5)])
    text = nightly.failure_message(out, "abc1234", disk_pct=60, limit=90)
    assert text == "5 of 40 integration tests failed on main (abc1234). First: f::t0; f::t1; f::t2."


def test_a_failure_on_a_full_disk_names_the_disk_first() -> None:
    out = nightly.Outcome(total=3, skipped=0, failed=["f::t"])
    assert nightly.failure_message(out, "abc1234", disk_pct=93, limit=90).startswith(
        "The disk is 93 percent full"
    )


def test_a_full_disk_is_its_own_message_and_nothing_starts(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(nightly, "disk_used_pct", lambda _path: 91)
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None
    assert alert.title == "Nightly tests did not run"
    assert "disk is 91 percent full" in alert.text
    assert "failed on main" not in alert.text
    assert steps == []


def test_a_stack_that_does_not_start_is_its_own_message(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(cmd: list[str], cwd: Path, step: str, **kw: object) -> str:
        if "databases" in step:
            raise nightly.StepFailed(f"{step} failed: no space left")
        return ""

    monkeypatch.setattr(nightly, "_run", fake_run)
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None
    assert alert.title == "Nightly tests did not run"
    assert "start of the test databases failed" in alert.text
    assert "pytest" not in steps


def test_a_green_run_sends_nothing(steps: list[str], tmp_path: Path) -> None:
    assert nightly.nightly(_cfg(tmp_path)) is None
    assert steps[-1] == "pytest"


def test_failed_tests_give_one_message_with_the_count(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    junit = _junit(tmp_path / "j.xml", failed=4, passed=6)
    monkeypatch.setattr(nightly, "run_tests", lambda cfg, checkout: (1, junit))
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None
    assert alert.title == "Nightly tests failed"
    assert alert.text.startswith("4 of 10 integration tests failed on main (abc1234). First: ")
    assert "test_bad2" in alert.text and "test_bad3" not in alert.text


@pytest.mark.parametrize("code", [2, 3, 4, 5])
def test_a_broken_run_is_not_called_a_failed_test(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    monkeypatch.setattr(
        nightly, "run_tests", lambda cfg, checkout: (code, tmp_path / "missing.xml")
    )
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None
    assert alert.title == "Nightly tests: no result"
    assert f"exit code {code}" in alert.text


def test_a_busy_lock_is_reported_after_the_wait(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    holder = os.open(lock, os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(nightly.StepFailed, match="lock stayed busy"):
            nightly.acquire_lock(lock, wait_s=0)
    finally:
        os.close(holder)


def _repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir()
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    for name, text in {"config/governance/budget.yaml.example": "caps: []", **files}.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    return f"file://{path}"


def test_the_checkout_is_a_fresh_clone_of_main_outside_the_repository(tmp_path: Path) -> None:
    url = _repo(tmp_path / "origin", {"a.txt": "1"})
    cfg = _cfg(tmp_path, repo_url=url)
    target, sha = nightly.fresh_checkout(cfg)
    assert (target / "a.txt").read_text() == "1"
    assert len(sha) == 7
    # CI copies the budget example before the tests; the tests read the copy.
    assert (target / "config/governance/budget.yaml").read_text() == "caps: []"
    (target / "stray.txt").write_text("left over")
    target2, _ = nightly.fresh_checkout(cfg)
    assert not (target2 / "stray.txt").exists()


def test_a_checkout_that_holds_an_env_file_is_refused(tmp_path: Path) -> None:
    url = _repo(tmp_path / "origin", {".env": "X=1"})
    with pytest.raises(nightly.StepFailed, match=r"holds \.env"):
        nightly.fresh_checkout(_cfg(tmp_path, repo_url=url))


def test_a_checkout_inside_the_repository_is_refused() -> None:
    cfg = nightly.Config(work_dir=nightly.REPO / "somewhere")
    with pytest.raises(nightly.StepFailed, match="inside the repository"):
        nightly.fresh_checkout(cfg)


def test_the_test_run_never_sees_the_ntfy_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SESHAT_BACKUP_NTFY_URL", SECRET_URL)
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://prod")
    env = nightly.test_env()
    assert SECRET_URL not in env.values()
    assert not any(key.startswith("AGENT_") and key != "AGENT_OWNER_EMAIL" for key in env)
    assert env["APP_ENV"] == "test"


def test_the_push_carries_the_url_on_stdin_and_never_in_the_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = tmp_path / "bin"
    fake.mkdir()
    curl = fake / "curl"
    curl.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path}/args"\ncat > "{tmp_path}/stdin"\n'
    )
    curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    assert nightly.send_push(SECRET_URL, "T", 'say "hi"') is True
    assert SECRET_URL not in (tmp_path / "args").read_text()
    stdin = (tmp_path / "stdin").read_text()
    assert SECRET_URL in stdin
    assert 'say \\"hi\\"' in stdin


def test_no_url_means_no_push() -> None:
    assert nightly.send_push("", "T", "m") is False


def test_the_units_run_the_script_in_the_real_tmp_and_not_at_the_backup_hour() -> None:
    service = (REPO / "infrastructure/systemd/seshat-nightly-tests.service").read_text()
    timer = (REPO / "infrastructure/systemd/seshat-nightly-tests.timer").read_text()
    directives = [line.split("=")[0] for line in service.splitlines() if not line.startswith("#")]
    assert "PrivateTmp" not in directives  # the lock lives in the real /tmp
    assert "ProtectSystem" not in directives
    assert "ExecStart=/usr/bin/python3 /opt/seshat/scripts/nightly_integration_tests.py" in service
    assert (REPO / "scripts/nightly_integration_tests.py").exists()
    assert "EnvironmentFile=-/etc/seshat-backup/ntfy.env" in service
    assert (
        "OnCalendar=*-*-* 04:" in timer
    )  # not 01:30 (backup), 02:30 (backup), Sunday 03:00 (prune)


HALF_UP = "Test Postgres (:5433) not reachable — run `make test-infra-up`"


def test_the_junit_file_gives_the_skip_reasons(tmp_path: Path) -> None:
    out = nightly.read_junit(_junit(tmp_path / "j.xml", failed=0, skipped=2, reason=HALF_UP))
    assert out.skip_reasons == [HALF_UP, HALF_UP]


def test_a_half_started_stack_gives_a_push_even_when_pytest_says_green(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Seeded negative: the stack is up for two databases only. Pytest exits 0, the tests skip."""
    junit = _junit(tmp_path / "j.xml", failed=0, skipped=3, passed=7, reason=HALF_UP)
    monkeypatch.setattr(nightly, "run_tests", lambda cfg, checkout: (0, junit))
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None
    assert alert.title == "Nightly tests did not all run"
    assert alert.text.startswith("3 tests did not run because a database was not reachable.")
    assert "First reason: Test Postgres" in alert.text


def test_a_new_silent_skip_gives_a_push_unless_the_manifest_accepts_it(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    junit = _junit(tmp_path / "j.xml", failed=0, skipped=2, reason="no docker image")
    monkeypatch.setattr(nightly, "run_tests", lambda cfg, checkout: (0, junit))
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None and "skipped for a reason that nobody expected" in alert.text
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/integration_coverage.toml").write_text(
        '[[allowed_skip]]\nmatch = "no docker image"\nreason = "seeded"\n'
    )
    assert nightly.nightly(_cfg(tmp_path)) is None


def test_failures_and_skips_give_one_message(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    junit = _junit(tmp_path / "j.xml", failed=1, skipped=1, reason=HALF_UP)
    monkeypatch.setattr(nightly, "run_tests", lambda cfg, checkout: (1, junit))
    alert = nightly.nightly(_cfg(tmp_path))
    assert alert is not None and alert.title == "Nightly tests failed"
    assert "1 of 4 integration tests failed" in alert.text
    assert "1 tests did not run because a database was not reachable" in alert.text


def test_the_clone_comes_over_https_from_a_fixed_address() -> None:
    assert nightly.REPO_URL.startswith("https://")
    assert nightly.Config().repo_url == nightly.REPO_URL
    source = (REPO / "scripts/nightly_integration_tests.py").read_text()
    assert (
        "remote.origin.url" not in source
    )  # no read of the remote of /opt/seshat, so no key is needed


# ── FRE-2032: a run that passes its time limit is a normal push, not an uncaught error ─────────────


def test_a_run_that_passes_its_time_limit_gives_the_no_result_push(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def too_slow(cfg: nightly.Config, checkout: Path) -> tuple[int, Path]:
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=cfg.run_timeout_s)

    monkeypatch.setattr(nightly, "run_tests", too_slow)
    alert = nightly.nightly(_cfg(tmp_path, run_timeout_s=7200))
    assert alert is not None
    assert alert.title == "Nightly tests: no result"
    assert "time limit" in alert.text and "120 minutes" in alert.text


def test_main_sends_exactly_one_push_for_a_run_that_passes_its_time_limit(
    steps: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def too_slow(cfg: nightly.Config, checkout: Path) -> tuple[int, Path]:
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=1)

    pushes: list[tuple[str, str]] = []
    monkeypatch.setattr(nightly, "run_tests", too_slow)
    monkeypatch.setattr(
        nightly, "send_push", lambda url, title, message: pushes.append((title, message)) or True
    )
    monkeypatch.setattr(nightly.Config, "from_env", classmethod(lambda cls, env: _cfg(tmp_path)))
    assert nightly.main() == 1
    assert [title for title, _ in pushes] == ["Nightly tests: no result"]


def test_run_tests_stops_the_whole_process_group_at_the_time_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A child of the runner (pytest under uv) must not outlive the limit and keep using the databases."""
    pidfile = tmp_path / "child.pid"
    uv = tmp_path / "uv"
    uv.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(nightly, "_run", lambda *a, **k: "tests/a.py")
    cfg = nightly.Config(
        work_dir=tmp_path / "work", lock=tmp_path / "lock", uv=str(uv), run_timeout_s=1
    )
    cfg.work_dir.mkdir()
    with pytest.raises(subprocess.TimeoutExpired):
        nightly.run_tests(cfg, tmp_path)
    child = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the child of the runner was still alive after the time limit")


def test_the_stack_start_runs_under_the_lock_that_the_night_holds() -> None:
    """`ensure` runs as a child without the lock. It must be told that the night holds it."""
    assert '"--lock-held"' in (REPO / "scripts/nightly_integration_tests.py").read_text()
