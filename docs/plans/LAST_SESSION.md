# Last session — master, 2026-12-14

## Doing / discussing  (≤5 sentences)
Master cleared stale state, then built and deployed FRE-361. Production Elasticsearch has
authentication on since 14:26 UTC, and all 10 criteria passed live. The evidence is on the ticket. No
worker runs. The next candidate is FRE-1851 (Approved, filed in this session).

## What was decided and why
- **Owner triage, 2026-12-14:** close FRE-1840 (no sharing between Seshat and Hermes). Park FRE-1780.
  Close PR #1511 (the reason is in its last comment: a working `glob` update needs Next.js 16). Remove
  the stale worktrees. Hold the Hermes items ("hold. not a priority"). Close FRE-1776.
- **The FRE-361 premise changed.** The May 2026 text named an internet `_bulk` path. FRE-1850 removed
  the Caddy listener behind it, and cc-local-pa removed its Cloudflare route. Then FRE-361 became "one
  ES user per client, and the model reads through a Caddy read proxy". The rejected designs are in the
  ticket description.
- **The flip is an `.env` value, not a merge** (`ES_SECURITY_ENABLED`). A normal deploy cannot turn
  authentication on or off. Rollback and rotation: `docs/guides/ES_SECURITY.md`.
- **Accepted gap:** a late ES attach does not reach the brainstem and monitor components. Master
  filed it as FRE-1851 and did not block the FRE-361 merge on it.
- **Plan error:** the flip took about 75 s, not 30 to 60 s. Plan for 90 s of log loss next time.

## Worktrees — anything special
- None remain except the main tree. The branch `fre-1780-bash-tasks-stay-on-primary` (local and on
  `origin`) still holds the parked FRE-1780 commit. Keep it.
- The untracked `docker/searxng/` in the main tree is the owner's. Ask before you touch it.

## Answers for the fresh start
- **Standing approval, NOT yet recorded.** The owner wrote: "You have a standing approved until hermes
  is fully in place." Master asked two questions, and the owner did not answer them:
  1. Scope: master acts on its own proposals and reports after. Paid runs, data deletion, live chat
     turns and model swaps stay with the owner.
  2. End condition: FRE-1839 and FRE-1842 reach Done.
  Master used the approval for the FRE-361 deploy (stated on the ticket). Ask the owner both questions
  again. Then copy the directive word for word to `OWNER_CONSOLE.md`. Until then, a grant does not
  exist there (ADR-0131 D3).
- **ES host reads need a credential now.** Memory:
  `reference_es_auth_on_host_reads_need_credential.md`. A 401 is not "ES down".
- **Ad hoc scripts** (`scripts/audit/`, `scripts/eval_04*.py`) need a credential before their next
  run. The list is in `docs/guides/ES_SECURITY.md`.
- **The live `.env` still holds a dead `ES_HOST` line** (from the removed Caddy listener). Optional
  cleanup. Record it in `seshat-config`.
- **cc-local-pa** merged `personal_agent_secrets` PR #11 on the owner's go, and removed the Cloudflare
  route for the old ES host. Nothing is pending there.
- **Hermes is on hold** by the owner. The Hermes safety rules from the README and memory still apply.
- **Carried, still open:** the older Awaiting Deploy tickets (FRE-1824, FRE-1831, FRE-1821, FRE-1803
  and older). The owner decisions on FRE-1838 and Unsloth fine-tuning. The healthcheck skill counts
  `level: WARN`, but the logs write `WARNING` (FRE-1838 Q5).
- **Local `main` is ahead of `origin`** by the LAST_SESSION commits only. A bare `git push` to main is
  blocked by a hook. Push them through a docs PR.
