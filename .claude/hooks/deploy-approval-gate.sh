#!/usr/bin/env bash
# PreToolUse hook: only master deploys and merges, and only from the primary tree (FRE-984, FRE-1798).
#   - A worker (the hook input has an agent_id): block a deploy and a merge.
#   - A command that runs in a worktree: block a deploy. Compose resolves paths from the current
#     directory, so a deploy from a worktree can start production with the wrong files.
#   - Master in the primary tree: allow. The ask rules in settings.json and the trust ladder apply.
# Exit 2 = block and surface the message (matches repo hook contract).
set -uo pipefail

input=$(cat)

# Classify the command: NONE | MERGE | DEPLOY. Line 1 is the class, line 2 is the agent id.
result=$(printf '%s' "$input" | python3 -c '
import json, re, sys

try:
    data = json.load(sys.stdin)
    cmd = " ".join((data.get("tool_input", {}).get("command") or "").split())
    agent = data.get("agent_id") or ""
except Exception:
    print("NONE"); sys.exit()

DEPLOY = (
    r"ENV=cloud make|make (rebuild|deploy|build|build-full|tunnel-up)",
    r"docker-compose\.cloud\.yml.* (up|build|down|restart|stop|start|rm|create|kill|pull)( |$)",
    r"docker (container )?(restart|stop|start|rm|kill) .*cloud-sim-",
)
if any(re.search(p, cmd) for p in DEPLOY):
    print("DEPLOY")
elif re.search(r"gh pr merge", cmd):
    print("MERGE")
else:
    print("NONE")
print(agent)
' 2>/dev/null)

class=$(printf '%s\n' "$result" | sed -n 1p)
agent=$(printf '%s\n' "$result" | sed -n 2p)

[ "$class" = "DEPLOY" ] || [ "$class" = "MERGE" ] || exit 0

if [ -n "$agent" ]; then
    printf 'BLOCKED: a worker does not merge, deploy or change a production container. Report to master.\n' >&2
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
