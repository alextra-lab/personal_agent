# ADR-0159: A Development Agent for Seshat — OpenCode in a Sandbox, Private Git Projects, Delivery Through the Artifact Path

**Status:** Accepted — 2026-12-05 (owner: "Accepted an approuved"), with Amendment 1. Proposed 2026-10-24. The design was built and run in production before this status line changed.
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
3. Repo name: `<type>-<name>-<8 hex of the job id>` (amended 2026-12-06, FRE-1828; the first text was `<artifact-slug>-<short-job-id>`). `type` is what the repo contains, not its language: `page` (one web page), `app` (a larger program with its own interface or service), `script` (a command-line tool or an automation) or `lib` (code that other code imports). It is separate from the job's `kind` (A3.1), which selects the check. `name` is 2 to 5 words of `a-z0-9` joined by single hyphens, at most 40 characters. The model proposes `type` and `name` as arguments of `start_dev_job`. The gateway checks them before the card, mints the job id there, and adds `job_id` and `repo` to the card's arguments, so the card shows the final repo name and the approval hash covers it. The executor takes the job id and the repo from the approved card and refuses a card whose repo does not match its own id, type and name. `dev_jobs.planned_repo` (migration 0047) holds the name until `prepare` creates the repo and stores it in `dev_jobs.repo`. The GitHub description of the repo holds the first line of the task, the job id and the date. A fix of a page that a job built keeps the repo of that job. Repos are kept. v0 deletes none.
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
- **AC-10 — Production keeps its memory.** During the evaluation window, Docker's retained events show no OOM kill for any container, including the agent and check containers. **Check:** `docker events --filter event=oom` for the window, and the kernel log. *Fails if* any OOM kill appears.

**Criteria of Amendment 1.** Adjudicated on FRE-1679 after the amendment's tickets land and deploy.

- **AC-11 — The budget grows only by an approved step.** Seeded jobs with the job cap set to a small value: (a) a call that does not fit pauses the job, and the job card shows the question; (b) **Extend** raises the cap by the step, and the same OpenCode session continues and makes its next call; (c) **Stop**, and no answer in 15 minutes, each end the job as `cap_reached` with its work saved; (d) a second answer to the same step, and an Extend after the 15-minute stop, change nothing; (e) a direct INSERT of a second active job while one job waits is refused by the one-job index; (f) a call in flight that settles as `cost_unknown` while the token is `paused` stops the job, and a later Extend does not start it again. For every job, committed plus reserved spend is at most the start cap plus the job amounts of its `extend` rows. For every UTC month, committed plus reserved spend of the role is at most €30 plus the month amounts of the `extend` rows of that month. Every pause row has one answer row, or its job is still waiting. **Check:** the seeded tests, `dev_job_pauses`, `dev_job_extensions`, `dev_job_spend`, `dev_month_spend` and `dev_job_calls`. *Fails if* spend passes an approved total, a job continues without an `extend` row, a stale or late answer changes a cap or a token, or a waiting job lets a second job start.
- **AC-12 — No end state loses the agent's work.** Seeded jobs that end as `failed`, `cap_reached`, `timed_out` and `failed_check`, each with changes that the agent did not commit. Each has a `job/<job-id>` branch on GitHub that holds those changes, and its save commit holds no path from the exclude list. More seeds: a symlink, a link that the agent committed (the job records `tree_has_link`, as today), a save step that reaches the wall-clock limit (the branch holds the agent's commits), a file over 100 MB, a `.gitignore` with `!node_modules/`, a recovery save, a workspace over the total limit after three agent commits (the branch holds the three commits, and the job records `save_too_large`), and a job with no commit that is over the limit (no branch, and the record says why). Two saves of the same work give the same commit id. **Check:** the GitHub compare API for each seeded job. *Fails if* a branch is missing, a change is missing, an excluded path, a link or an oversize file is in a save commit, or `main` moves for a job that did not pass.
- **AC-13 — The Python check stops broken programs and passes good ones.** Seeded `python` repos: one with no test, one whose test fails, one whose console script exits with an error on `--help`, one whose lock needs a source distribution, one whose lock names a URL off PyPI, one whose `[tool.uv]` allows builds and whose lock has a dependency with no wheel, and one with a path dependency whose `setup.py` writes a marker file. Each ends as `failed_check`, and no marker appears. A known-good `uv` project with one PyPI dependency passes. A `python` request with mode `fix` is refused with no row. **Check:** the seeded jobs' rows and the marker check. *Fails if* a broken repo passes, the good repo fails, a marker appears, or the `fix` request creates anything.
- **AC-14 — The sandbox reaches PyPI and nothing more.** The AC-3 probe adds `pypi.org` and `files.pythonhosted.org` as successes from the agent container. From the fetch container, only those two hosts answer, and `registry.npmjs.org`, the agent's proxy, the broker and an agent container are refused. Every refusal of AC-3 stays a refusal. The broker's database role is refused an update of the cap column of `dev_job_tokens`, and any write to `dev_month_caps`, `dev_job_pauses` and `dev_job_extensions`. The inspect report covers the fetch container. **Check:** the committed probe script. *Fails if* a PyPI host is refused, any target that AC-3 refuses answers, the fetch container reaches a refused target, a refused grant succeeds, or the inspect report lacks the fetch container.
- **AC-15 — A phone notification comes only for an unanswered question.** For the budget question and for the approval card: a question answered in 60 seconds sends no push, and a question left for more than 60 seconds sends one push. **Check:** a unit test with a fake clock for each, `owner_ntfy` logs, and one live check by the owner. *Fails if* a push goes before 60 seconds, goes for an answered question, or goes twice.

- **AC-16 — The owner chooses the model, and the model does not.** The approval card offers the three build models, with GLM-5.3 selected. A job approved with Sonnet 5 runs every call on Sonnet 5: its token, its `dev_job_calls` rows and its job row name that model. A tool call whose arguments name a model is refused before the card. **Check:** a seeded approval for each model, and `dev_job_calls`. *Fails if* a job runs on another model than the card's choice, or a model-written argument chooses the model.
- **AC-17 — The new limits bind.** A seeded job runs past 30 minutes and ends as `timed_out` after 60 minutes of running time, with paused time not counted. With the `_total` weekly counter full, a `dev_agent` call is still admitted by the cost gate, and the job and month counters still bind. **Check:** fake-clock tests, and the cost-gate configuration that the broker loads. *Fails if* a job ends at 30 minutes, runs past 60 minutes of running time, or a `dev_agent` call is refused by `_total`.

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
- **D5.8.** A model on a local provider costs 0 per call. The route reserves 0 and settles a known cost of 0, so no cap stops it. A cloud model with no price is still refused. The 3,600 s job limit still applies. A local call has its own limits (review of FRE-1864): 16,384 output tokens (paid: 8,192), a 600 s deadline (paid: 150 s), a 98,304-token prompt window (a larger prompt is a 400 `context_length_exceeded`) and one call in flight for each local provider, because the gateway shares the server slots.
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

---

**Template Version:** 1.1
