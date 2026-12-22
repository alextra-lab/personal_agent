# FRE-1922: score the entity adjudicator (stage 1 of FRE-1126)

Question: does a typed adjudicator (ADR-0114 D5 stage 2: `ALIAS_OF`, `SUBSUMED_BY`, `RELATED`,
`DISTINCT`, `uncertain`) meet the bar of ADR-0114 AC-2 on 150 hand-labelled candidate pairs of the
entity dedup guard? The bar is `ALIAS_OF` precision at least 0.95 and recall at least 0.90. Stage 2
(FRE-1923) builds the online adjudicator only if this stage meets the bar.

The pairs come from the owner's graph, so **the pair file, the descriptions and the results stay
outside the repository**. Every command takes the private directory as `--dir`. Tests use invented
names. The results go to Linear.

```bash
D=~/seshat-prompt-probes/2026-12-22-fre1922     # holds pairs_raw.tsv: class, cosine, name, name, type
uv run python -m scripts.eval.fre1922.run prepare   --dir $D --raw $D/pairs_raw.tsv
uv run python -m scripts.eval.fre1922.run fetch     --dir $D    # descriptions, read-only (seshat-diag)
uv run python -m scripts.eval.fre1922.run leakcheck --dir $D
uv run python -m scripts.eval.fre1922.run pilot     --dir $D --mode default   # invented dev pairs
git commit ...                                                  # the scripts must be committed
uv run python -m scripts.eval.fre1922.run freeze    --dir $D    # writes the prompt hash
uv run python -m scripts.eval.fre1922.run seeded    --dir $D    # AC-2, before any real pair
uv run python -m scripts.eval.fre1922.run score     --dir $D --run-id r1
uv run python -m scripts.eval.fre1922.run score     --dir $D --run-id r2
uv run python -m scripts.eval.fre1922.run report    --dir $D --runs r1 r2
```

## Design

- **Input of the model:** entity type, two names, two descriptions. No class, no similarity, no
  pair id. Pair ids are opaque, the file is shuffled with a seed, and a seeded coin sets which
  name is stored first. `leakcheck` counts, per class, the input features that could be a shortcut.
- **Prompt:** `adjudicator.SYSTEM_PROMPT`. It states the owner's rule: the same referent in context
  is an alias, and a narrower referent is `SUBSUMED_BY`. Its examples are invented. `freeze`
  writes the SHA-256 of prompt, reply schema, description cut and token cap; `seeded` and `score`
  refuse another prompt and refuse uncommitted scripts. A prompt change after a result is a second
  run on a seen set and must be reported as that.
- **Both orders:** each pair is sent as (1, 2) and as (2, 1). The rule that gives one label: both
  orders must give the same label, and a `SUBSUMED_BY` pair must name the same record as narrower
  once the swap is undone. Any disagreement is `uncertain`, which counts as `DISTINCT`, so it never
  merges. An unreadable reply, or one cut by the token cap, is `uncertain` and is counted.
- **Model:** the local `qwen4-35b-a3b`, one mode of the catalog (`config/models.yaml`), with the
  catalog sampler of that mode and the control set that the `llamacpp_qwen4` dialect sends for it.
  The reply is bound to a JSON schema. `system_fingerprint` is stored for every call.
- **The owner's Mac:** one call at a time. Before each batch of 8 the run reads the last five
  minutes of the gateway log and waits while a `task_started` line without `probe_turn=True` is
  there. A call over 60 s stops the run (no retry, no skip). A stopped run resumes from its file.
- **AC-2:** `seeded` sends five invented pairs with the expected label written into the
  description, then scores the answers against the right classes (all five must be correct) and
  against deliberately wrong classes (all five must be wrong). `score` refuses to start unless
  that check passed.
- **Numbers:** `scoring.py`. Precision and recall with 95% Wilson intervals (`fre1537.score`),
  class B report, wrong merges, order sensitivity, noise between runs, and the best-case interval
  that shows what 36 positives can decide.

## Result of the first run (2026-12-22)

The bar was **not met** (rule: every run must meet both numbers at the point estimate). Local
Qwen4, mode `default` (thinking on, effort `high`), 148 pairs (A 36, B 16, C 95, D 1), two runs:
precision 0.970 and 0.971, recall 0.889 and 0.917, and 5 of the 16 class B pairs came back
`ALIAS_OF` in both runs. The tables, the wrong merges and the limits are on FRE-1922 and FRE-1126
(Linear). A second prompt, or another mode, is a second run on a seen set and must be reported as
that. This README keeps no name and no pair of the owner's graph.
