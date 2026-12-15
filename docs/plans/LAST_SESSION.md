# Last session — master, 2026-12-14 to 2026-12-15

## Doing / discussing  (≤5 sentences)
Master built and deployed phase 1 of the Hermes strategy doc
(https://claude.ai/artifact/9S7Zr2ZkQtaQ9vDMecMwjR): the harness switch (FRE-1852), the learning
loops with approval (FRE-1853) and Hermes telemetry (FRE-1854). **Hermes is the active harness, and
Seshat (gateway, PWA, Neo4j, Redis, dev broker) is stopped.** The only open phase-1 step is the
switch back to Seshat (FRE-1852 AC7), which waits for an owner time slot. No worker runs. The next
phase in the doc is phase 2 (Hindsight memory). No ticket for it exists yet.

## What was decided and why
- **The owner lifted the Hermes hold:** "continue with the hermes work", then "you have a build plan,
  correct? follow it". Master read this as approval to file and build the phase-1 tickets. Each
  ticket quotes it.
- **Seshat is stopped by owner choice:** "We can stop seshat if that makes things easier - and
  easier for the vps". The first live switch ran 2026-12-14 about 16:30 UTC. Free memory went from
  9.4 GB to 11.3 GB.
- **Telemetry rule = Seshat's rule.** The owner asked: "what do you want to filter hermes in ways we
  don't filter seshat? to what advantage?" There was none. Hermes logs now lose secrets and contact
  identifiers and keep ids and free text. Memory: `project_hermes_vs_seshat_comparison.md`.
- **Filter order:** the secret script runs first, then the contact rules, then the guard. Both
  reviewers found that the reverse order leaked a password.
- **`group_add: 10000` on `filebeat-hermes`** (PR #1558). Hermes writes `agent.log` as 0660, and a
  root process with all capabilities dropped cannot read it. Rejected alternatives:
  `CAP_DAC_READ_SEARCH` (too broad) and a chmod (Hermes recreates the file).
- **`slm-requests-*` does not see Hermes calls.** The usage rows are the only token record for
  Hermes.
- **The "9 digits in a row" identifier check is broader than the filter.** Its 11 hits were runs of
  9 digits inside hex session or message ids, which the rule keeps. They were not phone numbers.
- **Background-review proposals can be false.** One claimed that the sandbox had network access,
  and the owner rejected it. The log line `result=none` does not mean "no proposal". Memory:
  `reference_hermes_review_result_none_can_still_stage.md`.
- **FRE-1855 filed as a bugfix (Approved by master).** Seshat's own `redaction.py` misses
  `..._PASSWORD_FOR_MIGRATIONS=` and `api_key_for_prod=`. Fix both filters together.

## Worktrees — anything special
- None remain except the main tree. Master deleted 10 merged local branches. The branch
  `fre-1780-bash-tasks-stay-on-primary` (parked FRE-1780) stays.
- The untracked `docker/searxng/` is the owner's. Ask before you touch it.
- `/opt/seshat/.playwright-mcp/` holds about 70 screenshots from the dashboard builder. The folder is
  git-ignored. Master asked the owner whether to delete them, and has no answer yet.

## Answers for the fresh start
- **Harness state:** `make harness-status` shows it. While Hermes is active, a Seshat deploy
  (FRE-1855, FRE-1851) needs `make harness HARNESS=seshat` first, which is the AC7 test. The
  `make harness` prompt stays with the owner. `make deploy` and `make up ENV=cloud` start only the
  platform while Hermes is active. `docker compose ... up -d --dry-run` exits 1 while Seshat is stopped
  (redis/neo4j), which is expected.
- **A Hermes config change goes live only through a recreate.** Run `hermes-config` first, then
  `docker compose -p hermes up -d --force-recreate --no-deps hermes`. The overlay is a file bind.
- **Waiting for an owner answer:**
  1. A time slot for the switch back and forth (FRE-1852 AC7).
  2. Whether to start FRE-1855 now. Its deploy waits for the switch.
  3. A docs PR for the local LAST_SESSION commits.
  4. Whether to delete the screenshots.
  5. The pending Hermes skill change `28cd9b93` (`maps`), decided by the owner on Signal.
- **Standing approval: still not recorded.** The owner wrote: "You have a standing approved until
  hermes is fully in place." The two questions on scope and end condition are still unanswered. Ask
  them again, then copy the words to `OWNER_CONSOLE.md` (ADR-0131 D3).
- **New secret:** `ES_FILEBEAT_HERMES_PASSWORD` is in `pass seshat/` and `.env`, with a
  `seshat-config` commit `d8ec029`.
- **Grafana API read from the host:** use
  `docker exec cloud-sim-grafana wget` with basic auth built by `base64 -w0`. BusyBox wraps the
  output at 76 characters, and the wrapped header gives a 400.
- **CodeQL alert dismissal needs the owner.** The VPS token gets 403. The owner dismissed alert 34
  ("Used in tests") in the web page.
- **Carried, still open:** the older Awaiting Deploy tickets (FRE-1824, FRE-1831, FRE-1821, FRE-1803
  and older), FRE-1851, adjudication of FRE-1620 and FRE-1763, the owner decisions on FRE-1838 and
  Unsloth fine-tuning, the dead `ES_HOST` line in `.env`, and the Caddy `X-Forwarded-Host` bug at
  `config/cloud-sim/Caddyfile` lines 24 and 221 (no ticket).
- **Local `main` is ahead of `origin`** by LAST_SESSION commits only. A bare `git push` to main is
  blocked by a hook. Push them through a docs PR.
