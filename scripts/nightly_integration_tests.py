"""Run the integration tests that need only the test databases, once a night (FRE-1156).

A systemd timer runs this script (`infrastructure/systemd/seshat-nightly-tests.*`). It
1. refuses to start on a nearly full disk (Elasticsearch takes no writes above 90 percent),
2. takes the pytest lock of the host, and holds it until the end,
3. clones `main` into its own folder outside the repository (no `.env` file, so the tests cannot
   read production settings), and installs the locked dependencies,
4. starts the test databases through `scripts/infra_test_stack.py ensure`; the idle timer stops them,
5. runs the files that `tests/integration_coverage.toml` names under `nightly`,
6. sends ONE push to the owner's phone when something is wrong, and nothing when all is well.

The push says which of five things happened: the disk is full, a setup step failed, the run broke
without a result (an exit code that is no test result, or the time limit of two hours), N tests failed (with the first three names), or N tests did not run (a skip whose
reason names a missing database, or a skip that `[[allowed_skip]]` of the manifest does not list).
The clone comes over HTTPS from a fixed address of the public repository: no key is needed. The ntfy URL holds the secret
topic. It goes to curl on standard input, and the test processes never see it.

Standard library only: the unit runs it with the system Python.
"""

from __future__ import annotations

import fcntl
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET  # noqa: S405 - the file is written by pytest, on this host
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path("/opt/seshat")
#: The repository is public: the clone needs no key and no credential.
REPO_URL = "https://github.com/alextra-lab/personal_agent.git"
#: Tests with these marks need more than the databases (a model, the study stack).
MARKERS = "integration and not requires_llm_server and not evaluation"
#: The files that `load_env_files` reads. None may exist in the clone.
ENV_FILES = (".env", ".env.local", ".env.test", ".env.test.local")
#: A skip whose reason says that a database is not there. Such a test did not run, and the night says so.
DATABASE_SKIP = re.compile(
    r"unavailable|not reachable|unreachable|not available|test-infra-up|make up|docker compose up",
    re.IGNORECASE,
)


class StepFailed(Exception):  # noqa: N818 - reads as the message of the push
    """A step before or after the tests failed. The text goes to the owner."""


@dataclass(frozen=True)
class Config:
    """Where things are. Every value has a default for the VPS; a test sets its own."""

    work_dir: Path = Path("/var/lib/seshat-nightly-tests")
    repo_url: str = REPO_URL
    branch: str = "main"
    lock: Path = Path("/tmp/seshat-pytest.lock")  # noqa: S108 - the host convention of every run
    uv: str = field(
        default_factory=lambda: shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    )
    ntfy_url: str = ""
    disk_path: str = "/"
    disk_limit_pct: int = 90
    lock_wait_s: int = 90 * 60
    run_timeout_s: int = 120 * 60

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Config:
        """Build the configuration from the unit's environment."""
        state = environ.get("STATE_DIRECTORY", "/var/lib/seshat-nightly-tests")
        return cls(
            work_dir=Path(state),
            ntfy_url=environ.get("SESHAT_BACKUP_NTFY_URL", ""),
            branch=environ.get(
                "NIGHTLY_BRANCH", "main"
            ),  # a branch, to try a change before the merge
        )


def disk_used_pct(path: str) -> int:
    """Return how full the filesystem is, in whole percent, rounded up."""
    usage = shutil.disk_usage(path)
    return math.ceil(100 * (usage.total - usage.free) / usage.total)


def send_push(url: str, title: str, message: str) -> bool:
    """Send one push through ntfy. The URL goes to curl on standard input, never to argv."""
    if not url:
        print("no ntfy URL is set, so the push was not sent")
        return False
    esc = message.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    config = f'url = "{url}"\nrequest = "POST"\nheader = "Title: {title}"\nheader = "Tags: warning"\ndata = "{esc}"\n'
    done = subprocess.run(  # noqa: S603, S607 - fixed arguments
        ["curl", "-4", "-sS", "--fail", "--max-time", "20", "-K", "-", "-o", "/dev/null"],
        input=config,
        text=True,
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def test_env() -> dict[str, str]:
    """The environment of the test run: no ntfy URL, no secret, only what the tests need."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "APP_ENV": "test",
        "PERSONAL_AGENT_INTEGRATION": "1",
        "SESHAT_TEST_STACK_AUTOSTART": "0",  # this script starts the stack itself, and fails loud
        "AGENT_OWNER_EMAIL": "ci-test@example.com",
    }


def _run(
    cmd: Sequence[str],
    cwd: Path,
    step: str,
    timeout: int = 1200,
    env: Mapping[str, str] | None = None,
) -> str:
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments
            list(cmd),
            cwd=cwd,
            env=dict(env or test_env()),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StepFailed(f"{step} failed ({type(exc).__name__}).") from exc
    if done.returncode != 0:
        tail = " | ".join((done.stderr or done.stdout).strip().splitlines()[-2:])
        raise StepFailed(f"{step} failed: {tail[:200]}")
    return done.stdout.strip()


def fresh_checkout(cfg: Config) -> tuple[Path, str]:
    """Clone `main` into the work folder, replacing the last clone. Return the folder and the commit."""
    target = (cfg.work_dir / "checkout").resolve()
    if target == REPO or REPO in target.parents:
        raise StepFailed("the checkout folder lies inside the repository.")
    shutil.rmtree(target, ignore_errors=True)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    _run(
        ["git", "clone", "-q", "--depth", "1", "--branch", cfg.branch, cfg.repo_url, str(target)],
        cfg.work_dir,
        f"the clone of {cfg.branch}",
    )
    # CI does the same: the unit tests read the budget file, which is not tracked.
    budget = target / "config/governance/budget.yaml"
    if not budget.exists():
        shutil.copyfile(target / "config/governance/budget.yaml.example", budget)
    present = [name for name in ENV_FILES if (target / name).exists()]
    if present:
        raise StepFailed(f"the clean checkout holds {', '.join(present)}.")
    return target, _run(["git", "rev-parse", "HEAD"], target, "reading the commit")[:7]


@dataclass(frozen=True)
class Outcome:
    """What the junit file of one run says."""

    total: int
    skipped: int
    failed: list[str]
    skip_reasons: list[str] = field(default_factory=list)


def read_junit(path: Path) -> Outcome:
    """Count the cases of a junit file, and name the failed ones (`file::test`)."""
    suite = ET.parse(path).getroot()  # noqa: S314
    total = skipped = 0
    failed = []
    reasons = []
    for case in suite.iter("testcase"):
        total += 1
        skip = case.find("skipped")
        if skip is not None:
            skipped += 1
            reasons.append(skip.get("message") or "no reason given")
        elif case.find("failure") is not None or case.find("error") is not None:
            failed.append(f"{case.get('classname', '').split('.')[-1]}::{case.get('name', '')}")
    return Outcome(total, skipped, failed, reasons)


def failure_message(outcome: Outcome, sha: str, disk_pct: int, limit: int) -> str:
    """Say how many tests failed and the first three names, in plain words."""
    first = "; ".join(outcome.failed[:3])
    text = f"{len(outcome.failed)} of {outcome.total} integration tests failed on main ({sha}). First: {first}."
    if disk_pct > limit:
        text = f"The disk is {disk_pct} percent full now, which may be the cause. " + text
    return text


def allowed_skips(checkout: Path) -> list[str]:
    """Return the reason texts that `[[allowed_skip]]` of the manifest accepts as a normal skip."""
    path = checkout / "tests/integration_coverage.toml"
    if not path.exists():
        return []
    return [entry["match"] for entry in tomllib.loads(path.read_text()).get("allowed_skip", [])]


def skip_message(outcome: Outcome, allowed: Sequence[str]) -> str:
    """Say how many tests did not run, and the first reason. A skip is a test that did not run.

    A reason that names a missing database counts always. Any other reason counts unless the
    manifest accepts it, so that a new silent skip shows up on the night it starts.
    """
    missing = [r for r in outcome.skip_reasons if DATABASE_SKIP.search(r)]
    other = [
        r for r in outcome.skip_reasons if r not in missing and not any(a in r for a in allowed)
    ]
    parts = []
    if missing:
        parts.append(
            f"{len(missing)} tests did not run because a database was not reachable. First reason: {missing[0][:120]}."
        )
    if other:
        parts.append(
            f"{len(other)} tests were skipped for a reason that nobody expected. First reason: {other[0][:120]}."
        )
    return " ".join(parts)


def run_tests(cfg: Config, checkout: Path) -> tuple[int, Path]:
    """Run the nightly selection. Return the pytest exit code and the junit file."""
    files = _run(
        ["python3", "scripts/check_integration_coverage.py", "--nightly-files"],
        checkout,
        "listing the files",
    ).split()
    junit = cfg.work_dir / "junit.xml"
    junit.unlink(missing_ok=True)
    cmd = [
        cfg.uv,
        "run",
        "--frozen",
        "python",
        "-m",
        "pytest",
        "-m",
        MARKERS,
        *files,
        "-p",
        "no:cacheprovider",
        "-q",
        "--tb=line",
        "-rs",
        f"--junitxml={junit}",
    ]
    # Its own process group: at the time limit the whole tree stops (uv, pytest and their children),
    # so that no test keeps using the databases after the push went out.
    proc = subprocess.Popen(cmd, cwd=checkout, env=test_env(), start_new_session=True)  # noqa: S603
    try:
        code = proc.wait(timeout=cfg.run_timeout_s)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise
    return code, junit


def acquire_lock(path: Path, wait_s: int) -> int:
    """Take the pytest lock, waiting up to ``wait_s``. The descriptor holds it until closed."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(fd)
                raise StepFailed(
                    f"the pytest lock stayed busy for {wait_s // 60} minutes."
                ) from None
            time.sleep(30)


@dataclass(frozen=True)
class Alert:
    """One push: a title, and the plain words of what is wrong."""

    title: str
    text: str


def _not_run(why: str) -> Alert:
    return Alert("Nightly tests did not run", f"The nightly integration tests did not run: {why}")


def nightly(cfg: Config) -> Alert | None:
    """Do the whole night. Return the push, or None when all is well."""
    pct = disk_used_pct(cfg.disk_path)
    if pct > cfg.disk_limit_pct:
        return _not_run(
            f"the disk is {pct} percent full. The test Elasticsearch takes no writes above 90 percent. "
            "Free space first."
        )
    try:
        fd = acquire_lock(cfg.lock, cfg.lock_wait_s)
    except StepFailed as exc:
        return _not_run(str(exc))
    try:
        checkout, sha = fresh_checkout(cfg)
        _run(
            [cfg.uv, "sync", "--frozen"], checkout, "the install of the dependencies", timeout=1800
        )
        _run(
            [
                "python3",
                "scripts/infra_test_stack.py",
                "ensure",
                "--project-dir",
                str(REPO),
                "--lock-held",  # this process holds the pytest lock; the child cannot inherit it
            ],
            checkout,
            "the start of the test databases",
        )
        try:
            code, junit = run_tests(cfg, checkout)
        except subprocess.TimeoutExpired:
            return Alert(
                "Nightly tests: no result",
                f"The nightly integration run on {cfg.branch} ({sha}) ended without a result: "
                f"it passed its time limit of {cfg.run_timeout_s // 60} minutes and was stopped.",
            )
        outcome = read_junit(junit) if code in (0, 1) and junit.exists() else None
        if outcome is None or (code == 1 and not outcome.failed):
            return Alert(
                "Nightly tests: no result",
                f"The nightly integration run on {cfg.branch} ({sha}) ended without a result: pytest exit code {code}.",
            )
        parts = []
        if outcome.failed:
            parts.append(
                failure_message(outcome, sha, disk_used_pct(cfg.disk_path), cfg.disk_limit_pct)
            )
        parts.append(skip_message(outcome, allowed_skips(checkout)))
        text = " ".join(p for p in parts if p)
        if not text:
            return None
        return Alert(
            "Nightly tests failed" if outcome.failed else "Nightly tests did not all run", text
        )
    except StepFailed as exc:
        return _not_run(str(exc))
    finally:
        os.close(fd)


def main() -> int:
    """Run the night and send the push when needed. Return 1 when something was wrong."""
    cfg = Config.from_env(os.environ)
    alert = nightly(cfg)
    if alert is None:
        print("nightly integration tests: all well")
        return 0
    print(alert.text)
    if not send_push(cfg.ntfy_url, alert.title, alert.text):
        print("the push failed or has no address")
    return 1


if __name__ == "__main__":
    sys.exit(main())
