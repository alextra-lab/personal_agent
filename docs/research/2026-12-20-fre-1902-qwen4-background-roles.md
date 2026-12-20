# FRE-1902: can Qwen4 replace the paid models in Seshat's background jobs?

**Date:** 2026-12-20. **Ticket:** FRE-1902. **Driver:** `scripts/eval/qwen4_local_driver.py` (PR #1605).

## Answer

No role passes as a full replacement on the recorded bars. One role is close.

| Role | Bound today | Qwen4 `worker` (thinking off) | Qwen4 `fast` (thinking on, low effort) | Recommendation |
|---|---|---|---|---|
| `session_summary` | `claude_sonnet` | AC-8, AC-12, AC-13 pass. AC-10 fails (agreement 0.786, bar 0.85), but it is closer to the bar than the Sonnet control (0.625) | AC-10 fails badly (0.286 / 0.692) | **Candidate.** Equal to or better than the Sonnet control on every recorded AC. Owner decision. |
| `entity_extraction` | `gpt-5.4-mini` | F1 0.781, hallucination 0, claims 3/12 | F1 0.738, claims 2/12 | **Possible candidate, not proven.** The prompt changed after the October control, so the figures are absolute only. A same-day control is needed before a swap. |
| `span_extraction` | `claude_sonnet` | 12/16 bars | 11/16 bars | **Keep Sonnet** (15/16). Qwen4 misses `connective_evaluative` precision and recall on two categories. |
| `captains_log` | `gpt-6.1-sol` (reflection off since FRE-990) | Not worse on 2/10 turns against Sonnet 5 (bar 8/10) | 0/10 | **Keep a paid model** if the reflection is turned back on. |
| `entailment`, `compressor`, `insights` | paid | not run | not run | Out of scope: no usable harness, or ruled out earlier (FRE-1628). |

**Thinking on did not help.** In `fast` mode, every role scored the same or worse, and every role was slower.

## Method

* **Model:** `qwen4-35b-a3b` on the local llama.cpp server, set by an in-memory driver. The driver refuses any call that is not the local Qwen4 deployment. It also refuses any write that is not to the test substrate (FRE-375).
* **Modes:** `worker` (thinking off) and `fast` (thinking on, low effort). In `fast` mode only, harness token caps below 16,384 were raised to 16,384, so that thinking could not cause a truncation.
* **Inputs:** the frozen fixtures of each harness. For captains_log, the archived FRE-1630 turns c01–c10 (c11–c20 and the Sol outputs are lost).
* **Controls:** the recorded October results (FRE-1628, FRE-1630, FRE-1633, FRE-1640). The owner chose "only test Qwen4", so no paid model ran on the same day.
* **captains_log judging:** 40 blind prompts (10 turns × 2 modes × both orders), with the October judge prompt and the run date. Judges: Codex and a fresh Claude. A turn counts as worse if either judge prefers Sonnet 5 in both orders (preregistered). Both judges gave mirrored verdicts in swapped orders.

## Run health

All eight full runs made zero paid calls, and had zero refusals, zero truncations and zero errors. Every call went to the local model with the thinking control of its mode.

## Latency per call (median / p90, seconds)

| Role | `worker` | `fast` |
|---|---|---|
| span | 4.6 / 6.8 | 4.6 / 9.4 |
| entity | 6.6 / 10.9 | 9.2 / 15.0 |
| session | 2.7 / 4.6 | 4.0 / 5.3 |
| captains_log | 13.8 / 18.2 | 43.7 / 64.2 |

These jobs run on the same local server as the owner's chat. Each swap adds its calls × latency to that server's daily load.

## Limits

* The comparison with October is sequential. A fixture that reads live data can make it unfair. The span and session fixtures are frozen. The entity prompt changed, so its comparison is not like for like.
* 10 captains_log turns is a small sample.
* `span_extraction` scored 156 documents with 144 model calls. The 12 others hold only verified code, and `grounding/extractor.py` sends no model call for them, for every model.

## Code change made for this study

`llm_client/dspy_adapter.py` now sends the thinking control and the samplers of the resolved mode on the local DSPy path (PR #1605). Before the change, a local reflection sent no `chat_template_kwargs`, so a Qwen4 binding for `captains_log` would have failed to its manual fallback in production too.
