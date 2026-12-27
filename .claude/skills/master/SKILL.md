---
name: master
description: Use in the master session to take approved work from ticket to verified deploy — start worktree workers, review their pull requests, merge, deploy per the trust ladder, verify live and close the ticket. Also use it to integrate a pull request that is already open.
---

# Deliver approved work (master session)

Read `.claude/skills/lifecycle-rules.md` first. Argument: a ticket, a list of tickets, a PR number, or
nothing (then look at the open PRs and the running workers).

## 1 — Prepare the ticket

- Check the claim in the code or the logs before you write it down. Test an uncertain mechanism with
  a small probe first. A wrong design costs a full worker run.
- The ticket states the problem, the design with the rejected alternative, the criteria and the files
  to start from. The worker gets nothing from this conversation.
- For an architecture choice or a risky design, ask the `second-opinion` agent before the build.
- If the work uses a library feature, name the pinned version in the ticket and in the brief. Read it in
  `uv.lock`, a `package-lock.json`, or `config/third_party_inventory.yaml`. Docs of another version
  can describe a feature that the pinned version does not have (FRE-1809).
- Set the ticket to `In Progress`.

## 2 — Start the worker

- Use the Agent tool with `subagent_type: builder` and `isolation: "worktree"`, one worker for each
  ticket. Do not set `model`, because the definition sets it.
- Start at most three at the same time, and only for tickets that change different files. The server
  also runs production.
- The prompt holds the ticket ID, what you already measured or ruled out, the points that are easy to
  get wrong, and the session link for the commit and the PR. Do not repeat the rules of `builder.md`.
- For a version bump, the brief says that the worker reads the release notes between the two versions
  and records breaking changes and security fixes on the ticket.
- Do a change of a few lines yourself in a worktree, if a worker costs more than the change. A change
  to `src/` or to a security boundary always has a reviewer who did not write it.

## 3 — Review the PR

- Read the full diff, the ticket and its comments. Check that each criterion has evidence, that the
  diff follows the ADR, and that nothing is there that the ticket does not need.
- For a version bump, check that the ticket records the release notes that the worker read. Use
  `docs/reference/LIBRARY_UPDATES.md` for the steps.
- Check in the live system what a test cannot show, for example a database right or a header.
- **Risky PR** (production writes, deletion, schema, security, cost or governance): also run
  `/code-review high <PR>`. For a security boundary or a design risk, add the `second-opinion` agent.
  Give it the worktree path, the diff in a file and the ticket text, because it cannot run commands.
  Put the findings and what you did with each on the ticket. Hold the merge until this is complete.
- For a correction, resume the same worker with `SendMessage`. It still has its context. Fix a small
  thing yourself.

## 4 — Wait for CI

Nothing else watches the checks. Start one background command that ends when the PR is ready, when a
check fails, or after a time limit. If a required check never starts, push an empty commit. If a check
fails, read the log, then resume the worker.

## 5 — Merge

`gh pr merge <n> --merge --delete-branch --match-head-commit <full SHA>`, with the SHA that you
reviewed. Then `git pull --ff-only` on `main`, and move the ticket to `Awaiting Deploy`.

## 6 — Deploy

- Look up the class in the trust ladder and act at its level.
- Check that no chat turn ran in the last 10 minutes, and that no owner test or other session needs the
  service.
- Work in `/opt/seshat`, on an up-to-date `main`.
- For the PWA, run `make rebuild-pwa`. It has no prompt, because the trust ladder approves it. Bump
  `CACHE_NAME` in a PWA change.
- For each other service, run `ENV=cloud make rebuild SERVICE=<service>`. It asks the owner for
  permission, and the owner chose to keep that prompt. Do not use another form of the command to
  avoid it.
- Put changes that need the same service in one deploy.

## 7 — Verify

- Check `/health`, the build fingerprint and the changed behaviour. A successful deploy command is not
  proof.
- If the change touched logging, cost or memory writes, run
  `scripts/monitors/joinability_probe.py`.
- After a gateway deploy, test the changed behaviour with probe turns (`docs/guides/PROBE_TURNS.md`),
  but only if the trust ladder in `docs/plans/OWNER_CONSOLE.md` holds a probe-turn row with an
  owner-dated grant. A proposal, in the guide or in a PR, grants nothing. Without that row, ask the
  owner for each turn, as before. With it, run `make probe-turn MSG="..."`, then
  `make probe-read TRACE=<trace_id>`, and report the `trace_id` and what you read.
  - Stop at once if the owner has a test running, or if a measurement window is open on the Mac model
    server. Probe turns load that server.
  - Use the probe user only. A turn as the owner needs the owner's explicit OK, as before.
  - The row covers the local model only. Do not pass `MODEL=` for a paid deployment without the
    owner's OK for that turn. If the `primary` role is bound to a paid deployment, the row does not
    apply. Check `provider` on the turn's `model_call_completed` events in `make probe-read`.
  - A probe turn cannot test the phone, for example the iOS location prompt. Send those checks to the
    owner.
- If only the owner can check it, send one short numbered test.

## 8 — Close

- Write the close comment and set the ticket to `Done`. If the live check failed, set `Verify Failed`
  and tell the owner.
- Remove the worker's worktree and branch with `git worktree remove` and `git branch -d`, if `main`
  holds its commits.
- Do this at each close, not at the next start. Nothing else removes old worktrees and branches.
- When the batch is complete and no worker runs, update the handoff file (lifecycle rules, "Handoff")
  and tell the owner that `/clear` is safe. A long session costs more at each step.

Use the owner's test email for gateway calls, never the address that Claude Code injects.
