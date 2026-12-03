#!/usr/bin/env bash
# PreToolUse hook: only master deploys and merges, and only from the primary tree (FRE-984, FRE-1798).
#   - A worker (the hook input has an agent_id): block a deploy, a merge, and a command inside a
#     production container.
#   - A command that runs in a worktree: block a deploy. Compose resolves paths from the current
#     directory, so a deploy from a worktree can start production with the wrong files.
#   - Master in the primary tree: allow. The ask rules in settings.json and the trust ladder apply.
# role_commands.py classifies the command. Exit 2 = block and surface the message.
set -uo pipefail

result=$(python3 "$(dirname "${BASH_SOURCE[0]}")/role_commands.py" deploy 2>/dev/null)
class=$(printf '%s\n' "$result" | sed -n 1p)
agent=$(printf '%s\n' "$result" | sed -n 2p)

case "$class" in DEPLOY|MERGE|EXEC) ;; *) exit 0 ;; esac

if [ -n "$agent" ]; then
    printf 'BLOCKED: a worker does not merge, deploy, or use a production container. Put the step in your report, and master does it.\n' >&2
    exit 2
fi

if [ "$class" = "DEPLOY" ]; then
    root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
    case "$root" in
        */.claude/worktrees/*)
            printf 'BLOCKED: do not deploy from a worktree. Change to the primary tree first.\n' >&2
            exit 2
            ;;
    esac
fi

# Master: allow.
exit 0
