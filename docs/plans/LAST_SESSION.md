# Last session — master, 2026-12-05 to 2026-12-06

## Doing / discussing  (≤5 sentences)
Master took the coding agent (ADR-0159) from its first paid jobs to a set of follow-ups: repo names,
Markdown render and share links, job telemetry, and Dependabot alerts. All of them are merged and live.
Three tickets wait only for the owner: FRE-1831 (AC-5, the owner's next coding job in the Grafana
dashboard "Coding agent jobs"), FRE-1824 and FRE-1821 (short free checks). Each ticket's last
comment says what master checks next. No worker runs.

## What was decided and why
- **Job org CI (owner, option c):** Seshat's own sandbox check stays the only gate for job repos. The
  org stays on GitHub Free. Each repo gets Dependabot alerts only (no update PRs, no `dependabot.yml`).
  Master first read "Stay on free" as option (a). The owner corrected it to (c). When a short answer
  can match more than one option, confirm the option number.
- **Owner verdict per job: deferred by the owner.** The owner can run the job's script only from the
  office. Do not build a verdict feature until the owner asks again.
- **Repo cleanup (owner):** the org keeps only `script-akamai-appsec-inventory-ba429b51`. Deleted ids,
  restorable by an org owner until about 2027-03-06: probe-83221fba 1449391873, probe-03d758a6
  1449625312, probe-746994bd 1449625664, page-click-counter-35bf5246 1484966264,
  script-akamai-threat-scan-6d94d440 1485033962, script-akamai-appsec-configs-deb61752 1485046355.
- **Open offer, no answer:** `scripts/verify_dev_agent_github.py` keeps the `lib-probe-check-<hex>`
  repo that it creates, so each run adds one repo to the org. Master offered to make it delete it.
- **Telemetry label:** the review of PR #1531 found that the shell command label could copy a secret
  from a heredoc. The fix accepts program names only from an allowlist (`KNOWN_PROGRAMS`). A missing
  tool shows as `other`. Add names when the dashboard needs them, never relax the allowlist.
- **Two live checks failed after deploys, and both times the check was out of date, not the feature:**
  `verify_dev_broker.py` did not know `AGENT_ELASTICSEARCH_URL` (PR #1533), and the share check
  expected `.html` for a rendered Markdown link (PR #1534). When a feature changes a container's
  environment or a response header, update its live check in the same PR.

## Corrections from this session
- Master told the owner "nothing is running" while Claude Code still counted the FRE-1825 builder.
  `ListAgents` showed it as "completed", but it waited for a message after its report. The
  `TaskStop` error text lists the agents that still count. Stop each builder after its PR merges.

## Worktrees — anything special
- `explore`: uncommitted `docker/searxng/settings.yml.example` and `scripts/eval/fre1517/out/`. The
  untracked `docker/searxng/` in the main tree is also the owner's. Ask before you remove either.
- `agent-a1bfa64901a31de38`: one unmerged FRE-1780 commit (2026-11-20). Its PR #1467 is closed,
  because FRE-1780 is on hold. Keep it until the owner decides FRE-1780.
- 16 other `agent-*` worktrees and `build`, `build2`, `adrs`, `fre-1826` are merged or idle. Master
  offered a cleanup of the merged ones, with no answer yet.

## Answers for the fresh start
- **PR #1511** (Dependabot, `glob` in the PWA) is older than this session and not reviewed.
- **Grafana API from the VPS answers 401** without credentials. Master checked the dashboard by its
  file in the container and by a `grafana_ro` read of the views.
- **Carried from 2026-12-03, not rechecked:** FRE-1780 is on hold (owner, 2026-11-21) although its
  state is `Approved`. FRE-1776 waits for one owner turn with Stop pressed while a helper runs. Two
  export faults in `artifact_export.py` have no ticket on purpose. The MTPLX results are with the
  owner, and the model binding does not change until the owner decides.
- **Memory:** many notes about seats, streams and dispatch are out of date. The first index line says
  so. A cleanup is still to propose.
