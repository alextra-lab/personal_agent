# Last session — master, 2026-11-11 to 2026-12-03

## Doing / discussing  (≤5 sentences)
The owner retired the dispatch system and the permanent build, ADR and explore sessions, and master
now starts short-lived workers (FRE-1798). The process text and the hooks are merged (PR #1490). The
next step is PR B, the removal of the dispatch code, as the first job of a `builder` worker. It did not
start, because the old master session did not load the new agent definition and needed a restart.
FRE-1798 holds the exact scope, the prompt points and the open steps.

## What was decided and why
- **Subagents, not background sessions.** Subagents report to master. Background sessions report only
  to the owner. Permanent sessions pay for old context at each step.
- **The token cost was not the reason.** For the same number of changed lines, both setups used about
  the same output. The machinery around the seats was the problem.
- **Model test (owner, "ok"):** `builder` runs on Sonnet with the Opus advisor for the next three
  product tickets. Compare tokens, corrections and review findings with the Opus workers of November.
  PR B is a deletion and does not count for this test.
- **Fable is included in the owner's plan** for designs and risky PRs, "as needed".
- **The owner keeps the permission prompt for each gateway deploy.** The PWA gets its own command
  without a prompt. Master used the direct `docker compose` form before, which skipped the prompt. Use
  `ENV=cloud make rebuild`.
- **The hooks had a real gap.** They matched the old worktrees by name only. They now use the worker's
  `agent_id`, but only mock input tested this. The first worker must prove it live.

## Corrections from this session
- "You can" from the owner was not a go to start dispatch. Ask when a short answer fits two questions.
- An open ticket is not always open work. FRE-1773, 1777, 1778 and 1779 were deployed for weeks and
  waited for evidence that the logs already held.

## Worktrees — anything special
- `explore` has uncommitted files: an edit in `docker/searxng/settings.yml.example` and
  `scripts/eval/fre1517/out/`. Ask the owner before you remove it. `build`, `build2` and `adrs` are
  clean and merged, and so are 22 old `agent-*` worktrees.

## Answers for the fresh start
- **Trust ladder:** the row "Dispatch actuation posture" has no use now. Master asked the owner to
  remove it, with no answer yet.
- **`explore` skill:** it stays with a retired notice until the owner decides where its evidence rules
  go.
- **Memory:** many notes about seats, streams and dispatch are out of date. The first line of the index
  says so. Propose the cleanup after PR B.
- **FRE-1780 is on hold** (owner, 2026-11-21), although its state is `Approved`. Do not build it.
- **FRE-1776** waits for one owner turn with Stop pressed while a helper runs.
- **Two export faults have no ticket, on purpose:** no retry for font downloads, and three rare parsing
  faults in `artifact_export.py`. File one only if it causes a real failure.
- **The MTPLX results** are with the owner. The model binding does not change until the owner decides.
