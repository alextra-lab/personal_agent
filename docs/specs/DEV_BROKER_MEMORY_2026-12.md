# The job broker and its memory: a measured comparison (FRE-1980)

**Date:** 2026-12-24. **Status:** Design and measurement. No product code changes. Option 0c was built in FRE-1984 (see `docker/dev-agent/README.md`, "The broker runs only while a job needs it"). **Method and limits:** the end of this file.

## 1. The answer in one table

All sizes are anonymous memory (`RssAnon`, the part that the cgroup counts as `anon`). Rows marked "measured" ran in the broker's own image. Rows marked "estimate" did not run.

| Option | Idle after start | After the first calls | Saving vs today | Work | Risk to money and keys |
|---|---|---|---|---|---|
| Today (the real broker code, fake providers) | 314 MB | 451 MB (peak cgroup 460 MB) | 0 | 0 | none |
| 0a. Two settings (`LITELLM_LOCAL_MODEL_COST_MAP`, `MALLOC_ARENA_MAX=2`) | 313 MB | 451 MB | 0 MB (measured) | 1 hour | none |
| 0b. Load LiteLLM at the first call | 108 MB | 451 MB after the first job of each start | about 340 MB until the first job, then 0 | 4 code spots | low |
| 0c. Start the broker only while a job runs (owner decision) | 0 MB | 451 MB while a job runs | 451 MB when idle | the gateway starts and stops it | low; adds 20 to 30 s to a job start (estimate) |
| **A. Python, no LiteLLM** (needs the ADR decision below) | 108 MB measured, about 120 to 135 MB with the new HTTP client (estimate) | same, plus the size of one request body | **about 320 MB** | about 1,000 new or changed lines | medium: the provider translation is new. The ledger SQL stays. |
| B. Go | 1.4 MB (prototype) | 15 MB (prototype). Expect 30 to 60 MB for the full broker (estimate). | about 400 MB | about 3,800 lines | high: the spend-limit SQL and the cost-gate protocol are written a second time |
| C. Rust | 0.3 MB (prototype) | 7 MB (prototype). Expect 25 to 50 MB for the full broker (estimate). | about 410 MB | about 4,400 lines | high, as B, with the slowest build |

**Rule before A, B or C:** ADR-0141 D1 and ADR-0159 (decision on the dispatch path, line "The broker dispatches each call through `LiteLLMClient`") require `LiteLLMClient` for every LLM call. Options A, B and C replace it, so each needs an owner decision: amend those two ADRs, or put the new native translators inside `llm_client/` as the one dispatch path. The pre-commit hook `check-llm-dispatch-confinement` matches only the calls `litellm.acompletion` and `litellm.completion` outside `llm_client/`. A Python broker that calls providers with the guarded httpx client does not trip it. The egress rules `no-raw-httpx-client`, `no-raw-openai-client` and `no-raw-anthropic-client` (ADR-0132 D2) do apply: A must use `create_guarded_http_client()`. This is the owner's decision, and it is the first ticket.

**Recommendation: do A, after the HTTP test suite exists. Do not rewrite the broker in Go or Rust now.**

- A saves about 320 MB. Go or Rust save about 80 to 100 MB more. That extra saving does not pay for a second copy of the spend-limit code. The cost gate and the ledger are shared with the gateway in Python.
- The HTTP suite (section 7) is the safety net for A. It is also the only thing that makes a later Go or Rust broker safe. A does not close that door.
- 0c is the cheapest way to reach 0 MB when idle. It needs the owner's decision and the job duty cycle (section 3). A and 0c add up: 0 MB idle, about 130 MB while a job runs.
- The host has 3.7 of 4 GB swap in use (2026-12-24). Each MB counts more than the free RAM figure says.

## 2. Where the 450 MB come from (measured)

The harness starts the real broker code the way `server.run()` starts it. It uses a throwaway Postgres with `init.sql`, a fake provider with TLS on the three provider hosts, and the broker's image. It sends requests of 0.1 MB (like production) and 1 MB.

| Stage | Anon MB | Step |
|---|---|---|
| Python 3.14 starts | 14 | |
| All imports of `dev_broker.server` | 297 | +283 |
| Catalog, cost gate, pool, dispatcher, both apps, Elasticsearch attach | 314 | +17 |
| First call, GLM (OpenAI chat route of LiteLLM) | 365 | +50 |
| First call, Sonnet (Anthropic translation) | 398 | +34 |
| First call, Sol (Responses route) | 450 | +52 |
| Qwen4 (local, streaming), three parallel calls | 451 | +1 |
| Same run with 1 MB request bodies | 540 (cgroup peak 582) | +90 more |
| Production today (read-only: cgroup `anon` 418, process RSS 452, peak 529) | 418 | |

Who owns the memory:

| Part | MB | How measured |
|---|---|---|
| LiteLLM and its libraries: import | about 206 | 314 minus the 108 of the stub run below |
| LiteLLM: provider code that loads at the first call of each dialect | 137 | the three steps above |
| **LiteLLM total** | **about 343 (76 %)** | |
| Everything else: Python, FastAPI, uvicorn, httpx, asyncpg, structlog, pydantic, YAML, our modules, the catalog, telemetry, the Elasticsearch client | 108 | the real broker code with `litellm` replaced by an empty module and a canned dispatcher |

Inside the import, exclusive of the import order: LiteLLM 187 MB, `openai` 27, `sqlalchemy` 12.6 (only `cost_gate/silence_monitor.py` needs it), `personal_agent.telemetry` 9.8 (OpenTelemetry), `aiohttp` 3.9, `click` 3.7, `rich` 2.6, `personal_agent.config` 2.1. Our own modules are about 15 MB. The model catalog is small. The 100 MB beyond the libraries are LiteLLM's own.

## 3. Option 0: no new broker

- **0a, settings.** `LITELLM_LOCAL_MODEL_COST_MAP=True` and `MALLOC_ARENA_MAX=2` changed nothing (451 MB, 451 MB). Pruning `litellm.model_cost` to 246 entries freed 0 MB (7,341 entries, about 13 MB shallow, kept alive by other references). Dead end.
- **0b, load LiteLLM at the first call.** It is not a one-line change. LiteLLM enters at start through four paths: `config/config_guard.py:1594` (via `llm_client/reasoning.py:72`, on every config load), `llm_client/types.py:15` (a hard import), `server.provider_urls` (imports `litellm_client` for `_KNOWN_DEFAULT_HOSTS`), and `LiteLLMDispatcher` (builds five clients at start). The stub run proves the rest of the broker works without it: 108 MB idle, 108 MB after calls, 140 MB peak with 1 MB bodies. The gain ends at the first job after each start, because Python does not give the 340 MB back. A deploy restarts the broker, so on a busy day this saves little.
- **0c, broker on demand.** The gateway already starts job containers. It could start the broker with the job and stop it after an idle time. Idle memory goes from 450 MB to 0. The cost: 20 to 30 s of start before the first model call (the real import takes 11.6 s of CPU at 1 CPU; the stub import took 3.1 s). It needs a stop rule that never cuts a call in flight (the broker's own stop waits up to 3 minutes). **The owner decides. The input that master can read is the job duty cycle:** the number of `dev_jobs` per day and their run time. The value of 0c is `450 MB x (1 - duty cycle)`.
- **0d, a worker process that exits when idle.** The broker keeps the ledger and relay (about 110 MB). A child process with LiteLLM serves model calls and exits after an idle time. Not built and not measured. It is A's work with a worse seam, so it is not proposed.

## 4. The prototypes (outside the repo)

Each prototype has one binary or script, two listeners, and the parts that decide memory:

- `:8700` takes a request of up to 2 MiB, parses the JSON, rebuilds the messages from known keys, checks the job token with **one Postgres connection** (the real `dev_job_tokens` table), calls the fake provider **over HTTPS with a private CA** (buffered, like the broker today) and returns a completion.
- `:8701` is a **streaming pass-through** of 300 server-sent chunks of 1 KB (30 s). It checks the token every 5 s, as the relay does.

Facts about the real broker that the test must respect: the model route does **not** stream from the provider for cloud models. It buffers the answer and replays it as server-sent events (`stream_events`). Only the relay and the local Qwen4 call stream.

| Prototype | Idle | One stream (mid) | After 5 calls of 1 MB and 3 parallel | Peak (HWM) | Artifact | Prototype size |
|---|---|---|---|---|---|---|
| A Python 3.14, FastAPI, uvicorn, httpx, asyncpg | 55.8 MB anon (+19.5 file) | 61.2 | 80.5 | 102 | the broker's image (3.2 GB, mostly Chromium and Node) or a slim image (not built) | 57 lines |
| B Go 1.27.5, `net/http`, pgx 5.13, `crypto/tls` | 1.4 (+8.0 file) | 1.5 | 15.3 | 24.9 | one 11.4 MB static binary | 119 lines |
| C Rust 1.100.1, axum, tokio-postgres, reqwest with rustls | 0.3 (+4.0 file) | 0.4 | 7.0 | 23.7 | one 3.5 MB binary (glibc) | 47 lines |

Reading the table: the peak of every prototype is the 1 MB body, parsed and rebuilt three times in parallel. Python holds a few MB after that and keeps them. The full broker adds the thinking store (at most 32 MB, bounded), an HTTP client pool for five models, TLS sessions, a larger catalog and the telemetry client. That is why the full-broker figures in section 1 are estimates, and larger than the prototypes.

Not measured: the full Go or Rust broker, a Python A broker with the real provider translators, the build time of Rust (a few minutes with `-j2`), and the cost of Rust's `aws-lc-sys` C code in the image (ADR-0159 Amendment 2, B2.6, already needs `gcc` there).

## 5. The code to write, from the list of behaviors

Lines are lines of code without comments and docstrings. "Today" is `src/personal_agent/dev_broker/` (1,927 code lines; 3,442 with docs; about 7,200 lines of tests in 21 files). Go and Rust are estimates: the prototypes are 1.2 times as long as Python by characters and 2 times by lines after `gofmt`; I used 1.3 and 1.5, which include error handling.

| Behavior | Today (Python) | A: change | B and C: write again |
|---|---|---|---|
| Config file, listen addresses, health, clock, token hash | 170 | none | 170 |
| Startup checks: keys, egress allowlist probe, price-map check, role totality | 309 (`server.py`) | edit 60 | 300 |
| Request checks: size, JSON, roles, text only, tools, `$ref`, tool choice | 120 + 150 in `model_route.py` | none | 270 |
| Worst case: byte bound, price tiers, free and local path, boundary hold, slot | 49 + 150 | the price source moves to a pinned file (40) | 200 |
| Ledger: token check, reserve with row locks, settle, stale sweep, relay check | 330 | none | 330 |
| Cost gate (`dev_agent` role, shared with the gateway), `api_costs` insert | 0 here, 448 + 305 in shared code | cut the import chain (40) | 350 (second copy of the protocol) |
| Anthropic Messages: system hoist, tool blocks, cache markers, effort, thinking off, thinking blocks | in LiteLLM | **250 new** | 250 |
| OpenAI Responses for Sol: request, answer, usage, tools | in LiteLLM (195 of ours) | **150 new** | 150 |
| OpenAI-compatible chat for Scaleway and the local model, with dialect fields | in LiteLLM | **250 new** (the local stream and its reset retry are 150 of it) | 250 |
| Errors to outcomes, timeouts, price from usage | 60 + LiteLLM | **160 new** | 160 |
| Thinking store (bounded) | 68 | none | 70 |
| Relay: secret, job check, DNS and subnet check, header allowlist, stream, revocation re-check | 186 | none | 200 |
| Telemetry: event allowlist and Elasticsearch shipping (or stdout and Filebeat) | 38 + shared 866 | none | 150 |
| Egress guard in process | shared `security.py` | none | 100 |
| **Total** | about 1,900 + shared | **about 1,000 new or changed** | **2,950 Python-equivalent: about 3,800 Go, 4,400 Rust** |

Size in builder time (estimate, not a promise): the HTTP suite 3 to 4 days; A 5 to 7 days; B 12 to 16 days; C 16 to 22 days.

## 6. What LiteLLM does for each model on the approval card

| Model on the card | Provider | What LiteLLM does today | Native OpenAI-compatible endpoint | What is lost there |
|---|---|---|---|---|
| Qwen4 35B-A3B (Mac) | llama.cpp behind Caddy | Always streams, so a stall shows. Flattens `extra_body` (`top_k`, `min_p`, `repetition_penalty`, `cache_prompt`, `chat_template_kwargs`, `thinking_budget_tokens`). Maps an HTTP 500 and a reset to errors. Retries by policy. Price 0. | Yes, native. [llama.cpp server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) (tool calls need `--jinja`; the page was found by search and not re-read in full here) | Nothing. The route is OpenAI format already. The retry policy and the error map must be rewritten (about 150 lines). |
| GLM-5.3 | Scaleway | Chat completions with `reasoning_effort` allowed through. Catalog price. | Yes. [Scaleway: OpenAI compatibility](https://www.scaleway.com/en/docs/generative-apis/api-cli/openai-compatibility/) and [reasoning models](https://www.scaleway.com/en/docs/generative-apis/how-to/query-reasoning-models/). Facts below come from the search result text. The page refused an automated fetch (HTTP 403), so the ticket must re-read it. | Per that text: function tools only; `n`, `frequency_penalty`, `logit_bias`, `top_logprobs` and `user` are not supported. No cache price exists (the catalog says so). |
| DeepSeek V4.1 Flash | Scaleway | As GLM | As GLM | As GLM |
| GPT-6.1 Sol | OpenAI | Bridges a chat request with tools to the **Responses API** (`responses_route.py`). The bridge does not pass our guarded client, so the broker keeps its own copy. Applies the prompt tier above 272,000 tokens. | Partly. [OpenAI: migrate to Responses](https://developers.openai.com/api/docs/guides/migrate-to-responses) says GPT-6.1 Sol "require[s] the Responses API for tool calling". Chat Completions takes no tools with an effort other than `none`. | Chat Completions is not an option for Sol with tools. A needs its own Responses translator (150 lines). |
| Sonnet 5 | Anthropic | Translates chat to Messages: system hoist, `tool_use` and `tool_result` blocks, adaptive thinking with effort, `thinking: disabled`, signed thinking blocks back, up to four five-minute cache markers, the beta header, the forced tool choice rule. Reads cache tokens for the price (read 0.1x, write 1.25x). | Exists, but [Anthropic calls it a test layer](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk) and "not ... production-ready". | Prompt caching is not supported. No thinking comes back, so the signed blocks cannot round-trip. `usage.prompt_tokens_details` is always empty, so cache tokens and the cache price are lost. `strict` and `reasoning_effort` are ignored. A forced tool choice can return 400. **The broker must use the native Messages API** (250 lines). |

Other LiteLLM work for all five: price from usage with the cache and tier rules (`completion_cost` plus `price_map_entry`, 1.114.2); the egress-guarded client; error classes (4xx except 408 is `failed`; 5xx, timeout and a lost connection keep the worst case); and **retries**: the broker sets none for cloud calls, and the local call retries up to `llm_max_retries` (3). Whether the OpenAI and Anthropic SDK objects inside LiteLLM retry by themselves was not verified. A must keep one attempt for a cloud call, because a retry after a billed call doubles the spend that the reserve covers.

## 7. What an HTTP test suite must cover

One suite over HTTP, run against the old and the new broker. It needs three fixtures: a test Postgres with `init.sql`; a fake upstream that **records each outbound request** (path, headers, key, body) and plays scripted answers (success, 4xx, 408, 5xx, hang, cut stream, bad JSON, missing usage); and a **base-URL override for the providers** in both brokers, for tests only. That override is new work, and it must not be settable in production.

**First: spending limits.**
1. The reserve before the call equals the worst case, to the micro-dollar: bytes + overhead at the highest reachable tier, plus `max_tokens` (clamped to the model, the paid bound, or the request) at the output rate. The row in `dev_job_calls` shows it.
2. A call that does not fit the job cap or the month ceiling is 403 `budget_step`. The token is `paused` with both overflow amounts and the month. The provider received nothing.
3. A call blocked only by calls in flight is 429 `cap_busy`. The token stays `active`.
4. Ten parallel calls never pass either cap; the month row of the gateway replaces the default ceiling; a call at 23:59 on the last day counts in its own month.
5. Settle by outcome: `settled` with the reported cost; a cost above the reserve keeps the cost and stops the token; missing usage or zero cost is `cost_unknown` at the worst case and stops the token; 4xx other than 408 is `failed` at 0; 408, 5xx, timeout and a cut connection are `provider_error` or `timed_out` at the worst case; a client that leaves is `cancelled` at the worst case.
6. A second settle changes nothing. A stale reservation is settled at the worst case by the sweep.
7. The 150 s call limit (600 s for a local model) ends with 504. No call starts in the 180 s before 00:00 UTC.
8. The global cost gate: a denial is 503, writes the stop reason `cost_gate_denied`, and the next call is 403. The `dev_agent` counters move on reserve and commit. A row lands in `api_costs`.
9. The unpriced cloud model is 500 `model_unpriced`; a local model reserves 0 and has its own limits (output, window, one slot, 429 `model_busy`).

**Second: keys and tokens.**
10. No token is 401; unknown 401; wrong model, expired, revoked, stopped and paused tokens are 403. Only the SHA-256 of a token is stored.
11. **A provider key never appears** in a response body, a response header, a log line, an Elasticsearch document or an error text. Test with a provider error that echoes the request and the `Authorization` header.
12. The key sent to each provider is that provider's key, and only on its host. The agent's `Authorization` header never leaves the broker.
13. The broker refuses to start with a missing key, a missing control secret, an egress host that is not in the list, or a model without a catalog entry. The error names the variable and never prints a value.
14. The egress rule: a request to any other host fails. No redirect is followed.
15. The control relay: no secret is 401; a job that is not current is 404; a revoked job closes an open stream within the check interval; a name that resolves outside the `dev-agent` subnet is 502; only the four request headers go through.

**Third: the request and the answer.**
16. Body over 2 MiB is 413; bad JSON 400; non-text content, an unknown role, a hosted tool, a `$ref` schema, a forced tool that is not in the request: 400, with no ledger change.
17. The outbound body for each dialect, recorded by the fake upstream: Anthropic (hoisted system, tool blocks, at most four five-minute cache markers, no one-hour marker, no `thinking_blocks` from the agent); Sol (Responses shape); Scaleway and the local model (OpenAI shape with the dialect fields); `temperature` dropped where the dialect refuses it.
18. The inbound answer: content, tool calls with `finish_reason` `tool_calls`, usage, the SSE replay (`stream: true`, `include_usage`, `[DONE]`), the OpenAI error shape.
19. Sonnet's thinking blocks come back on the next turn of the same job, and the call goes out with thinking off when they are missing.
20. Telemetry: one `dev_job_model_call` event per call with ids and numbers only, never text; the event allowlist holds.
21. Process: `--health` answers within 5 s; a stop lets calls in flight finish and settle; the two listeners bind their own addresses only.

Today's 330 tests mostly call Python objects (the ledger, the route class, the filters). Only the ASGI tests of the route and the relay go through HTTP. A new broker cannot run the rest.

## 8. The switch and the way back

- **What stays fixed.** The service name, both ports, the pinned `cloud-sim` address and alias, the image user and flags, the `--health` command, the environment names (`verify_dev_broker.py` checks them as an allowlist), the schema, and the cost-gate counters. No migration is needed, so the way back is clean.
- **Before the switch.** The owner decision on the dispatch path (section 1) is recorded. The suite passes against the old broker and the new one. `make dev-broker-verify` passes on the new one. A paid-provider test run needs the owner's go on the ticket.
- **The switch.** Today the broker builds from `Dockerfile.gateway`, and the `rollback-<date>` tags exist only for the gateway image. The A ticket adds a compose variable for the broker image tag and a rollback tag for the broker. Tag the old image, build the new one, `up -d` the one service. The stop waits for calls in flight (up to 3 minutes). **Never run two brokers at once against the ledger.** The thinking store is lost, which turns thinking off for one tool loop of Sonnet. That is safe.
- **The way back.** Set the variable to the rollback tag and `up -d`. The ledger and the cost gate are the same, so a call reserved by the new broker settles under the old one (the stale sweep settles an orphan at the worst case after 210 s).
- **Watch for the first day.** `dev_job_calls` rows by status; `settled_usd` against the provider's own usage page; the count of `cost_unknown` and `provider_error`; the container memory.

## 9. What each option means for the gateway

The gateway holds 618 MB anon (cgroup 798 MB; peak 1.24 GB; 2026-12-24, read only). It loads the same LiteLLM. I did not measure the share. By the broker's numbers it is up to 240 MB at import and up to 130 MB more after the first call of each dialect.

| Option | Effect on the gateway |
|---|---|
| 0a | nothing |
| 0b, 0c | nothing. The gateway calls models all day, so a late load saves nothing, and it cannot be switched off. |
| A | **nothing directly.** The gateway keeps LiteLLM. A does cut the import chain that pulls LiteLLM into `config`, `llm_client` and `cost_gate`. Those cuts make a later gateway change cheaper. |
| B, C | nothing, and the gateway's cost gate, price catalog and egress guard now exist twice. |

The big lever for Seshat is the gateway. Its LiteLLM share is not measured; by the broker's numbers it is 40 to 60 % of its memory. Replacing LiteLLM there means `llm_client/litellm_client.py` (1,522 code lines), the local streaming path, structured output, tools and embeddings, with about 3 times the surface of the broker. It needs its own design. The work in A (native Anthropic and Responses translators, a pinned price file) is the first half of it.

## 10. Found, and not fixed

1. **The price map follows upstream `main`.** LiteLLM fetches its cost map from `raw.githubusercontent.com` at import, with its own client, outside the egress guard. `cloud-sim` has a route out (`internal=false`) and the broker log has no failure line, so the fetch most likely works. The worst-case prices (`worst_case.py`, `check_price_map`) then follow a file that is not pinned to 1.114.2. The gateway container has no LiteLLM variable set (names read from its environment) and its log has no line about the fetch, so the gateway most likely has the same exposure. The fix ticket must cover both services and compare the bundled 1.114.2 entries with the remote entries for the five card models: a switch to the local map changes `worst_case_rates` wherever the two differ, so it is not a no-op for the spend limits. `LITELLM_LOCAL_MODEL_COST_MAP=True` turns the fetch off (read in `litellm_core_utils/get_model_cost_map.py` of the image). That setting costs no memory and removes an unguarded outbound call. A pinned price file in A fixes it by design.
   **Fixed in FRE-1985 (2026-12-24):** `Dockerfile.gateway` sets `LITELLM_LOCAL_MODEL_COST_MAP=True`, and so do the `seshat-gateway` and `seshat-dev-broker` services in `docker-compose.cloud.yml`. The 10 paid models of the catalog have the same worst-case price on the bundled 1.114.2 map and on the public map of that day. A test (`test_fre1985_pinned_cost_map.py`) pins the setting and checks that every paid model has a price.
2. LiteLLM's first call of each dialect adds 34 to 52 MB, so the broker's memory grows over its first job. The 768 MB limit has headroom (peak 529 MB), but a 1 MB request body took the same run to 582 MB.
3. `server.provider_urls` imports `litellm_client` only for a two-entry dict.


## 11. Method and limits

- Every figure is from this host on 2026-12-24 in containers that I named `fre1980-*` and removed after. Memory limit per container 0.5 to 1 GB; at most 2 CPUs in use; the broker image was used read-only with the worktree source mounted. The default bridge network was used (the host has no free address pool for a new one).
- Anon, file and cgroup values were read from `/proc/<pid>/status` and the container cgroup. Production was read only (`docker top`, cgroup files, `docker logs`). Nothing was changed there.
- The fake provider, the key values (`fake-not-a-key`), the CA and the Postgres passwords are test literals. No real provider was called. No `.env` was read. LiteLLM did make its own cost-map fetch from GitHub in the harness at import (an outbound request to a public file, no credential).
- The harness copies `server.run()` without the two-network check and listens on all addresses. A `/mem` route reports the process.
- The Go and Rust prototypes are not the broker. They are 47 to 119 lines. Treat their memory as a floor.
- The prototype sources and the harness are outside the repository, in the builder's probe folder `2026-12-24-broker-memory`.
