# Hermes on Qwen4, reached from the owner's phone through Signal — design

Date: 2026-12-13 · Status: draft for owner approval · Author: master, from the owner conversation of 2026-12-13

## Intent

The owner wants to use the local Qwen4 model from the phone for general use: questions, research,
everyday tasks. It is not for development work. The owner finds the Seshat PWA weaker than a full agent
harness (Claude Code, OpenCode, Hermes) for this.

Claude Code was the first choice. It cannot work: Claude Code turns off Remote Control and channels
when `ANTHROPIC_BASE_URL` points at a non-Anthropic host (checked on the VPS with 2.1.336, and in the
docs). The owner chose **Hermes Agent** (Nous Research, MIT) because it is a general agent with a
built-in messaging gateway and works with any OpenAI-compatible endpoint.

## Goals

- G1. The owner sends a Signal message from the normal Signal app on the primary phone, and Hermes
  answers it with Qwen4 as the model.
- G2. Hermes can search the web and read pages, and it keeps its own memory and sessions between
  conversations.
- G3. Hermes runs on the VPS as a service that survives a reboot.

## Non-goals (v1)

- Development work, git, or access to the Seshat repo.
- Voice notes (speech to text) and spoken replies.
- A web UI. Signal is the only client.
- Access to Seshat's memory, knowledge graph or any Seshat data.
- Group chats.

## Anti-goals (a failure even if it works)

- Hermes reaches any Seshat datastore (Postgres, Neo4j, Elasticsearch, Redis) or Seshat's `.env`.
- Conversation content goes to a vendor that the owner did not choose. The owner chose: Signal
  (transport), Exa and Brave (search queries). Nothing else.
- Hermes answers anyone other than the owner's primary number.
- Hermes slows Seshat or evicts Seshat's prompt cache under normal light use.
- The phone numbers appear in the repo, a ticket, a log that leaves the VPS, or Claude memory.

## Constraints

- **Model path.** Qwen4 (`unsloth/qwen4-35b-a3b`) is served by llama.cpp b13000 behind the slm_server
  router on the owner's Mac. The VPS reaches it only through Caddy's egress listener `:8600`
  (`config/cloud-sim/Caddyfile`), which holds the Cloudflare Access credential and allows
  `/v1/chat/completions`, `/v1/models`, `/v1/embeddings`, `/v1/rerank` and `/health`. Hermes uses
  `/v1/chat/completions`, so **no change on the Mac and no change to the Caddy path list**.
- **Shared context pool.** The model has `--ctx-size 131072` with `--parallel 3 --kv-unified`: one pool
  for all slots, shared with Seshat. Hermes must cap its context at 65,536 tokens (Hermes refuses a
  window below 64,000).
- **Caddy `:8600` binds to 127.0.0.1 on the host.** A container on a bridge network cannot reach it
  through the host loopback. The Seshat gateway reaches Caddy as `http://caddy:8600` on the
  `seshat_cloud-sim` network.
- **That network also carries Seshat's datastores**, and Elasticsearch has no authentication
  (FRE-361). Hermes must not join it.
- **Version pinning.** The owner's rule for the dev agent (2026-12-05): "Once it is in prod, it gets
  pinned." Hermes is pinned by version and digest. Latest is v1.0.3 (2026-12-12).
- **Signal registration needs the owner live:** a captcha token from `signalcaptchas.org`, then the SMS
  code sent to the second number. Both expire within minutes.
- **Secrets.** The bot number is in the VPS password store as `hermes/signal-number` (E.164, checked).
  The owner's primary number is not stored yet. Use both through `pass show` in commands and never
  print them. Search keys come from Seshat's `.env`: `AGENT_EXA_API_KEY`, `AGENT_BRAVE_API_KEY`.
- **Process.** A builder worker implements this (owner directive of 2026-07-31: master-authored changes
  to a security boundary go through a build seat). Deploy is the "everything else" class:
  do-and-report.

## Approaches considered

1. **Claude Code on Qwen4, reached from the Claude apps.** Impossible: Remote Control and channels
   are disabled with a custom base URL, and they need an Anthropic login. Rejected.
2. **Claude Code on Qwen4 in tmux, reached over SSH from a phone terminal app.** It works, but it is a
   terminal on a phone, it needs the Mac router and Caddy to gain `/v1/messages`, and `WebSearch`
   does not work on a local model. Rejected for general use.
3. **OpenCode with its web UI in a phone browser.** A good harness, but designed for coding.
4. **Hermes Agent with its Signal gateway.** Chosen by the owner. It needs no change to the model path,
   it is designed for general use, and Signal gives end-to-end encryption to the VPS.

Messaging choices: Signal with a separate number (chosen), Signal linked to the owner's own number
(rejected: the VPS would hold a device that reads all of the owner's chats), and Telegram (rejected:
bot chats are not end-to-end encrypted). Search choices: a new Brave key, DuckDuckGo, or Seshat's
keys. The owner chose **Seshat's existing Exa and Brave keys** and knows that Hermes then shares
search credit with production.

## Design

### Parts

```
Owner's phone ── Signal ──▶ signal-cli daemon (bot account, 2nd number) ──▶ Hermes gateway
                                                                              │ /v1/chat/completions
                                                                              ▼
                                                    Caddy :8600 ──▶ CF tunnel ──▶ slm_server ──▶ Qwen4
                                                                              │
                                                    Exa / Brave (search, extract)
```

- **`hermes`**: the official image `nousresearch/hermes-agent:1.0.3`, pinned by digest, running
  `gateway run`. State in a named Docker volume mounted at `/opt/data` (config, memory, `state.db`
  sessions, skills, logs).
- **`hermes-signal`**: `signal-cli` as a JSON-RPC/HTTP daemon (`daemon --http`) on the private network
  only, never on a host port. Its data volume holds the account keys. The builder picks the image
  (the native signal-cli build needs no Java) and pins it.
- **Network**: a new Docker network that only `hermes`, `hermes-signal` and Caddy join, so that Hermes
  reaches `http://caddy:8600/v1` and the internet, and nothing of Seshat. Caddy joins it through one
  added network in `docker-compose.cloud.yml`. Recreating Caddy interrupts the PWA and the API for a
  few seconds, so it happens at a quiet time and is reported.
- **Compose**: a separate Compose project (for example `docker/hermes/docker-compose.yml`), so that
  Seshat's deploy commands and render tests do not depend on it. No `${VAR:?}` in any Seshat compose
  file (it breaks every compose command).
- **Secrets file**: `/opt/seshat/.env.hermes`, mode 600, gitignored, holding the search keys, the bot
  number and the owner's allowlisted number. It is filled from `pass` and Seshat's `.env` by a script,
  not by hand, and nothing prints the values.

### Hermes configuration

- Model: `provider: custom`, `base_url: http://caddy:8600/v1`, `default: unsloth/qwen4-35b-a3b`,
  `api_key: ""`, `context_length: 65536`. Compression stays on and runs on the same model
  (`auxiliary.*` on `auto` = main model). Pin `auxiliary.vision` and `auxiliary.title_generation`
  explicitly to the main model, because the docs show an OpenRouter fallback for them.
- Web: `web.search_backend: exa`, `web.extract_backend: exa`, Brave as the second search backend if
  Hermes supports a fallback, `web.keyless_fallback: false`. `security.allow_private_urls: false`
  (the default) stays.
- Off: Mixture-of-Agents presets, image generation, TTS, STT, plugin auto-update,
  `auth.adopt_external_logins`, `telemetry.shared_metrics`, background review if it adds a model call
  per turn (builder: measure, then decide).
- **Toolsets (my call):** v1 has **no terminal and no code execution**. The docker terminal backend
  needs the Docker socket inside the Hermes container, which is root on the host. File tools stay
  inside Hermes's own volume. Web, memory, skills, session search and scheduled tasks (cron) stay on.
  A safe shell sandbox is a later ticket.
- Approvals: `approvals.mode: manual` (no auxiliary classifier call).
- Signal: `SIGNAL_HTTP_URL` to the daemon, `SIGNAL_ACCOUNT` = bot number, `SIGNAL_ALLOWED_USERS` = the
  owner's primary number only, groups off.
- Persona (`SOUL.md`): short, stating that it is the owner's general assistant on a local model, with
  the owner's timezone (CET/CEST).

### Signal account setup (master, with the owner, at deploy)

1. Owner solves the captcha at `signalcaptchas.org` and pastes the `signalcaptcha://…` token.
2. `signal-cli -a "$(pass show hermes/signal-number)" register --captcha <token>`; voice call if no SMS.
3. Owner pastes the SMS code. `verify <code>`.
4. Set a registration-lock PIN (stored as `hermes/signal-pin` in `pass`) and the profile name "Hermes".
5. Owner stores the primary number as `hermes/owner-number` in `pass`. The setup script writes the
   allowlist.
6. Owner adds the second number as a contact and sends "hello".

### Operations

- Restart policy `unless-stopped` for both containers.
- Hermes logs stay on the VPS. Request telemetry for the model calls already exists in the slm_server
  router (Hermes goes through it).
- A backup of the two volumes is out of scope for v1; losing them loses Hermes's memory and the
  Signal keys (re-registration fixes the second).
- Rollback: `docker compose -p hermes down`; Caddy's added network is harmless when unused.

## Acceptance criteria

- AC-1. A Signal message from the owner's primary number gets a Qwen4 answer. Evidence: the reply on
  the phone, and the matching request in the slm_server router telemetry for model
  `unsloth/qwen4-35b-a3b`.
- AC-2. A message from any other number gets no reply, and Hermes logs a refusal.
- AC-3. "Search the web for <current event>" returns an answer with sources. Evidence: one Exa or
  Brave call, and no call to any other search vendor in the Hermes logs.
- AC-4. From inside the `hermes` container, `postgres:5432`, `neo4j:7687`, `elasticsearch:9200` and
  `redis:6379` do not resolve or do not connect.
- AC-5. No terminal or code-execution tool is offered to the model (Hermes tool list for the Signal
  platform).
- AC-6. The Hermes config sets `context_length` 65536, and one long conversation stays under it
  (compression fires).
- AC-7. Both containers come back after `docker restart`, and the Signal account still works.
- AC-8. `git grep` finds neither phone number in the repo, and the secrets file is mode 600 and
  gitignored.

## Left to the builder

- Image choice and pin for signal-cli. Exact Compose layout and network name.
- Exact Hermes config keys where the docs conflict (per-platform toolsets, vision fallback). Verify
  against the pinned v1.0.3, not the latest docs.
- Whether Brave can be a fallback search backend in Hermes, or only one backend applies.
- The setup script that writes `.env.hermes` from `pass` and Seshat's `.env` without printing values.

## Open for later

- A shell sandbox without the Docker socket. Voice notes. A backup of the Hermes volumes.
- Whether Hermes's search spend needs its own line in `api_costs`.
