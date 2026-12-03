# Lifecycle rules

The shared rules of the build process. The `master` skill holds the steps, and
`.claude/agents/builder.md` holds the rules of a worker. Coding standards are in `.claude/CLAUDE.md`.

The owner set this process on 2026-12-03 (FRE-1798). It replaced the dispatch system and the
permanent build, ADR and explore sessions.

## Roles

- **The owner** decides what to build, approves features and architecture, and gives the go for the
  actions that the trust ladder keeps.
- **Master** is the one permanent session. It writes tickets, starts and resumes workers, reviews,
  merges, deploys, verifies and closes tickets. Only master changes ticket states, labels and
  relations. The owner can change them at any time.
- **A worker** (`builder`) builds one ticket in its own worktree, opens one PR and ends.
- **Dependabot:** analyze only, and never push to its branch. Merge a green patch or minor update. A
  major update or a red check goes to the owner.

## Tickets

- Build only `Approved` tickets. Master can approve bugfix, docs, config and test-only work, and
  reports it after (trust ladder).
- States: `Needs Approval` → `Approved` → `In Progress` (a worker or master has it) →
  `Awaiting Deploy` (merged) → `Done`. `Verify Failed` means that the check after the deploy failed.
  `Backlog` holds notes, and `Parked` holds work that the owner put on hold.
- Each ticket has acceptance criteria that can fail, and that its own change can prove.
- Fix small things in the current PR. File a ticket only for separate work that someone will
  plausibly do soon.
- **Done = merged, deployed and verified live.** The close comment has the PR, the merge SHA, the
  deploy and who approved it, and what was checked with the observed result. Linear rejects some
  code blocks, so use prose and links.

## Deploy

**Authority is in the trust ladder** (`docs/plans/OWNER_CONSOLE.md`). A grant exists only if the
ladder records it, and the ladder wins on a conflict.

- Reversible classes: PWA-only rebuild · additive ES template (no type change) · Grafana dashboard
  import.
- Everything else: `seshat-gateway` rebuild · ES type change or reindex · Postgres schema or
  migration · cost, budget or governance. If you are not sure, use the stricter class.
- Only master deploys. `main` takes PRs only, with green required checks.

## Owner console

`docs/plans/OWNER_CONSOLE.md` is in the owner's voice: the directives and the trust ladder. Master
adds a directive word for word with its date, and removes one only when its stated condition is met.
`docs/plans/LAST_SESSION.md` holds what the last session knew and no other source holds. Both have a
size limit. If one is over its limit, tell the owner.

## Stop and ask the owner

- The ticket is not `Approved`, and it is outside master's own grant.
- The change would delete or hide stored data. Give the row count first.
- The deploy worked, but the live check gives the wrong result.
- The same error comes back after three attempts.

## Paid runs (owner, 2026-10-21)

A paid run is any eval, probe or fixture recording that calls a paid API (model, search, rerank).

- Before the run, post a preflight on the ticket: the environment, a 1-to-2 item trace, and the
  projected calls, time and cost.
- The preflight asks the owner if every paid API that the run calls has room for the projected
  calls with margin, by prepaid credit or by monthly limit. A rate-limit header does not answer
  this. A run that could use up credit that production shares does not start. Record only that the
  owner confirmed room, with the date. Never store a balance, a limit, a recharge setting, a card
  or an account name on a ticket, in the repo, in memory or in a log (owner, 2026-11-05).
- If the ticket or the preflight says that the run waits for the owner's go, the run starts only
  after that go is recorded on the ticket, quoted and dated. A go given in a seat session is
  recorded on the ticket first.
- Stop the run and tell master if the spend reaches 1.5 times the projection, or if a vendor
  returns a credit or quota error.

Origin: FRE-1641 run r1 (2026-10-21) started without a recorded go and used up the Exa and Brave
credit that production web search shares.

## Implementation Plan Naming Convention

**One canonical location:** `docs/superpowers/plans/YYYY-MM-DD-fre-XXX-<slug>.md`

**Never write to** `/plans/` (Claude Code scratch dir, gitignored) or `docs/plans/` (project-level docs only).

## Pre-Merge Checklist

- [ ] Issue is `Approved` in Linear
- [ ] Type hints on all public APIs
- [ ] Google-style docstrings on public classes/functions
- [ ] No `print()`, `os.getenv()`, bare `except:`
- [ ] `trace_id` in all structlog calls
- [ ] `make test` passes
- [ ] `make mypy` passes
- [ ] `make ruff-check` + `make ruff-format` clean
- [ ] Files placed per file organization rules (`.claude/CLAUDE.md` §2)
- [ ] ADRs/specs linked in commit message and PR
- [ ] Every pytest call held the shared lock (`flock /tmp/seshat-pytest.lock`)
- [ ] New tools use Tier 1/2; Tier 3 (MCP) requires ADR justification
- [ ] **PWA changes**: `cd seshat-pwa && npm run lint` exits 0 (mirrors backend `ruff-check`; FRE-395)
