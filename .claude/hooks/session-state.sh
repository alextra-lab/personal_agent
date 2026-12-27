#!/usr/bin/env bash
# SessionStart hook (startup, clear, compact) of the master session: print the handoff file and a
# short state, so that a compaction or a /clear loses little. Read-only.
# Claude Code cuts hook output at 10,000 characters, so the handoff is cut at 7,000 with a notice.
# A check that fails prints CHECK FAILED. Silence must never look like "all clear".
set -uo pipefail

root="${SESSION_STATE_ROOT:-/opt/seshat}"
handoff="${SESSION_STATE_HANDOFF:-$HOME/.claude/projects/-opt-seshat/memory/handoff.md}"

# Only the primary tree holds the master session. A worktree session gets nothing.
[ "$(readlink -f "${CLAUDE_PROJECT_DIR:-.}")" = "$(readlink -f "$root")" ] || exit 0

echo "# Session state (from .claude/hooks/session-state.sh, $(date -u +'%F %H:%M') UTC)"
echo "## Handoff ($handoff). It can be out of date: a ticket, git or a live check wins."
if [ -s "$handoff" ]; then
    head -c 7000 "$handoff"
    echo
    [ "$(wc -c <"$handoff")" -le 7000 ] || echo "HANDOFF CUT at 7,000 characters. Read the file, then shorten it."
else
    echo "CHECK FAILED: the handoff file is missing or empty"
fi

check() { # <label> <command...>
    local label="$1" out
    shift
    if out="$("$@" 2>&1)"; then
        [ "${#out}" -le 450 ] || out="${out:0:450} ... CUT, run the check yourself"
        printf -- '- %s: %s\n' "$label" "${out:-none}"
    else
        printf -- '- %s: CHECK FAILED: %s\n' "$label" "$(printf '%s' "$out" | head -c 200)"
    fi
}

echo "## State"
check "main" git -C "$root" log -1 --format='%h %s'
check "uncommitted files" git -C "$root" status --short
check "worktrees" git -C "$root" worktree list
check "local branches" git -C "$root" for-each-ref --count=15 --format='%(refname:short)' refs/heads
check "open pull requests" timeout 15 gh pr list --repo "$(git -C "$root" remote get-url origin)" --json number,title --jq '.[] | "#\(.number) \(.title)"'
check "health" timeout 10 curl -sf http://localhost:9001/health
