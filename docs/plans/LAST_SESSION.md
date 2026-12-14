# Last session — master, 2026-12-13 to 2026-12-14

## Doing / discussing  (≤5 sentences)
Master worked through the Hermes backlog. FRE-1843 (sandbox plotting image) and FRE-1848 (charts and
widgets in the Hermes Webapp, through Hermes's own `/output` folder) are Done. The owner's live test of
FRE-1848 passed on the Webapp and on Signal. The upstream gap report for Hermes is final but NOT posted:
the owner posts it (see below). The owner then declined more work for now and invoked the reset.

## What was decided and why
- **Hermes as designed, not patched.** The first FRE-1848 design was a Hermes plugin that called
  private Hermes functions. It failed live (no sandbox found in the hook). The owner asked "Are we
  attempting to modify the default behavior of Hermes". Master switched to Hermes's designed `/output`
  volume. Rule for the next session: before any Hermes change, look for the feature Hermes already has.
  Memory: `project_hermes_vs_seshat_comparison.md`.
- **R2 was rejected for `/output`.** Hermes translates `/output/x` only to a host folder. A bucket
  adds network and keys, and Hermes cannot read it.
- **The owner accepted three costs ("All 3")**: approval prompts, one folder that all sandboxes
  share, and 128 MB with a 14-day prune.
- **The approval prompts are wider than planned.** Master expected prompts only for `rm -rf` and
  similar. With any host-path volume, Hermes applies its full command guard in the sandbox, so every
  `python3 - <<'EOF'` chart script asks too (`approval/gate.py` `_should_skip_container_guards`).
  The owner saw it on Signal and approved. No ticket yet. File one only if the owner says the prompts
  get in the way.
- **Moving the Hermes stack from Docker to Podman** is a separate spike, FRE-1849 (Needs Approval).
  The owner: "not yet approved".
- **Multi-user is out of scope** (FRE-1844 canceled). The Hermes Webapp has one owner by design.
- **The model does not always write to `/output`.** On Signal it wrote to `/workspace`. That still
  works on Signal, because Signal copies files out of the sandbox. In the Webapp it followed SOUL.md.
- **Reset timing.** The owner pushed back on a reset at 35% context. Master agreed that the skill's
  "offer a reset after each batch" is not a reason by itself. The owner then chose to reset anyway.

## Worktrees — anything special
- Only `build` (fre-1762) and `explore` (owner files) remain as worktrees. The worktrees named in the
  previous LAST_SESSION are gone. The FRE-1837 D7 run folders lived in one of them and may be lost.
  The branch `fre-1780-bash-tasks-stay-on-primary` still holds the FRE-1780 commit.
- The untracked `docker/searxng/` in the main tree is the owner's. Ask before you touch it.

## Answers for the fresh start
- **Upstream Hermes issue: the owner posts it.** Both GitHub tokens on the VPS answer 403 for another
  repo (memory: `reference_github_tokens_cannot_post_upstream.md`). The final title and body are FRE-1848
  comment `1e8875a0`. When the owner sends the issue link, add it to FRE-1848.
- **Hermes tickets still open:** FRE-1839 and FRE-1842 wait for their last acceptance criteria. Read
  each ticket's last comment. FRE-1840 is Approved, but the strategy doc proposes closing it (no
  sharing between Seshat and Hermes). FRE-1845, FRE-1846 and FRE-1847 are Backlog. The strategy doc
  (link in the Hermes memory note) holds 6 open owner decisions.
- **Hermes safety rules from the README and memory still apply.** No live Hermes turn without the
  owner's go. Inspect the image only with `docker run --rm --network none --entrypoint sh`. Never
  `docker compose -p hermes config` or a full `docker inspect` of the Hermes containers.
- **Mac model server:** production seen on 2026-12-14 as b13000, UD-Q8_K_XL, MTP depth 1. The test
  window that day found no gain from llama.cpp master, and DFlash2 was about 2 times slower than MTP.
  slm_server messages master before each window and when production is back. Hold probes in between.
- **Carried from 2026-12-13, still open:** the older Awaiting Deploy tickets (FRE-1824, FRE-1831,
  FRE-1821, FRE-1803 and older). The owner decisions on FRE-1838 and Unsloth fine-tuning. PR #1511
  (Dependabot `glob`) is not reviewed. The healthcheck skill counts `level: WARN`, but the logs write
  `WARNING`, so a Seshat answer of "0 warnings" cannot be trusted until FRE-1838 Q5 is fixed.
- **Local `main` is ahead of `origin`** by the LAST_SESSION commits only. A bare `git push` to main is
  blocked by a hook. Push them through a docs PR when convenient.
