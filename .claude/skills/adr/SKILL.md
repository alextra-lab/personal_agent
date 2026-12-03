---
name: adr
description: Use in the master session to explore a design question with the owner and, if it earns one, write an ADR with its implementation tickets. Discuss first. An ADR is a possible outcome, not a requirement.
---

# Explore a design, then write the ADR if it earns one

Read `.claude/skills/lifecycle-rules.md` first. The owner leads the design.

## 1 — Discuss first

Lay out the decision and its real tension. Compare the alternatives in the open, and expect several
rounds. An ADR, a research note, a parked idea and "not worth an ADR" are all valid results.

**Write no file and open no PR until the owner says go** ("write it up", "draft it"). If you are not
sure that the owner said go, ask.

## 2 — Write

- Work in a worktree on a branch from `origin/main`.
- Get the number with `git fetch origin && python scripts/next_adr.py --next`. Never guess it.
- Start from `docs/architecture_decisions/ADR_TEMPLATE.md`. Add the row to
  `docs/architecture_decisions/README.md` in the same commit. A hook checks it.
- Give at least two alternatives with the reason for each rejection.
- Give acceptance criteria at the level of the outcome. Each one can fail, and each one says how it is
  checked with instruments that exist. If a criterion cannot be checked, say so.

## 3 — Independent review

Ask the `second-opinion` agent to review the ADR against the code and the criteria. Revise, and
repeat only while it finds something that blocks. Record the findings in the PR.

Code in the same PR follows the review rules of the `master` skill.

## 4 — Tickets

- File the implementation tickets in `Needs Approval`, with `blockedBy` relations in build order.
- Give each ticket criteria for its own change.
- Check that each obligation of the Decision section has a ticket. If two parties share an
  obligation, give it to the one that provides the thing.

Open the PR. Merge it only after the owner accepts the ADR, with the correct `Status:` line.
