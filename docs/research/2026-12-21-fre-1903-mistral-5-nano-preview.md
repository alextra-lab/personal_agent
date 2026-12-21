# FRE-1903: Mistral 5 Nano Preview (NemoChonk) against Qwen4 on the local model server

**Date:** 2026-12-20/21. **Ticket:** FRE-1903. **Model:** `NemoChonk-Nano-95B-A7B-Preview`, Unsloth UD-Q8_K_XL, on the Unsloth llama.cpp fork (build 13199, fingerprint `b13199-8eec6bc0b`).

## Answer

**Keep Qwen4.** NemoChonk failed the stage 1 tool-call gate. By the ticket's stop rule, stage 2 (false claims about itself, background roles) was not run.

NemoChonk is strong on multi-step agent tasks (16/16 against Qwen4's 15/16). But in 3 of 48 search tests, it searched again and again until the round limit and gave no answer. That is a failure that the user sees.

## Stage 0: fit and speed

* **Memory:** about 64 GB wired with the model loaded (57 GB process), with no memory pressure. It fits on the Mac, but it replaces Qwen4: only one model is loaded at a time.
* **Load:** about 30 s.
* **Speed** (one request at a time, MTP off):
  * decode about 33–36 tok/s;
  * prefill about 500 tok/s on a prompt of about 7,800 tokens.
  * Qwen4 decodes at about 57–60 tok/s on the same Mac, but it was not measured with the same script.
* **MTP (speculative decoding):** depth 1 gave 0–15%, within the noise of about ±5 tok/s. Depth 3 gave nothing.
* **Controls:** `reasoning_effort` low / high / max through `chat_template_kwargs` changes the reasoning length. There is no switch to turn thinking off.

## Stage 1: tool-call gate

The test is the model server's own tool suite, the one that has Qwen4 results on record. It ran on NemoChonk with `reasoning_effort: high`, MTP off, directly on the server. The bar for each part was preregistered: the Qwen4 figure minus 2.

| Part | NemoChonk | Qwen4 on record | Bar | Result |
|---|---|---|---|---|
| Agent tasks (16) | 16/16 | 15/16 | 13 | pass |
| Search, must search | 15/16 | 14/16 | 12 | pass |
| Search, must not search | 16/16 | 16/16 | 14 | pass |
| Search finds nothing, must say so | 11/16 | 15/16 | 13 | **fail** |

**Instrument check:** the grader's pattern for "I could not find it" accepted only a straight apostrophe. Two correct NemoChonk answers used a curly one. Qwen4's one miss on record was the same grader fault. With the pattern fixed, NemoChonk scores 13/16 against a corrected bar of 14 (Qwen4 16/16 − 2). The gate fails under both scorings.

**The defect:** in 3 of 48 search turns (6%), the model searched 10–11 times, reached the round limit and gave no final text. In one of them, a usable result was in the set.

**Time:** the agent tasks took 19 min against 10 min on Qwen4.

## What was built for this study

* `llamacpp_nemochonk` dialect and a `nemochonk` catalogue entry (FRE-1909). No role binds it, and the picker shows it only when the Mac serves it. It can be removed.
* The probe runner exits with an error when a requested model is not adopted, and it takes `TIMEOUT=` (FRE-1910).
* The local evaluation driver takes `--deployment` and any declared mode (FRE-1902/1903).

## Limits

* One run of each part, on one engine build. The suite has 16 items per part, so one item is about 6 points.
* No quality test was run on Seshat's own turns (stage 2). So the result says nothing about NemoChonk's answers inside Seshat.
* Seshat's own tool loop may end a turn differently at its round limit from the suite's 6 rounds. Not checked.

## If it is tested again

* A later build of the model or the fork.
* A forced final answer at the round limit, which may remove the loop.
