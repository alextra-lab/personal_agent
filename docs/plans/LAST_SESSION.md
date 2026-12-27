# Last session — master, 2026-12-22 to 2026-12-27

## Doing / discussing  (≤5 sentences)
Nothing is in work. The fact check, its corrections, the button "Check this conversation", pictures and
the conversation outline are live, and the owner now uses them. The two-week judge trial runs, and week 1
is Qwen4 alone. The owner agreed that memory recall needs more development, and that results decide the
next step. Master asked the owner to report each question where Seshat forgets something.

## What was decided and why
- **The judge choice belongs to the owner.** Master closed it once alone and was corrected. Four decision
  models were equal within the noise, so the trial decides. Dates and the week 2 switch: memory
  `project_fact_check_two_week_trial.md`.
- **Accuracy first, no audit trail.** The owner asked for a light history now. The stored old statement,
  corrected value and time of the last decision are that light history. No extra work was built.
- **A correction reaches a conversation as a note, not through the compaction (FRE-2016).** Master first
  said that the compaction must receive corrections. That was wrong: a compaction is local to one turn,
  and its summary never reaches a later turn. The advisor's simpler design replaced it.
- **Old answers are checked only by a button (FRE-2017).** The owner chose one conversation at a time, not
  everything at once. The highest cost for all old answers was about USD 25.
- **An outline is a simple list of one conversation.** The owner rejected a large bar and an interactive
  page. The separate living outline (FRE-2004) was removed.
- **The CI failures in `test_primitives_path_env.py` came from other tests.** Two logger tests left
  structlog reset. Master's first repair was incomplete. The cause is fixed at the source in #1773.
- **Splash stays until the owner ends the trial.** No automatic switch back. Collect slips, do not solve
  each one.

## Worktrees — anything special
- All worktrees hold only merged commits. Remove the clean ones when convenient.
- Four hold untracked files. Look before you remove them: `agent-ac2d40e9eaadd45ee` and
  `agent-adcb479f229a66afd` (one Playwright config each), `fre1938-old` (three test files), and the
  scratch worktree `fre1851b/redwt`.
- `scripts/research/` in the primary tree is untracked and not master's. Leave it.

## Answers for the fresh start
- **What only the owner can prove (not proven live):**
  - The first run of "Check this conversation". It uses the owner's search budget, so master never taps it.
  - The first "Correct it". Then master checks three things: one `user_corrections` entry in the next
    request, none in the turn after it, and the mark `user_correction` in a memory search.
  - Outline and tab on the iPhone, "Show me pictures of …", and Private/Group at a new conversation.
  - After each check, move the ticket to Done. Older owner checks are in Linear under `Awaiting Deploy`.
- **After week 2 of the trial, one message to the owner** holds the judge report, FRE-2014 and the
  proposal for a new recall measurement (FRE-2018).
- **Test budget:** the owner approved USD 15 in total for model tests. About USD 9.34 is used. Warn at
  USD 12, and ask before USD 15.
- **Owner decisions still open:**
  - Group rule: master assumed that a corrected fact counts for everyone in the group.
  - The place for the private long-term project (memory `project_autobiography_is_the_readiness_goal.md`).
  - The list in FRE-2008, and FRE-2012.
  - The writer for the facts backfill: about 10 hours of Qwen4, or about USD 33.
  - The files of the other judge models on the Mac, and slm_server's commit of the `/v1/systemone` route.
- **Known limits of the fact check** are listed on FRE-2018. Do not report them as new bugs.
- **Found, not fixed, no ticket:** `_HARNESS_TOOLS` in `session_history.py` lacks `WORKER_REPORTS_TOOL`.
  Two development-only library alerts have fixes (`postcss-selector-parser` 6.1.6, `minimatch` 11.0.10).
  `orjson` stays by owner decision, and no fixed version exists.
- **Rules learned for builder briefs**, not yet in `builder.md`: one background job and then end the turn,
  no Monitor, fixed UUIDs in parametrized tests, tool tables for each new tool, two pushes for each PR.
- **Deploy practice:** deploy the gateway only after 10 idle minutes. The image tag `rollback-20261227a`
  is the way back from the deploy of 09:20 UTC. The next free migration number is 0068.
- **Words agreed with the owner:** "in work" (being built), "ready" (tested, not in Seshat), "live"
  (usable). Do not discuss the meaning of the green and red icon again.
