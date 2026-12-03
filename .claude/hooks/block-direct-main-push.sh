#!/usr/bin/env bash
# PreToolUse hook: no direct push to origin main by a worker or from a worktree (FRE-680, FRE-1798).
#   - A worker (the hook input has an agent_id), or a command that runs in a worktree: block a push
#     whose destination is main, and a push that names no branch.
#   - Master in the primary tree: allow.
# role_commands.py classifies the command. Exit 2 = block and surface the message.
set -uo pipefail

result=$(python3 "$(dirname "${BASH_SOURCE[0]}")/role_commands.py" push 2>/dev/null)
class=$(printf '%s\n' "$result" | sed -n 1p)
agent=$(printf '%s\n' "$result" | sed -n 2p)

case "$class" in TARGETS_MAIN|BARE) ;; *) exit 0 ;; esac

root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
in_worktree=no
case "$root" in */.claude/worktrees/*) in_worktree=yes ;; esac

if [ -n "$agent" ] || [ "$in_worktree" = yes ]; then
    printf 'BLOCKED: no direct push to main from a worker or a worktree. Push your branch by name (git push -u origin <branch>) and open a PR. Master merges.\n' >&2
    exit 2
fi

# Master in the primary tree: allow.
exit 0
