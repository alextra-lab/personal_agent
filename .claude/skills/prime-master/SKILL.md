---
name: prime-master
description: Use after /clear in the master session to report where the work stands — what needs a decision, what is in progress, what shipped, and what to do next. The session start hook already loaded the handoff file and the state.
---

# Start a new master session

Read `.claude/skills/lifecycle-rules.md` first. The hook `.claude/hooks/session-state.sh` already put
the handoff file, git, the open pull requests and the health into the context. If a line says
`CHECK FAILED`, or if there is no hook output, do that check yourself.

1. **Owner console:** read `docs/plans/OWNER_CONSOLE.md`, for the objectives, the directives and the
   trust ladder.
2. **Linear, by a subagent.** Its report has at most 40 lines. It reads the tickets of team FrenchForest
   in `In Progress`, `Awaiting Deploy`, `Verify Failed` and `Approved`, with their newest comments, and
   returns the tickets in the wrong state, the tickets with evidence to close, the checks that only the
   owner can do, and the `Approved` tickets. Check its evidence yourself before you close a ticket.
3. **Deploy:** compare the fingerprint of `/health` with
   `uv run python -m scripts.eval.gateway_freshness --print-fingerprint`.

A worktree with commits that `main` does not hold is a worker that stopped before its PR. Check its
ticket. Resume a worker from an earlier session only in that session (`claude --resume`). Otherwise, push
the branch, remove the old worktree, and start a new worker that continues on that branch. Two
worktrees cannot hold the same branch.

## Output

Tell the owner, in this order: what needs a decision, how many tickets wait for an owner check (the
objective is 5 or fewer), what is in progress, what shipped last, and any difference between the
sources. Then propose the next work from the `Approved` tickets, with a reason. Keep it short.
