"""Tests for the two role hooks: no deploy, merge or push to main by a worker (FRE-1798).

Each test gives a hook a mock PreToolUse payload and checks the exit code. Exit 2 blocks the command.
No test runs the command itself.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / ".claude" / "hooks"
_DEPLOY = "deploy-approval-gate.sh"
_PUSH = "block-direct-main-push.sh"
_BLOCK = 2

_DEPLOY_COMMANDS = [
    "ENV=cloud make rebuild SERVICE=seshat-gateway",
    "make ENV=cloud rebuild SERVICE=seshat-gateway",
    "make SERVICE=seshat-gateway rebuild",
    "make -C /some/tree rebuild SERVICE=seshat-pwa",
    "make restart ENV=cloud SERVICE=seshat-gateway",
    "make deploy",
    "make tunnel-down",
    "cd /some/tree && make rebuild-pwa",
    "BUILD_FINGERPRINT=x docker compose -f docker-compose.cloud.yml up -d --no-deps seshat-gateway",
    "docker compose -f docker-compose.cloud.yml build seshat-pwa 2>&1 | tail -3",
    "docker-compose -f docker-compose.cloud.yml restart seshat-pwa",
    "docker restart cloud-sim-postgres",
    "sudo docker container stop cloud-sim-postgres",
    "bash -c 'make deploy'",
    "make harness HARNESS=hermes",
    "ENV=cloud make harness HARNESS=seshat",
    "make harness HARNESS=hermes HARNESS_FORCE=1",
    "bash infrastructure/scripts/harness.sh switch hermes",
    "bash infrastructure/scripts/harness.sh up",
    "sh /opt/seshat/infrastructure/scripts/harness.sh switch seshat",
    "HARNESS_DRY_RUN=1 bash -x infrastructure/scripts/harness.sh switch hermes",
    "./infrastructure/scripts/harness.sh guard seshat-pwa",
    "bash -o errexit infrastructure/scripts/harness.sh switch hermes",
    "bash -O extglob infrastructure/scripts/harness.sh switch hermes",
    "bash --rcfile /dev/null infrastructure/scripts/harness.sh up",
    "zsh --init-file /dev/null infrastructure/scripts/harness.sh up",
    "bash -x -o pipefail -e infrastructure/scripts/harness.sh up caddy",
    "source infrastructure/scripts/harness.sh switch hermes",
    ". infrastructure/scripts/harness.sh switch hermes",
    "cd /opt/seshat && . ./infrastructure/scripts/harness.sh up",
    "make tunnel-up",
    "bash infrastructure/scripts/harness.sh switch hermes -n",
]
_MAIN_PUSHES = [
    "git push origin main",
    "git push origin HEAD:main",
    "git push origin refs/heads/main",
    "git push origin +HEAD:main",
    "git push -o ci.skip origin main",
    "git push --delete origin main",
    "git push",
    "git push origin",
    "git push origin 2>&1",
    "git push --all origin",
    "git -C /some/tree push origin HEAD:main",
    "git push origin fre-1-x && git push origin HEAD:main",
    "git push origin fre-1-x\ngit push origin main",
    "git push origin \\\n  main",
    "git push origin main;echo done",
    "(cd sub && git push origin main)",
    'bash -c "git push origin HEAD:main"',
]
_WORKER_ONLY = [
    "gh pr merge 12 --merge",
    "gh -R owner/repo pr merge 12 --merge",
    "gh api -X PUT repos/owner/repo/pulls/12/merge",
    "docker exec cloud-sim-postgres psql -U agent -d personal_agent -c 'ALTER TABLE t ADD c int'",
    "docker exec -i cloud-sim-postgres psql -U agent < docker/postgres/migrations/0042_x.sql",
]
_ALLOWED = [
    (_DEPLOY, "make test"),
    (_DEPLOY, "make test-infra-up"),
    (_DEPLOY, "flock /tmp/seshat-pytest.lock make test-file FILE=tests/test_x.py"),
    (_DEPLOY, "ENV=cloud make ps"),
    (_DEPLOY, "make harness-status"),
    (_DEPLOY, "bash infrastructure/scripts/harness.sh status"),
    (_DEPLOY, "bash -o errexit infrastructure/scripts/harness.sh status"),
    (_DEPLOY, "source infrastructure/scripts/harness.sh status"),
    (_DEPLOY, "cat infrastructure/scripts/harness.sh"),
    (_DEPLOY, "bash -n infrastructure/scripts/harness.sh"),
    (_DEPLOY, 'grep -rn "harness.sh" docs/ Makefile'),
    (_DEPLOY, 'git commit -m "docs: make harness HARNESS=hermes stops Seshat"'),
    (_DEPLOY, "docker compose -f docker-compose.test.yml up -d"),
    (_DEPLOY, "docker compose -f docker-compose.cloud.yml logs --tail 5 seshat-gateway | grep start"),
    (_DEPLOY, "docker compose -f docker-compose.cloud.yml ps | grep -i up"),
    (_DEPLOY, "docker logs cloud-sim-postgres"),
    (_DEPLOY, "cat docker-compose.cloud.yml | grep -n -A3 restart"),
    (_DEPLOY, 'grep -rn "make build" docs/ CLAUDE.md'),
    (_DEPLOY, 'grep -rn "gh pr merge" .claude/ docs/'),
    (_DEPLOY, 'git commit -m "fix: pin the image in docker-compose.cloud.yml so the build is stable"'),
    (_DEPLOY, "git commit -F - <<'E'\ndocs: the runbook\n\nmake rebuild is the worker's note\nE"),
    (_DEPLOY, 'gh pr create --title "x" --body "After ENV=cloud make rebuild, check /health.\nmake it so"'),
    (_PUSH, "git push -u origin fre-1-x"),
    (_PUSH, "git push \\\n  -u origin fre-1-x"),
    (_PUSH, "git push --force-with-lease origin fre-680-x"),
    (_PUSH, "git push origin feature-mainline"),
    (_PUSH, "git push -u origin fre-1-x 2>&1 | tail -2"),
    (_PUSH, "git push -u origin fre-1-x # before the rebase on main"),
    (_PUSH, "git push origin fre-1-x\ngh pr create --base main"),
    (_PUSH, "git commit -F - <<'E'\nfix: the worker's note\n\ngit push origin main is blocked\nE"),
    (_PUSH, "git log origin/main"),
]  # fmt: skip


@pytest.fixture
def primary(tmp_path: Path) -> Path:
    """A directory that is not a worktree."""
    path = tmp_path / "primary"
    path.mkdir()
    return path


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """A directory with the path shape of a worker's worktree."""
    path = tmp_path / ".claude" / "worktrees" / "agent-0a1b2c"
    path.mkdir(parents=True)
    return path


def _run(hook: str, command: str, cwd: Path, *, worker: bool) -> int:
    payload: dict[str, object] = {"tool_name": "Bash", "tool_input": {"command": command}}
    if worker:
        payload |= {"agent_id": "a123", "agent_type": "builder"}
    result = subprocess.run(
        ["bash", str(_HOOKS / hook)],
        input=json.dumps(payload),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode


@pytest.mark.parametrize(
    ("hook", "command"),
    [(_DEPLOY, c) for c in _DEPLOY_COMMANDS] + [(_PUSH, c) for c in _MAIN_PUSHES],
)
def test_only_master_in_the_primary_tree_can_run_it(
    hook: str, command: str, primary: Path, worktree: Path
) -> None:
    """A worker is blocked in each directory, and master is blocked in a worktree."""
    assert _run(hook, command, worktree, worker=True) == _BLOCK
    assert _run(hook, command, primary, worker=True) == _BLOCK
    assert _run(hook, command, worktree, worker=False) == _BLOCK
    assert _run(hook, command, primary, worker=False) == 0


@pytest.mark.parametrize("command", _WORKER_ONLY)
def test_only_the_worker_is_blocked(command: str, primary: Path, worktree: Path) -> None:
    """Master can merge and query from a worktree, because neither depends on the directory."""
    assert _run(_DEPLOY, command, worktree, worker=True) == _BLOCK
    assert _run(_DEPLOY, command, primary, worker=True) == _BLOCK
    assert _run(_DEPLOY, command, worktree, worker=False) == 0


@pytest.mark.parametrize(("hook", "command"), _ALLOWED)
def test_a_worker_can_do_its_normal_work(hook: str, command: str, worktree: Path) -> None:
    """A text that only mentions a deploy or a push does not match."""
    assert _run(hook, command, worktree, worker=True) == 0
