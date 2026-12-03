#!/usr/bin/env bash
# PreToolUse hook: no direct push to origin main by a worker or from a worktree (FRE-680, FRE-1798).
#   - A worker (the hook input has an agent_id), or a command that runs in a worktree: block a push
#     whose destination is main, and fail closed on a push that names no branch.
#   - Master in the primary tree: allow.
# The push target comes from argv tokens, not from a substring match.
# Exit 2 = block and surface the message (matches repo hook contract).
set -uo pipefail

input=$(cat)

# Classify the command: NONPUSH | FEATURE | BARE | TARGETS_MAIN. The worst push in it wins.
# Line 1 is the class, line 2 is the agent id.
result=$(printf '%s' "$input" | python3 -c '
import json, shlex, sys

try:
    data = json.load(sys.stdin)
    cmd = data.get("tool_input", {}).get("command") or ""
    agent = data.get("agent_id") or ""
except Exception:
    print("NONPUSH"); sys.exit()

try:
    lexer = shlex.shlex(cmd.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    argv = list(lexer)
except ValueError:
    argv = cmd.split()

GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def is_operator(token):
    return bool(token) and set(token) <= set("();<>|&")


def hits_main(spec):
    target = spec.split(":")[-1].lstrip("+")
    if target.startswith("refs/"):
        target = target.rsplit("/", 1)[-1]
    return target == "main"


found = {"NONPUSH"}
for i, token in enumerate(argv):
    if token.rsplit("/", 1)[-1] != "git":
        continue
    j = i + 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in GIT_OPTIONS_WITH_VALUE else 1
    if j >= len(argv) or argv[j] != "push":
        continue
    args = []
    for arg in argv[j + 1:]:
        if is_operator(arg):
            # In "2>&1", the 2 is a file descriptor and not a branch.
            if arg[0] in "<>" and args and args[-1].isdigit():
                args.pop()
            break
        args.append(arg)
    refspecs = [a for a in args if not a.startswith("-")][1:]
    if {"--all", "--mirror"} & set(args) or any(hits_main(s) for s in refspecs):
        found.add("TARGETS_MAIN")
    elif refspecs:
        found.add("FEATURE")
    else:
        found.add("BARE")

print(next(c for c in ("TARGETS_MAIN", "BARE", "FEATURE", "NONPUSH") if c in found))
print(agent)
' 2>/dev/null)

class=$(printf '%s\n' "$result" | sed -n 1p)
agent=$(printf '%s\n' "$result" | sed -n 2p)

[ "$class" = "TARGETS_MAIN" ] || [ "$class" = "BARE" ] || exit 0

root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
in_worktree=no
case "$root" in */.claude/worktrees/*) in_worktree=yes ;; esac

if [ -n "$agent" ] || [ "$in_worktree" = yes ]; then
    printf 'BLOCKED: no direct push to main from a worker or a worktree. Push your branch by name (git push -u origin <branch>) and open a PR. Master merges.\n' >&2
    exit 2
fi

# Master in the primary tree: allow.
exit 0
