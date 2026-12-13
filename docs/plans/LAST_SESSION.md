# Last session — master, 2026-12-06 to 2026-12-13

## Doing / discussing  (≤5 sentences)
Master took FRE-1837 (planner decline rule on Qwen4) to an end: the prompt shipped, and the owner
closed the Qwen4 planner gate after a live A/B. FRE-1838 (Needs Approval) holds the 5 open questions.
The owner asked whether to fine-tune with Unsloth. Master advised no, for now, and the owner gave no
decision. The last activity was slm_server's Mac tests (Strata engine, new Q8 MTP shard). Master held
its probes during them. Production came back unchanged on b13000. No worker runs.

## What was decided and why
- **The expected result was wrong, not the model.** Master called the 2 live healthcheck expansions
  "misses". The owner asked whether "decline" was even right. Every model with a planner expanded a
  deep healthcheck (GLM 8/8, Flash-Next 2/2, Qwen4). The only defensible defect is the one-task plan.
- **Do not read intent from model output.** Master said that a HYBRID plan "meant" SINGLE. The owner
  rejected this. Memory: `feedback_model_output_shows_no_intent.md`.
- **The A/B, not D7, decided the gate.** D7 passed 13/13, but live answers were slower and less
  accurate with the gate open. Memory: `project_qwen4_planner_gate_closed_after_ab.md`. It also holds
  why a split buys no speed on the local model (sequential fan-out).
- **Prompt variants were tested and not shipped** (scratchpad batch, 3 draws, Qwen4 thinking off):
  removing `Strategy: HYBRID` plus a neutral first sentence gave 15/15 fixture declines. The skill-name
  line (FRE-1617) made both live requests decline 6/6. These numbers are on FRE-1837 and FRE-1838.
- **The memory digest does not explain the misses** (13/15 against 14/15 declines). Do not re-test it.
- **Fine-tuning (Unsloth): master advised against it now.** The reasons were too little labelled
  data, frequent model swaps, and cheaper fixes (FRE-1838 Q1 and FRE-1617). Unsloth support for Qwen4
  was not checked. The owner did not answer. Treat it as open, not refused.

## Worktrees — anything special
- `agent-a4d7a20b3425218c9` (locked): holds the gitignored D7 run directories of FRE-1837
  (`telemetry/evaluation/fre1537-planner-probe/20261206-fre1837*`) and a copied gitignored
  `budget.yaml`. Copy the runs out before you remove it, if the owner wants them kept.
- `agent-a1bfa64901a31de38`: one unmerged FRE-1780 commit. Its PR #1467 is closed. Keep it until the
  owner decides FRE-1780.
- `explore`: uncommitted owner files. The untracked `docker/searxng/` in the main tree is the owner's
  too. Ask before you remove either.
- All other worktrees are merged (checked 2026-12-13). Master offered a cleanup on 2026-12-06 with
  no answer yet.

## Answers for the fresh start
- **Awaiting Deploy holds 7 tickets that are older than this session** (FRE-1824, FRE-1831,
  FRE-1821, FRE-1803 and older ones). Master did not work on them in this session. Read each ticket's
  last comment for the check it waits for.
- **Open owner decisions:** which FRE-1838 questions to build (Q5, the `level: WARN` count, is small
  and caused false answers in both A/B arms), and Unsloth fine-tuning.
- **The healthcheck skill counts warnings with `level: WARN`.** The field value is `WARNING`. Until
  FRE-1838 Q5 is fixed, a Seshat answer that says "0 warnings" is not to be believed.
- **Still open from 2026-12-06:** PR #1511 (Dependabot `glob`) is not reviewed. The
  `verify_dev_agent_github.py` cleanup offer has no answer. FRE-1780 is on hold although `Approved`.
- **Mac test windows:** slm_server messages master before each window and when production is back.
  Hold probes and evals in between. Check the first `agent-monitors-slm-health` probe after the window.
