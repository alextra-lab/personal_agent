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
    "make deploy",
    "docker compose -f docker-compose.cloud.yml up -d --no-deps seshat-gateway",
    "docker compose -f docker-compose.cloud.yml build seshat-pwa",
    "docker restart cloud-sim-postgres",
]
_MAIN_PUSHES = [
    "git push origin main",
    "git push origin HEAD:main",
    "git push origin refs/heads/main",
    "git push origin +HEAD:main",
    "git push",
    "git push origin",
    "git push origin 2>&1",
    "git push --all origin",
    "git -C /some/tree push origin HEAD:main",
    "git push origin fre-1-x && git push origin HEAD:main",
    "git push origin fre-1-x\ngit push origin main",
    "git push origin main;echo done",
]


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


def test_a_worker_cannot_merge(primary: Path, worktree: Path) -> None:
    """Master can merge from a worktree too, because a merge runs on GitHub."""
    command = "gh pr merge 12 --merge"
    assert _run(_DEPLOY, command, worktree, worker=True) == _BLOCK
    assert _run(_DEPLOY, command, worktree, worker=False) == 0
    assert _run(_DEPLOY, command, primary, worker=False) == 0


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        (_DEPLOY, "make test"),
        (_DEPLOY, "make test-infra-up"),
        (_DEPLOY, "docker compose -f docker-compose.test.yml up -d"),
        (_DEPLOY, "docker compose -f docker-compose.cloud.yml logs seshat-gateway"),
        (_DEPLOY, "docker logs cloud-sim-postgres"),
        (_PUSH, "git push -u origin fre-1-x"),
        (_PUSH, "git push --force-with-lease origin fre-680-x"),
        (_PUSH, "git push origin feature-mainline"),
        (_PUSH, "git push -u origin fre-1-x 2>&1 | tail -2"),
        (_PUSH, "git push origin fre-1-x\ngh pr create --base main"),
        (_PUSH, "git log origin/main"),
    ],
)
def test_a_worker_can_do_its_normal_work(hook: str, command: str, worktree: Path) -> None:
    """The hooks do not block tests, logs or a push of a named feature branch."""
    assert _run(hook, command, worktree, worker=True) == 0
