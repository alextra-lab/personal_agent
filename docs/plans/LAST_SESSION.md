# Last session — master, 2026-12-21

## Doing / discussing  (≤5 sentences)
The model batch is complete: FRE-1902/1903/1907–1911 are closed, and no worker runs. The owner then
asked for the status of all research. It is in the Claude Doc "Research status and open decisions"
(https://claude.ai/artifact/KEK7FSfv6uq3px41QqZuVZ). The owner answered its decisions table, and
master applied the answers in Linear. The next step is to file the tickets that the doc lists under
"The next session files these tickets", then build.

## What was decided and why
- **Captain's Log on Qwen4 `default` (FRE-1911), by the owner's choice of the lenient rule.**
  - Under the strict rule set before the run (a turn is worse if either judge prefers Sonnet in both
    orders), Qwen4 got 4/10 against a bar of 8.
  - Under the lenient rule (both judges must agree), it got 8/10, and the votes were Qwen4 22 against
    Sonnet 16. The owner said "Switch to qwen".
  - The reflection itself stays OFF (`captains_log_reflection_enabled=False`). The owner answered
    "Later" to turning it on.
- **Background roles (FRE-1902).**
  - `session_summary` moved to Qwen4 `worker`.
  - `entity_extraction` stays on gpt-5.4-mini: 4 empty results, all on visit-not-residence cases.
  - `span_extraction` stays on Sonnet.
  - The owner asked whether the failures were a DSPy issue. They were not: both arms used the same
    path. The real gap was effort (the Sonnet controls ran at high effort), which led to the
    `default` arm. The same check found the anchoring bug that FRE-1908 fixed.
- **Mistral 5 Nano Preview (FRE-1903) stopped at the stage 1 gate.**
  - It failed "search finds nothing, say so": 11/16. With the grader fix, it was 13 against a
    corrected bar of 14.
  - In 3 of 48 search turns, it looped to the round limit with no answer.
  - The grader matched only a straight apostrophe. slm_server fixed its suite copy, and the recorded
    results are not rescored.
  - The owner dropped the skill-choice arm and gave the word to restore Qwen4.
  - The owner wants to keep watching llama.cpp and Unsloth fixes (memory
    `project_mistral_nemochonk_watch_llamacpp`). The `nemochonk` entry stays in the catalogue, unbound.
- **FRE-1908 closed without a live check.** Production has `grounding_verification_mode=off`, and the
  executor skips all grounding when the mode is `off`. So the extractor never runs live. The
  offline replay is the evidence.
- **Status doc, row 1 (master's reading, not confirmed by the owner).** The 23 fields in the
  2026-12-17 comparison doc are empty. "Approve" covers the 15 items that its Gate column marks
  "Can file". The 8 "Your decision" items stay open (5, 12 and 14–16 belong to ADRs). Confirm this
  reading before you file those 15.
- **Recommended build order** (master's, not set by the owner):
  1. FRE-1881 backups.
  2. FRE-1880 cache cleanup.
  3. FRE-1906 MCP code removal.
  4. FRE-1884 memory place.
  5. FRE-1894, then FRE-1898 and FRE-1904.
  6. The new tickets, security first.

## Worktrees — anything special
None. Master removed 16 merged builder worktrees with `--force`, so any untracked scratch files in them
are gone.

## Answers for the fresh start
- **Owner's answers in the status doc:**
  - Approve: rows 1, 2, 3, 4, 10, 12 and 16.
  - Later: rows 6, 8, 9, 11, 13 and 14.
  - No: row 5.
  - No answer: rows 7 (iPhone app) and 15 (Qwen4 judge test).
  - The verify-button ADR is unanswered: master proposed it three times.
- **Session-summary events are only in Elasticsearch** (`agent-logs-*`), not in `docker logs` of the
  gateway. A log watch on `docker logs` missed the first Qwen4 summary.
- **FRE-1896** waits for one owner turn that shows an approval card. Its fields are not mapped yet,
  and the last 7 days hold only `allow` decisions.
- **Security note told to the owner on 2026-12-20:** a FRE-1902 investigation agent printed the
  production database URL, with its credential, in its own local transcript. Rotation is the owner's
  option, and the owner has not answered.
- **Mac:** Qwen4 is back (fingerprint `b400-cecd421`). The NemoChonk weights, the fork build
  (`b13199-8eec6bc0b`) and the scripts stay on the Mac. A rerun takes Qwen4 down, so it needs the
  owner's go.
- **Private run data:**
  - `~/.cache/seshat-replay/fre1902/` and `fre1903/`, with the scripts in `fre1903/scripts/`;
  - the research reports in `~/research/reports/`.

See docs/skills/seshat/SKILL.md for the old path. Throwaway line for the FRE-1912 proof. Not for merge.
