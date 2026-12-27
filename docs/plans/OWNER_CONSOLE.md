# Owner Console

> **Authorship contract (ADR-0131 D2) — the owner writes; master transcribes and retires.** Master may
> append a directive the owner gave conversationally, **verbatim, attributed and dated**, and may delete
> one **only when its stated retirement condition is met, citing that condition in the commit**. Master
> never authors content here. Only the owner moves a ladder row.
> **Size bound: 60 lines.** Exceeding it is a contract violation to **surface to the owner** — never a
> compaction chore. This file has no growth engine by construction; if it grows, the contract broke.
> Nothing with an authoritative home elsewhere belongs here (D1): derived state → the dispatch resolver,
> Linear, git, the health probe; analysis and findings → a ticket or a research document.

**Record schemas (ADR-0131 AC-4).**
Directive — `- [YYYY-MM-DD · owner | relayed <session-date>] <text> · Retires: <event>`, where
`<event>` is **objectively decidable** (a merge, a date, a deploy, a measured threshold).
"When no longer needed" is not a retirement condition and the directive is refused.
Ladder row — class · level · dated grant · promotes-when · demotes-when.

## Objectives

Approved by the owner on 2026-12-27: "All approved". Number 2 is in the owner's own words. Retires: an
owner directive replaces the list.

1. The owner writes the autobiography outline with Seshat. Met when: the outline exists by a date that the owner sets.
2. "New Ideas or Problems Encountered and often one comes from the other". Met when: each new ticket names the owner's idea or the problem.
3. At most 5 tickets wait for a check by the owner. Met when: the Linear count is 5 or fewer.
4. The owner never repeats an instruction to master. Met when: the weekly count of repeats is zero.
5. The rules do not grow. Met when: the memory index is below 12 KB, and this console is within its limit.

## Trust ladder — the single source of standing authority (D3)

A grant exists **iff** this table records it. Skills and lifecycle-rules describe *mechanics*; they no
longer *grant* authority. Levels: `ask-first` → `do-and-report` → `standing-approved`.

| Action class | Level | Granted | Promotes when | Demotes when |
|---|---|---|---|---|
| **Deploy — reversible classes**: PWA-only rebuild · additive ES template (no type change) · Kibana dashboard import | `standing-approved` | 2026-06-26 · owner | — (top of ladder) | a standing-class deploy causes an incident |
| **Deploy — everything else**: `seshat-gateway` rebuild · ES type-change or reindex · Postgres schema/migration · cost, budget or governance | `do-and-report` | 2026-08-06 · owner (scoped) · widened to do-and-report globally 2026-08-18 · owner (process streamline) | a sustained incident-free record, owner's call | a deploy causes an incident |
| **Ticket approval — Tier-3 / mechanical**: bugfix · docs · config · test-only (never features or architecture) | `do-and-report` — master may approve + dispatch directly, reporting after | 2026-08-18 · owner (process streamline) | — | a self-approved ticket turns out to be feature/architecture scope, or causes rework |
| **Observe the other sessions** — read seat panes, worktrees and dispatch state | `standing-approved` | 2026-08-06 · owner | — (top of ladder) | observation is used to actuate a seat outside the dispatch contract |
| **On-merge board transition** — merged ticket → `Awaiting Deploy` | `standing-approved` | 2026-07-31 · owner | — (top of ladder) | a transition is missed and the board drifts |
| **Merge to `main`** | `standing-approved` | 2026-07-31 · owner | — (top of ladder) | a merge lands that the gate should have bounced |
| **Probe turns on the local model** — as the probe user (FRE-1886/1887), through `make probe-turn`, `make probe-read` and `make probe-browser` (the real PWA in a headless browser, FRE-1919). A probe turn on a paid model, or any turn as the owner, is not in this row | `standing-approved` | 2026-12-20 · owner: "You may freely run probe to the local model as you need." · 2026-12-20 · owner: "Tests that use the local model with websearch are approved." (`web_search` bills outside the cost gate) · 2026-12-22 · owner: "1 yes", to the question whether master may add the browser check to this row | — (top of ladder) | a probe turn reaches the owner's data, or runs while the owner tests or a measurement window is open on the Mac model server |
| **Console write** | `do-and-report` — transcription and mechanical retirement **only**; **authoring is forbidden at every level** | 2026-07-31 · owner | — (authoring never promotes) | master authors, or retires without a met condition |

## Standing directives

- [2026-07-31 · relayed 2026-07-31 (FRE-1085 migration)] Then, in order: telemetry residuals (FRE-983, ES lifecycle, parked mid-phase) · Configuration Management · Linear async feedback · Seshat Inference. · Retires: all four reach Done in Linear
- [2026-08-06 · owner | relayed 2026-08-06] "Observability project is what we are going to address after the VPS project is reduced to its natural smallest size." · Retires: the Observability Foundation project reaches Done in Linear
- [2026-07-31 · relayed 2026-07-31 (FRE-1085 migration)] Personal data is already committed to the public repo; the owner sets the redaction scope — redaction alone leaves it in git history. · Retires: a Linear ticket recording the redaction scope reaches Approved
- [2026-07-31 · relayed 2026-07-31 (FRE-1085 migration)] Master-authored changes to `src/` or a security boundary have no independent gate — route them through a build seat. · Retires: a merged PR adds an independent gate for master-authored `src` changes
- [2026-08-31 · owner | relayed 2026-08-31] "Waive unless seriously necessary" — on an `escalated` diff class, master merges without asking, and brings one to the owner only where master judges an owner `/code-review ultra` seriously necessary. · Retires: an escalated diff merged under this directive causes an incident
- [2026-11-04 · owner | relayed 2026-11-05] "i can't run it. you will need to use a Claude Code review" — an `escalated` diff no longer goes to the owner for ultra, which replaces the owner step in the 2026-08-31 line above. The working seat runs `/code-review high <PR>` and posts the result on the ticket, and master holds the merge until that comment arrives. · Retires: an owner directive replaces it
- [2026-10-21 · owner | relayed 2026-10-21] "1 and 2 yes": a paid run that waits for the owner's go starts only after that go is recorded on the ticket, and every paid preflight checks vendor credit against the projected calls (after FRE-1641 run r1 used up the shared Exa and Brave credit). The mechanics are in `.claude/skills/lifecycle-rules.md` § Paid runs. · Retires: an owner directive replaces it
- [2026-12-03 · owner | relayed 2026-12-03] "you master directly manage ephemeral sessions/worktrees that complete the streams you manage directly. Almost what we do now, but remove the cc-*build sessions. You create as many worktrees sessions as you deem necessary and you manage them directly." (FRE-1798) · Retires: an owner directive replaces it
- [2026-12-15 · owner | relayed 2026-12-15] "your recommendations are approved until hermes has been fully deployed per the install/strategy document.  It still needs access to the other models - just like seshat." (the document "Seshat and Hermes: strategy"; the models are FRE-1845) · Retires: the last roadmap phase of that document reaches Done in Linear
