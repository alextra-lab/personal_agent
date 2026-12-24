# ADR-0159: A Development Agent for Seshat — OpenCode in a Sandbox, Private Git Projects, Delivery Through the Artifact Path

**Status:** Accepted — 2026-12-05 (owner: "Accepted an approuved"), with Amendment 1. Proposed 2026-10-24. The design was built and run in production before this status line changed. Amendment 2 (Rust and Go programs, FRE-1954) is Accepted since 2026-12-23 (owner: "Yes all three").
**Date:** 2026-10-24
**Deciders:** Project owner (design decisions recorded on FRE-1679, 2026-10-24), adr seat (Opus)
**Tags:** delegation, coding-agent, sandbox, artifacts, cost, governance
**Supersedes:** ADR-0050 D4 and D6 (outbound delegation and its adapters). ADR-0050 D1–D3 and D5 are not changed by this ADR.

---

## Context

### The case that started it

Trace 8e60be11 (session afe4d1cd, 2026-10-24) had three turns about one interactive page.

- Turn 1 asked for a page. `artifact_draft` sent the plan to the builder (Sonnet 5, 32,768-token ceiling), and the builder made the page.
- Turn 2 said that the widgets did not work. Turn 3 asked Seshat to test, fix and improve the page.
- `artifact_draft` takes only a plan and builds a new page (ADR-0077 D1). No path gives the builder an existing page to fix. So the local primary (12,288-token output limit) wrote the whole page itself.
- Turn 3 ran 23 minutes. Its last call stopped at the output limit inside one tool call. No answer reached the owner.

A development harness works in a loop that neither path has: write, open in a headless browser, operate the widgets, read the errors, fix. That loop is what turn 3 asked for.

### The owner's request

The owner asked for this discussion on 2026-10-24 (FRE-1679), in these words:

> "Is it time to build the agent to agent functionality. What if: a request to build gets delegated to claude code, or even Opencode running on the vps? It builds the artifact - full on dev performed by a harness built for development - which then places the artifact in our s3 storage. We could consider using private git repos for the remote developer agent."

> "The dev agent would be configured to create private git projects. This could open a world of possibilities"

### What exists today (verified on `main` 7b9bbd87)

| Item | State | Where |
|---|---|---|
| Outbound delegation design | ADR-0050 D4 and D6, Accepted 2026-04-13. Not wired. | `docs/architecture_decisions/ADR-0050-remote-agent-harness-integration.md` |
| Delegation adapters | `ClaudeCodeAdapter` runs `claude --print <task>` with no workspace and no file return. It cuts the result to 500 characters. It passes `--mcp-server`, which is not a Claude Code flag. No code path calls any adapter. | `src/personal_agent/delegation/adapters/` |
| Delegation contract | `DelegationExecutorProtocol` (`delegate`, `available`) | `src/personal_agent/delegation/protocols.py` |
| Gateway DELEGATE route | Chosen by intent class, off by `delegation_enabled=False` | `request_gateway/decomposition.py:176`, `orchestrator/executor.py:5731` |
| Sandbox pattern | `run_python` starts a sibling container through the Docker socket: non-root, read-only root, `--cap-drop ALL`, `--network=none` by default | `tools/primitives/sandbox.py:178-217`, `docker-compose.cloud.yml:381` |
| The network that `run_python(network=true)` joins | `cloud-sim`, a plain bridge with internet egress. Every data store is on it. `caddy:8601` on it reads every user's artifact by UUID. | `docker-compose.cloud.yml:662-669`, `config/cloud-sim/Caddyfile:325-331` |
| Egress control for containers | None | — |
| Artifact write path | `artifact_write_executor(slug, content_type, content, title, summary, tags, ctx)`. It needs `ctx.user_id`. It generates a new UUID and uploads to R2 before it inserts the row. The `artifacts` table has no metadata, version or parent column. The size cap is 5 MB. | `tools/artifact_tools.py:418-641`, `docker/postgres/init.sql:437-454` |
| Artifact read path | `artifact_read_executor` returns content inline only up to 256 KB. A larger page needs an owner-scoped row lookup and `R2ArtifactStore.get`. | `tools/artifact_tools.py:727-888`, `storage/artifact_store.py:222` |
| Production artifact CSP | Lives in the Cloudflare Worker (`personal_agent_secrets`). The in-repo mirror is `expected_csp_directives()`. A Playwright server serves pages with the same directives from a generated manifest, with the artifact origin rebound to localhost. `make verify-envelope` catches drift between the mirror and the Worker. | `observability/artifact_envelope/spec.py:24-56`, `scripts/build_e2e_artifact_fixtures.py:106-123`, `e2e/artifact-lib/csp-server.ts` |
| Approval card | A tool on `ask` shows a PWA card. Deny, timeout and a lost connection all refuse. An explicit `ask` rule offers "allow once" only. The production flag `AGENT_APPROVAL_UI_ENABLED` is true. The request is persisted as a session event. The decision comes back through an in-memory waiter and is only logged. | ADR-0063 Amendment A, ADR-0156 D8, `tools/executor.py:266-580`, `transport/agui/transport.py:915-1000` |
| Cost gate | `CostGate.reserve/commit/refund` by budget role and window. Windows are daily and weekly only. A reservation expires after 180 seconds. `task_id` on a reservation is audit data and keys no counter. No per-job and no monthly cap exists. `api_costs` has no job column, and a row is written only for a positive cost. | `cost_gate/gate.py:54-354`, `cost_gate/types.py:24-28`, `llm_client/litellm_client.py:1781`, `docker/postgres/init.sql:108-122` |
| OpenAI-compatible endpoint for paid models | None. LiteLLM runs in-process only. | `service/app.py` |
| Work that outlives a turn | No job mechanism. `_push_event(event, session_id)` persists an event to `session_events` and puts it on the calling process's local queue. So it reaches a connected client only when the gateway process itself calls it. A reconnecting client replays persisted events. | `transport/agui/transport.py:107-160` |

ADR-0095 has "delegation boundary" in its title, but it is about the model that a sub-agent runs on. This ADR does not touch it.

### Measured headroom on the VPS (2026-10-24)

| Resource | State |
|---|---|
| CPU | 8 vCPU, load average 1.3 |
| RAM | 22 GiB, 6.8 GiB available, no swap. About 4.3 GB goes to idle test and eval stacks, two with no memory cap. |
| Disk | 197 GB, 84% used. Docker can reclaim about 88 GB (62.9 GB build cache, 25.6 GB unused images). |

The model runs at the vendor, so a job uses the VPS for OpenCode, a headless Chromium and package installs. A memory cap is required, because with no swap a job with no cap can wake the OOM killer on production containers.

---

## Decision

This ADR gives Seshat a development agent. Seshat hands it a build or a fix. The agent works in its own git repo and tests the page in a browser. Seshat checks the result and publishes it through the existing artifact path.

### The parts, and who does what

| Part | Where it runs | What it does | What it holds |
|---|---|---|---|
| **Gateway** (exists) | `cloud-sim` | Creates the job after approval. Runs the job supervisor. Starts and removes the agent, handoff and check containers through the Docker socket it already holds. Owns the GitHub App and is the only party that writes to GitHub. Imports, checks and publishes pages. Pushes job events to the session. | What it holds today, plus the GitHub App private key |
| **Broker** (new) | `cloud-sim` and `dev-agent` | Model route for the agent (D5). Control relay from the gateway to the job's OpenCode server (D4). Nothing else. | The Scaleway key, a restricted database role, the control secret. No Docker socket. |
| **Egress proxy** (new) | `dev-agent` and an external network | Forwards only to the allowlist of D4 | Nothing |
| **Agent container** (new, one per job) | `dev-agent` only | Runs OpenCode on the job | The job's two credentials (D6). No GitHub credential. |
| **Handoff container** (new, one per job) | No network | Bundles the agent's commits from the workspace (D8.8) | Nothing |
| **Check container** (new, one per check) | No network | Runs the publish check (D7) | Nothing |

### D1 — Scope of v0

1. v0 does one kind of job: **build or fix an interactive artifact**. A job has one of two modes, `build` or `fix`.
2. v0 delivers one sealed HTML page per job through the artifact path, under the ADR-0089 sealed box.
3. The job contract keeps larger outputs possible (owner's choice). The agent writes its deliverable into a **build-output folder**, `dist/`, in the repo. v0 publishes `dist/index.html` only. A later ADR decides where multi-file outputs are hosted. It does not need a new contract.
4. Other development work (scripts, services, tools for Seshat) is out of scope for v0.

### D2 — The harness is OpenCode, behind the existing delegation contract

1. The harness is **OpenCode 2.x**, pinned to one version in the agent image. Owner's reason: it keeps Seshat's models separate from the owner's own coding agent (Claude Code), and it teaches us a second harness.
2. A new adapter, `OpenCodeAdapter`, implements `DelegationExecutorProtocol`. The protocol stays. The three unused adapters (`claude_code.py`, `codex.py`, `generic_mcp.py`) are deleted. A later adapter can still be added behind the same protocol.
3. The adapter drives OpenCode through its HTTP server (`opencode serve`), through the broker's control relay. It follows progress on the server's event stream.
4. Every job runs with an explicit OpenCode permission file. OpenCode asks a client when no rule matches, and a headless job has no client to answer, so every action needs a rule. The file allows reads, edits and shell in the workspace. It denies external directories, web search and web fetch.
5. **The permission file is defense in depth, not the boundary.** The agent has a shell, so the permission file cannot stop a read outside the workspace. The container (D3) is the boundary.
6. Each repo carries an `AGENTS.md` that states the test loop and the test contract (D7).

### D3 — Placement: a fresh container for each job, a separate VPS if the evaluation shows value

1. The gateway starts **one agent container for each job** and removes it at the job's end state. No process, file, OpenCode session or cache survives from one job to the next.
2. The gateway starts it the same way `run_python` starts its sandbox, but on the `dev-agent` network. Only one job runs at a time (D9).
3. The container boundary:
   - non-root user, `--cap-drop ALL`, `no-new-privileges`, a process limit, memory cap 3 GB, 2 CPUs.
   - read-only root filesystem.
   - writable paths: a new workspace volume for this job, a `tmpfs` for `/tmp`, and a `tmpfs` for OpenCode's state.
   - read-only mount: the pinned toolkit (`/lib/`, ADR-0089 Addendum A), verified against its digest.
   - no other mount, no Docker socket, no host path.
   - environment: the two job credentials of D6, the proxy variables, and a fixed list of non-secret runtime variables (`PATH`, `HOME`, `LANG`, `TZ`, `NODE_ENV`, the OpenCode config path), declared in the launcher. Nothing is inherited from the gateway.
4. The gateway deletes the workspace volume at every end state.
5. Seshat talks to OpenCode only over HTTP, and it starts the container through one launcher interface. A move to a separate VPS replaces the launcher and the base URLs, not the job logic. The decision to move belongs to the owner, with the evaluation of D11 as input.

### D4 — Network isolation

1. The agent container is **not** on `cloud-sim`. It is on a new Docker network, `dev-agent`, with `internal: true`. That network has no route to the internet, to the data stores, to Caddy or to the gateway.
2. Two other containers join `dev-agent`. No other container joins it.
3. **The broker** runs two separate listeners, each bound to one interface address, never to `0.0.0.0`:
   - on `dev-agent`: the model route of D5 only, authenticated by the job token.
   - on `cloud-sim`: the control API, authenticated by a secret that only the gateway holds.
   The control API relays requests to the OpenCode server of the current job's container only. The broker forwards nothing else, and it has no general proxy function.
4. The broker runs with an explicit environment allowlist: the Scaleway key, a restricted database role, and the control secret. The role can read and write only the cost-gate tables, the job token table and the spend tables of D5, and `api_costs`. It has no access to `dev_jobs`, `artifacts` or any other table.
   **Amendment (FRE-1831):** the broker also reaches Elasticsearch on `cloud-sim`, for telemetry only (`AGENT_ELASTICSEARCH_URL`). It ships an exact list of event names, each with ids and numbers and no exception text, and it never reads from Elasticsearch.
5. **The egress proxy** also joins an external network. It allows only `registry.npmjs.org`, by host name. It refuses IP literals, other ports and other hosts. npm uses it through `HTTPS_PROXY`. The agent needs no GitHub access, because the gateway places the repo in the workspace and takes the commits out (D8).

### D5 — Model access through a metering route that Seshat owns

1. The agent holds **no model vendor key**. Its only model endpoint is the broker's OpenAI-compatible route. The route supports streaming.
2. The broker dispatches each call through `LiteLLMClient` with the egress guard, as ADR-0141 D1 and D2 require for every LLM call. Scaleway gets a catalog entry and a guard allowlist entry like any other provider.
3. The broker holds the Scaleway key. It is an application credential under ADR-0132 D2, so it stays in a Seshat service and never moves to the environment layer or to the agent.
4. Each request carries the **job token** (D6). The broker checks it against a **job token table** that the gateway writes: token hash, job id, model, status, expiry, stop reason. The broker accepts a token only while its status is `active`, before its expiry, and only for its model. The gateway sets the status to `revoked` at every end state.
5. **The caps are atomic counters that Seshat owns, not the cost gate's windows.** Two counters exist:
   - one row per job, with committed and reserved spend.
   - one row per UTC calendar month for the `dev_agent` role, with committed and reserved spend.
6. Before each call, the broker reserves the call's worst-case cost on both rows in one database transaction, with row locks. Worst case means the counted prompt tokens and the requested output tokens at list price. The transaction refuses the call if the reservation takes either row past its cap: **€2 for the job, €30 for the month**. Parallel calls therefore cannot pass a cap together.
7. These reservations have no time limit. A reservation is released only when its call settles.
8. After each call, the broker settles the reservation with the cost from the provider's reported usage. If the usage is missing or the cost cannot be computed, the broker keeps the worst-case reservation as spent. In the same transaction it sets the job token's status to `stopped` with the stop reason `cost_unknown`. A refusal at a cap sets `stopped` with `cap_reached` the same way. The supervisor reads the token row on each lease renewal, and it ends the job with that reason.
9. The broker writes one row per call to a new table, `dev_job_calls`: job id, model, tokens, reservation, settled cost, status. This table is the per-job ledger. Each job also runs under its own trace id, so the `api_costs` rows that `LiteLLMClient` writes join to the job by trace id.
10. The broker also reserves each call on the cost gate under a new budget role, `dev_agent`, so the global daily and weekly caps of ADR-0065 also count this spend. A cost-gate reservation expires after 180 seconds. So the broker ends every model call at **150 seconds** and clamps the output tokens that a call can request. A call that reaches 150 seconds is settled at its worst-case reservation, on the cost gate and on the job and month counters, before the 180-second expiry. No cost-gate reservation of this role can expire during a live call.
11. `CostGate.commit()` and its reaper find the counters from the window that is current at settle time, not at reserve time (`cost_gate/gate.py:312`, `:410`). A call that crosses a daily or weekly window boundary therefore settles against the wrong counter. So the broker starts no call in the 150 seconds before a cost-gate window boundary. It holds the call until the boundary passes. The general defect, which affects every role, is a separate ticket.
12. The limits are the owner's numbers (FRE-1679, 2026-10-24). They are configured as their equivalents in the ledger currency (USD), with the conversion factor stated in config.
13. Vendor and models (owner's choice): **Scaleway Generative APIs**, Paris. The default model is `deepseek-v4.1-flash`, which has vision and a cached-input price. The alternatives are `glm-5.3` and `qwen3.8-27b`. The model is a configuration value, not a tool argument. The Scaleway console marked all three as PREVIEW on 2026-10-24, so the job record stores the model id.

### D6 — The credentials in the agent container

The container holds exactly two credentials. The model can read both through its shell, so each one grants only what this job may do anyway:

| Credential | What it grants | Lifetime |
|---|---|---|
| Job token | The broker's model route, for this job and its model, inside the caps of D5 | Revoked at the job's end state |
| OpenCode server password | Access to this job's own OpenCode server. It is endpoint authentication, not a secret from the agent. | New for each job |

The container holds no GitHub token, no Scaleway key, no Anthropic key, no R2 credential, no database URL and no `.env`.

### D7 — The test loop and the publish check

1. The agent image contains headless Chromium, Playwright and the CSP test server from `e2e/artifact-lib/`. That server sends the production CSP directives from the generated manifest, with the origin rebound to localhost.
2. `AGENTS.md` requires the loop: open the page, operate every widget, read console errors and CSP violations, fix, repeat. It also requires the **test contract**: the repo holds at least one Playwright test in `tests/` that operates the page's controls and asserts their effect.
3. Before Seshat publishes, the gateway runs the **publish check** in a check container. The model does not control the check. The repo's tests are code that the model wrote, so the check container has the same kind of boundary as the agent container:
   - no network, non-root user, `--cap-drop ALL`, `no-new-privileges`, read-only root.
   - memory cap 2 GB, 1 CPU, a process limit, and a wall-clock limit of 5 minutes.
   - read-only inputs: the `dist/` and `tests/` folders exported by the gateway from the result commit, and the pinned toolkit.
   - one bounded `tmpfs` for writable scratch.
4. The check has three steps. All three must pass:
   - **Load:** the page loads under the CSP with zero console errors, zero page errors and zero CSP violations.
   - **Generic interaction:** a script that Seshat owns clicks every button, changes every input, select, checkbox and range, and then requires zero new errors and zero CSP violations.
   - **Repo tests:** the repo's tests run and pass. A repo with no test fails this step.
5. The check stores its result on the job: pass or fail per step, the console and CSP messages, and the digests of the check image, the toolkit and the CSP manifest.
6. A page that fails the check is not published. The job ends as `failed_check`, and the job card shows the repo link and the check result.
7. A page that passes is published directly, with no owner approval step (owner's choice for v0).

### D8 — Private git projects and the handoff of the result

1. The owner creates a new private GitHub organization, separate from `alextra-lab`, and a GitHub App installed only on that organization.
2. The gateway holds the App's private key and is the only party that writes to GitHub. It creates each repo as private. **The agent never holds a GitHub credential and never reaches GitHub.** A repo-scoped token cannot be limited to one branch, and branch rules on private repos need a paid GitHub plan. So the agent gets no token at all.
3. Repo name: `<type>-<name>-<8 hex of the job id>` (amended 2026-12-06, FRE-1828; the first text was `<artifact-slug>-<short-job-id>`). `type` is what the repo contains, not its language: `page` (one web page), `app` (a larger program with its own interface or service), `script` (a command-line tool or an automation) or `lib` (code that other code imports). It is separate from the job's `kind` (A3.1), which selects the check. `name` is 2 to 5 words of `a-z0-9` joined by single hyphens, at most 40 characters. The model proposes `type` and `name` as arguments of `start_dev_job`. The gateway checks them before the card, mints the job id there, and adds `job_id` and `repo` to the card's arguments, so the card shows the final repo name and the approval hash covers it. The executor takes the job id and the repo from the approved card and refuses a card whose repo does not match its own id, type and name. `dev_jobs.planned_repo` (migration 0047) holds the name until `prepare` creates the repo and stores it in `dev_jobs.repo`. The GitHub description of the repo holds the first line of the task, the job id and the date. A fix of a page that a job built keeps the repo of that job. Repos are kept until the owner deletes one (amended 2026-12-24, FRE-1976; see the status update of that date). Nothing else deletes a repo.
4. Before the agent container starts, the gateway clones the repo at the base commit into the job's workspace volume, on a branch `job/<job-id>`. The agent commits there. Nothing that the agent does in the workspace reaches GitHub until the handoff.
5. **Build mode** creates the repo from a template that holds `AGENTS.md`, the test setup and an empty `dist/`. The template commit is the base commit.
6. **Fix mode, page built by the agent:** the job continues that page's repo (owner's choice). The base commit is the result commit of the job that built the page. The gateway finds both through `dev_jobs`.
7. **Fix mode, page not built by the agent:** the gateway looks up the artifact row by id **and** by the requesting user, and requires `type='artifact'`, an HTML content type and `upload_pending=false`. It refuses any other row. It reads the page with `R2ArtifactStore.get`, up to the 5 MB artifact cap. It creates a new repo from the template and commits the page as `dist/index.html`. That commit is the base commit.
8. **The handoff.** When OpenCode reports the session done, or at the time limit, the gateway does these steps in order:
   1. It revokes the job token and stops the agent container. From here the agent can change nothing.
   2. It starts a handoff container with no network and the same limits as the check container. The container mounts the workspace read-only, with git hooks and repo-local config disabled. It writes a `git bundle` of `job/<job-id>` to an output folder. The workspace is untrusted, so the gateway never runs git on it directly.
   3. The gateway fetches the bundle into its own clean mirror of the repo. It requires that the bundled head descends from the base commit, and that `dist/index.html` exists and is at most 5 MB.
   4. It pushes the head to `job/<job-id>` on GitHub with its own token, and stores the head as the job's result commit.
9. After a successful publish, the gateway moves the repo's `main` to the result commit, by fast-forward only. A fix can start from an older version of a page, while `main` already holds a later fix. Then the result does not descend from `main`. In that case `main` stays where it is, the result stays on `job/<job-id>`, and the page is still published. The job card says that `main` did not move.

### D9 — The job record, the supervisor and delivery

1. A new Postgres table, `dev_jobs`, holds one row per job. Columns: id, user id, session id, job trace id, approval request id (unique), mode, task text, source artifact id, repo, base commit, result commit, preallocated result artifact id, model id, state, spend, check result, lease owner, lease expiry, start and end times, failure reason.
2. Job states: `queued`, `running`, `checking`, `delivering`, `succeeded`, `failed`, `failed_check`, `cap_reached`, `cost_unknown`, `timed_out`, `cancelled`.
3. A partial unique index allows at most one job in `queued`, `running`, `checking` or `delivering`. That index enforces "one job at a time".
4. **The supervisor** is a task in the gateway process. It takes a job by writing a lease to its row: an owner id, an expiry, and a lease number that grows by one on each take. It renews the lease while the job runs. Every state change is one transaction on the row that requires the current lease number. A supervisor that lost its lease therefore cannot change the job.
5. **Fencing of external work.** The lease lasts 2 minutes and is renewed every 30 seconds. Immediately before each external action (start a container, push to GitHub, upload to R2, insert the artifact row), the supervisor renews the lease in a transaction that requires its lease number. If that transaction fails, it does not do the action. If it cannot renew for 60 seconds, it stops all work on the job. Every external action is keyed by the job: containers carry the job id as a label, GitHub writes touch only `job/<job-id>` and a fast-forward of `main`, and the R2 key derives from the preallocated artifact id. So a late action by a stale supervisor repeats the same keyed action, and recovery can find and undo it.
6. **Recovery.** The supervisor scans for expired leases on a fixed interval while the gateway runs, not only at start. A restart before the old lease expires is covered by a later scan. For each job that is not at an end state and whose lease expired, it takes the lease, and then:
   - a job in `delivering` resumes delivery. Delivery is idempotent (D9.8), so the resumed delivery ends with one published artifact.
   - a job in any other state is cleaned up: its containers are removed by label, its job token is revoked, its workspace is deleted, and it is marked `failed` with the reason `supervisor_restart`. v0 does not resume such a job.
   The job leaves the one-job slot of D9.3 only after this cleanup.
7. The time limit is 30 minutes from the start of the agent container. When the limit is reached, the job goes to the handoff of D8.8. It ends as `timed_out` if no result passes.
8. **Idempotent delivery.** The gateway preallocates the result artifact id on the job row before it publishes. The publish call takes that id instead of a new UUID, and the R2 key derives from it. A retry after a crash at any step finds the same id. It produces at most one R2 object and one `artifacts` row.
9. The gateway publishes the `dist/index.html` bytes that it read at the result commit, with the job's user id and session id. It never reads from the agent's working tree.
10. The `artifacts` table does not change apart from what idempotent delivery needs. Provenance and lineage live in `dev_jobs`.

### D10 — Consent, trigger and the user experience

1. A new native tool starts a job. The primary calls it with the task, the mode, and for a fix the artifact id.
2. `config/governance/permissions.yaml` puts the tool on an explicit `ask` rule. **Every job shows the approval card in v0**, including when the owner asked directly (owner's decision). The card offers "allow once" only (ADR-0156 D8.3). Deny, timeout and a lost connection refuse (ADR-0063 Amendment A).
3. **The approval decision becomes durable.** The permission layer persists each card's decision as a row of a new table, `tool_approval_decisions`: request id (the key), session, tool call id, tool, a SHA-256 of the arguments that the card showed, decision, time. The table has no TTL. It passes the request id to the executor. The executor inserts the job row only when an `approve` row matches the request id, the session, the tool call id, the tool and the argument hash. It stores the request id on the job row, under the unique constraint of D9.1. A replayed or second use of one approval cannot create a second job.
   *Amended 2026-11-08 (FRE-1687):* the first text said "as a session event". A `session_events` row is not durable: the TTL sweep deletes it after 24 hours. Kept past the sweep, it would also break the replay-gap check, which reads the oldest retained `seq` of the session, and so hide a real gap from a reconnecting client. A table of its own keeps the record and leaves the event stream as it is.
4. The model never decides that the owner "asked directly". A later change can add a direct path that code recognizes, for example a command or a PWA button, and that path can skip the card. v0 has no such path.
5. After approval, the executor creates the job row and returns at once. The turn ends with "build started". If a job is active already, or the month cap is reached, the executor refuses and says why.
6. The supervisor runs in the gateway process, so its `_push_event` calls reach a connected client directly, and a reconnecting client replays them. The PWA shows a job card with the state, the latest step from the OpenCode event stream, the spend, and at the end the artifact card or the failure.
7. The gateway DELEGATE route and `delegation_enabled` stay off. This ADR does not use them.

### D11 — The first evaluation decides whether the work continues

1. The first paid run uses the trace 8e60be11 fix as its task. It runs each of the three models three times. The repeats show the noise. Today's path is the baseline, and it failed on this task. Nine jobs at most €2 each stay inside the €30 month.
2. The run follows the paid-run rule: a preflight on the ticket, a check of the Scaleway balance, and the owner's recorded go.
3. The owner rates each delivered page blind, as working or not working.
4. The result goes to the owner, who decides whether to continue and whether to move the agent to a separate VPS (D3.5). This ADR sets no automatic threshold for that decision.

### Amendment 1 (2026-12-05) — Budget in steps, saved work, and Python programs

**Status of this amendment:** Accepted 2026-12-05 (owner). The owner chose the direction on 2026-12-05 ("Follow your recommendations. For python use uv. Allow pypy." and the 60-second notification rule), and answered the four open questions the same day (end of A1).

**Why.** Job `6d94d440` (2026-12-05 19:21–19:24 UTC) built a Python command-line tool on GLM-5.3. It made 34 model calls, read 829,819 input tokens and spent USD 1.98 in 3 minutes. The broker then refused a call of USD 0.43 as `call_too_large`, because it did not fit the €2 job cap. OpenCode ended its run, and the job ended as `failed` with `agent: failed`. The agent made no commit, so the handoff found no change and nothing was kept. The task was also outside D1: the publish check of D7 can only pass a web page.

The owner's decisions of 2026-12-05:
- A large build is normal. The job must ask for more budget in steps, not stop.
- A stopped job keeps its work.
- Every build includes tests and a validation that fit what it builds. Python is a second kind of build, and it uses `uv` and PyPI.
- The older page builder (`artifact_draft`, ADR-0077) stays for quick drafts.
- A phone notification comes only when a card waits 60 seconds without an answer.

#### A1 — The job budget grows in steps that the owner approves (amends D5.5, D5.6, D5.8, D5.12, D9.2, D9.3, D9.6, D9.7)

1. A job starts with a cap of **USD 5**, not €2. Each approved step adds **USD 5**. The month ceiling stays at **€30**, and it also grows only by an approved step.
2. When a call does not fit in the room that the job cap or the month ceiling leaves, the broker refuses that call. It also sets the job token's status from `active` to `paused`, with the reason `budget_step`, and records the amount that the refused call needed. This replaces the `call_too_large` refusal and the `cap_reached` stop of the job cap. The `cap_busy` refusal (only calls in flight block the room) does not change.
3. **Token status rules.** `stopped` and `revoked` always win over `paused`. A settle that stops a token (D5.8, `cost_unknown`) also stops a `paused` token. Only the gateway's Extend transaction (A1.7) moves a token from `paused` to `active`, and from no other status. The model route (D4.3) refuses a `paused` token. The control relay stays open for a `paused` token, as it does for `stopped`, so the supervisor can read the end event and interrupt the session.
4. The supervisor waits for the OpenCode run to end (its end event), or interrupts the session first. Then it moves the job to a new state, `awaiting_budget`, and writes one **pause row** to a new table, `dev_job_pauses`: job id, step number, the cap that binds (job or month), the amount that the refused call needed, the start time. The agent container stays, with OpenCode idle. `awaiting_budget` is an active state: it joins the one-job index of D9.3, the active states of the code, and the recovery scan of D9.6.
5. The job card in the PWA shows the spend, the cap that binds, the amount that the next call needs, and two buttons: **Extend** and **Stop**. Extend adds the smallest multiple of USD 5 that fits the refused call, and the card shows that amount. Usually it is USD 5 (Q4). The question waits **15 minutes**. The phone notification follows A5.
6. Each answer is one row of a new table, `dev_job_extensions`: job id, step number (unique with the job id), decision, the job amount, the month amount, user, time. The PWA answer endpoint writes it, with the owner's authenticated session. No tool and no model path can write it (D10.4).
7. **Extend** is one transaction. It requires that the job is `awaiting_budget` at that step and that the token is `paused`. It inserts the `extend` row, raises the job cap, raises the month ceiling of the pause's month when the month binds, moves the token's expiry forward by the paused time, and sets the token to `active`. After the commit, the supervisor sends the same OpenCode session one prompt to continue the task. Paused time does not count against the 30-minute limit of D9.7. A second answer to the step, or an answer to an older step, fails the transaction and changes nothing.
8. **Stop, or no answer in 15 minutes:** the transaction that leaves `awaiting_budget` writes a `stop` row for the step. Every other path out of `awaiting_budget` writes the same row: a `cost_unknown` stop, a cost-gate refusal and recovery. So a late Extend fails. Then the job revokes its token, stops the agent container, and ends as `cap_reached` after the save step of A2.
9. **The broker reads the caps but cannot change them** (D4.4). The job cap is a column of `dev_job_tokens`, which the broker can read and whose cap column it cannot update. The month ceiling is a row of a new table, `dev_month_caps`, which only the gateway writes. The broker config keeps the defaults: USD 5 for a job, €30 for a month. The creation check of D10.5 and the job card read the same columns, not the config. At the month ceiling, creation still refuses a new job (D10.5). Only a running job can ask for a month step.
10. A refusal by the cost gate (ADR-0065, `on_denial: raise` for `dev_agent`) during a job ends the job through the save step of A2, with the stop reason `cost_gate_denied`. Today the same refusal ends the job as `agent: failed`.
11. **Verified (FRE-1826 spike, 2026-12-06, OpenCode 2.2.5 on the pinned image, a fake provider).** A 403 or 402 from the provider ends the run: OpenCode emits `session.step.failed`, then `session.execution.failed`. An interrupt gives `session.execution.interrupted`. After either end, a new prompt on the same session works and keeps the history. OpenCode **retries** a 429, a 5xx and a network error (`session.retry.scheduled`) and does not end the run. So the broker refuses a paused token with **HTTP 403 and the code `budget_step`**, and `cap_busy` stays a 429. A 429 for the pause would leave the run in a retry loop with no end event. The adapter has two new methods, `resume` (a second prompt) and `interrupt`. Option K stays unused. The same spike found that a cost-gate refusal reaches OpenCode as a 503, which it retries. So the broker stops the token on a cost-gate refusal (`cost_gate_denied`, A1.10), and the job ends through the save step.

**The owner's answers of 2026-12-05 ("Follow your recomendations"):**
- **Q1 — The weekly total cap.** The `dev_agent` role leaves the cost gate's weekly `_total` cap (USD 30). Its own job and month counters and the owner's steps bound it. Before this change, two extended jobs in one week could use the `_total` cap up and stop every cloud call of Seshat.
- **Q2 — A model for each job (amends D5.13).** The approval card offers the broker's three build models: GLM-5.3, Sonnet 5 and GPT-6.1 Sol. GLM-5.3 is selected by default. The owner's choice is part of the durable decision of D10.3, and the job row stores it. The model still is not a tool argument: the model never chooses it.
- **Q3 — The time limit (amends D9.7).** A job may run 60 minutes, not 30. Paused time does not count (A1.7). The token expiry follows the new limit.
- **Q4 — One call larger than USD 5.** One Extend approves the smallest multiple of USD 5 that fits the refused call, and the card shows that amount (A1.5).
- "pypy" in the owner's message means PyPI, the Python package registry (A4). The PyPy interpreter is not in scope.

#### A2 — Every end state keeps the agent's work (amends D8.8 and D9.6)

1. At every end state after the agent ran, the handoff saves the work. This includes a failure, a stop, `cap_reached` and `timed_out`. The order of D8.8.1 stays: revoke the token, stop the agent container, then hand off.
2. The handoff keeps the design of `handoff-bundle.sh`: a clean `GIT_DIR` that Seshat owns, the workspace as the work tree, the workspace objects as an alternate, the index and new objects in the output folder, and git plumbing only (`write-tree`, `commit-tree`). It makes no copy of the workspace. No hook, filter driver or repo config of the agent applies. In order:
   1. It writes the bundle of the agent's last commit, as today.
   2. It lists the uncommitted files. It leaves out links, nested `.git` folders, files over 50 MB (GitHub refuses a file over 100 MB), and the paths of a list that Seshat owns: `node_modules/`, `.venv/`, `__pycache__/`, the `uv` and npm caches, and build output other than `dist/`. The list filters the candidates directly, so a `!` line in the agent's `.gitignore` cannot put a folder back. It sums the sizes before any hash, and it stops over a total limit.
   3. It writes a save commit on top of the last commit, with a fixed author and fixed dates. The same work therefore gives the same commit id, also in a recovery save. It writes a second bundle with that commit.
   4. If step 2 or step 3 fails, passes a limit or reaches the wall-clock limit, the handoff keeps the bundle of step 1, and the job records `save_too_large` or `save_failed`. The launcher must copy bundle 1 out before step 2 starts, because a timeout removes the output volume today.
   5. A link that the agent committed still refuses the whole head (`tree_has_link`), as today. This amendment does not change that rule.
3. The gateway pushes the saved head to `job/<job-id>` at every end state. Only a job that passes its check moves `main` (D8.9 does not change). The rule that `dist/index.html` must exist (D8.8.3) applies only to the delivery of a page.
4. The save commit is part of the result. The publish check runs on the saved head, so uncommitted changes to `dist/index.html` are checked and, if they pass, published.
5. The job card shows the repo and branch link at every end state.
6. Recovery (D9.6) runs the save step before its cleanup when the job's workspace volume still exists.

#### A3 — Two kinds of job: a page and a Python program (amends D1, D7, D8.5, D10.1)

1. The tool takes a `kind`: `page` or `python`. The approval card shows it. Other kinds stay out of scope. v0 refuses `python` with mode `fix`, because a Python job publishes no artifact that a fix can name.
2. Each kind has its own template repo and `AGENTS.md`. Every `AGENTS.md` requires the agent to write tests and a validation that fit the build, and to run them before it ends. The Python `AGENTS.md` makes the agent run its tests the same way as the check: with no install, through `PYTHONPATH`, with no test that starts a console script by name or reads the installed package metadata. The tool adds the same requirement to every task text.
3. **`page`:** D7 does not change.
4. **`python`:** the repo is a `uv` project with `pyproject.toml` and `uv.lock`. `pytest` is a locked development dependency. The publish check has two parts:
   - **Fetch.** A new container receives only `pyproject.toml` and `uv.lock`, exported from the gateway's clean mirror at the result commit. No other repo file is present, so no repo code can run. It installs the locked dependencies from wheels only, without the project, without workspace or path members, and without the project's own `uv` config (`--frozen --no-install-project --no-install-workspace --no-build --no-config`). The image fixes the Python, the environment path and the cache. It has a wall-clock limit and a size limit on the environment. It reaches PyPI through its own proxy, whose list holds only the two PyPI hosts (A4.2). A lock that names another index, a URL or a git source therefore fails.
   - **Check.** Networkless containers with the limits of D7.3 mount the environment and the exported repo read-only. Nothing is installed. Each step runs in its own container, and the exit status decides it. All three steps must pass:
     - **Import:** a script that Seshat owns reads `[project.scripts]` with `tomllib`, puts the source folder on `PYTHONPATH`, and imports the package.
     - **Generic run:** the same script calls each declared entry point with `--help`. Each must exit with code 0.
     - **Repo tests:** `pytest` from the environment runs at least one test, and every test passes.
5. A `python` job that passes its check moves `main` by fast-forward (D8.9). It publishes no artifact. The job card shows the repo link and the check result.
6. The older page builder (`artifact_draft`, ADR-0077) stays for quick drafts. The coding agent is for builds that need a repo and tests. The two tool descriptions say this.

#### A4 — PyPI and `uv` in the sandbox (amends D4.5 and D7.1)

1. The egress proxy also allows `pypi.org` and `files.pythonhosted.org` for the agent, by host name and on port 443 only. Every other rule of D4.5 stays.
2. The fetch container of A3.4 does not join `dev-agent`. It is on its own internal network, with its own proxy instance whose list holds only the two PyPI hosts. It cannot reach the agent's proxy, the broker or an agent container. The parts table gains the fetch container and its proxy.
3. The agent image and the fetch image hold `uv`, pinned to one version, and the same Python at the same path. `uv` uses only that Python. Python downloads are off (`UV_PYTHON_DOWNLOADS=never`), because GitHub stays blocked. The agent's `uv` cache is in the workspace, on the exclude list of A2. The new variables join the declared runtime variables of D3.3.
4. **Risk:** the agent can install any PyPI package, as it can install any npm package today. The container boundary of D3 stays the control. A package can send data to PyPI in a request. The container holds only the two job credentials of D6.

#### A5 — A phone notification waits 60 seconds (amends D10.6)

The budget question of A1 goes to the PWA first. The phone notification goes 60 seconds later, only if nobody answered the question. The same rule applies to the approval card of D10.2 (FRE-1821).

#### A6 — The evaluation (amends D11.1)

The plan of nine jobs at most €2 each no longer fits. The preflight of FRE-1689 must compute the run again under the caps of A1, and the owner's go follows the paid-run rule.

#### Alternatives considered for Amendment 1

- **Option J: a larger fixed job cap, with no question.** For example €10 for each job. Rejected by the owner: they want to approve each USD 5 step.
- **Option K: the broker holds the call open while the job waits.** No new prompt is needed. Rejected as the first choice: one HTTP request stays open for up to 15 minutes, and the OpenCode provider timeout must rise above that. The broker holds the call before its reserve, so the 150-second rule of D5.10 needs no exception. It stays the fallback of A1.11.
- **Option L: the Python check gets network access to PyPI.** Rejected: the tests are code that the model wrote, and the check container stays without network (D7.3). The fetch step installs wheels only and runs no repo code.
- **Option M: stop at the cap, and let the owner start a second job.** Rejected: a new job starts a new OpenCode session, which reads the whole repo and task again.

### Amendment 2 (2026-12-23) — Rust and Go programs (FRE-1954)

**Status of this amendment:** Accepted 2026-12-23. The owner asked for it on 2026-12-23 ("Can we add go and rest dev to python?", "Rust") and accepted the design on the same day with the answer "Yes all three" to the three questions of B12: the load limits for Rust, 2.1 GB of disk, and no C++, no OpenSSL and no `cgo` in the first version. AC-10 and AC-14 change with it (see the two criteria). The stages are the tickets FRE-1963 to FRE-1968 (B10). This text is the design. It holds no product code.

**Why.** Seshat has no Rust compiler and no Go compiler. It can write source in both languages, and it cannot build or test it. A Python job (A3) already has its own template, its own tests, and a check that the model does not control. This amendment adds `rust` and `go` in the same way. Rust comes first, because the owner named it in a real task.

**How the numbers below were made (2026-12-23).** Sizes of official images come from the registry manifests, with no pull. A pull of `rust:1.100.1-slim-trixie` and `golang:1.27.5-trixie` gave the unpacked sizes (2.6 GB in all, removed after). The Rust toolchain archives were downloaded (130 MB) and read with `xz --robot -l`. Package hosts were read from the log of a throwaway proxy that allowed any host on port 443. The programs were small: a Rust program with 28 crates was built, and two Go programs were built. No Rust program with `reqwest` was compiled. Every number that was not measured says so. Everything that this work created was removed by name.

#### B0 — The decisions in short

1. `kind` has four values: `page`, `python`, `rust`, `go`. Only `page` takes mode `fix` (B1).
2. One image pair for each language, on a slim Debian base: a `check` image and an `agent` image that adds git and OpenCode. No browser, no Node. The fetch container is the `check` image on the fetch network (B2).
3. Every job starts cold. No cache survives from one job to the next. Build output lives on a disk volume of the job, with a size watcher, and is deleted with the job (B2.4).
4. A Rust agent gets 6 GiB and 3 CPUs. A Go agent gets 3 GiB and 2 CPUs. Both get a low CPU weight and the highest OOM score, so that production wins under load (B3).
5. The agent proxy gains four hosts: `index.crates.io`, `static.crates.io`, `proxy.golang.org`, `sum.golang.org`. The fetch proxy gains two: `static.crates.io` and `proxy.golang.org` (B4).
6. Automatic toolchain downloads are off. Rust has no `rustup` in the image. Go runs with `GOTOOLCHAIN=local` (B4.3).
7. The Rust fetch step reads only `Cargo.lock`. A Seshat script downloads each crate from `static.crates.io`, checks its SHA-256 against the lock, and builds a vendor folder. No `cargo` runs in the fetch container (B5).
8. The Go fetch step reads only `go.mod` and `go.sum`, and runs `go mod download` (B6).
9. The check runs with no network, from the vendored sources. Build scripts, proc macros and test code run only there (B5.3, B6.3). Go builds with `CGO_ENABLED=0`.
10. The tool text gets two new values in `kind` and a cut of the repeated text. The start prompt gets 78 characters smaller with both kinds (B8). The limit does not rise.

#### B1 — Four kinds of job (amends A3.1, D1)

1. The tool takes `kind`: `page`, `python`, `rust` or `go`. The card shows it (it is an argument of the call, and the approval hash covers it).
2. Every kind other than `page` takes mode `build` only. The rule of A3.1 ("`python` with `fix` is refused") becomes "only `page` takes `fix`". The database constraint `dev_jobs_python_is_build` becomes `kind = 'page' OR mode = 'build'`, and `dev_jobs_kind_check` lists the four kinds. Both changes are catalog-only, as migration 0045 was.
3. A job of `python`, `rust` or `go` is a **toolchain kind**: it has its own template repo, its own check, and no artifact. Code that tests `kind == "python"` today (`repo_pipeline`, `job_card`, the PWA job card, the phase clock) tests "not `page`" or "is a toolchain kind" after this amendment, and the dispatch to the check reads a table.
4. The repo `type` of D8.3 (`page`, `app`, `script`, `lib`) does not change. It names what the repo contains, not its language.

#### B2 — Images (amends D3, D7.1, A4.3)

**B2.1 The choice.** One image for each language, on `debian:trixie-slim` (the digest that `Dockerfile.handoff` and `Dockerfile.proxy` pin already). Each language has two targets:

| Target | Tag | Holds | Used by |
|---|---|---|---|
| `check` | `seshat-dev-rust-check:0.1`, `seshat-dev-go-check:0.1` | the base, `ca-certificates`, `python3` (for the driver scripts and the probe), the toolchain, and for Rust `gcc` and `libc6-dev` | the check steps, and the fetch step (on the fetch network) |
| `agent` | `seshat-dev-rust-agent:0.1`, `seshat-dev-go-agent:0.1` | `check` plus `git` and the OpenCode binary | the job |

The `check` target is a prefix of the `agent` target, so Docker stores the shared layers once. The page and Python images do not change and hold no compiler.

OpenCode runs on this base. Checked: the `opencode.exe` of the pinned image (a 272 MB ELF that needs only `libc`, `libm`, `libdl` and `libpthread`) prints `opencode v2.6.6` on `debian:trixie-slim`. So the new images need no Node and no Chromium. The agent target copies that binary and `opencode.json` from the existing `agent` target (`--build-context agent=docker-image://seshat-dev-agent:0.1`). The OpenCode pin stays one value (D2.1). The builder of stage 2 must prove that the named context works with `docker build` on this host. If it does not, the new targets go into `Dockerfile.browser` and use `COPY --from=agent`.

**B2.2 Sizes.**

*Official images, from the registry manifests (compressed, amd64) and one pull (unpacked):*

| Image | Compressed | Unpacked | Note |
|---|---|---|---|
| `debian:trixie-slim` | 29.9 MB | 105 MB (measured by `du` in a container) | the base |
| `rust:1.100.1-slim-trixie` | 329.4 MB | 1,277 MB | rustup, minimal profile, gcc. **No clippy**: `cargo clippy` fails with "not installed" |
| `rust:1.100.1-trixie` | 604.8 MB | not pulled | |
| `golang:1.27.5-trixie` | 317.1 MB | 1,303 MB | holds git, mercurial, subversion, ssh and gcc. Not used as a base |
| `golang:1.27.5-alpine` | 75.4 MB | not pulled | |
| `ubuntu:24.04` | 29.8 MB | not pulled | for comparison with the Playwright base |

*Toolchain parts, from the official archives:*

| Part | Compressed | Unpacked |
|---|---|---|
| `rustc` 1.100.1 | 84.9 MB | 422.6 MB |
| `rust-std` | 31.4 MB | 168.3 MB |
| `cargo` | 10.9 MB | 36.8 MB |
| `clippy` | 5.4 MB | 17.3 MB |
| `rustfmt` | 2.5 MB | 7.6 MB |
| **Rust toolchain** | **135.1 MB** | **652.6 MB** |
| Go 1.27.5 (`/usr/local/go` from the official image) | 70.8 MB (archive size of the go.dev list) | 283 MB |

*Debian packages on the base (unpacked, measured by installing in a throwaway container):* `ca-certificates` and `python3-minimal` 21 MB (stage 2 found that `python3-minimal` has no `ssl` and no `http.client`, so the images use `python3`, 18 MB more; FRE-1964). `git` 100 MB. `gcc` and `libc6-dev` 193 to 217 MB.

*The new images (a sum of the measured parts; stage 2 and stage 5 measure the built image, and AC-18 binds it). "Unpacked" is the sum of the layer sizes (`docker history --human=false`). On a host with the containerd image store, `docker image inspect .Size` adds the compressed blobs and reads about 35 percent higher. Stage 2 measured: `seshat-dev-rust-check` 1,009 MB, `seshat-dev-rust-agent` 1,395 MB:*

| Image | Unpacked |
|---|---|
| `seshat-dev-rust-check` | about 1,000 MB (105 + 21 + 217 + 653) |
| `seshat-dev-rust-agent` | about 1,375 MB (check + git 100 + OpenCode 272) |
| `seshat-dev-go-check` | about 410 MB (105 + 21 + 283) |
| `seshat-dev-go-agent` | about 780 MB |
| Both pairs, shared layers counted once | **about 2.1 GB** |

*Today, for comparison:* `seshat-dev-agent` 4.0 GB, `seshat-dev-check` 3.52 GB and `seshat-dev-fetch` 3.49 GB share one Playwright base of 3.43 GB (2.06 GB of system libraries and browsers, 0.35 GB of Node and tools). The three together use about 4 GB on disk. `docker system df` on 2026-12-23: images 41.3 GB (14.8 GB reclaimable), containers 2.0 GB, volumes 10.3 GB, build cache 58.0 GB of which 39.8 GB is reclaimable. The disk has 197 GB, and 35 GB were free at the start of this work.

**B2.3 Why not the Playwright base.** Putting the compilers on the Playwright base would cost less disk (about 1.2 GB, not 2.1 GB). It would put Chromium (1.2 GB) and Node into every Rust and Go job, where nothing uses them. The slim base costs about 0.9 GB more and gives a job image with no browser, no Node and no `npm`. The owner's ticket asks for one image for each language so that a page or Python job does not carry the compilers. The same reason applies the other way. The 39.8 GB of reclaimable build cache is the larger lever for the disk. This amendment does not touch it (Q2).

**B2.4 Caches, where they live, when they go.** Nothing is shared between jobs (D3.1). Each job pays a cold build.

| What | Where | Deleted |
|---|---|---|
| Cargo registry cache and sources (`CARGO_HOME`), `target/`, Go module cache, `GOCACHE`, temporary files | the volume `seshat-dev-build-<job id>`, mounted at `/build` in the agent. Not in `/workspace`, so the handoff never sees it | at every end state, with the workspace volume (D3.4). Recovery removes it by label (D9.6) |
| Check: vendored crates or Go module cache | the volume `seshat-dev-check-env-<job id>`, mounted at `/env` (written by the fetch container, read-only in the check) | after the check, as `remove_python_check` does |
| Check: `target/`, `GOCACHE`, temporary files | the volume `seshat-dev-check-build-<job id>`, mounted at `/build`, shared by the steps of one check | after the check |
| Image layers | the Docker store | not by a job |

`/tmp` stays a `noexec` tmpfs in every profile. Build scripts, test binaries and proc-macro libraries must run from a disk volume. Measured: with `CARGO_TARGET_DIR` in a `noexec` tmpfs, `cargo build` fails with "could not execute process ... build_script_build (never executed) ... Permission denied". With `GOTMPDIR` unset, `go test` fails with "fork/exec ... prog.test: permission denied". So `TMPDIR`, `GOTMPDIR`, `CARGO_TARGET_DIR` and `GOCACHE` point into `/build`. A tmpfs for `/build` is no option: tmpfs counts against the memory cap (`ContainerProfile`, `container_spec.py`).

A named volume has no size cap, and the workspace volume has none today. This amendment adds a **size watcher** for the volumes of the toolchain kinds: the launcher reads the size of `/build` (and `/workspace`) every 15 seconds and stops the container when the cap is passed. The job then ends through the save step with the reason `volume_too_large`. The caps are in B3. The disk is ext4, so no quota exists. A watcher is the only bound, and a very fast writer can pass the cap by some GB before the next read. The caps are far below the free space for that reason.

**B2.5 What a typical build leaves behind (measured).**

| Program | Sources | Build output | Cold time (2 CPUs, low priority) | Peak memory of the cgroup |
|---|---|---|---|---|
| Rust: `clap`, `serde`, `serde_json` (28 crates) | 3.9 MB downloaded, 29 MB vendored | `target/` 127 MB after a debug build, 145 MB after the tests, 201 MB after a release build. With `debug = 0`: 64 MB | debug 11 s, test 0.3 s, release 16 s | 0.37 GB (debug), 0.51 GB (release) |
| Rust: the same plus `reqwest` 0.13.5 with its default TLS (188 crates) | 37.9 MB downloaded, 278 MB vendored (11,615 files). `cargo fetch` leaves an index of 17 MB, `.crate` files of 37 MB and sources of 277 MB | **not measured** (a Rust build of this stack was out of scope on the production server). Estimate, from the small program: 0.4 to 1 GB with `debug = 0`. The estimate is weak | **not measured** | **not measured** |
| Go: `chi` v5.5.0 | module cache 1 MB | `GOCACHE` 90 MB after the build, 112 MB after `vet` and `test`. The binary is 9 MB | build 19 s, vet 4 s, test 6 s | 0.32 GB |
| Go: `gin` (37 modules, 89 lines in `go.sum`) | module cache 198 MB (35 MB of it zip files) | `GOCACHE` 214 MB after the build, 230 MB after `test` | build 49 s, vet 8 s, test 9 s | 1.6 GB (includes the page cache of the container) |

`CARGO_PROFILE_DEV_DEBUG=0` halves the size of `target/` (127 MB to 64 MB, measured) and is set in every Rust profile. A panic still shows its file and line. `CARGO_INCREMENTAL=0` is set in the check.

**B2.6 The TLS crate (the hard case).** `reqwest` 0.13.5 resolved to `rustls` with `aws-lc-rs` and `aws-lc-sys` 0.48.0. `ring` 0.17.14 is in the lock too, and `native-tls` and `openssl-sys` are not. On x86-64 Linux, `aws-lc-sys` builds its C code with the `cc` crate and a C compiler. Its `cmake` build dependency is used only as a fallback (read in `builder/main.rs`; not compiled here). So the Rust images need `gcc` and `libc6-dev`, and they do not need `cmake`, `pkg-config`, `libssl-dev`, `perl` or `g++`. `AGENTS.md` tells the agent to use the default TLS of its crates and never `native-tls`, `openssl` or a `vendored` OpenSSL feature. A crate that needs C++ fails in the check, and the agent sees the error.

#### B3 — Limits (amends D3.3, D7.3)

**B3.1 Today.**

| Container | Memory | CPUs | Processes | Time | Writable |
|---|---|---|---|---|---|
| agent (page, python) | 3 GiB | 2 | 512 | 3,600 s | `/workspace` (no cap), `/tmp` 512 MB, home 256 MB |
| check (page), `python_check` | 2 GiB | 1 | 256 | 300 s | `/tmp` 640 MB |
| fetch | 2 GiB | 1 | 256 | 300 s | `/tmp` 1 GiB, `/env` (watched by the script: 1 GiB, 100,000 files) |
| handoff | 2 GiB | 1 | 256 | 300 s | `/out` |

**B3.2 New.** All new containers keep the flags of D3.3: non-root, read-only root, `--cap-drop ALL`, `no-new-privileges`, swap equal to memory. Two flags are new, and both are checked live: `--cpu-shares 128` (the CPU weight is 21, the default is 100) and `--oom-score-adj 1000`. A non-root process can set both (checked on this host: `/proc/self/oom_score_adj` read 1000, `cpu.weight` 21). `ContainerProfile` gains both fields.

| Container | Memory | CPUs | Processes | Time | `/build` cap | Parallelism |
|---|---|---|---|---|---|---|
| Rust agent | 6 GiB | 3 | 1,024 | 3,600 s | 5 GiB | `CARGO_BUILD_JOBS=3` |
| Go agent | 3 GiB | 2 | 512 | 3,600 s | 2 GiB | `GOMAXPROCS=2`, `GOFLAGS=-p=2` |
| Rust check steps | 4 GiB | 2 | 512 | fetch 200 s, build 840 s, run 60 s, test 280 s, clippy 560 s | 3 GiB | `CARGO_BUILD_JOBS=2` |
| Go check steps | 2 GiB | 2 | 512 | fetch 200 s, build 280 s, vet 120 s, run 30 s, test 280 s | 1 GiB | `GOMAXPROCS=2` |
| Rust fetch | 1 GiB | 1 | 256 | 200 s | `/env` 1 GiB | one download at a time |
| Go fetch | 2 GiB | 1 | 256 | 200 s | `/env` 1 GiB | |

**Reasons.**

- **Rust agent memory, 6 GiB.** Two `rustc` processes run at once, and a linker runs on top of them. `aws-lc-sys` runs a C compiler for a few hundred files. The small program peaked at 0.37 to 0.51 GB. The large stack was not measured, so 6 GiB is a safe guess, not a result. Stage 4 records the real peak, and the number in `container_profiles.yaml` follows the measurement. The cap is a cgroup cap. A process that passes it is killed inside the container, and no other container is touched.
- **Go agent memory, 3 GiB.** The `gin` build peaked at 1.6 GB, including the page cache.
- **CPUs.** The host has 8 cores and a load average of 1.5. One job runs at a time (D9.3), and the agent and the check never run together (D8.8.1). The peak is one container: 3 cores for Rust, 2 for Go.
- **Check memory and time.** A cold check builds every dependency again, with no cache, and with fewer cores than the agent used. So the check has its own, larger time limit for the build step. The worst case of all Rust steps is about 32 minutes. The typical small program takes one minute. The time of the large stack is not measured.
- **The fence.** `SupervisorPolicy.action_timeout_seconds` is 300 s, and one fenced action holds the job row. The pipeline runs each step of a check as its own fenced action (`python_check_<step>`), so the limit binds one step. The Rust build step (840 s) and the clippy step (560 s) pass a longer limit to `Fence.run` (the run limit plus 60 s, a new argument). The default does not change.
  What protects the job during a long action (read in `supervisor.py`, `jobs.py` and the README of the dev agent): the fenced transaction holds the job row `FOR UPDATE` until the action returns, and recovery takes jobs with `SKIP LOCKED`, so the lease cannot change hands. The lease keeper does **not** renew during an action (`_in_action`), and its stale-lease stop does not fire during one. So the limit of the action, not the lease, bounds the wait. Stage 1 tests this with a fake clock: a 900 s action under a 120 s lease keeps its row, recovery skips it, and the keeper does not stop the work.
  *Database timeouts (master read production on 2026-12-23):* `statement_timeout`, `idle_in_transaction_session_timeout`, `transaction_timeout` and `lock_timeout` are all 0, and no role sets another value. A fenced action of 900 s is not cut by the database. The asyncpg pools have `command_timeout` of 10 or 30 s, which applies to each database command, not to the time between two commands of an open transaction.
  *The owner's Stop during a check (read in `owner_stop.py` and `supervisor.py`, FRE-1948):* the Stop writes the token row (`dev_job_tokens`, `lock_timeout` 2 s) and never locks the job row, so a fenced action does not make it wait. What it does depends on the phase. While the agent runs, the supervisor reads the stop at the next lease renewal and ends the job as `stopped_by_owner`. After the agent ends, the supervisor revokes the token in the fenced action `revoke_token`, before the handoff, the check and the delivery. From then on the Stop answers `finishing` and changes nothing. So **a running check step cannot be stopped by the owner.** It ends at its step limit. The longest wait is one Rust build step (840 s), and the whole Rust check can last about 32 minutes in the worst case (Go: about 15 minutes). The same is true today for the Python check, with a worst case of about 15 minutes. This amendment does not change the rule. Stage 1 checks that the job card shows the `finishing` answer in words that say the check is running, and that the owner cannot stop it. A stop of the check itself is a later ticket (B11).
- **The build step shares one volume with the later steps** of the same check (`/build`), so that the test and clippy steps do not compile the dependencies again. The volume holds only what the check wrote. The repo code of one step can change what a later step finds there. That is inside the trust of the check (B5.4), and the volume goes with the check.

**B3.3 What happens to production when a job runs.**

- **CPU.** A Rust job can use up to 3 of 8 cores for the length of the build. With weight 21 against the default 100, a production container gets about five times the share of the job when the cores are busy. An idle core is used.
- **Memory.** The host has 23.4 GB. At 2026-12-23 07:20 UTC, 9.5 GB were used and 13.9 GB were available (12.9 GB of that is page cache), with no swap. A Rust agent at its cap takes 6 GiB of the available part. If the host runs out of memory before the job reaches its cap, the kernel kills the process with the highest OOM score. The job container has score 1,000 and is the first one chosen. If the job reaches its own cap first, only its own process is killed.
- **Disk.** The worst case at one time is `/build` 5 GiB plus the workspace plus `/env` 1 GiB: about 7 GiB of the 35 GB free. All of it is deleted at the end state. The two new image pairs add about 2.1 GB once. The Go build copies the Go toolchain from the official image `golang:1.27.5-trixie`, which stays in the Docker store at 1.3 GB until someone removes it (B7.2).
- **Disk I/O.** The build volume is on the same disk as the databases. No I/O weight is set. A `reqwest` build may write about 1 GB (an estimate). The effect on the databases is not measured.
- **The existing rule.** AC-10 says that no container is OOM-killed during the evaluation. A job container that passes its own cap is a failed job, not a production event. AC-10 counts only containers without the label `seshat.dev_job` for this reason (AC-22).

**B3.4 The fixed environment of each profile (adds to `env_fixed`, D3.3).** The AC-3 probe compares the container environment with these lists, so a variable that is in one place only fails the check.

| Profile | New variables (besides `PATH`, `HOME`, `LANG`, `LC_ALL`, `TZ`, and for the agent `OPENCODE_CONFIG`, `HTTPS_PROXY`) |
|---|---|
| `rust_agent` | `CARGO_HOME=/build/cargo`, `CARGO_TARGET_DIR=/build/target`, `TMPDIR=/build/tmp`, `CARGO_BUILD_JOBS=3`, `CARGO_PROFILE_DEV_DEBUG=0` |
| `go_agent` | `GOPATH=/build/go`, `GOMODCACHE=/build/go/mod`, `GOCACHE=/build/go/cache`, `GOTMPDIR=/build/tmp`, `GOTOOLCHAIN=local`, `GOPROXY=https://proxy.golang.org`, `GOVCS=*:off`, `GOWORK=off`, `CGO_ENABLED=0`, `GOMAXPROCS=2` |
| `rust_check` | `CARGO_HOME=/tmp/cargo`, `CARGO_TARGET_DIR=/build/target`, `TMPDIR=/build/tmp`, `CARGO_BUILD_JOBS=2`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_INCREMENTAL=0`, `CARGO_NET_OFFLINE=true` |
| `go_check` | `GOMODCACHE=/env/gomod`, `GOCACHE=/build/gocache`, `GOTMPDIR=/build/tmp`, `GOTOOLCHAIN=local`, `GOPROXY=off`, `GOFLAGS=-mod=readonly`, `GOWORK=off`, `CGO_ENABLED=0`, `GOMAXPROCS=2` |
| `rust_fetch` | `HTTPS_PROXY=http://dev-fetch-proxy:3128` and nothing of the toolchain |
| `go_fetch` | `GOMODCACHE=/env/gomod`, `GOCACHE=/tmp/gocache`, `GOTOOLCHAIN=local`, `GOPROXY=https://proxy.golang.org`, `GOVCS=*:off`, `GOFLAGS=-mod=readonly`, `GOWORK=off`, `HTTPS_PROXY=http://dev-fetch-proxy:3128` |

The Go agent leaves `GOFLAGS` unset: the default is `-mod=readonly` when no `vendor/` folder exists, and `go get` and `go mod tidy` must stay free to write `go.mod` and `go.sum`. Whether `GOFLAGS=-mod=readonly` would block them was not tested. `AGENTS.md` forbids a `vendor/` folder, and the check ignores one.

#### B4 — Package hosts (amends D4.5, A4.1, A4.2)

**B4.1 The hosts.** Read from the log of a throwaway Squid that allowed port 443 to any host, with the pinned `cargo` 1.100.1 (`cargo add`, `cargo generate-lockfile`, `cargo fetch`) and the pinned Go 1.27.5 (`go mod tidy`, `go mod download`).

| Host | Port | Agent proxy | Fetch proxy | Used for |
|---|---|---|---|---|
| `index.crates.io` | 443 | new | no | the sparse index. `cargo add`, `cargo update`, the first `cargo build` of a new dependency |
| `static.crates.io` | 443 | new | new | the crate files (`.crate`). The index file `config.json` names it: `"dl": "https://static.crates.io/crates"`, checked live. The Cargo book shows `crates.io/api/v1/crates` as the example of `dl`. The live answer differs, and the live answer decides |
| `proxy.golang.org` | 443 | new | new | module metadata and zip files. Nothing else was seen with `go.sum` complete |
| `sum.golang.org` | 443 | new | **no** | Go asked it **directly** for a new `go.sum` line (two connections in the log, also with `GOPROXY=https://proxy.golang.org`). The agent needs it for `go get` and `go mod tidy`. The fetch step finds every line in `go.sum`, and the log shows no connection to it |
| `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org` | 443 | as today | PyPI as today | |

Both proxies match the host name only, on port 443, with no reverse lookup, and refuse IP literals (D4.5 does not change). The fetch proxy holds the PyPI hosts and the two new hosts. One proxy and one network serve all three kinds. The code that runs in the fetch container is a Seshat script or `go mod download`, and it builds its own URLs. A repo cannot make it call a host. The cost of one proxy for each kind (more networks, more containers) is more than this gain.

**B4.2 Hosts that stay refused, and why.**

| Host | Why it stays refused |
|---|---|
| `crates.io` | the web API. No build step calls it. Not seen in the log |
| `github.com` | the old Cargo index, git dependencies, and `direct` Go downloads from a repo. Cargo.lock names crates.io as `registry+https://github.com/rust-lang/crates.io-index` even with the sparse protocol. That string is a name. Cargo does not connect to it |
| `static.rust-lang.org`, `go.dev`, `dl.google.com` | toolchain downloads. The Rust and Go archives are in the image. `dl.google.com` answered 404 for every Go archive from the production server, so the image takes Go from the official Docker image (B7.2) |
| `storage.googleapis.com` | the proxy sent the 70 MB `golang.org/toolchain` zip to a signed URL on this host (HTTP 302). The host answered "not available in your location" from the production server. Module zips of 0.1 to 4 MB came straight from `proxy.golang.org`. Whether a larger module is redirected is **not verified**. If it is, the download fails closed and the agent sees the error. This host is not added |
| `golang.org`, vanity hosts, VCS hosts | reached only by `direct` or by a VCS fetch. Both are off (B4.3) |

**B4.3 Toolchain downloads are off.**

- **Rust.** The images hold no `rustup`. A `rust-toolchain.toml` in a repo is read by the `rustup` proxy, so with plain `cargo` and `rustc` it should have no effect. That rests on how `rustup` works, not on a test of this work. Stage 3 seeds a file that asks for `nightly` and checks that `rustc -vV` still prints 1.100.1 (AC-19). `rustup` is not in the image, so the agent cannot install a component or another toolchain. `cargo install` of a crate works, because it needs only the two allowed crate hosts, and it builds in `/build`. That is the agent's own work inside its container.
- **Go.** `GOTOOLCHAIN=local` in every Go profile, set in `env_fixed`. The default is `auto`, which fetches a newer toolchain as the module `golang.org/toolchain` **through `proxy.golang.org`**, an allowed host, so a host block does not stop it. Measured: with `auto` and `toolchain go1.99.0` in `go.mod`, Go connected to the proxy and answered "toolchain not available". With `local`, no connection was made, and a `go` line above 1.27.5 makes Go refuse the module (go.dev/doc/toolchain).
- **No `direct`.** `GOPROXY=https://proxy.golang.org`, with no `,direct`. The default list ends in `direct`, which asks a VCS host on a 404. `GOVCS=*:off` closes the same door.

**B4.4 Risk (as A4.4).** The agent can send data to any listed host in the path of a request. The container holds only the two job credentials (D6). The container boundary stays the control.

#### B5 — Rust: the fetch step and the check (amends A3.4, A4.2)

**B5.1 Input.** The Rust template is a Cargo package. The result commit holds `Cargo.toml` and `Cargo.lock`. The fetch container receives **only `Cargo.lock`** (at most 8 MiB, exported from the clean mirror), at `/input`, read-only. It does not receive `Cargo.toml`, so it needs no stub target, and no manifest of the repo is parsed with network access.

**B5.2 The fetch.** A Seshat script (`docker/dev-agent/fetch-rust.py`, standard library only, in the `rust-check` image) does this:

1. Read `Cargo.lock` with `tomllib`. Refuse a `version` other than 3 or 4.
2. For each package with a `source`: the source must be exactly `registry+https://github.com/rust-lang/crates.io-index`. Any other source (a git URL, another registry, the `sparse+` form) fails the step. A package with no `source` is repo code and is skipped.
3. Check the name and the version against fixed patterns. Build the URL itself: `https://static.crates.io/crates/<name>/<name>-<version>.crate`. The URL never comes from the lock.
4. Download through the fetch proxy. Check the SHA-256 against the `checksum` of the lock. A missing or wrong checksum fails the step.
5. Extract only regular files below `<name>-<version>/`. Refuse links, absolute paths, `..`, and any file over a per-file cap. Write `/env/vendor/<name>-<version>/`, and in it `.cargo-checksum.json` with the SHA-256 of each file and `"package"` set to the lock's checksum. This is the format of `cargo vendor`.
6. Stop at a time limit (170 s), at 1,500 crates, and at a size cap (1 GiB, 100,000 files), as `fetch-env.py` does for Python.

**Measured with a prototype of this script on the host (not in the container):** the 188 crates of the `reqwest` program: 37.9 MB downloaded in 8.4 s, 278 MB on disk. `cargo metadata --locked --offline` resolved the whole tree from that folder in a networkless container. The 28-crate program built, tested and ran from a vendor folder that the script made, with the repo mounted read-only.

**B5.3 The check.** After the fetch, four networkless containers (the `rust-check` image, profile `rust_check`), one for each step, share one `/build` volume. `/env` (the vendor folder) and `/repo` are read-only. Each step passes two `--config` arguments from the Seshat-owned script `rust-check.py` in the image (no separate file): `source.crates-io.replace-with = "vendored"` and `source.vendored.directory = "/env/vendor"`. Every step also passes `--locked --offline`. *Built in stage 3 (FRE-1965):* the script starts cargo in `/opt/check` and names the repo with `--manifest-path /repo/Cargo.toml` (see B5.4). A failed `fetch` runs no other step, and a failed `build` runs none of `run`, `test` and `clippy` (they would judge a program that does not build); their messages say "not run". A failed `run` or `test` does not stop the steps after it. Every step prints a last line `resources: ...` with its time, the peak memory of its cgroup, the resident size of its largest process and the size of `/build`, so each job's card and log carry the measurement of AC-22. The exit status decides each step.

| Step | Command | Pass rule |
|---|---|---|
| `fetch` | `fetch-rust.py` on the fetch network | exit 0 |
| `build` | `cargo build --all-targets --message-format short --locked --offline` | exit 0. A lock that does not match `Cargo.toml` fails here (`--locked`) |
| `run` | each `bin` target from `cargo metadata --no-deps --offline --locked`, run with `--help`, 10 s each | each exits 0. A repo with no `bin` passes this step with the message "no binary" |
| `test` | `cargo test --locked --offline` | exit 0, and the driver reads the lines `test result: ok. N passed` and requires a sum of at least 1 and no `FAILED` |
| `clippy` | `cargo clippy --all-targets --message-format short --locked --offline -- -D warnings` | exit 0 |

`rustfmt` is in the image for the agent and is **not** a gate. A formatting difference does not fail a job.

**What the repo can reach in each step.**

| Step | Repo code runs? | Network | What a build script, proc macro or test can touch |
|---|---|---|---|
| agent (the job) | yes: the shell, `cargo build`, tests | the proxy list of B4 | the same as the agent's shell: the listed hosts, the broker's model route, `/workspace`, `/build`, and the two job credentials in the environment (D6) |
| `fetch` | **no.** Only `Cargo.lock` is present, and no `cargo` runs | the fetch proxy | nothing of the repo |
| `build`, `run`, `test`, `clippy` | yes: `build.rs` of the repo and of every crate, proc macros, tests | **none** | `/repo` and `/env` read-only, `/build` and a `noexec` `/tmp` writable, no secret, the D7.3 flags |

**B5.4 What the check proves, and what it does not.** It proves that the code builds from the lock alone, that every binary answers `--help`, that at least one test runs and passes, and that clippy reports no warning, all with no network. **It is a check against a careless model, not a proof against a hostile repo.** The `build`, `test`, `run` and `clippy` steps all run repo code (a `build.rs` can print the lines that the driver reads, as in A3.4). The steps also share `/build`, which is writable and can run programs, so a build script of an early step can leave a file there that a later step runs. A `.cargo/config.toml` in the repo can name a `build.rustc-wrapper` or a `target.<triple>.runner` outside the source keys, and the `--config` of the source replacement does not touch those keys. So a repo that wants a green `clippy` or `run` step can get one. The stance is the same as in A3.4: the check stops mistakes of the model and the missing tests it forgets to write. Two measures narrow the hole at low cost. `CARGO_HOME` of `rust_check` is a small `tmpfs` of the step (`/tmp/cargo`, which cannot run programs; a vendored build needs nothing in it: the 28-crate program built and tested offline with `CARGO_HOME` in a `noexec` tmpfs and the target directory on a disk volume), so a config file cannot be left there. Stage 3 seeds a repo whose config sets a wrapper and a runner to a file that its `build.rs` writes under `/build`. The expected result is `failed_check`. If the seed passes, stage 3 either closes it (an explicit `--config` for both keys, tested by the same seed) or writes the limit in this section. *Stage 3 closed it (FRE-1965), and not with a `--config`:* cargo reads `.cargo/config.toml` from its working folder and the folders above it, not from the folder of `--manifest-path` (measured: with the repo as working folder, a repo config with `build.rustc-wrapper = "/bin/true"` took effect and broke `rustc -vV`; with `/opt/check` as working folder the same repo compiled and reported its real error). So `rust-check.py` runs cargo in `/opt/check`, in the read-only root of the image, and no config file of the repo is read at all, and no step can leave one in `/build` for a later step. The seeded repo ends `failed_check` at `test`. Two more seeds prove it: a config that replaces the source changes nothing, and a config with `rustflags = ["--cfg", "from_repo_config"]` over a `compile_error!` under that cfg does not fail the build, while the same repo with cargo started in `/repo` does. What cargo does with an empty wrapper value is **not** asserted here. A source `--config` wins over a file (the Cargo book; checked: a repo file that sets `replace-with = "evil"` did not stop the build).

**B5.5 Seeded repos for AC-20** are listed there. A repo with a path dependency that is inside the repo is allowed (it is repo code). A workspace is allowed in the check and is not in the template.

#### B6 — Go: the fetch step and the check

**B6.1 Input.** The fetch container receives **only `go.mod` and `go.sum`** (each at most 8 MiB), read-only at `/input`.

**B6.2 The fetch.** `go mod download` in the `go-check` image, with `GOMODCACHE=/env/gomod`, `GOFLAGS=-mod=readonly`, `GOPROXY=https://proxy.golang.org`, `GOVCS=*:off`, `GOTOOLCHAIN=local`, `GOWORK=off`, `GOCACHE` and `HOME` in `/tmp`. A wrapper script (`docker/dev-agent/fetch-go.py`) adds the time limit (170 s) and the size and file limits (as `fetch-env.py`). Measured, with only `go.mod` and `go.sum` of the `gin` program: exit 0, 198 MB in the module cache, and one host in the log (`proxy.golang.org`). `go mod download` compiles nothing and runs no code of a module. A line missing from `go.sum` should fail the step (`-mod=readonly` does not let Go write the file). This was not run, and AC-21 seeds it. A `replace` to a folder is not fetched. A folder inside the repo is repo code and is present in the check.

**B6.3 The check.** Networkless containers (`go-check` image, profile `go_check`), on one `/build` volume. `/env` (the module cache) and `/repo` are read-only. The environment is `GOPROXY=off`, `GOFLAGS=-mod=readonly`, `GOMODCACHE=/env/gomod`, `GOCACHE=/build/gocache`, `GOTMPDIR=/build/tmp`, `GOTOOLCHAIN=local`, `GOWORK=off`, `CGO_ENABLED=0`. `-mod=readonly` also makes Go ignore a `vendor/` folder of the repo, so the check always builds from the checked module cache.

| Step | Command | Pass rule |
|---|---|---|
| `fetch` | `fetch-go.py` on the fetch network | exit 0 |
| `build` | `go build -o /build/bin/ ./...` | exit 0 |
| `vet` | `go vet ./...` | exit 0 |
| `run` | each `main` package (from `go list`), its binary run with `--help`, 10 s each | each exits 0. The standard `flag` package exits 0 on `--help`. A repo with no `main` passes with "no binary" |
| `test` | `go test -count=1 -json ./...` | exit 0, and at least one `pass` event of a test, no `fail` event. `-count=1` stops a cached result: `GOCACHE` is shared by the steps of one check, and a run must run |

**`CGO_ENABLED=0`** is a decision (Q3). The Go images hold no C compiler. A `cgo` import fails the build, with the message that Go prints. This closes the `cgo` code path (a C compiler run on repo code) in Go jobs, and saves about 290 MB (the official Go image adds `g++`, `gcc`, `libc6-dev` and `make`). Seeded: a test imports `"C"`, and the step fails.

**Built in stage 5 (FRE-1967), and what the build measured.** (1) The fetch runs `go mod download` with `GOSUMDB=off` and a read-only `/input`. A line missing from `go.sum` fails there ("updating go.sum: read-only file system"), and a wrong hash fails with "SECURITY ERROR". The fetch does not need `sum.golang.org`: `go.sum` is the record. (2) `go 1.99` with `toolchain go1.99.0` fails at once ("requires go >= 1.99 ... GOTOOLCHAIN=local") with no connection. A `toolchain` line with a low `go` line is ignored, and the repo passes. (3) A `.go` file that imports `"C"` is left out of the build when `CGO_ENABLED=0`. The build fails only when `main.go` imports `"C"` (no main package) or when other code needs a symbol of the file (`undefined: One`). So the seed of AC-21 is a cgo `main.go`, and a cgo file that the other code needs. (4) A `replace` to a folder of the repo fails in the fetch step (`reading chi/go.mod: no such file`), because the fetch container has only two files. A Go job cannot use a local `replace` until a later change decides it. (5) B3.2 says the agent has `GOFLAGS=-p=2`, and B3.4 says the agent leaves `GOFLAGS` unset. The build follows B3.4. (6) The `golang` image is pulled by digest, so Docker stores it with no tag: remove it by its id. (7) The gateway code of the check is one function for both toolchains (`ToolchainSpec`): the files of the fetch, the steps and the steps that need a build are data.

What a build can reach is the same as in B5.3: the fetch step runs no repo code, and the other steps run all of it with no network. `go vet` and `go build` run no repo code without `cgo`. `go generate` is never run by the check.

#### B7 — Pins, sources, checksums

**B7.1 Rust 1.100.1** (stable of 2026-11-25, the manifest of 2026-11-27). The Dockerfile holds `ARG RUST_VERSION=1.100.1` and one SHA-256 for each archive. The URL is `https://static.rust-lang.org/dist/2026-11-27/<part>-1.100.1-x86_64-unknown-linux-gnu.tar.xz`. The checksums come from `https://static.rust-lang.org/dist/channel-rust-1.100.1.toml` and match the downloaded files (checked):

| Part | SHA-256 |
|---|---|
| `rustc` | `e8e8f0a79da23a7526aea34f2da59e96ea8f51e4ef5e5a3831f71f41e63a495e` |
| `cargo` | `f0a81f7ea2e3238e85fadb3b9f5bc03111ed368697a04dd350567f6ed836d638` |
| `rust-std` | `27c6ff8ce7d6a968dc98c74e0c214a92a1e7b61d7c2b027189040bc649a4bdc1` |
| `clippy` | `b52b5e99cefde12a46f861c39f335a4fc441e5c56bddf1f4884536ebf29a6fd7` |
| `rustfmt` | `26c96dbf9253c9be9c340233d91ca9e385095335fd8a97a2698373e188620461` |

The build installs the five parts with the `install.sh` of each archive into `/usr/local`, and removes the archives in the same layer. The pinned `cargo` prints `cargo 1.100.1` (built image, FRE-1964; an earlier text of this amendment said 0.101.0, which is the crate version inside the manifest). The Cargo book of 1.100.1 is the reference of B4 and B5.

**B7.2 Go 1.27.5.** The Dockerfile copies `/usr/local/go` from `golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50` (the digest of the image index, read on 2026-12-23). The archive on `go.dev` has the SHA-256 `174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91`, but it cannot be downloaded from the production server (404 at `dl.google.com`). The image can. The pull leaves a 1.3 GB image in the Docker store. Master removes it after the build: `docker rmi golang:1.27.5-trixie`. The alternative `golang:1.27.5-alpine` (75 MB compressed) was not tested.

**B7.3 Inventory.** `config/third_party_inventory.yaml` gets these entries in stage 2 and stage 5. `tests/scripts/test_third_party_inventory.py` fails if an `ARG ..._VERSION` or an image has no entry, or an entry has no file. The weekly report can follow both upstreams (checked: `newest_tag` returns `1.100.1` for the track `1.100.` and `go1.27.10` for `go1.27.` on sample lists):

| id | kind | reference | upstream |
|---|---|---|---|
| `rust-toolchain` | `dockerfile_arg` | `RUST_VERSION=1.100.1` | `{github: "rust-lang/rust", track: "1.100."}` (the repo has GitHub releases) |
| `go-toolchain-image` | `image` | `golang:1.27.5-trixie@sha256:9e90ede8...4e50` | `{github: "golang/go", source: "tags", track: "go1.27."}` |
| `go-version` | `dockerfile_arg` | `GO_VERSION=1.27.5` | the same |

The debian base is `debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0`, which the inventory has already. The Debian packages (`gcc`, `libc6-dev`, `git`, `python3-minimal`, `ca-certificates`) follow the way that `Dockerfile.proxy` lists `squid` today. Crates and modules are covered by `Cargo.lock` and `go.sum` of each job repo, and GitHub's Dependabot alerts (FRE-1832) watch those repos.

#### B8 — The tool text and the size guard (amends A3.1, D10.1)

`test_fre1944_base_prompt_size.py` sets `LIMIT_CHARS = 62_500`. Measured on this branch (with the test run under the lock, `LIMIT_CHARS` set to 1 for the run, then restored): the start of an owner's first call is **62,495 characters**. That leaves 5. The enum JSON is part of the count.

**The text.** Two edits of `start_dev_job_tool`, and a generalised `task` text:

*Description (replaces the paragraph now there):*

> Start a development agent job for a build that needs its own git repo and its own tests. kind 'page' builds or fixes one interactive HTML page, tests it in a browser, and publishes it as an artifact. kind 'python', 'rust' or 'go' builds a program with its own tests and publishes no artifact: the result is the repo. For a quick draft of a page with no repo and no tests, use artifact_draft. The user approves every job on a card that shows its kind. The call returns at once; the job runs for minutes, and its result arrives on the job card. mode 'fix' works only for kind 'page'. Only one job runs at a time. The repo is named <type>-<name>-<job id>. The task text is fixed at the start: finish it first, and ask the owner if it is not final. The owner can stop a job on its card.

*Parameter `kind`:* description `'page', 'python', 'rust' or 'go'.` and `"enum": ["page", "python", "rust", "go"]`. *Parameter `task`:* description starts `What to build or fix, in full: the agent sees only this text and, for a fix, the page.`

**Size, measured.**

| State | Characters | Against the limit of 62,500 |
|---|---|---|
| Today | 62,495 | 5 left |
| Stage 4 (`python` and `rust`, the cut below) | **62,405** | 95 left |
| Stage 6 (all four kinds) | **62,417** | 83 left |

**What repeated text goes.** (1) "with the job id" and "the job gets its own private repo, named ...: the card shows the final name" collapse to "The repo is named <type>-<name>-<job id>." The `type` and `name` parameters already say the rest. (2) "The call returns at once with the job id; the job runs for minutes, and its result arrives on the job card" loses "with the job id". (3) The Python sentence ("a Python program (a uv project) with pytest tests") is one sentence for three kinds, because each repo's `AGENTS.md` names its test tool. (4) The `task` text no longer says "page". The detail of each toolchain lives in the template's `AGENTS.md` and in `_REQUIREMENTS`, which go into the task text of the job and not into the first prompt of every conversation.

**The limit.** Stage 4 lowers `LIMIT_CHARS` to 62,420 in the same PR. The comment of the constant says the limit goes down when the prompt gets smaller, and this PR makes the prompt smaller. 62,420 is the final size of stage 6 plus 3, so the Go stage fits and no other text gets the 80 characters that the cut freed. Nothing raises the limit. If the owner prefers to keep the 83 characters free for other work, stage 4 leaves 62,500 and nothing else changes.

**Stage 4 closed it (FRE-1966).** Measured on `origin/main` before the change: **62,414** characters (other work had cut 81 since the table above). The tool text of B8 with `python` and `rust` (the enum is `page`, `python`, `rust`; `go` stays out) gives **62,389**, so the prompt is 25 characters shorter than before. `LIMIT_CHARS` is **62,392** (the new size plus 3). The stage-6 text adds `'go'` to the enum and the description (about 12 characters): that stage cuts the same amount elsewhere, or says in its PR what it costs. `kind` is a required parameter, so a strict call (FRE-1971) always sets it. The sentence "Rust code is built only with this tool: no other tool has cargo." stands in the description, because on 2026-12-23 the model looked for `cargo` and `rustc` in the gateway and in the Python sandbox, and then asked the owner where Rust is.

#### B9 — What the owner gets

**The repo, as for Python (A3.5).** A passing job moves `main` of its private repo by fast-forward, publishes no artifact, and the job card shows the repo link, the branch, and the check result with each step. A failing job keeps its work on `job/<job id>` (A2). The check records the id of the check image and of the fetch image, as A3.4 does.

**A program for the Mac, as a later option (Go: built in stage 6, FRE-1968; see the entry of 2026-12-24).** A ready program for the owner's Mac is a cross build for `aarch64-apple-darwin`, and it is not part of this amendment. Go builds it with `GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 go build` and needs nothing else in the image, because the Go linker adds the ad-hoc signature that Apple Silicon needs. Rust needs the `rust-std` archive of the Mac target and a Mach-O linker with the macOS system libraries. Apple's licence does not let Seshat ship its SDK, so a linker that brings its own headers (a `zig`-based one) would have to be proven first. Neither path is tested. Either one would run as one more networkless container after a passing check, with the vendored sources, the repo read-only, and one size-capped output volume. The gateway would then hand the file to the owner through a new download path (the artifact path serves sealed HTML pages only). A browser download carries the quarantine flag, so the owner clears it or signs the file with their own Apple developer account. This is a separate ticket, after Rust and Go run live.

#### B10 — The stages (one PR each, in this order)

Every stage can go live alone. Until stage 4 the tool refuses `rust`. Until stage 6 it refuses `go`.

| Stage | Content | Tests, in the PR | Live check |
|---|---|---|---|
| **1. Plumbing** (FRE-1963) | Migration `0052` (the number is the next free one at merge time) and `init.sql`: the four kinds, and `kind = 'page' OR mode = 'build'`. `JobKind`. The toolchain-kind table in `repo_pipeline` (template, check dispatch, no artifact), `job_card`, and the PWA card (`kind !== 'page'`). `ContainerProfile` fields `cpu_shares` and `oom_score_adj`. `Fence.run(timeout=)`. `target` joins `SAVE_EXCLUDE_ROOT`, in `save_policy.py` and `handoff-bundle.sh`. `"lsp": false` in `opencode.json`. | The CHECK refuses `('rust','fix')` and `('x','build')`. `create_build_args` renders the two flags. The dispatch table runs a fake kind. A long action under a fake clock keeps its lease. The PWA card renders a `rust` state. The save step leaves out `target/`. **All page and Python tests pass unchanged.** | Master applies 0052 first. A page job and a Python job run as before (a job on the local model). |
| **2. Rust sandbox** (FRE-1964) | `Dockerfile.toolchains` (the `rust-check` and `rust-agent` targets), profiles `rust_agent`, `rust_check`, `rust_fetch` (the fetch profile uses the check image), the new volume mounts and the size watcher with a peak-memory sample, `squid.conf` and `squid-fetch.conf` (B4), the probe sets, `make dev-agent-build`, the inventory entries, the README. | The squid guards in `tests/scripts/test_dev_agent_compose.py` change with the allow lists: `test_squid_access_rules_in_order`, `test_squid_allows_the_npm_host_and_the_two_pypi_hosts_without_a_reverse_lookup` (its count of two `dstdomain` lines), `test_the_fetch_squid_allows_only_the_two_pypi_hosts` (renamed to name the four hosts of B4.1, with its `_PYPI_ACL` constant), and `test_the_two_squid_configs_differ_only_in_the_allow_list` (its filter drops the new agent-only lines). In `docker/dev-agent/probe.py`, `fetch_targets` gains the two allowed fetch hosts and the refusals of `index.crates.io` and `sum.golang.org`, and `default_targets` gains the four agent hosts. In `scripts/verify_dev_agent_images.py`, the `--set fetch` run and `fetch_isolation_specs` follow, and so do their tests in `tests/scripts/test_verify_dev_agent_images.py`. The profile tests. The inventory test. The size test of the images (AC-18). `make dev-agent-verify`: hosts (AC-19), environment, inspect flags. | Master builds the images, recreates the two proxies, and runs `make dev-agent-verify`. |
| **3. Rust check** (FRE-1965) | `fetch-rust.py`, `rust-check.py`, the generalised check protocol (the toolchain version of `python_check.py`), the launcher methods, `_check_toolchain` for `rust`, the result JSON. | Unit: lock parsing and every refusal of B5.2, tar safety, the parser of `test result`. **Live (a test with its own network and proxy, as `test_python_check_live.py`):** the seeded repos of AC-20, a good program with `clap` and `serde`, and a good program with `reqwest`. | The live test, run by master under the pytest lock. It records time and `memory.peak` of the `reqwest` check. |
| **4. Rust job** (FRE-1966) | The Rust template and its `AGENTS.md`, `_REQUIREMENTS['rust']`, the tool text with `rust` (B8, 62,405) and `LIMIT_CHARS = 62_420`, the PWA labels, `cargo test` counted as a test run in `telemetry.py`, the README. | The size test. The tool refuses `rust` with `fix`. The card shows the kind. The template passes its own check (the live test of stage 3 runs on the template). | **One real job on the local model** (a small command-line program with one dependency, tests, a passing check). Needs the owner's go on the ticket: the job shares the model slots of the Mac. |
| **5. Go sandbox and check** (FRE-1967) | `go-check` and `go-agent` targets, the Go profiles, `squid.conf` (+ the two Go hosts) and `squid-fetch.conf` (+ `proxy.golang.org`), `fetch-go.py`, `go-check.py`, the check dispatch for `go`, the inventory entries. | As stages 2 and 3: the squid and probe guards of stage 2 again for the two Go hosts, AC-19, AC-21 (seeded repos: no test, failing test, compile error, vet error, missing `go.sum` line, `toolchain go1.99.0`, a `cgo` import, a `vendor/` folder with changed code). | `make dev-agent-verify`, then the live test. |
| **6. Go job** (FRE-1968) | The Go template and its `AGENTS.md`, `_REQUIREMENTS['go']`, the tool text with `go` (62,417), the PWA labels, `go test` counted as a test run. | The size test (the limit of 62,420 holds). The tool refuses `go` with `fix`. | **One real job on the local model**, with the owner's go. |

**The tests and the criteria.** Each stage lists AC numbers that the PR proves. A criterion that needs the live system is adjudicated on FRE-1954 after the deploy, as the criteria of Amendment 1 are on FRE-1679.

#### B11 — What stays out

- A program for the Mac, and any other cross build (B9).
- `cgo` for Go, and C++, `cmake`, `libssl-dev`, `pkg-config` and OpenSSL for Rust (B2.6, B6.3).
- Git, path (outside the repo), `[patch]` and alternative-registry dependencies, in both languages. A lock or `go.sum` that needs one fails the check.
- `rustup`, `rust-toolchain.toml`, nightly Rust, `rust-analyzer`, `gopls`, other targets such as WebAssembly. OpenCode gets `"lsp": false` (the OpenCode docs say that no language server starts when the key is absent and that none of the two is auto-installed; stage 1 pins it so that a default cannot change).
- A cache that survives a job (D3.1).
- Mode `fix` for any kind other than `page`.
- A job whose tests need the network.
- Seeding the crates or modules from a cache of Seshat. Every dependency comes from the registry, through the check of its checksum.
- A stop of a running check by the owner (B3.2). A later ticket, if the owner wants it.
- The change of the 39.8 GB reclaimable build cache and the 14.8 GB of unused images. Master prunes them only when the owner says so.
- `rustfmt` and `gofmt` as gates.

#### B12 — The three questions for the owner, answered "Yes all three" on 2026-12-23

1. **The load limit of a Rust job: 6 GiB, 3 CPUs, low priority.** The agent can hold up to 6 GiB of the 13.9 GB that is available now, and 3 of 8 cores, for the time of a build. The production containers win when the host is under pressure (weight 21 against 100, the job is the first OOM victim). *Recommendation:* accept the limits. Stage 4 records the real peak and the numbers follow it. A job that hits the cap fails, and no other container is touched. Run a Rust job when no heavy test or eval stack is running.
2. **Disk: about 2.1 GB of images, and 1.3 GB of the Go source image that master removes.** The disk has 35 GB free. 39.8 GB of the Docker build cache is reclaimable. *Recommendation:* do not prune for this work. The worst case of a job is 7 GiB at one time, and it is deleted at the end. Prune the build cache when the free space falls under 20 GB. That is your decision, not this work's.
3. **No `cgo` for Go, and no C++ or OpenSSL for Rust, in the first version.** A Go program that needs `cgo` (for example the `mattn` SQLite driver) or a Rust crate that needs `g++` or `libssl-dev` fails the check. The pure-Go and pure-Rust ways exist (`modernc.org/sqlite`, `rustls`). *Recommendation:* accept. It saves about 290 MB in the Go image, removes the C compiler from Go jobs, and the agent sees the error and changes the dependency. Add `cgo` when a real task needs it, with its own stage.

#### B13 — What was not verified

- **The Rust `reqwest` build:** time, peak memory and the size of `target/` (B2.5, B3.2). The limits for it are reasoned, not measured. Stage 3 measures them with the live test.
- **`clippy` and `rustfmt` runtime**, and Rust doc tests with `TMPDIR` on the build volume. The `noexec` failure of `/tmp` was measured for build scripts and `go test`. The fix (a disk volume) was measured for both. Doc tests were not run.
- **The built images.** The sizes of B2.2 are sums of measured parts. The `docker-image://` build context was not tried. OpenCode was started on the slim base with `--version` only, not as a job.
- **A module zip larger than 4 MB from `proxy.golang.org`**, and whether it is redirected to `storage.googleapis.com` (B4.2).
- **`rust-toolchain.toml` has no effect.** This rests on how `rustup` works. It was neither read in the documentation nor tested here. Stage 3 seeds it (AC-19).
- **OpenCode 2.6.6 starts no language server.** From the OpenCode docs ("LSP is disabled by default"), not run.
- **The effect of a build on the databases** (disk I/O) and on the latency of the gateway. No load test was run (a criterion that loads the production server is not allowed).
- **The Go archive from `go.dev`.** It cannot be downloaded from the production server, so its checksum is the one of the official list and the image is the source.
- **`aws-lc-sys` needs no `cmake`.** Read in its source, not compiled.
- **The Mac build paths** (B9).
- **The 15-second watcher** against a very fast writer. The caps assume that it can pass a cap by some GB.

#### Alternatives considered for Amendment 2

- **Option N: the compilers on the Playwright base.** Cheaper on disk (1.2 GB against 2.1 GB). Rejected: Chromium and Node in every Rust and Go job (B2.3).
- **Option O: one image for all kinds.** Rejected by the owner's ticket: a page job would carry the compilers.
- **Option P: `cargo vendor` or `cargo fetch` in the fetch container.** Both parse `Cargo.toml` of the repo and need a stub target. `cargo vendor` also reads the repo's `.cargo/config.toml`. Rejected for the script of B5.2, which reads the lock only.
- **Option Q: `rustup` in the image.** Rejected: it reaches `static.rust-lang.org`, and a `rust-toolchain.toml` can switch the toolchain.
- **Option R: a read-only cache of popular crates shared by all jobs.** Rejected: D3.1, and a stale or poisoned cache is a new supply-chain risk. Cold build times (B2.5) do not call for it yet.
- **Option S: a script for Go too (a `file://` module proxy).** Not tested. `go mod download` is the real tool, it needs only `go.mod` and `go.sum`, and it ran with only the proxy host in the log.
- **Option T: one fetch proxy and network for each kind.** Rejected (B4.1).
- **Option U: `GOPROXY=https://proxy.golang.org,direct` (the default).** Rejected: `direct` reaches VCS hosts on a 404.
- **Option V: a tmpfs for `/build`.** Rejected: tmpfs counts against the memory cap.

---

## Alternatives Considered

### Option A: Give `artifact_draft` an edit mode and add a browser check (fix Goal A only)
**Description:** Pass the existing page into the builder, and run a headless check after it writes.
**Pros:**
- Small change in code that exists.
- Days of work, not weeks.
**Cons:**
- No loop: the builder writes once and cannot react to what the browser shows.
- The edit mode becomes dead code when the development agent ships.
**Why rejected:** The owner chose the development agent as the goal, with the artifact fix as its first use case. Option A is work that D1–D10 replace.

### Option B: Claude Code as the harness
**Description:** Run Claude Code headless with an Anthropic key, as ADR-0050 D4 sketched.
**Pros:**
- The strongest coding harness that the owner knows.
- The owner trusts its results.
**Cons:**
- Anthropic models only.
- It mixes Seshat's agent with the owner's own coding agent.
**Why rejected:** Owner's decision. Claude Code stays the owner's tool. OpenCode keeps the models open and teaches a second harness.

### Option C: A separate VPS from day one
**Description:** Run the agent on its own small VPS (OVH VPS-2 or VPS-3, €7.21 to €10.40 a month excluding VAT).
**Pros:**
- The agent never runs on the production host.
- Its RAM and disk do not compete with production.
**Cons:**
- One more machine to patch and monitor before the idea has shown value.
**Why rejected:** Deferred, not rejected. D3.5 keeps the move to a launcher and configuration change, and D11 gives the owner the evidence to decide.

### Option D: One long-lived agent container for all jobs
**Description:** Run `opencode serve` in one container and give each job a folder and a session.
**Pros:**
- No container start for each job.
**Cons:**
- OpenCode sessions, caches and processes survive from one job to the next.
- The server password lives for the life of the container.
**Why rejected:** A job must not see what an earlier job left. A fresh container for each job gives that by construction.

### Option E: Put the agent on `cloud-sim`, as `run_python(network=true)` does
**Description:** Reuse the existing network and sandbox call.
**Pros:**
- No new network or proxy.
**Cons:**
- The container can reach Postgres, Neo4j, Elasticsearch and Redis.
- It can reach `caddy:8601`, which reads every user's artifacts.
- It has open internet egress.
**Why rejected:** The blast radius is the whole production data plane.

### Option F: Give the agent the Scaleway key, or use the cost gate's windows for the caps
**Description:** Put the vendor key in the container and rely on Scaleway billing limits, or enforce the caps with `CostGate` alone.
**Pros:**
- No metering route and no new counters to build.
**Cons:**
- No hard spend cap at Scaleway was confirmed. Their billing is postpaid.
- The model can read the key through its shell.
- The cost gate has no monthly window, keys no counter by job, and expires reservations after 180 seconds.
**Why rejected:** The cap must sit outside the agent, hold under parallel calls, and survive long calls.

### Option G: Self-hosted Forgejo for the repos
**Description:** Run a git server on the VPS.
**Pros:**
- Everything stays on our host.
**Cons:**
- One more service to run and back up.
- Every repo uses the production disk.
**Why rejected:** The owner chose a private GitHub organization.

### Option I: Give the agent a repo-scoped GitHub token, and let it push
**Description:** The agent pushes its own branch with a short-lived installation token.
**Pros:**
- No handoff container.
**Cons:**
- An installation token cannot be limited to one branch. The agent can rewrite or delete `main` before the token ends.
- Branch rules that stop it on private repos need a paid GitHub plan, and a second App identity.
- The agent needs GitHub egress.
**Why rejected:** The handoff of D8.8 keeps every GitHub write with the gateway, at no plan cost, and removes a credential from the container.

### Option H: Let the model decide that the owner asked directly, and skip the card
**Description:** The primary sets a flag such as `owner_requested=true`.
**Pros:**
- One tap less for a direct request.
**Cons:**
- The gate is then under the model's control.
**Why rejected:** A consent gate that the gated party can open is not a gate. D10.4 keeps the later direct path deterministic.

---

## Consequences

### Positive Consequences
- Seshat gets a write-test-fix loop for pages, which neither `artifact_draft` nor the primary has.
- The agent holds no production credential and no GitHub credential. Its network reaches only npm and one broker route.
- Every model call is metered on our side, with hard per-job and monthly caps that hold under parallel calls.
- Each delivered page has a repo and a commit, so a fix continues from history instead of from HTML alone.
- A check that the model does not control operates the page before it is published.
- The `DelegationExecutorProtocol` gets its first real implementation, and three dead adapters leave the tree.

### Negative Consequences
- New moving parts: the broker, the egress proxy, the agent, handoff and check images, two new tables and a job-spend table, a supervisor, a GitHub organization and App, a PWA job card.
- A new vendor (Scaleway) and a new budget role.
- The broker builds an OpenAI-compatible streaming route, which Seshat does not have today.
- The permission layer and `artifact_write_executor` both change in small ways (D10.3, D9.8).
- A job takes minutes, so the owner waits for a card instead of an answer in the turn.

### Risks and Mitigations

| Risk | Severity | Mitigation |
|---|---|---|
| Container escape on the production host | High | The D3.3 boundary. D3.5 keeps the move to a separate VPS a launcher change. |
| A compromised broker reaches production | High | No Docker socket, a restricted database role, an environment allowlist, interface-bound listeners (D4.3, D4.4). |
| The model misuses a job credential | Medium | Each credential grants only what the job may do anyway, and ends with the job (D6). Only the gateway writes to GitHub (D8.2). |
| A job uses up memory with no swap | Medium | 3 GB memory cap, one job at a time (D3, D9.3). |
| A preview model changes or disappears at Scaleway | Medium | The model is configuration (D5.13). The job record stores the model id. |
| The CSP mirror drifts from the Worker | Medium | The existing `verify-envelope` probe catches drift. The check records the manifest digest (D7.5). |
| Disk fills with workspaces and images | Low | The workspace is deleted at every end state (D3.4). The repos live at GitHub. |

---

## Implementation Notes

**Order of work (one phase per PR):**
1. The `dev-agent` network, the egress proxy, the agent image (OpenCode pinned, Chromium, Playwright, CSP server), the handoff image and the check image.
2. The broker: the two listeners, the model route with the job token table, the job and month counters, `dev_job_calls`, the 150-second call limit, the cost-gate role `dev_agent`, the control relay, the restricted database role.
3. The GitHub organization and App (the owner creates both), repo creation, the workspace clone, the handoff container and bundle import, the template repo with `AGENTS.md` and the test setup.
4. `dev_jobs` (in `docker/postgres/init.sql` and a migration), the supervisor with lease and recovery, `OpenCodeAdapter`, the launcher, the handoff, the publish check, idempotent delivery.
5. The native tool, the durable approval decision, its `permissions.yaml` ask rule and `tools.yaml` entry, and the deletion of the three old adapters.
6. The job events and the PWA job card.
7. The paid evaluation of D11, with a preflight.

**Prerequisites outside this repo:**
- The owner creates the Scaleway account and key, and puts the key in the secrets store.
- The owner creates the GitHub organization and installs the App.
- Master prunes the Docker build cache and unused images before the first job.

---

## Verification / Acceptance Criteria

These criteria are adjudicated on the umbrella ticket FRE-1679, after the implementation chain lands and deploys. They are not adjudicated at the merge of this ADR. Each criterion that inspects successful jobs first requires that such jobs exist, so an empty run cannot pass.

- **AC-1 — No job starts without its own approval.** Every `dev_jobs` row carries an approval request id. That id matches one persisted decision `approve` for the same session and tool. **Check:** SQL join of `dev_jobs` to `tool_approval_decisions` on `approval_request_id = request_id`, with the same session, `tool = 'start_dev_job'` and `decision = 'approve'` (D10.3, amended 2026-11-08). Seeded negatives: a denied card, a card left to time out, and a second job submitted with an approval id that was already used. None creates a job row, an agent container or a model call. *Fails if* any row lacks a matching `approve`, or a seeded negative creates a row, a container or a `dev_job_calls` row.
- **AC-2 — Spend never passes a cap, also under parallel calls.** At every point, a job's committed plus reserved spend is at most the €2 equivalent, and a UTC month's is at most the €30 equivalent. For each job, the count of broker-dispatched calls equals its `dev_job_calls` rows. **Check:** SQL over `dev_job_calls` and the counters. Seeded tests: (a) a job with its cap set to the €0.05 equivalent receives ten parallel calls, and the admitted reservations sum to at most the cap; (b) a call whose usage is missing ends the job as `cost_unknown` and keeps its worst-case reservation; (c) with a fake clock, spend reserved at 23:59 UTC on the last day of a month counts in that month, and the next month starts at zero; (d) a call held open past 150 seconds is ended and settled at its worst case before its cost-gate reservation expires. (e) With a fake clock, a call requested 100 seconds before a daily or weekly cost-gate boundary starts only after the boundary, and every counter it touched balances. *Amended by A1 (2026-12-05):* a job's cap is its start cap plus the job amounts of its approved steps, and a month's cap is €30 plus the month amounts of the approved steps of that month. AC-11 adjudicates these totals. *Fails if* any sum passes its cap, a seeded test admits more than its cap, a month boundary is wrong, a cost-gate reservation of the role expires while active, or a call has no ledger row.
- **AC-3 — The agent container cannot reach production, GitHub or an earlier job.** A probe runs inside a live agent container and reports:
  - connection failure for Postgres, Neo4j, Elasticsearch, Redis, `caddy:8600`, `caddy:8601`, the gateway, the broker's control listener, the host, `169.254.169.254`, `github.com`, an IP literal, an IPv6 address, a host off the allowlist, and an allowlisted host on another port.
  - success for `registry.npmjs.org` through the proxy.
  - an environment with exactly the D6 credentials, the proxy variables and the declared runtime variables, and no file of an earlier job in any writable path or in OpenCode's state.
  A port scan of the broker from each network finds only the listener of D4.3 for that network. The control relay refuses a target other than the current job's container. The broker's database role is refused on `dev_jobs`, `artifacts` and `users`. `docker inspect` of the agent, handoff and check containers shows the D3.3, D7.3 and D8.8 flags and limits, and no socket or host mount. A seeded agent commit that rewrites `main` in the workspace does not change `main` on GitHub. **Check:** a committed probe script and inspect report, run on every image change and on two consecutive jobs. *Fails if* any forbidden target answers, any extra variable or earlier-job file is present, a refused probe succeeds, a flag, limit or mount differs, or `main` changes outside D8.9.
- **AC-4 — The published page is the committed page, once.** At least one build job succeeded. For every `succeeded` job, the SHA-256 of the artifact bytes in R2 equals that of `dist/index.html` at the result commit, and the result commit is the head that the gateway pushed to `job/<job-id>` from the handoff bundle. A seeded crash at each of four points (before upload, after upload, after the row insert, before the end state), followed by recovery, leaves exactly one R2 object and one `artifacts` row, and the job ends as `succeeded`. **Check:** a script over all succeeded jobs, and the seeded crash test. *Fails if* no build succeeded, a hash pair differs, or a crash leaves a duplicate or an orphan.
- **AC-5 — A fix continues the right history, and imports only the owner's page.** At least one fix of an agent-built page succeeded. For each such fix, the result commit descends from the source job's result commit in the same repo. A fix of a page that the agent did not build, larger than 256 KB, succeeds, and the SHA-256 of `dist/index.html` at its base commit equals that of the source artifact's R2 bytes. A fix request with another user's artifact id is refused, and no repo is created. A seeded fix that starts from an older version, while `main` holds a later fix, publishes its page and leaves `main` unchanged. **Check:** the GitHub compare API per fix job, and the two seeded requests. *Fails if* no such fix succeeded, a history check fails, the large page fails to import or its hash differs, the cross-user request creates anything, or the older-version fix moves `main` or fails.
- **AC-6 — The publish check stops broken pages and passes good ones.** Seeded pages: one that throws only when a button is clicked, one that calls `fetch()`, and one whose repo has no test. Each ends as `failed_check`, with no artifact row. A known-good page that uses the Chart.js toolkit passes. A mutation test breaks the asserted interaction in a passing repo, and that repo's tests then fail. Every check result carries the three digests of D7.5. **Check:** the seeded jobs' rows and the `artifacts` table. *Fails if* a broken page is published, the good page fails, the mutated repo's tests still pass, or a digest is missing.
- **AC-7 — The job outlives the turn and the gateway.** The turn that starts a job ends within 10 seconds after approval. The job's end state reaches a client that stays connected, and a client that connects after the end. A gateway restart in the middle of a job, made just after a lease renewal, ends that job as `failed` with `supervisor_restart` once its lease expires. After that, its container is gone, its job token is revoked, and its end state reaches the session. A seeded supervisor that is paused past its lease, while recovery takes the job, performs no external action after it resumes. **Check:** the turn trace, `session_events`, `docker ps`, the job token table, and the seeded restart. *Fails if* the turn waits for the job, a client misses the end state, the restarted job is left running or without an end state, or the paused supervisor starts a container, writes to GitHub or writes to R2 after it resumes.
- **AC-8 — One job at a time, and the limits end a job cleanly.** A second request while a job is active is refused, with no row and no container. A seeded job that passes 30 minutes ends as `timed_out`. A seeded job that reaches the month cap is refused at creation. Each seeded end leaves no container and no `active` job token. **Check:** the seeded requests, `docker ps` and the job token table. *Fails if* two jobs run at once, or a seeded end leaves a container or an active token.
- **AC-9 — The evaluation is complete and decided.** The D11 report on FRE-1679 lists, for each model and each of three runs: the job id, the check result, the owner's blind rating, the spend and the duration. It also records the owner's dated decision on continuing and on the move to a VPS. **Check:** the report and the decision comment. *Fails if* a model, a run, a rating or the decision is missing. This criterion sets no pass mark for the agent's quality. That judgement is the owner's.
- **AC-10 — Production keeps its memory.** During the evaluation window, Docker's retained events show no OOM kill for any container, including the agent and check containers. **Check:** `docker events --filter event=oom` for the window, and the kernel log. *Fails if* any OOM kill appears. *Amended by Amendment 2 (2026-12-23):* a container with the label `seshat.dev_job` that passes its own memory cap is a failed job, not a production event, so the check counts OOM kills of containers without that label. The job's own kill shows on its card. The owner accepted this change on 2026-12-23.

**Criteria of Amendment 1.** Adjudicated on FRE-1679 after the amendment's tickets land and deploy.

- **AC-11 — The budget grows only by an approved step.** Seeded jobs with the job cap set to a small value: (a) a call that does not fit pauses the job, and the job card shows the question; (b) **Extend** raises the cap by the step, and the same OpenCode session continues and makes its next call; (c) **Stop**, and no answer in 15 minutes, each end the job as `cap_reached` with its work saved; (d) a second answer to the same step, and an Extend after the 15-minute stop, change nothing; (e) a direct INSERT of a second active job while one job waits is refused by the one-job index; (f) a call in flight that settles as `cost_unknown` while the token is `paused` stops the job, and a later Extend does not start it again. For every job, committed plus reserved spend is at most the start cap plus the job amounts of its `extend` rows. For every UTC month, committed plus reserved spend of the role is at most €30 plus the month amounts of the `extend` rows of that month. Every pause row has one answer row, or its job is still waiting. **Check:** the seeded tests, `dev_job_pauses`, `dev_job_extensions`, `dev_job_spend`, `dev_month_spend` and `dev_job_calls`. *Fails if* spend passes an approved total, a job continues without an `extend` row, a stale or late answer changes a cap or a token, or a waiting job lets a second job start.
- **AC-12 — No end state loses the agent's work.** Seeded jobs that end as `failed`, `cap_reached`, `timed_out` and `failed_check`, each with changes that the agent did not commit. Each has a `job/<job-id>` branch on GitHub that holds those changes, and its save commit holds no path from the exclude list. More seeds: a symlink, a link that the agent committed (the job records `tree_has_link`, as today), a save step that reaches the wall-clock limit (the branch holds the agent's commits), a file over 100 MB, a `.gitignore` with `!node_modules/`, a recovery save, a workspace over the total limit after three agent commits (the branch holds the three commits, and the job records `save_too_large`), and a job with no commit that is over the limit (no branch, and the record says why). Two saves of the same work give the same commit id. **Check:** the GitHub compare API for each seeded job. *Fails if* a branch is missing, a change is missing, an excluded path, a link or an oversize file is in a save commit, or `main` moves for a job that did not pass.
- **AC-13 — The Python check stops broken programs and passes good ones.** Seeded `python` repos: one with no test, one whose test fails, one whose console script exits with an error on `--help`, one whose lock needs a source distribution, one whose lock names a URL off PyPI, one whose `[tool.uv]` allows builds and whose lock has a dependency with no wheel, and one with a path dependency whose `setup.py` writes a marker file. Each ends as `failed_check`, and no marker appears. A known-good `uv` project with one PyPI dependency passes. A `python` request with mode `fix` is refused with no row. **Check:** the seeded jobs' rows and the marker check. *Fails if* a broken repo passes, the good repo fails, a marker appears, or the `fix` request creates anything.
- **AC-14 — The sandbox reaches PyPI and nothing more.** The AC-3 probe adds `pypi.org` and `files.pythonhosted.org` as successes from the agent container. From the fetch container, only those two hosts answer, and `registry.npmjs.org`, the agent's proxy, the broker and an agent container are refused. Every refusal of AC-3 stays a refusal. The broker's database role is refused an update of the cap column of `dev_job_tokens`, and any write to `dev_month_caps`, `dev_job_pauses` and `dev_job_extensions`. The inspect report covers the fetch container. **Check:** the committed probe script. *Fails if* a PyPI host is refused, any target that AC-3 refuses answers, the fetch container reaches a refused target, a refused grant succeeds, or the inspect report lacks the fetch container. *Amended by Amendment 2 (2026-12-23, accepted by the owner):* the fetch clause now reads "only `pypi.org`, `files.pythonhosted.org`, `static.crates.io` and `proxy.golang.org` answer" (B4.1), and `registry.npmjs.org`, `index.crates.io` and `sum.golang.org` are refused from the fetch container. Every other target of this criterion stays as written. AC-19 holds the probe for the new list.
- **AC-15 — A phone notification comes only for an unanswered question.** For the budget question and for the approval card: a question answered in 60 seconds sends no push, and a question left for more than 60 seconds sends one push. **Check:** a unit test with a fake clock for each, `owner_ntfy` logs, and one live check by the owner. *Fails if* a push goes before 60 seconds, goes for an answered question, or goes twice.

- **AC-16 — The owner chooses the model, and the model does not.** The approval card offers the three build models, with GLM-5.3 selected. A job approved with Sonnet 5 runs every call on Sonnet 5: its token, its `dev_job_calls` rows and its job row name that model. A tool call whose arguments name a model is refused before the card. **Check:** a seeded approval for each model, and `dev_job_calls`. *Fails if* a job runs on another model than the card's choice, or a model-written argument chooses the model.
- **AC-17 — The new limits bind.** A seeded job runs past 30 minutes and ends as `timed_out` after 60 minutes of running time, with paused time not counted. With the `_total` weekly counter full, a `dev_agent` call is still admitted by the cost gate, and the job and month counters still bind. **Check:** fake-clock tests, and the cost-gate configuration that the broker loads. *Fails if* a job ends at 30 minutes, runs past 60 minutes of running time, or a `dev_agent` call is refused by `_total`.

**Criteria of Amendment 2.** Adjudicated on FRE-1954 after the stages land and deploy. Each criterion that inspects successful jobs first requires that such jobs exist.

- **AC-18 — The images hold what the amendment says, and nothing more.** For `seshat-dev-rust-check`, `seshat-dev-rust-agent`, `seshat-dev-go-check` and `seshat-dev-go-agent`: the unpacked sizes are at most 1.2 GB, 1.6 GB, 0.5 GB and 0.95 GB, and the four together (shared layers once) at most 2.4 GB. `rustc`, `cargo` and `cargo-clippy` print 1.100.1 and `go version` prints go1.27.5, the pins of B7. `opencode --version` prints the pin of D2.1. No image holds `node`, a browser or `rustup`. The Go images hold no `gcc`. The page, Python, fetch and check images of today hold none of `rustc`, `cargo` and `go`. `docker inspect` of each new profile shows the memory, CPUs, process limit, `--cpu-shares 128`, `--oom-score-adj 1000` and flags of B3, no network for a check profile, and no socket or host mount. The probe reports an environment equal to `env_fixed` (B3.4). **Check:** `make dev-agent-verify`, extended. *Fails if* a size, a version or a flag differs, a compiler is in an old image, or the environment has a variable that `env_fixed` lacks.
- **AC-19 — The sandbox reaches the new hosts and nothing more.** From a Rust and from a Go agent container, the probe succeeds for `index.crates.io`, `static.crates.io`, `proxy.golang.org` and `sum.golang.org`, and for the three hosts of AC-14. It is refused for `crates.io`, `github.com`, `static.rust-lang.org`, `go.dev`, `dl.google.com`, `storage.googleapis.com`, `golang.org`, an allowed host on port 80, and an IP literal. From the fetch container only `static.crates.io`, `proxy.golang.org` and the two PyPI hosts answer. `index.crates.io`, `sum.golang.org` and the npm registry are refused there, and so are the targets of AC-14. Seeded: (a) a repo with a `rust-toolchain.toml` that asks for `nightly`: `rustc -vV` in its check prints 1.100.1; (b) a `go.mod` with `go 1.99` and `toolchain go1.99.0`: the Go check fails, and the proxy log of that run shows no connection. **Check:** the committed probe script, and the proxy logs. *Fails if* a refused host answers, an allowed host fails, or a toolchain is downloaded.
- **AC-20 — The Rust check stops broken programs and passes good ones.** Seeded `rust` repos each end as `failed_check` at the named step: no test (`test`); a failing test (`test`); a compile error (`build`); a clippy warning (`clippy`); a binary that fails `--help` (`run`); a lock with a git source, a lock with another registry, a lock with a wrong checksum (each `fetch`); a lock that `Cargo.toml` does not match (`build`); a crate in the repo whose `build.rs` writes a marker file to the fetch volume, and a path dependency inside the repo with a proc macro that does the same (no marker appears: the fetch container holds no repo code); a `build.rs` that opens a connection (it fails: no network); a `.cargo/config.toml` that replaces the source (the build still uses the vendor folder); a `.cargo/config.toml` with a `build.rustc-wrapper` and a `target.<triple>.runner` that point to a file that the repo's `build.rs` writes under `/build` (expected `failed_check`; see B5.4 for what stage 3 does if it passes). A known-good program with `clap` and `serde` passes. A known-good program with `reqwest` and its default TLS passes inside the limits of B3. The check run twice gives the same steps and the same count of passed tests. A `rust` request with mode `fix` is refused with no row. **Check:** the seeded jobs' rows and the marker check. *Fails if* a broken repo passes, a good repo fails, a marker appears, or the two runs differ.
- **AC-21 — The Go check stops broken programs and passes good ones.** Seeded `go` repos each end as `failed_check`: no test; a failing test; a compile error; a `go vet` error; a `go.sum` with a missing line; a `go.mod` that needs a newer Go; a `replace` to a remote host; a file that imports `"C"` (the build fails with `CGO_ENABLED=0`); a `vendor/` folder with changed code and a `modules.txt` that fits it (the check ignores the folder, so the result follows the real module). A known-good program with one web dependency (`chi` or `gin`) passes. The check run twice gives the same steps and the same count of passed tests, and the test step reports no `(cached)` line. A `go` request with mode `fix` is refused with no row. **Check:** the seeded jobs' rows. *Fails if* a broken repo passes, a good repo fails, or the two runs differ.
- **AC-22 — The limits bind, and production keeps its memory.** In a live container of each new profile, `memory.max`, `cpu.max`, `cpu.weight` (21), `pids.max` and `/proc/self/oom_score_adj` (1000) read the values of B3. A seeded job with a `/build` cap of 64 MB (a test setting) writes 128 MB: the watcher stops it, the job ends through the save step with the reason `volume_too_large`, and its volumes are gone. Each toolchain job emits the event `dev_job_resource_peak` with the peak memory and the peak size of `/build`. In the evaluation window of AC-10, `docker events --filter event=oom` shows no kill of a container that has no label `seshat.dev_job`. A kill of a job container is a failed job, and it appears in its card. No test loads the production server. **Check:** the inspect report, the cgroup files, and the events. *Fails if* a value differs, a job passes its volume cap without a stop, or a container without the label is OOM-killed.
- **AC-23 — The tool, the card and the database know the new kinds, and the prompt stays small.** The tool lists the kinds of its stage in the enum, and refuses an unknown kind, and `rust` and `go` with mode `fix`, before the card. The database refuses `('rust','fix')`, `('go','fix')` and `('x','build')`. The approval hash differs for two calls that differ in `kind` only. The job card of the PWA shows a repo link, the steps of the check and the phase labels for `rust` and `go` as it does for `python`. `cargo test` and `go test` count as test runs in `agent_test_runs`. `test_fre1944_base_prompt_size.py` passes with the text of B8 (62,405 characters at stage 4, 62,417 at stage 6) and a limit that is not above 62,500. Page and Python jobs run as before: the seeds of AC-6 and AC-13 pass again. **Check:** the unit tests, and one page job and one Python job after the deploy. *Fails if* a refusal is missing, the card hides the kind, the limit is raised, or a page or Python seed changes its result.
- **AC-24 — The library watch covers both compilers and the images.** `config/third_party_inventory.yaml` holds `rust-toolchain`, `go-toolchain-image` and `go-version` (B7.3). `test_third_party_inventory.py` passes. A dry run of `scripts/dependency_report.py` finds the newest release for each of the three, and reports none as "no release on the track". A test compares the archive checksums and the image digest in the Dockerfiles with the constants of B7. **Check:** the test, and the dry run. *Fails if* a pin has no entry, an entry has no file, or a checksum differs.
- **AC-25 — One real job for each language.** With the owner's go on FRE-1954, on the local model: one Rust job and one Go job, each a small command-line program with one dependency, tests and a passing check. Each ends as `succeeded`, with all steps of its check passed, `main_moved = true`, no artifact, and a repo link on the card. The check, run twice on the result commit, gives the same steps and counts. The report records the phase times, the peak memory and the peak size of `/build`. **Check:** the job rows, the card, and the events. *Fails if* a job does not end `succeeded`, a step fails, the two runs differ, or a peak passes its limit.

**Coverage of the decision by the criteria:**

| Decision | Criteria |
|---|---|
| D1 scope, `dist/` contract | AC-4, AC-6 |
| D2 OpenCode pinned, adapter, permission file | AC-3 (inspect report records the image digest and OpenCode version), AC-4 |
| D3 per-job container and its boundary | AC-3, AC-10 |
| D4 network, broker listeners, egress proxy | AC-3 |
| D5 metering, caps, ledger | AC-2, AC-8 |
| D6 credentials | AC-3, AC-7, AC-8 |
| D7 publish check | AC-6 |
| D8 repos, branch, handoff, import | AC-3, AC-4, AC-5 |
| D9 job record, supervisor, recovery, delivery | AC-4, AC-7, AC-8 |
| D10 consent, durable approval, async card | AC-1, AC-7 |
| D11 evaluation | AC-9 |
| A1 budget steps, caps the broker cannot change | AC-11, AC-2, AC-14 |
| A2 saved work at every end state | AC-12 |
| A3 two kinds, the Python check | AC-13 |
| A4 PyPI, `uv`, the fetch container | AC-14 |
| A5 notification after 60 seconds | AC-15 |
| A6 evaluation | AC-9 |
| A1 Q1 weekly total, Q3 time limit | AC-17 |
| A1 Q2 model chosen on the card | AC-16 |
| B1 four kinds | AC-23 |
| B2 images, caches, size watcher | AC-18, AC-22 |
| B3 limits and the load on production | AC-22, AC-10 |
| B4 hosts, toolchain downloads off | AC-19 |
| B5 Rust fetch and check | AC-20 |
| B6 Go fetch and check | AC-21 |
| B7 pins and the library watch | AC-18, AC-24 |
| B8 tool text and the size guard | AC-23 |
| B9, B10 delivery and the stages | AC-25 |

---

## References

- FRE-1679 — the owner's request and the decision log (comments of 2026-10-24)
- [ADR-0050](ADR-0050-remote-agent-harness-integration.md) — Remote Agent Harness Integration (Accepted). D4 and D6 superseded by this ADR.
- [ADR-0063](ADR-0063-primitive-tools-action-boundary-governance.md) — Primitive tools and action-boundary governance, Amendment A (approval fails closed)
- [ADR-0065](ADR-0065-cost-check-gate.md) — Cost check gate (the role `dev_agent` joins its daily and weekly caps)
- [ADR-0069](ADR-0069-r2-backed-artifact-substrate.md) — R2-backed artifact substrate
- [ADR-0077](ADR-0077-artifact-draft-subagent-generation.md) — Artifact draft (Implemented). Not changed. Its edit mode is not built.
- [ADR-0089](ADR-0089-artifact-execution-security-model.md) — Artifact execution security model (the sealed box, the curated toolkit)
- [ADR-0132](ADR-0132-outbound-authenticated-egress.md) — Outbound authenticated egress, D2 (credential custody: a provider key stays in the application)
- [ADR-0141](ADR-0141-one-llm-dispatch-path.md) — One LLM dispatch path, D1 and D2 (every call rides `LiteLLMClient` with the egress guard)
- [ADR-0156](ADR-0156-skills-and-tools-follow-the-industry-standard.md) — Skills and tools follow the industry standard, D8 (deny/ask/allow)
- `docs/research/2026-10-24-fre-1667-opencode-context-and-prompts.md` — OpenCode study (compaction, prompts, skills)
- OpenCode docs at upstream commit `5e4aa55c` (2026-10-24): `cli/commands.mdx` (`serve`, `run`), `cli/web.mdx` (server password), `permissions.mdx` (unmatched rule asks), `providers.mdx` (OpenAI-compatible `baseURL`), `network.mdx` (`HTTPS_PROXY`), `instructions.mdx` (`AGENTS.md`), `build/client/effect.mdx` (event stream)
- [GitHub: best practices for creating a GitHub App](https://docs.github.com/en/enterprise-cloud%40latest/apps/creating-github-apps/about-creating-a-github-app/best-practices-for-creating-a-github-app) — installation tokens are repository-scoped, not branch-scoped (Option I)
- [Scaleway Generative APIs pricing](https://www.scaleway.com/en/pricing/model-as-a-service/), [supported models](https://www.scaleway.com/en/docs/generative-apis/reference-content/supported-models/) and [data privacy](https://www.scaleway.com/en/docs/generative-apis/reference-content/data-privacy/)
- [OVHcloud VPS range](https://www.ovhcloud.com/fr/vps/) — prices for Option C
- [The Cargo Book 1.100.1: registry index](https://doc.rust-lang.org/1.100.1/cargo/reference/registry-index.html) and [configuration](https://doc.rust-lang.org/1.100.1/cargo/reference/config.html) — the sparse index, `dl`, `--config` precedence, proxy variables, source replacement (Amendment 2)
- [Go modules reference](https://go.dev/ref/mod) and [Go toolchains](https://go.dev/doc/toolchain) — `GOPROXY`, `-mod=readonly`, `GOTOOLCHAIN` (Amendment 2)
- [Rust release manifest 1.100.1](https://static.rust-lang.org/dist/channel-rust-1.100.1.toml) and [the Go download list](https://go.dev/dl/?mode=json) — the checksums of B7 (Amendment 2)
- [OpenCode LSP servers](https://opencode.ai/docs/lsp/) — disabled by default; `lsp: false` (Amendment 2)

---

## Status Updates

### 2026-10-24 - Proposed
**Changed By:** adr seat (Opus), after the owner's go ("write it up") on FRE-1679
**Reason:** Discussion with the owner completed. Decisions recorded on FRE-1679.

### 2026-11-08 - D10.3 and AC-1 amended
**Changed By:** build seat (Opus), FRE-1687, at master's gate request on PR #1439
**Reason:** The decision record moves from a `session_events` row to the table `tool_approval_decisions`. The 24-hour TTL sweep deletes session events, and a retained decision row would hide a replay gap from a reconnecting client. The intent of D10.3 does not change.

### 2026-12-05 - D5.13 amended: the vendors and models are the owner's three build models
**Changed By:** build worker, FRE-1808, after the owner's decision on FRE-1689 ("glm-5.3, sonnet, gpt. I want cost effective and high quality.")
**Reason:** D5.13 named Scaleway as the one vendor and `deepseek-v4.1-flash` as the default. The owner builds with GLM-5.3, Sonnet and GPT. The broker now routes to `glm-5.3-scaleway` (Scaleway), `claude_sonnet` (Sonnet 5, Anthropic) and `gpt-6.1-sol` (GPT-6.1 Sol, OpenAI). DeepSeek stays a route and is no longer the default. The default is `glm-5.3-scaleway`: it has the lowest output price of the three, its provider is the one that the broker already uses, and its catalog entry carries the measured limits of FRE-1692 and FRE-1699.

What this changes in the text above:

- **D5.2.** The broker's egress guard allows the hosts of the providers that its models name (three hosts), not the Scaleway host alone. It refuses to start if the guard allows any other probe host, or if the key of one of those providers is empty. The broker holds the Anthropic and OpenAI keys. The agent container still holds no key.
- **D5.8.** Each route keeps every broker rule: the job token names one model, the call limit is 150 seconds, the broker reserves the worst case before the call and settles with the cost that the reported usage gives. Prompt caching is used where the route can use it. A cached token settles at the cached price where litellm's price map has one (Sonnet 5 and Sol). Scaleway has none in the catalog, so cached input there settles at the full price.
- **Models.** The catalog prices per million tokens are about $2.12 in and $6.49 out for GLM-5.3, $2 and $10 for Sonnet 5, and $2 and $10 for Sol up to 272,000 prompt tokens. The caps do not change: EUR 2 for each job and EUR 30 for each month. A job that reaches the cap is a result of the paid run (FRE-1689), not a fault of the broker.
- **Unchanged.** D5.13 says the model is a configuration value and not a tool argument. The `dev_job` tool still runs a job on `default_model`.

What the review of the same change added (FRE-1808, 2026-12-05):

- **The request is rebuilt.** The agent controls the request body, and litellm forwards hosted tools (web search and fetch, code execution, an advisor tool with a model of the caller's choice, a remote MCP server) that the reservation does not price. The route accepts a tool only as `type: function` and rebuilds it from its name, description, parameters and `strict`. It accepts `tool_choice` only as `auto`, `none`, `required`, or a function that is in the request. It rebuilds each message from the known message and block keys, so a message-level `cache_control` (for example `ttl: 1h`, which bills a write at twice the input price) cannot pass. Anything else is a 400 before a reserve. The client also counts a message-level marker in its limit of four breakpoints.
- **The prompt bound counts what leaves (FRE-1810 review).** litellm 1.106.0 (and 1.114.2, re-measured in FRE-1937) replaces each `$ref` of an Anthropic tool schema that has `definitions` or `components.schemas` by a full copy of its target (`sanitize_input_schema_for_anthropic`), so a schema of 22 KB can leave as 700 KB, after the bound was counted. The route refuses a tool schema with a `$ref` (a 400 before a reserve), because OpenCode 2.2.5 sends none: its eight tools (read in the agent image with a fake provider on loopback, no network) have no `$ref`, `$defs`, `definitions` or `components`. A schema with no `$ref` has nothing to copy. The broker also refuses to start if the price map holds a `tiered_pricing` table for one of its models, because litellm reads that table before the `_above_<N>k_tokens` keys (1.106.0 and 1.114.2) and the reservation does not.
- **The reservation is the worst case.** It uses the highest input and output price that a call of the broker can bill, from litellm's price map (never below the catalog price): a five-minute cache write for Sonnet (1.25x input), and for Sol the tiers that the call's prompt bound can reach (FRE-1810, below). The broker sends no service tier, no batch and no extended cache lifetime, so the keys for those are not prices of this route.
- **The reservation counts only the price tiers that the call can reach (FRE-1810, 2026-12-05).** The first version of the rule reserved every call of a model at its highest tier. For Sol that was a $5 cache write and $15 output, about twice the normal tier, so a small call reserved about three times its real cost. The prompt bound of a call is an upper bound on its prompt tokens. A tier "above N tokens" applies only when the prompt is above N, so the reservation counts a tier only when the bound is above N. The rule is the one of litellm 1.106.0, which settles the cost (`_get_token_base_cost` in `litellm_core_utils/llm_cost_calc/utils.py`; litellm 1.114.2 moved the price engine into Rust and a test still runs its own cost on both sides of the 272,000 boundary, FRE-1937): it compares `usage.prompt_tokens` with N and applies the tier above N, not at N (for xAI at N and above). The same rule holds for every model. For Sol, a call with a bound of 272,000 or less reserves a $2.50 cache write and $10 output per million tokens. A larger call reserves $5 and $15. The smallest call of a job (the test of `cap_reached`) is priced at the lowest tier. The catalog price stays the floor, and the caps do not change.
- **Sonnet thinking in a tool loop.** Anthropic needs the signed thinking blocks of the last assistant turn back on the next call. The broker keeps them in a bounded store in memory, under the job token and the tool call ids, and puts them back before the matching turn. If a block is missing (the broker restarted, or the store dropped it), that call and the rest of the loop go out with thinking off. A forced tool choice (`required`, or a named function) becomes `auto` on this dialect, because Anthropic refuses a forced choice while thinking is on.

Not yet measured: the first paid calls on Sonnet 5 and Sol belong to FRE-1689. The thinking round trip is proven on the wire with a fake provider, and no request has gone to Anthropic.

### 2026-12-05 - Amendment 1 proposed: budget steps, saved work, Python programs
**Changed By:** master, after the owner's decisions of 2026-12-05 on FRE-1689 (job `6d94d440`)
**Reason:** A large build spent the €2 job cap in 3 minutes, and the failed job kept nothing. The owner chose USD 5 steps that they approve, saved work at every end state, tests and validation for every build, and Python programs with `uv` and PyPI. The owner answered the four open questions (A1, Q1–Q4) the same day. An independent review (second-opinion, 2026-12-05) found 4 blocking defects in the first draft: a Python check that could not pass a good project, token status rules for `paused`, a stale AC-2 and no month bound, and a save step that could lose commits. This text fixes all four. A second pass found one more (the control relay must stay open for a `paused` token), also fixed.

### 2026-12-05 - Accepted, with Amendment 1
**Changed By:** master, on the owner's acceptance ("Accepted an approuved", 2026-12-05)
**Reason:** The owner accepted Amendment 1 and approved its six tickets: FRE-1822 (saved work), FRE-1823 (limits), FRE-1824 (model on the card), FRE-1825 (PyPI and `uv`), FRE-1826 (budget steps), FRE-1827 (Python jobs). The ADR status moves from Proposed to Accepted. Until then it had stayed Proposed, although the design was live.

### 2026-12-06 - A1.11 verified, and A1 built (FRE-1826)
**Changed By:** FRE-1826 builder
**Reason:** The spike on the pinned OpenCode image answered both questions of A1.11 with yes (see A1.11). One detail follows from it: the paused refusal is a 403, because OpenCode retries a 429. The migration is 0046. The broker reads the caps from `dev_job_tokens.job_cap_usd` and `dev_month_caps`. The supervisor, the job card, the WebSocket message `DEV_JOB_BUDGET_DECISION` and the PWA buttons follow A1.4 to A1.8. The push of A5 waits 60 s and reads the answer row once.

### 2026-12-06 - D8.3 amended: repo names follow a convention (FRE-1828)
**Changed By:** FRE-1828 builder, on the owner's decisions of 2026-12-06 ("the private repos created in the private org should be name appropriately as to indicate what they contain or context. Equally, establish a naming convention."; type is page, app, script or lib, not the language)
**Reason:** Every new repo was `page-<8 hex>`, a name that said nothing about the content, and a Python job got `page-` too. D8.3 now reads `<type>-<name>-<8 hex of the job id>`. The three existing repos are renamed once, with `scripts/migrate_fre1828_rename_job_repos.py` (a dry run by default), through the dev-agent App: the rename needs `administration: write`, which the App holds already for repo creation. GitHub keeps a redirect from the old name. The guard of the GitHub client keeps accepting `page-<8 hex>` until that script has run.

### 2026-12-06 - Job repos get Dependabot alerts, and nothing else of the project's CI (FRE-1832)
**Changed By:** FRE-1832 builder, on the owner's decision of 2026-12-06 (option c; "Stay on free for now", "It was option c", "1 go")
**Reason:** The owner asked that the job organization follow the same CI configuration and rules as the Seshat project. The organization is on the GitHub Free plan. On Free, a private repo has no rulesets and no CodeQL. A Team plan (USD 4 per user a month) would add rulesets. GitHub Code Security (USD 30 per active committer a month) would add CodeQL. The owner chose to stay on Free. The decision:

- Seshat's own sandbox check stays the only gate for `main` (D8.9 does not change). No GitHub Actions workflow is added to a job repo.
- `GitHubAppHost.create_private_repo` turns on Dependabot alerts for each repo that it creates or finds again (`PUT /repos/{owner}/{repo}/vulnerability-alerts`). GitHub turns on the dependency graph in the same call. The call needs `administration: write` ("Permissions required for GitHub Apps"), which the App holds already for repo creation. The App's permissions do not change. A failure is logged as `dev_agent_dependabot_alerts_failed` and does not fail the job, because the alerts inform the owner and do not gate anything.
- The repo that existed before this change gets the alerts once, with `scripts/enable_dependabot_alerts_fre1832.py` (a dry run by default; `--apply` acts). Both modes read the state first (`GET` on the same path needs `administration: read`; 204 is on, 404 is off), and `--apply` reads again after the call.
- No Dependabot security-update pull requests and no `dependabot.yml`: a job repo gets no automatic pull request.

### 2026-12-16 - D5.13 amended: Qwen4 on the owner's Mac is the default build model (FRE-1864)
**Changed By:** FRE-1864 builder, on the owner's decision of 2026-12-16 ("Seshat also used a dedicated build model - Hermes had success with Qwen4 - we should set Seshat to use Qwen4 as well.")
**Reason:** Hermes built a tool on Qwen4 in 46 minutes at no cost per call. The job of 2026-12-05 on GLM-5.3 sent 829,819 input tokens and reached its cap. The owner's three paid models and DeepSeek stay on the card.

- **D5.13.** The broker also routes to `qwen4-35b-a3b` on the provider `slm_local`. It is the default and the first model of the card.
- **D5.2.** The egress guard also allows the host of the model server: `AGENT_SLM_BASE_URL`, the Caddy model listener (`caddy`). Caddy adds the Cloudflare credential, so the broker holds no key for this model. The guard matches a host and not a port, so it cannot tell `:8600` from `:8601`. Caddy refuses the broker's pinned cloud-sim address (`172.25.0.200`) on every listener except `:8600` (`broker_refuse`).
- **D5.8.** A model on a local provider costs 0 per call. The route reserves 0 and settles a known cost of 0, so no cap stops it. A cloud model with no price is still refused. The 3,600 s job limit still applies. A local call has its own limits (review of FRE-1864): 16,384 output tokens (paid: 8,192), a 600 s deadline (paid: 150 s), a 98,304-token prompt window (a larger prompt is a 400 `context_length_exceeded`) and one call in flight for each local provider, because the gateway shares the server slots. *Amended by FRE-1983 (2026-12-24):* the output limit is 32,768 tokens (the catalog's 16,384 binds the chat, not this route), the deadline is 720 s, and the prompt window is 80,000 tokens, so that the window, its estimate margin, the overhead and the largest output fit the 131,072-token pool. The route passes the deadline to the client.
- The broker does not forward the agent's `temperature` to this model: the catalog mode owns the sampler, as the gateway sends it. OpenCode 2.2.5 sends none for it (measured).

### 2026-12-22 - OpenCode moves from 2.2.5 to 2.6.6 (FRE-1934)
**Changed By:** FRE-1934 builder, on the owner's go of 2026-12-22 ("I'm in favor of the update", FRE-1679).
**Reason:** 2.2.5 has the high advisory GHSA-6rrh-crf8-pfvx (a web page can make the server serve an HTML file that calls `/api/shell` and skips the permission rules). Upstream fixed it in 2.2.6 (PR 62422). During development the image takes the current OpenCode version (owner, 2026-12-05); it is pinned when the agent is in production.

- **D2.2.** The pin is 2.6.6 (`Dockerfile.browser`, `container_profiles.yaml`, the inventory). The wire shapes that the adapter reads are the same as on 2.2.5, except that the tool set lost `skill`. A1.11 holds on 2.6.6: a 403 ends the run, a 429 and a 5xx are retried, an interrupt and a resume work.
- **D2.4.** `opencode.json` sets `"automations": false` and `"warming": false`. Deny-all alone does not stop an automation: a prompt automation that the API creates runs, and each run is a model call. Cache warming is off by default; the file says so, so a Console workspace config cannot turn it on.
- **A1.11 (adapter).** Since 2.3.1 a shell command that outlives its `timeout` moves to the background, and a finished job wakes the session with a synthetic message, so a second `session.execution.succeeded` follows the first. The adapter ends a run only on an end event after OpenCode delivered its own prompt (the answer of `POST /api/session/{id}/prompt` carries the inbox id, and `session.inbox.delivered` names it). It does not wait for a background job.
- **Checked, not changed (D2.5).** The shell tool applies `external_directory` to a command only for some shapes. On 2.2.5 and on 2.6.6 alike (probed with a fake model, 2026-12-22): `cat /etc/passwd`, `ls /etc`, `bash -c 'cat /etc/passwd'` and `cat $(echo /etc/passwd)` run and return the file; `cd /etc && ls` is refused. So this is not new in 2.6.6, but it is weaker than the FRE-1805 text suggests. The container (read-only root, no network, no secrets) is the boundary. The permission endpoint that `test_opencode_permissions_live.py` asks is not the shell tool's own check.
- **Request shape.** The model request of 2.6.6 has the same keys as 2.2.5 (`max_completion_tokens`, `model`, `stream`, `stream_options`), no `temperature` and no `$ref`, for each model of the card.
- **Event stream.** 2.6.4 compresses `/api/event` with `gzip`, with a flush after each frame, when the client asks. The relay's client asks, decodes, and forwards each frame as it arrives (`test_a_compressed_event_stream_reaches_the_gateway_one_event_at_a_time`).

### 2026-12-23 - The owner can stop a running job (FRE-1948)
**Changed By:** FRE-1948 builder, on the owner's approval of 2026-12-23.
**Reason:** In one conversation Seshat started a job and then went on to change the plan. The running job kept the old text, and Seshat had no way to stop it. The owner needs a stop that does not depend on the model.

- **D9.2.** A new end state, `stopped_by_owner`. It does not hold the one-job slot. The state of a job that the owner stopped is not `failed` and not `cap_reached`, so the card and the dashboard tell them apart. `failure_reason` is `owner_stop`.
- **D5.8.** A new token stop reason, `owner_stop`. It is the same signal as `cap_reached`: the token goes to `stopped`, the broker refuses the next model call (`inactive_token`), and the supervisor reads the stop at its next lease renewal (30 s). The existing path then runs: revoke, stop the container, save the work on `job/<job id>` (A2.1), cleanup, end state. No second mechanism.
- **D10.4.** The only way to request the stop is the Stop button of the job card, the WebSocket message `DEV_JOB_STOP` with the job id. No tool and no model path reaches it. `start_dev_job` tells Seshat that the owner can stop a job on its card. The request uses the connection checks of the budget answer (A1.6): a probe is refused, and the user and the session must be the job's (`not_found` otherwise). The request only writes the token. The supervisor owns the job and ends it.
- **Which job can be stopped.** A `running` job and a job that waits for a budget answer (the token is `paused`). The button shows on a `running` card only: a waiting card has its own Stop (A1.6), which still ends `cap_reached`. A job with no token yet (queued, or still in `prepare`) answers `not_started`, and the owner taps again. A job that revoked its token already (the save, the check, the delivery) answers `finishing`: the agent has stopped, and delivery is never cut. A second stop answers `already_stopped`. A stop after the end answers `already_ended`. Each of them changes nothing.
- **Race.** The supervisor reads the token under `FOR UPDATE` when it revokes it (D8.8.1), and the request locks the same row. A stop that commits first is read, and a stop that comes later finds `revoked`. This also closes the same gap for a broker `cost_unknown` stop.
- **Not built.** A `stop_requested_at` column on `dev_jobs` would let a stop reach a job before its token exists. It is a second mechanism. The window is the time of `prepare`, and the card says to try again.
- Migration `0051_dev_job_owner_stop.sql` widens the state CHECK of `dev_jobs` and the stop-reason CHECK of `dev_job_tokens`. Apply it before the gateway image. The broker needs no change.

### 2026-12-23 - Amendment 2 accepted: Rust and Go programs (FRE-1954)
**Changed By:** FRE-1954 builder (design), then master, on the owner's request of 2026-12-23 ("Can we add go and rest dev to python?", "Rust") and the owner's acceptance of the same day ("Yes all three": the load limits for Rust, 2.1 GB of disk, no C++, no OpenSSL and no `cgo` in the first version)
**Amends two accepted criteria, accepted with the amendment:** AC-14 (the fetch container reaches four hosts, not two) and AC-10 (an OOM kill of a job container is a failed job, not a production event). Both changes are written in the criteria themselves. The owner accepted them with the rest of the amendment. The six stage tickets are FRE-1963 to FRE-1968. Master read the production Postgres timeouts on the same day (all 0).
**Reason:** Seshat can write Rust and Go and cannot build either. The amendment adds two kinds of job on the model of the Python kind (A3, A4): one slim image pair for each language, no browser and no Node, cold builds with no cache between jobs, limits that let production win under load, the registry hosts of both ecosystems (four on the agent's proxy, two on the fetch proxy), a fetch step that reads only the lock files, and an offline check. It names the six stages, with their tickets. The status of the ADR does not change.

### 2026-12-24 - The owner can delete the repo of an old job (FRE-1976)
**Changed By:** FRE-1976 builder, on the owner's approval of 2026-12-24 ("It was a test. We need a process to remove builds/projects(repos) too", 2026-12-23).
**Reason:** Each job makes a private repo and v0 deleted none. Test jobs left repos behind, and the owner had no list of them.

- **D8.3.** A repo is deleted only by the owner's tap, on the job card or in the list of projects (the `/projects` page). No tool, no model path and no timer deletes a repo. `start_dev_job` and the start prompt do not change.
- **What the server checks.** The request names a job and nothing else. The server reads the repo from the `dev_jobs` row, and the row must belong to the caller (`not_found` otherwise). It refuses while a job that has not ended names the repo, in `repo` or in `planned_repo` (`job_active`). `GitHubAppHost.delete_repo` reads the repo first and sends no delete unless it is private and in the organization. The name must match the repo convention, or no call goes out.
- **What GitHub does.** `DELETE /repos/{owner}/{repo}` needs `administration: write` (GitHub REST documentation, "Delete a repository"). GitHub answers 403 when the organization blocks the deletion. The call mints a token with no repo list, because GitHub refuses a token call that lists a repo it no longer has, and the 404 must stay visible. A 404 means that the repo is gone. It is treated as deleted only because a job row of the owner names it, and the answer says so (`already_gone`). It is also the way back after a delete that GitHub did and the database did not record.
- **What stays.** The job row, its cost and its history stay. `dev_jobs.repo_deleted_at` (migration 0053) holds the date, and it is set on every row of the owner that names the repo, because a fix job keeps the repo of the job that built the page. The card says "Deleted by you" and shows no repo link and no branch link. A published page stays, because it is an artifact of its own. A refusal by GitHub writes nothing, and the app shows the reason.
- **What the owner is told.** The confirmation names the repo. GitHub can restore a deleted repo for 90 days. Only an owner of the organization can do it, in the organization settings, and it can take up to an hour before the repo shows there (GitHub documentation, "Restoring a deleted repository"). Seshat cannot restore it. Team permissions do not come back.
- **D8.6.** A fix of a page whose repo the owner deleted refuses (`source_repo_deleted`), before the card and again in `prepare`. The page stays published, so the fix does not fall back to the import of D8.7: that would make a new repo that the owner did not ask for.
- **Not built.** The deletion of a program download of a Rust or Go job (done for Rust in FRE-1975, see the entry of 2026-12-24). A list of repos at GitHub that no job row names, for the owner to decide: a one-time step, with no endpoint. A race remains: a fix job that is approved between the check and the GitHub call fails in `prepare` (the repo is gone), and the job ends `failed`.
- Migration `0053_dev_jobs_repo_deleted_at.sql` adds a nullable column. Apply it before the gateway image, because the job card query reads the column.

### 2026-12-24 - A finished Rust job gives the owner a program to download (FRE-1975)
**Changed By:** FRE-1975 builder, on the owner's approval of 2026-12-24 (ticket FRE-1975; first agreed on 2026-12-23)
**Reason:** The first real Rust job (FRE-1966) passed every check, and the owner could not use the result: the card linked to a private repo only. Seshat can neither read the job repo nor run Rust code.

- **Which program.** The Rust check builds a debug binary for Linux x86-64 (the system of the check image, Debian 13 with glibc 2.41). The offered file is the binary that has the name of the root package. A library, a workspace root or a package whose binary has another name offers none, and the card says so.
- **Where the file comes from.** From the check volume, read by `docker cp` out of a helper container that never starts, after all steps passed and before the volume is removed. Never from the agent's container. The gateway parses the tar (one regular file, the expected name, at most 64 MiB), checks the ELF header, records the SHA-256 of the bytes that it received, and reads the highest `GLIBC_x.y` of the file for the card. The file is never run on the host.
- **Storage.** The table `dev_job_programs` (migration 0054) and one object for each row in the object store. Not an `artifacts` row: that would give the file a public URL, a share link, a place in the owner's library and a way to the model's read tools. The key is `(job_id, system)`, so a job can hold one program for each system. Only `linux-x86_64` is written.
- **Download.** The owner only, through `GET /api/v1/dev-jobs/{job_id}/programs/{system}`, as an attachment of type `application/octet-stream`. The job must have succeeded, and the repo must not be deleted. No public link and no share link exist.
- **A failure never fails the job.** The check passed, so the job succeeds. The card shows no download and one line says why.
- **Delete.** The owner's delete of the project removes the objects first, and the rows are marked in the same statement that removes the program rows. If an object cannot be deleted, nothing is marked. This answers the "Not built" item of the FRE-1976 entry for the Rust case.
- **Not built.** A program for the Mac (a Rust Mac program needs the Apple SDK, whose licence allows its use on Apple-branded hardware only), any Go program, a run of the program by Seshat, and a download on the `/projects` page. The comparison is in the PR of FRE-1975.
- Migration `0054_dev_job_programs.sql` adds the table. Apply it before the gateway image, because the job card query reads it. No check image changes.

### 2026-12-24 - The broker runs only while a job needs it (FRE-1984)
**Changed By:** FRE-1984 builder, on the owner's approval of 2026-12-24 (option 0c of `docs/specs/DEV_BROKER_MEMORY_2026-12.md`, FRE-1980).
**Reason:** The broker holds about 440 MB all day. Production had 7 coding jobs in 20 days, on 4 days. The money rules do not change.

- **D4.3 and D9.4 (placement of the broker).** The gateway starts the existing broker container (`docker start`, by name) after it claims a job and before the repo work, and stops it (`docker stop -t 180`) when the database shows no active job, no call in flight and an idle time of 10 minutes. It never creates, builds or reconfigures the container: the compose file stays the only definition. `AGENT_DEV_BROKER_ON_DEMAND=false` keeps the broker on, as before.
- **D5 (the ledger).** Unchanged. The broker settles stale `reserved` calls once before it listens (`sweep_before_serving`), as well as on its 60 s interval.
- **A failed start** ends the job `failed` with `broker_not_started`, before any token, so no spend row changes.
- **Cost.** A job's first start adds about 30 to 35 s (read from the production broker's log of its start on 2026-12-22, with its limit of 0.5 CPU: 34 s from container start to `dev_broker_started`).
- **Not built.** A broker without LiteLLM (options A, B, C of the comparison). The start does not wait for a Docker health state (the compose check has a 30 s interval); the gateway polls `/healthz` itself.

### 2026-12-24 - Seshat builds a Go program in a real job, with a program for the Mac (FRE-1968)
**Changed By:** FRE-1968 builder, on the owner's approval of the ticket (stage 6 of B10) and the owner's request for a Mac program.
**Reason:** Stage 5 made the Go sandbox and check. Stage 6 lets a real job use them. The owner has a MacBook with Apple silicon, and a Go program is the one kind that can be built for it without an Apple SDK.

- **B10 stage 6.** `go` is live: `LIVE_KINDS`, the enum and the text of the tool, `_REQUIREMENTS['go']`, the Go template (`config/dev_agent/go_template/`) with its `AGENTS.md`, the `go_agent` profile in the launcher, the size watcher for the Go volume, and `go test` as a test run in the shell telemetry. The start prompt is **62,385** characters: 29 under the size before stage 4 (62,414). `LIMIT_CHARS` stays 62,392.
- **B9, a program for the Mac (Go only).** A Go job offers two programs: `linux-x86_64` and `darwin-arm64`. Both are built by the check, in its `build` step: the second call is `GOOS=darwin GOARCH=arm64` into `/build/bin-darwin-arm64/`, with no network and the same limits. Both come from the check volume, never from the agent's container, and the gateway reads both with `docker cp` as in the Rust entry. Nothing runs the Mac file. The gateway checks its Mach-O header (magic, CPU type arm64, file type executable, subtype 0 or 1) and a code-signature command, like the ELF check for Linux. The Go linker signs an arm64 program ad hoc when it cross-compiles on Linux, which Apple silicon needs: measured on Go 1.27.5, the signature is there and every page hash matches.
- **The first start on a Mac.** The card says how to start it. macOS blocks a program that is not from an identified developer: Apple's page "Safely open apps on your Mac" gives the way (System Settings, Privacy & Security, Open Anyway). A Mac program of a Rust job stays out: it needs the Apple SDK (see the entry of FRE-1975).
- **Which program, for a repo with more than one.** The binary that has the name of the module (the last element of the module path, with no `/vN`). The same rule as for Rust.
- **A program that does not build for the Mac fails the check.** The build step fails when the Mac build fails, or when a package that only builds on Linux leaves a program with no Mac file. A job that passes has both programs.
- **No migration.** The `system` pattern of `dev_job_programs` already allows `darwin-arm64`. The check image changes (`go-check.py`), so master rebuilds `seshat-dev-go-check`.

---

**Template Version:** 1.1
