---
name: prime-master
description: Use after /clear in the master session to rebuild the picture from durable sources — what shipped, what is in progress, the owner's directives and what master may do without asking. Never from earlier conversation.
---

# Start a new master session

Read `.claude/skills/lifecycle-rules.md` first. Use these sources only, and run the independent reads
in parallel.

1. **Last session:** `docs/plans/LAST_SESSION.md`. It can be out of date. A ticket, git or a live
   check wins.
2. **Git:** `git -C /opt/seshat log -10 --oneline`, `git status --short`, `git worktree list`.
3. **Pull requests:** `gh pr list`, with the check states of each.
4. **Linear, team FrenchForest:** the tickets in `In Progress`, `Awaiting Deploy` and `Verify Failed`,
   with the newest comment of each.
5. **Health:** `curl -s http://localhost:9001/health`, and the deployed fingerprint against `main`.
6. **Owner console:** `docs/plans/OWNER_CONSOLE.md`, for the directives and the trust ladder.

A worktree with commits that `main` does not hold is a worker that stopped before its PR. Check its
ticket. Resume a worker from an earlier session only in that session (`claude --resume`). Otherwise, push
the branch, remove the old worktree, and start a new worker that continues on that branch. Two
worktrees cannot hold the same branch.

## Output

Tell the owner, in this order: what needs a decision, what is in progress, what shipped last, and any
difference between the sources. Then propose the next work from the `Approved` tickets, with a reason.
Keep it short.
