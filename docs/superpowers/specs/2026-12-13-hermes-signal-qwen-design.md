# Hermes on Qwen4, reached from the owner's phone through Signal — design

Date: 2026-12-13 · Status: approved by the owner 2026-12-13 ("Ok. Continue implementing"). Scope widened by the owner the same day: Hermes gets the same capability classes as Seshat, with its own data (see "Toolsets" under Hermes configuration) · Author: master, from the owner conversation of 2026-12-13; build notes by the builder of FRE-1839

**Amendment, 2026-12-13 (owner): "Don't give Hermes linear for now."** Linear is removed from Hermes completely: no MCP server, no key variable, no proxy rule, no `SOUL.md` line. Where this document still describes Linear below, the text is marked as superseded. Context7 and Exa are unchanged. The risk that this document accepted for Seshat's Linear key (see "Accepted risk") no longer exists.

## Intent

The owner wants to use the local Qwen4 model from the phone for general use: questions, research,
everyday tasks. It is not for development work on the Seshat repo. The owner finds the Seshat PWA weaker than a full agent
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
- Access to Seshat's datastores, memory or knowledge graph, also read-only. Read access for health
  checks is a separate, later ticket.
- Voice notes (speech to text) and spoken replies.
- A web UI. Signal was the only client in v1. The Webapp is a later addition (FRE-1842, `docs/superpowers/specs/2026-12-13-hermes-webapp-design.md`).
- Group chats.

## Anti-goals (a failure even if it works)

- Hermes reaches any Seshat datastore (Postgres, Neo4j, Elasticsearch, Redis) or Seshat's `.env`.
- Conversation content goes to a vendor that the owner did not choose. The owner chose: Signal
  (transport), Exa and Brave (search queries) and Context7 (library questions, added
  in the scope of 2026-12-13). Nothing else. (Linear was in this list until the owner removed it on
  2026-12-13.)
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
  The owner's primary number is in `pass` as `hermes/owner-number` (E.164, checked). Use both through `pass show` in commands and never
  print them. Search keys come from Seshat's `.env`: `AGENT_EXA_API_KEY`, `AGENT_BRAVE_API_KEY`.
- **Qwen4 request controls.** `config/models.yaml` records that the Qwen4 template answers HTTP 500 for
  some effort and `enable_thinking` pairs, and that the server has no default effort: every client must
  send the full control set. Hermes must send the same control set that Seshat sends for its primary
  role (my call: known to work; the owner can change the mode later).
- **Cloudflare.** The model path ends TLS at Cloudflare's edge (the tunnel). Seshat already accepts this
  for every primary turn. It is part of the owner's own model path, not a new vendor.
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

- **`hermes`**: the official image `nousresearch/hermes-agent:v1.0.3`, pinned by digest, plus one
  layer that installs `exa-py` (`docker/hermes/Dockerfile.hermes`), running `gateway run`. State in a named Docker volume mounted at `/opt/data` (config, memory, `state.db`
  sessions, skills, logs).
- **`hermes-signal`**: `signal-cli` as a JSON-RPC/HTTP daemon (`daemon --http`) on the private network
  only, never on a host port. Its data volume holds the account keys. Built from the signal-cli 0.14.11
  native release (SHA-256 checked in `Dockerfile.signal-cli`). It needs a 384 MB `exec` tmpfs: it
  unpacks `libsignal` there at every start (128 MB fails, 256 MB works; measured). It runs with
  `--no-receive-stdout`: without it signal-cli prints every received message, with its body, to its
  container log (the plain-text receive handler of `DaemonCommand`). The HTTP events endpoint that
  Hermes reads has its own handler, so the flag does not change delivery. Warnings and errors stay in the
  log, and `--scrub-log` masks the numbers, UUIDs and addresses in the lines that remain.
- **Attachments (FRE-1839, found live).** Hermes does not send file bytes to signal-cli. It sends a PATH
  (`"attachments": [path]` in the `send` RPC), and signal-cli opens it in its own container. So the files
  that Hermes sends must exist in `hermes-signal` at the same path. Hermes sends only from its media
  cache: a file that it copied out of the sandbox (`cache/documents`), an image that it downloaded from
  a URL (`cache/images`), and a received document, image or voice note that it sends back
  (`cache/documents`, `cache/images`, `cache/audio`). `hermes-signal` mounts exactly these three
  subdirectories of the Hermes data volume, read-only, at the same paths. It sees no config, memory, session
  or key file. Hermes writes cached files as mode 0600 in directories of mode 0700, so signal-cli can read
  them only with the same uid: `hermes` runs with `HERMES_UID=10001`, the uid of signal-cli (the image
  remaps its own user at boot and re-owns the old files once). A path outside the three directories does
  not exist in `hermes-signal`, so the send fails ("Failed to send message"): this is wanted. The
  other direction needs no mount: signal-cli returns a received attachment as bytes in the
  `getAttachment` answer, and Hermes writes its own copy into its cache. signal-cli keeps its own
  copy in its data volume (it has no expiry; unchanged).
  **Limit:** Hermes prefers a populated legacy cache directory (`document_cache`, `image_cache`,
  `audio_cache`) over `cache/*`, and a profile has its own caches. Neither exists here; the README has a live
  check and `check-bump.py` a bump check. **Rollback** needs `HERMES_UID=10001` kept, or a chown of the
  volume back to 10000 (README, "Attachments").
- **Network (my call, after the review)**: an `internal` Docker network (no direct internet) that
  `hermes`, `hermes-signal`, an egress allowlist proxy and Caddy join. This copies the repo's existing
  `dev-agent` pattern (internal network plus squid allowlist, `docker-compose.cloud.yml`).
  - Hermes reaches the model only as `http://caddy:8600/v1`.
  - The proxy allows only CONNECT to port 443 of three hosts: `api.exa.ai`, `api.search.brave.com`
    and `mcp.context7.com`. (`mcp.linear.app` was the fourth until the owner removed Linear, 2026-12-13.) Numeric authorities are refused.
  - **Builder finding:** `signal-cli` 0.14.11 has no HTTP-proxy support (only `--tls-proxy`), so
    `hermes-signal` gets direct egress on a network of its own (it talks only to Signal). `hermes` never
    gets direct egress. The Signal hosts are therefore not on the proxy list.
  - **Caddy guard (Caddyfile change, security boundary):** Caddy listens on every network it joins, so
    the Hermes subnet must reach only `:8600`. Add `remote_ip` guards that refuse the Hermes subnet on
    the `localhost` site (`:80`/`:443`, which routes to the gateway API and the PWA) and on `:8601`
    (artifact egress with the Access credential).
  - Caddy joins the network through one added network in `docker-compose.cloud.yml`. Recreating Caddy
    interrupts the PWA and the API for a few seconds, so it happens at a quiet time and is reported.
- **Compose**: a separate Compose project (for example `docker/hermes/docker-compose.yml`), so that
  Seshat's deploy commands and render tests do not depend on it. No `${VAR:?}` in any Seshat compose
  file (it breaks every compose command).
- **Secrets file**: `/opt/seshat/.env.hermes`, mode 600, gitignored, holding the search keys, the bot
  number and the owner's allowlisted number. It is filled from `pass` and Seshat's `.env` by a script,
  not by hand, and nothing prints the values.

### Hermes configuration

- Model request controls: the Seshat primary control set (see Constraints). The builder confirms how
  Hermes v1.0.3 sends extra request fields (`chat_template_kwargs` or an equivalent). If it cannot,
  the builder stops and reports. No request-rewriting component without master's approval.
- Model: a named provider `qwen4` (`providers.qwen4.api: http://caddy:8600/v1`),
  `default: unsloth/qwen4-35b-a3b`, `context_length: 65536`. **Builder finding:** Hermes v1.0.3 sends
  the control set from `providers.qwen4.extra_body` at the top level of the request, which is where
  llama.cpp expects `chat_template_kwargs`. It also sends a top-level `reasoning_effort`; the
  `model_overrides.custom.<model>.unsupported_params: [reasoning_effort]` entry removes it. Auxiliary
  blocks do not inherit `extra_body` once `provider:` is set, so compression carries the worker control
  set (thinking off) itself. Hermes v1.0.3 reads no `model.max_tokens`, so the 16,384 output cap
  of Seshat's catalog is in the same `extra_body` blocks. Both request forms were measured on the wire
  with a fake server, built the way the gateway builds them. Compression stays on and runs on the same model
  (`auxiliary.*` on `auto` = main model). Pin `auxiliary.vision` and `auxiliary.title_generation`
  explicitly to the main model, because the docs show an OpenRouter fallback for them.
- Web: `web.search_backend: exa`, `web.extract_backend: exa`, `web.keyless_fallback: false`. **Builder
  finding:** Hermes v1.0.3 has one search backend at a time and no keyed fallback chain
  (`agent/web_search_registry.py`), and Brave cannot extract pages. Brave is a one-line switch
  (`web.search_backend: brave-free`); the key is in the secrets file and its host is on the allowlist.
  The `exa-py` client is not in the official image (Hermes installs it from PyPI at first use), so a
  thin derived image installs the pinned version at build time. `security.allow_private_urls: false`
  (the default) stays.
- Any feature that needs a model other than the Qwen4 chat model (embeddings for memory or session
  search, a vision provider) is off in v1 (my call: the Mac serves only chat, and the anti-goals allow
  no other vendor). Vision stays on only if Qwen4 through this path accepts images.
- Scheduled tasks run only when the owner creates them. No built-in job is enabled by default.
- Off: Mixture-of-Agents presets, image generation, TTS, STT, plugin auto-update,
  `auth.adopt_external_logins`, `telemetry.shared_metrics`, background review if it adds a model call
  per turn (builder: measure, then decide).
- **Toolsets (scope of 2026-12-13, owner).** Hermes gets the same capability classes as Seshat, with
  its own data: shell and code in a sandbox, web search and fetch, Context7
  library docs, its own memory, files and sessions. The toolset and terminal settings sit in one marked
  block at the top of `docker/hermes/config.yaml`. The first version of this design had no terminal;
  that was replaced by the sandbox below.
  - **Sandbox.** `terminal.backend: docker`. The Hermes container mounts `/var/run/docker.sock` and starts
    one sandbox container per session. The sandbox runs with `--network=none`, none of the Hermes data
    volume, one dedicated scratch volume at `/workspace` (a 768 MB tmpfs, see "Disk bound"), a read-only root file system, `cap-drop ALL` (five capabilities added back
    by Hermes: `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`), `no-new-privileges`, a pids limit,
    and an image pinned by digest. It receives none of Hermes's environment variables.
  - **Disk bound (builder finding, v1.0.3).** The host Docker disk is ext4 and shared with the Seshat
    datastores. Hermes applies `container_disk` only on XFS with project quota, so on this host a
    sandbox had two unbounded paths on the host disk: the writable layer of its root file system and a
    plain named scratch volume (measured: a write loop wrote 1100 MB to each and did not stop). Now the
    root is read-only (`docker_extra_args: ["--read-only"]`, which Hermes passes last) and the scratch
    volume is a `tmpfs` volume with `size=768m`. A write loop stops at 768 MB with ENOSPC (a 1 GB size let the memory limit kill the writer instead). Every other writable
    path is a tmpfs, so the total is RAM, and it counts against the sandbox memory limit
    (`container_memory: 1024` MB, which caps the sum of all tmpfs). The cost: `/workspace` files are gone
    when the last sandbox stops, and a sandbox can use up to 1 GB of RAM (the host had about 2.7 GB
    available and no swap when measured, so the limit was lowered from 2048 MB). A sum of paths past the
    limit makes the kernel kill the writing command (exit 137) inside the sandbox cgroup; Hermes stays
    up. Worst-case SUM: one sandbox for the Signal session (one allowed user, one session; Hermes has
    an unset `max_concurrent_sessions` cap) plus one job sandbox (`cron.max_parallel_jobs: 1`, default
    unbounded) = 2 GB of RAM, no host disk. The only host-disk path left is the container log, bounded by
    the host daemon (`json-file`, 10m x 3 = about 30 MB for each sandbox); no log option is added here. `container_disk: 0`
    also skips a Hermes probe that creates the unpinned image `hello-world` on the host daemon.
  - **Host bind mounts of the sandbox (builder finding, v1.0.3).** The sentence "no bind mount" is
    wrong. Hermes always adds read-only binds of its skills directory and its cache directories
    (`terminal_backends/docker.py:575-598` `_readonly_skill_mount_args`, line 744;
    `terminal_backends/credential_files.py:265-272` and `:370-372`): `/opt/data/skills`,
    `/opt/data/{attachments,composer-pastes,images}` and `/opt/data/cache/{audio,delegation,documents,
    generated,images,pruned,screenshots,spillover,videos,web}`, each `:ro`. No config key turns them
    off. The host daemon resolves those paths on the HOST, where they did not exist, and created them
    as empty, root-owned directories under `/opt/data`. The sandbox sees empty read-only directories, so
    no Hermes data reaches it. The host gets that empty tree. A file that anyone puts under the host's
    `/opt/data` would be visible, read-only, in every sandbox, so the host path stays unused.
    `terminal.container_persistent` stays `false`: `true` would add writable binds of a host sandbox
    directory. The named volume `/workspace` is the only writable mount.
  - **Where each execution path runs** (v1.0.3 source, checked by the builder). `terminal`: the Docker
    backend (`terminal_backends/docker.py`). File tools: the same sandbox; only `LocalEnvironment` sets
    `uses_host_filesystem` (`terminal_backends/local.py:1463`). `execute_code`: any backend other than
    `local` runs it through the terminal backend (`tools/code_execution_tool.py:794`). Skill scripts run
    through `terminal`. Inline skill shell (`!cmd`) runs in the Hermes process and stays off. Left out of
    the toolset because they run in the Hermes process: browser, delegation, kanban (and its dispatcher),
    computer use. `code_execution` is also left out, because the terminal already runs Python.
  - **Cron.** A scheduled job may name a `script`. It runs in the Hermes process, but only a file that
    already exists in `$HERMES_HOME/scripts` (`cron/job_args.py:453`). That directory is empty, and no
    model tool writes there (file tools write in the sandbox).
    **Cron toolsets (security review).** A scheduled job runs on the platform `cron`, and the model can
    set `enabled_toolsets` per job. Without a `cron` list Hermes applies the bundle `hermes-cron`
    (browser, `execute_code`, `delegate_task`, computer use, vision), and `browser_exec` runs model
    Python in the Hermes process, which holds the socket. Two controls close this, both measured on the
    v1.0.3 image with a job that names every toolset: `platform_toolsets.cron` is an explicit list, and
    `agent.disabled_toolsets` names every toolset that runs in the Hermes process. Hermes subtracts it
    last, for the gateway (`gateway/run_turn.py:405-409`) and for cron (`cron/scheduler.py:418-440`, used
    at `:2371-2372`; `tools/toolsets.py:648-666`). Without the list, the same job gets `browser_exec`,
    `delegate_task`, `execute_code`, `kanban_create`, `manage_connections` and `vision_analyze`. With it,
    none. The `cronjob` tool stays in the Signal list; Hermes removes it from every cron run.
  - **Secrets and the sandbox (security review).** A skill can declare `required_environment_variables`,
    and a declared name that Hermes does not strip is passed to the sandbox
    (`tools/skills_tool.py:615-636`, `terminal_backends/env_passthrough.py:71-85`). The Linear key's
    first name, `LINEAR_API_KEY`, had the category `skill` and was passed (measured with a fake key); it
    was renamed to `HERMES_PROVIDER_LINEAR_API_KEY`. **Superseded:** Hermes has no Linear key now, so this
    case is gone. The Exa, Brave and Signal names are blocked by Hermes already (measured, and checked again by
    `docker/hermes/check-bump.py` check 3). Also
    `skills.write_approval: true`: every `skill_manage` write waits for the owner's `/skills approve`
    (measured: staged, not written).
  - **`approvals.deny` is not the control.** It is a glob on the command text, a speed bump. The
    controls are the sandbox: no network, no socket, `cap-drop ALL`, `no-new-privileges`, no Hermes data.
  - **Accepted residual risk.** The socket is root on the host and bypasses the internal network. A
    compromised Hermes process could start any container, also one on `seshat_cloud-sim`. AC-4, AC-4b and
    AC-4c therefore hold for the model's tools, not for an attacker who already runs code in the Hermes
    process. The owner accepted this on 2026-12-13.
  - **Superseded: the accepted risk of Seshat's Linear key (owner, 2026-12-13).** This design first let Hermes
    use Seshat's Linear key with `save_issue`, and accepted that an injected instruction could update a ticket,
    including a move to `Approved`. The owner then decided: "Don't give Hermes linear for now." Hermes has no
    Linear key, no Linear tool and no route to `mcp.linear.app`, so this risk does not exist. Linear can come back
    only by a new owner decision, with a separate key of fewer rights.
  - **MCP.** Context7 (`mcp.context7.com`) over HTTPS, from the Hermes
    process, through the allowlist proxy. (Linear was a second server until the owner removed it.) No `npx` and no catalog plugin: both fetch
    from the internet at run time.
  - **Weather** is not built. Seshat uses Open-Meteo (keyless), but Hermes has no process-side HTTP tool
    to use it, and the sandbox has no network. Search answers weather questions.
- Approvals: `approvals.mode: manual` (no auxiliary classifier call). **Builder finding:** an isolated
  Docker sandbox skips the dangerous-command prompt (`approval/gate.py:1351`
  `_should_skip_container_guards`), and only the operator's `approvals.deny` rules apply. Those rules
  are in `config.yaml` and tested live. A prompt appears only when a sandbox mounts a host path, which
  this design never does. The Signal adapter has no button card; if a prompt were raised, Hermes sends
  plain text with `/approve` steps (`gateway/run_turn_runner.py:873`).
- Signal: `SIGNAL_HTTP_URL` to the daemon, `SIGNAL_ACCOUNT` = bot number, `SIGNAL_ALLOWED_USERS` = the
  owner's primary number, plus the owner's Signal account id (UUID) once known, groups off. **Builder
  finding:** Signal can hide a sender's number, and then the envelope carries only the UUID. The
  adapter takes `sourceNumber` or else `sourceUuid` as the sender (`plugins/platforms/signal/adapter.py:423`)
  and compares it with the list (`:973`), so a message without the number is dropped unless the UUID is
  listed. The runbook resolves the owner NUMBER to its UUID through the daemon (`getUserStatus`,
  `docker/hermes/owner-uuid.py`; it fails and prints nothing unless exactly one registered account
  answers, and never takes "the only identity") and stores it in `pass` (`hermes/owner-uuid`). `hermes-signal` starts in multi-account mode (no
  `--account`; Hermes names the account in every request, `adapter.py:299`, `:720`), so it needs no
  environment variables, and no number shows in `ps` or `docker inspect`.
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
- Hermes logs stay on the VPS. Since FRE-1854 they also leave Hermes through a read-only subpath of the data volume
  (`logs` only), through a filter that removes secrets and contact identifiers, into `hermes-telemetry-*`
  (`docs/superpowers/specs/2026-12-14-hermes-telemetry-design.md`). Hermes's model calls are identified in Caddy's `egress_slm` access log
  by the Hermes source address (Caddy rewrites the User-Agent, so router telemetry cannot tell Hermes
  from Seshat).
- **Effect on Seshat (my call: measure and report, no guard in v1).** One Hermes context (65,536) plus
  one Seshat tool turn (55K to 62K) nearly fills the 131,072 pool. After one week of use, master
  reports Seshat primary latency and prompt-cache hit rate for the week before and the week after.
  A guard (for example, Hermes waits while Seshat is busy) is a follow-up only if the numbers show harm.
- A backup of the two volumes is out of scope for v1; losing them loses Hermes's memory and the
  Signal keys (re-registration fixes the second).
- Rollback: `docker compose -p hermes down`; Caddy's added network is harmless when unused.

## Acceptance criteria

- AC-1. A Signal message from the owner's primary number gets a Qwen4 answer. Evidence: the reply on
  the phone, and the matching `/v1/chat/completions` request from the Hermes source address in Caddy's
  `egress_slm` access log.
- AC-2. A message from any other number gets no reply, and Hermes logs a refusal.
- AC-3. "Search the web for <current event>" returns an answer with sources. Evidence: one Exa or
  Brave call, and no call to any other search vendor in the Hermes logs.
- AC-4. From inside the `hermes` container, `postgres:5432`, `neo4j:7687`, `elasticsearch:9200` and
  `redis:6379` do not resolve or do not connect.
- AC-4b. From inside the `hermes` container, `caddy:80`, `caddy:443` and `caddy:8601` refuse the
  connection or answer 403, and `caddy:8600/v1/models` answers 200.
- AC-4c. From inside the `hermes` container, a direct HTTPS request to a host off the allowlist (for
  example `https://example.com`) fails, and an Exa request through the proxy succeeds.
- AC-5. The Signal platform offers the model exactly the toolsets of the marked block in `config.yaml`
  (web, terminal, file, memory, session_search, skills, todo, cronjob, clarify). Browser, delegation,
  kanban, `code_execution` and computer use are absent (Hermes tool list for the platform). The Webapp
  chat (`platform_toolsets.cli`, FRE-1842) offers the same list.
- AC-10. From the sandbox, a network request fails (`curl https://example.com` and a raw socket both
  error with "network unreachable").
- AC-11. From the sandbox, the Hermes data volume (`/opt/data`) and the host file system are not
  visible. Only `/workspace` (the scratch volume, a tmpfs of 768 MB) and the tmpfs directories that Hermes creates are writable. The root file system is read-only. The read-only skills and cache binds
  are empty. Host side: `docker inspect` of a sandbox shows the mounts listed under "Host bind mounts",
  all `:ro` and empty, and no other bind. A skill that declares a secret name gets nothing of it.
- AC-12. From the sandbox, `/var/run/docker.sock` does not exist and the Docker API cannot be reached.
- AC-13. Linear is absent (owner, 2026-12-13; this replaces "a Linear read works"). `config.yaml` has no
  Linear MCP server, `write-env.sh` writes no Linear variable, the proxy does not allow `mcp.linear.app`, and the
  running container has no Linear variable.
- AC-6. The Hermes config sets `context_length` 65536, and one long conversation stays under it
  (compression fires).
- AC-7. Both containers come back after `docker restart`, and the Signal account still works.
- AC-9. A Hermes request with the configured controls gets HTTP 200 from Qwen4 (no template 500).
- AC-8. `git grep` finds neither phone number in the repo, and the secrets file is mode 600 and
  gitignored.
- AC-14. A file that Hermes sends (for example a chart that it made in the sandbox) reaches the phone.
  In `hermes-signal` the three cache directories are mounted read-only and nothing else of the Hermes
  data volume is visible (`config.yaml`, `memories`, `sessions` and `state.db` are absent).
- AC-15. After a message from the owner, the `hermes-signal` log holds no message body, no
  "Envelope from" line, no phone number and no UUID (counted, never printed). Warnings and errors still appear.

## Left to the builder

- Image choice and pin for signal-cli. Exact Compose layout and network name.
- Exact Hermes config keys where the docs conflict (per-platform toolsets, vision fallback). Verify
  against the pinned v1.0.3, not the latest docs.
- Whether Brave can be a fallback search backend in Hermes, or only one backend applies.
- The setup script that writes `.env.hermes` from `pass` and Seshat's `.env` without printing values.

## Open for later

- A shell sandbox without the Docker socket. Voice notes. A backup of the Hermes volumes.
- Whether Hermes's search spend needs its own line in `api_costs`.
