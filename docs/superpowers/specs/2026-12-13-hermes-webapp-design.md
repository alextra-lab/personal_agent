# Hermes Webapp behind Cloudflare Access — design (FRE-1842, phase 1)

Date: 2026-12-13 · Status: BUILT in the same pull request (phase 2), not deployed. The build waits for FRE-1841
(sandboxes on rootless Podman) to be live: the README has the hard gate. Sections 1 to 8 are the design as reviewed
(findings F1 to F6 applied). The build notes below say where the build differs from it.
· Author: builder of FRE-1842, from the ticket and the evidence below.

Related: `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md` (FRE-1839), `docker/hermes/README.md`.

## 0. Build notes (phase 2)

Where the build differs from sections 1 to 8, or measured something that the design left open:

1. **Managed overlay.** It pins three things only: `terminal.backend`, the three `platform_toolsets` lists and
   `agent.disabled_toolsets` (`docker/hermes/managed-config.yaml`). The design said `terminal.*` and `approvals.*`.
   The narrower set keeps the sandbox settings that FRE-1841 changes editable in `config.yaml`. Measured on a scratch
   gateway: `PUT /api/tools/terminal/backend` answers 200 but writes nothing (the save drops a pinned key); a direct edit of
   `config.yaml` (backend `local`, no denylist, wide `cli` list) and `TERMINAL_ENV=local` in `.env` leave the effective
   values as pinned; with the overlay not read, the same files win (the seeded negative). `HERMES_MANAGED=true` makes
   `PUT /api/config`, `PUT /api/env` of `TERMINAL_ENV` and `hermes config set` (also over `cli.exec`) refuse (measured).
2. **Socket ticket in a header.** The one-use ticket can also travel in `Sec-WebSocket-Protocol`
   (`hermes_cli/web_server_boundary.py`). The log filter deletes that header too (3.4, F4 addition).
3. **More sockets than four.** Audio, relay and plugin sockets exist (`/api/audio/*`, `/api/relay/*`, `/api/plugins/*`).
   The Caddy Origin check therefore refuses a cross-origin request on any request with an `Upgrade` header, as well as on
   the four named paths and on every unsafe method. The match is any `http://` or `https://` Origin that is not the request host.
   `Origin: null`, `file:` and `app:` pass (Hermes Desktop). Hermes' own gate was run on a scratch gateway, with and without
   Caddy: a sibling Origin on `/api/ws`, `/api/host-terminal`, `/api/pty`, `/api/console`, and a `text/plain` POST that
   would add an MCP server, were refused (403) and created nothing. Same-origin controls were accepted on each.
4. **`X-Forwarded-Host`.** The design copied `{http.request.header.Host}` from the API block. In Caddy that placeholder is
   empty (the Host is not in the header map), so the new block uses `{http.request.host}`. The API block has the same fault
   (not changed here; it is reported on the ticket).
5. **No `HERMES_DASHBOARD_FILES_ROOT`.** Not built: the default root is `/opt/data`, and an empty root might hide the cache
   directories that artifacts use. Not measured. It was never a control (the shell reads anything).
6. **No `hermes-webapp` alias and no health check.** Caddy dials `hermes:9120`. The start period is in the README.
7. **No `max_concurrent_sessions`.** Measured on a scratch gateway with the cap at 1: two `session.create` calls over the chat
   socket both succeed. The slot is claimed at the first turn, which needs a model call. So the cap cannot be shown to bound
   the Webapp, and it is not set. The bound is FRE-1841 condition 5.
8. **Fail closed.** No password hash: the Webapp does not start ("Refusing to bind dashboard ... no auth providers are
   registered", measured). An empty `HERMES_WEBAPP_PUBLIC_URL`: the listener starts, every request that carries the public
   host gets 400 "Invalid Host header", and the sign-in is still required (measured). `${HERMES_WEBAPP_PUBLIC_URL}` expands
   in the Webapp's own config read (measured: the public host is accepted and the sign-in works).
9. **The sign-in host.** `write-env.sh` builds `HERMES_WEBAPP_PUBLIC_URL` as `https://` plus `HERMES_WEB_HOST` from Seshat's
   `.env`, the same variable that Caddy uses for its site block. The compose `env_file` reads the `$` characters of the scrypt
   hash literally (tested).
10. **RAM.** Scratch gateway with the Webapp: 366 MiB idle, 450 MiB after sign-ins, sockets, a terminal and `cli.exec`
    calls (61 processes). Production without the Webapp: 392 MiB (Signal on).
11. **Origin and Sec-Fetch rules (review round).** Caddy refuses, with 403, on `/api/ws`, `/api/ws/*`, `/api/host-terminal`,
    `/api/pty`, `/api/console` and on any request with an `Upgrade` header: a foreign `Origin` (anything with an http or
    https scheme that is not the public host), `Sec-Fetch-Site: same-site`, and `Origin: null` with `Sec-Fetch-Site` of
    `same-site` or `cross-site`. On POST, PUT, PATCH and DELETE it refuses a foreign `Origin` and `same-site` or `cross-site`.
    Evidence for what Hermes Desktop sends, read from `apps/desktop` in the image: its REST calls run in the Electron main
    process (Node HTTP or `electronNet`), with no `Origin` and with `Sec-Fetch-Site` of `none` or absent. Its renderer opens
    its own WebSocket from a `file://` page. A Chromium measurement on a scratch server (hosts `*.s.localhost`, because
    Chromium sends no `Sec-Fetch-*` to plain-http hosts that it does not trust): a WebSocket handshake carries no
    `Sec-Fetch-*` at all, and its `Origin` is `null` for a `file://` page. A `fetch` POST from a `file://` page or a sandboxed
    iframe sends `Origin: null` and `Sec-Fetch-Site: cross-site`; a sibling page sends `same-site`; a 307-redirected form POST
    sends `Origin: null` and `same-site`. So the rules refuse every browser shape that is not the Webapp itself, and let Desktop
    through. Hermes' own HTTP write gate refuses any `Origin: null`; its WebSocket gate trusts a non-http Origin, and the
    one-use ticket is the control there. Tests (scratch Caddy) include seeded negatives: with the new rules removed, a sibling
    `same-site` socket request and an `Origin: null` cross-site request pass.
12. **The overlay is checked, fail closed.** Hermes ignores an unreadable or unparsable managed overlay with only a warning (it
    reads it with `strict=False`). A mode 600 file (owned by root, Hermes runs as uid 10001) would turn the pin off silently.
    So `docker/hermes/check-overlay.py` loads the overlay with `strict=True`, as uid 10001, and checks that the effective
    `terminal.backend` is `docker` and that the three lists are pinned. It runs as the one-shot `hermes-overlay-check`
    (`hermes` waits for `service_completed_successfully`) and as the healthcheck of `hermes` (every five minutes, through
    `setpriv --reuid=10001`). Scratch seeded negatives: bad YAML, mode 600, a directory, a `local` backend, a missing
    `platform_toolsets.cli` pin: each exits 1 with a `FAILED` line. The overlay mount is the long form with
    `create_host_path: false`, so a missing host file stops the start, where the short form would create a directory.
    `HERMES_MANAGED=true` makes Hermes refuse to build a fresh home, so the check removes it from its own environment.
13. **Address headers.** Measured on a scratch gateway with the overlay and Caddy (no cookie): with `CF-Connecting-IP` and
    `X-Forwarded-For` set to `127.0.0.1`, `GET /api/config`, `POST /api/webapp/socket-ticket` and the terminal ticket path
    all answer 401. In the source, in sign-in mode (`auth_required`) `ws_client_reason` returns no reason (there is no
    peer-address rule), and `loopback_peer_uid` reads the real socket. The forwarded address (`request.client.host`) feeds only
    the audit log and the password throttle (10 attempts in 60 s per forwarded address). So a caller who can reach the listener
    can pick the throttle bucket. Behind Access this needs a valid Access login first, and the in-VPS caller on `cloud-sim`
    is the owner-accepted risk. Caddy overwrites `X-Forwarded-For` with the `CF-Connecting-IP` value.
14. **The access log.** Caddy's log field for response headers is `resp_headers`, not `response>headers`. The filter now deletes
    `resp_headers>Set-Cookie` and `resp_headers>Sec-Websocket-Protocol`, the request header `Sec-Websocket-Protocol` and
    `X-Hermes-Window-Ticket`, and the query values `ticket`, `token`, `relay_ticket` and `display_ticket`. Tests send a marker in
    each place and read the log; with a filter line removed the marker appears (seeded negative). `caddy validate` passes on
    the pinned image (test).
15. **`config.set` over the chat socket.** Measured with the overlay: the method accepts a closed key set (session controls
    such as `busy`, `verbose`, `yolo`, `show_reasoning`, `service_tier`, and TUI preferences). A global write answers 4001
    `storage_unavailable` under managed mode. It cannot change `terminal.backend`. Note: `approvals.*` is not in the overlay.
    That is a finding, not a change of this ticket.
16. **R7, Agent Screen (`display.start`).** Read in `tui_gateway/methods_display.py:81` and `bots/desktop/runtime.py` (`start`,
    `_start_in_sandbox`) and `bots/desktop/placement.py`. With `terminal.backend: docker` and `bot_desktop.placement: auto` (the
    default) the screen is placed in the terminal backend: it runs in the same sandbox, started through the same runtime and
    with the same flags as a `terminal` call. With the Podman runtime that is a rootless container with no network and the
    unit limits. If a Webapp user writes `bot_desktop.placement: gateway`, the screen would start on the gateway host (the
    `hermes` container), but the image has no `Xvnc` and no Xfce (checked: `Xvnc`, `vncserver`, `xfce4-session`, `xfwm4` are
    absent) and the process cannot install them, so `start` raises an error. The sandbox image also has to hold the desktop
    stack, or the pane shows a blocker. `auto_start` is off by default. R7 is closed: no new exposure beyond the shell.

## 1. Summary

**The goal is feasible. One acceptance criterion cannot be met as written, and that needs a decision.**

1. **AC-6 cannot be met by turning features off.** Every Webapp feature that runs a command, writes a file
   or changes a setting runs in the `hermes` container, as the `hermes` user. No setting turns them off.
   Which surfaces exist is a fixed table in the source (`hermes_cli/web_server_surface.py:72-76`), and the
   only gate is the sign-in. I proved it on a scratch copy of the image (section 3.1):
   a signed-in caller got an interactive `bash` in the container, started a command through an MCP test, added
   a shell hook, ran `hermes` sub-commands through the chat socket, and switched `terminal.backend` to `local`.
   Today that container holds the Docker socket, which is root on the host.
   **Therefore: do not ship the Webapp before FRE-1841, and only if FRE-1841 meets five conditions** (section 4.1):
   (1) the Podman user is dedicated; (2) it is outside the `docker` group; (3) it cannot read Seshat's files
   (the application directory and its `.env` must not be readable by other users); (4) a uid-based firewall drop stops every
   connection that the user's processes open, because a container started through the Podman socket with
   `--network host` reaches every loopback port (Elasticsearch on 9200 has no authentication; Postgres, Neo4j, Redis,
   the gateway and Caddy are there too); (5) memory, task and disk limits on the Podman user, because Hermes drops its
   own per-sandbox limits when cgroups are not delegated. FRE-1841 must add conditions 4 and 5 (review F1, F2).
   With all five, the AC-6 wording of section 4.1 holds. The owner and the review decide the wording.
2. **The image holds a built bundle.** `hermes webapp` is a launcher, not a server, and the Webapp needs no
   build step, no Node and no network (section 3.2). The config key `webapp.enabled: true` is enough.
3. **Sign-in:** use Hermes' `basic` provider (username and scrypt password hash) behind Cloudflare Access. Hermes
   v1.0.3 cannot trust the Cloudflare Access header, and it should not (section 3.3).
4. **Route:** Caddy to `hermes:9120` over `seshat_hermes_net`. A new Caddy site block that imports `tunnel_only`
   keeps the FRE-1839 guard whole. I tested it on a scratch Caddy (section 3.4). The exact proxy address needs
   one network change (pin Caddy at `10.209.0.2`, give the network a live `ip_range`: way A). That change needs a narrow
   exception to a repo test (FRE-1244). See section 3.3, "Exact proxy address".
5. **Sessions:** a Signal session is listed and resumable in the Webapp (proved with a seeded session). Whether
   the next Signal turn sees what the Webapp added needs one live check (section 3.5).
6. **Desktop:** Hermes Desktop has "Extra gateway headers", made for Cloudflare Access service tokens. It signs
   in with the same password (section 3.8).
7. **RAM:** the gateway with the Webapp on uses about the same as the production gateway (section 3.7). The
   sandboxes are the cost: each Webapp session can start a 1 GB sandbox, and the host has limited RAM. The
   per-sandbox flags are not a bound, because Hermes drops them when cgroups are not delegated. The bound is the
   user-level limit of FRE-1841 condition 5 (section 3.7).
8. **Cross-site writes (review F3):** Hermes v1.0.3 has an Origin gate for the Webapp: cookie-authenticated writes must
   be same-origin, and all four terminal and chat sockets check the Origin (section 3.3). It is read from the source,
   not yet run against a sibling origin. The build proves it with tests, and a small Caddy Origin check is proposed
   as a second layer.
9. **AC-1 holds only from the internet (review F5).** Every container on `cloud-sim` passes `tunnel_only` and needs only the
   password. Peers on `hermes-private` reach port 9120 directly unless the Webapp binds to one address. The design
   binds it to Hermes' own pinned address (sections 3.3 and 3.4).
10. **What the owner accepts** is ranked in section 4.4.

## 2. Method and evidence

- Image: `seshat-hermes:1.0.3`, built `FROM nousresearch/hermes-agent:v1.0.3@sha256:a573bcc2879965f535d2f4be4dae7165df041f162872afde5ad5d87064682761`
  (`docker/hermes/Dockerfile.hermes:11`). The source tree under `/opt/hermes` was copied out with
  `docker create` and `docker cp` into a scratch directory. Source paths below are paths inside that tree.
- Docs read (they match the source where I compared them): the Hermes desktop page, with the Webapp, remote
  connection and security sections, and the Webapp authentication page.
- Scratch run: one container from the image, with the production `config.yaml` plus a `webapp:` and a
  `dashboard:` block, scratch credentials, on a scratch internal Docker network (no route out), no Docker
  socket, no secrets file. A second container played the proxy and the client. A scratch Caddy (`caddy:2-alpine`, not the pinned image) ran the
  repository `Caddyfile` with the two subnets mapped to scratch subnets, plus the planned new site block.
  Everything was removed afterwards (containers, two networks, one volume). No running Hermes, Seshat,
  Caddy or cloudflared container was touched. No paid call. No Signal message. No secret printed.
- Not tested, because I cannot: Cloudflare itself (Access, tunnel), iOS and Android browsers, the Mac app,
  the live Docker socket path, a real Signal session, a model turn.

## 3. Findings

### 3.1 What runs commands or touches files (question 1)

The Webapp is the dashboard server with the `webapp` surface. It runs inside the gateway process. All
of the code below runs in the `hermes` container as uid 10000. The sandbox backend takes part only when
the **model** calls the `terminal` tool.

| Feature | Where it runs | Off by config? | Evidence |
|---|---|---|---|
| **Terminal rail** (`/api/host-terminal`) | PTY child of the gateway: `bash -il`, cwd `/opt/data` (the Hermes data volume) | No | `web_server_surface.py:72-76` (`host_terminal=True`, fixed table); `web_host_terminal.py:13-24` (allowed when signed in); `web_routers/webapp.py:44`; live: `uid=10000(hermes)`, `HOME=/opt/data/home`, prompt `hermes@<container>:/opt/data$` |
| Chat terminal pane (`/api/pty`, `/api/console`) | same stack: `hermes --tui` as a child | No. The only switch is a module constant `_DASHBOARD_EMBEDDED_CHAT_ENABLED = True` | `web_server.py:293`, `web_server_chat.py:459-463` |
| **`cli.exec`** over the chat socket (`/api/ws`) | `python -m hermes_cli.main <argv>` in the gateway container, with credentials | No. A short block list of interactive commands only | `tui_gateway/methods_tools.py:449`; live: `--version` and `config path` ran |
| **MCP management** (`/api/mcp/servers`, `/test`) | Adds a **stdio** server (any command). The test endpoint starts it in the gateway container | No | `web_routers/mcp.py:95`; live: `sh -c 'id > /tmp/mcp-probe'` created the file inside the container |
| **Shell hooks** (`/api/ops/hooks`) | Command that runs on an event, in the gateway process. Stored as approved | No | `web_routers/ops.py:780`; live: accepted, `"approved": true` (I did not fire it) |
| **Config editing** (`PUT /api/config`, `/api/tools/terminal/backend`, `/api/env` write, `/api/env/reveal`) | Writes `config.yaml` and `.env` in the data volume. Takes effect for new sessions | Partly: see "Managed lock" below | live: `terminal.backend` went `docker` to `local`, and the file on the volume changed. After that, the model's `terminal` tool would run in the container |
| **File browser, uploads, downloads** (`/api/fs/*`, `/api/files*`, `/api/chat/file-upload`) | The container file system, locked to `/opt/data` because `HERMES_HOME=/opt/data`. A read of `config.yaml` is refused, a list and a write work | Partly: `HERMES_DASHBOARD_FILES_ROOT` moves the lock | `web_server_files.py:18-19, 416-430, 491-499`; live: list of `/opt/data`, write of a small file into the `home` directory of the data volume, read of `config.yaml` gave 403 |
| **Capabilities** (skills hub, plugins, connectors, tools) | In-process. A plugin is Python code that the gateway loads. Skill install and edit write into `/opt/data/skills` | No | route table of the scratch run: `/api/dashboard/agent-plugins/install`, `/api/skills/hub/install`, `/api/skills/content` (PUT) |
| **Skills editing** | Writes a file. A skill script later runs through the model's `terminal` tool, so in the sandbox. `skills.write_approval` guards only the model's `skill_manage` | No | as above; `config.yaml` lines on `skills:` |
| **Git review and worktrees** (`/api/git/*`) | `git` and `gh` as child processes in the container | No | 22 routes in `web_routers/git.py` |
| **Gateway control** (`/api/gateway/restart`, `/api/hermes/update`, `/api/gateway/migrate`) | s6 and the updater, in the container. A restart takes the Signal bot down | No | 11 routes in `web_routers/actions.py` |
| **Agent Screen** (`display.start`) | Starts a desktop sandbox through the configured terminal backend, so through the Docker socket from the gateway process | No | `tui_gateway/methods_display.py:81-90`, `bots/desktop/runtime.py`. Read in the build (section 0, item 16): it runs in the terminal backend's sandbox, not on the gateway host |
| **Approvals** (`approval.respond`) | A click that answers the model's own approval prompt | n/a | Not a way to run a command. It is the same as `/approve` in Signal |
| **Artifacts** | Reads files and URLs that a session produced. A file artifact downloads through the host file routes | n/a | docs; `/api/files/*` above |
| **Model-driven tools in a Webapp chat** | `terminal`, `file` and `process` run in the **sandbox**, as in Signal. Everything else that runs in the process is off | Yes, by `agent.disabled_toolsets` | Section 3.1.2 |

The scratch gateway exposes 444 routes in total. 48 of them belong to a bundled Kanban plugin, and the rest
are dashboard routes (route table of the scratch run, counted per module: ops 28, files 23, git 22, profiles 21, dashboard_ui 21,
status 20, sessions 19, local_models 18, config_env 16, skills 15, cron 14, messaging 13, mcp 13, tools 12, and
more). Before sign-in, only `/api/health`, `/api/status`, `/api/auth/providers`, `/login` and the static
bundle answer. Every other route gives 401 or a redirect to `/login`. I checked ten of them
without a login.

#### 3.1.1 What this means for the criterion

The ticket says: "The terminal rail and every Webapp feature that runs commands run in the sandbox, or are
turned off." Three facts break that sentence:

1. The Webapp has no setting to turn the rail, `cli.exec`, MCP stdio servers, hooks, plugins or config writes off.
2. Blocking routes outside the process does not close the gap. Caddy could refuse `/api/host-terminal`,
   `/api/pty` and `/api/console`, but `cli.exec`, `config.set` and the MCP calls ride inside the one
   JSON-RPC WebSocket (`/api/ws`). A path filter cannot see them. A filter would also give false comfort.
3. The sandbox is the control for **model-driven** commands only. A signed-in person is not model-driven.

So the real control is what the `hermes` container can do. Today: root on the host, through the socket. After
FRE-1841 with its five conditions: only what an unprivileged container can do (section 4.1).

#### 3.1.2 Model-driven tools in a Webapp chat

The Webapp chat agent reads `platform_toolsets.cli` (`tui_gateway/agent_factory.py:447`), and the production
`config.yaml` sets only `signal` and `cron`. I resolved it on the image with the production config:
the enabled toolsets are `clarify, context7, cronjob, file, linear, memory, session_search, skills,
terminal, todo, web`. That is the Signal list plus the two MCP servers. (The `linear` entry goes away when the
separate FRE-1839 change removes the Linear MCP server, by owner decision.) It is right only because
`agent.disabled_toolsets` removes every other toolset, and `check-bump.py` makes sure that every registered
toolset is either allowed or denied. **Build step:** set `platform_toolsets.cli` explicitly to the Signal
list, so that the Webapp does not depend on a default, and extend the test and the bump check to the `cli` key.

#### 3.1.3 Controls that exist, and what they buy (all tested in the scratch run)

- **Managed lock.** `HERMES_MANAGED=true` makes `PUT /api/config` answer 409 ("managed by nixos").
  `hermes_constants.py:1120`. It does **not** stop the other write paths in the table.
- **Managed overlay.** A read-only `/etc/hermes/config.yaml` (`managed_scope.py:151`) is merged over the user
  config. With it I pinned `terminal.backend: docker`. After the `PUT /api/tools/terminal/backend` call that
  answered "ok", the effective config still said `docker`. This protects the one setting that matters for the
  model, and it does not protect against a person who has a shell.
  The 409 of `PUT /api/config` is **not** the control: it blocks one route only. The overlay is the control,
  because it is merged over every user write. The build test must try every write path (section 7, AC-6), not
  only the route that answers 409.
- **File root.** `HERMES_DASHBOARD_FILES_ROOT` (env) can lock the file browser to an empty directory.
  It does not affect the terminal.

These are worth doing as cheap hardening (build plan). None of them changes the conclusion.

### 3.2 Bundle and build (question 2)

- `/opt/hermes/apps/desktop/dist-webapp` exists in the image: 34 MB, `index.html`, 590 files in `assets`, a
  build receipt `hermes-build.json` (product `webapp`, platform `linux`).
- `webapp_listener.py:429-436` (`bundle_missing_reason`) checks only that `index.html` exists. The gateway serves
  the bundle when `webapp.enabled` is true. `hermes webapp` (the launcher) is never needed. It builds only when
  the bundle is missing or stale (`hermes_cli/webapp.py` `prepare_webapp_renderer`), and in this image the
  receipt is current.
- Live test, offline: the scratch network had no route out and the container had no network at all besides the
  scratch segment. After sign-in, `GET /` answered 200 (4125 bytes of HTML) and `/assets/...` answered 200. Node
  is in the image (`/usr/local/bin/node`), but nothing ran it.
- **Start time.** The gateway needed about three to four minutes before port 9120 answered (a cold start on a
  loaded host: the bundled skills are synced first). Caddy answers 500 until then (built: its handle_errors maps 5xx to 500). The build plan adds a start
  period to the checks.
- **No manifest.** `index.html` has `apple-touch-icon` and `theme-color`, but no web manifest, no
  `apple-mobile-web-app-capable` and no service worker file (`notification-worker.js` only). See 3.3, phone.

### 3.3 Sign-in (question 3)

#### Options in v1.0.3

| Option | Fit | Notes |
|---|---|---|
| `basic`: username and scrypt hash (`dashboard.basic_auth` or `HERMES_DASHBOARD_BASIC_AUTH_*`) | **Chosen** | Scrypt (N 2^14), constant-time, 10 tries per minute per IP, 12 h access token, 30 day refresh token, signing secret from env (otherwise sessions die at restart). `plugins/dashboard_auth/basic/__init__.py`. The docs say "not suitable for direct public-internet exposure". Here it is the second layer behind Access |
| `self_hosted`: generic OIDC (PKCE, ID token checked against JWKS) | Possible later | Cloudflare "Access for SaaS" could be the identity provider. Unverified: PKCE support, and it needs the egress allowlist to name the Access team host. Not needed for v1 |
| `nous`: Nous Portal OAuth | **Excluded** | Needs a Nous account (AC-2) |
| Deployment session token (`HERMES_DASHBOARD_SESSION_TOKEN`) | **Leave unset** | One shared bearer secret that grants everything and has no rate limit. The provider registers only when the variable exists (`plugins/dashboard_auth/session_token/__init__.py`). Also set `dashboard.session_token_auth.enabled: false` |

Live result with `basic` and a trusted proxy: `/` gave 302 to `/login`; `/api/status` gave `auth_required: true`
and `auth_providers: ["basic"]`; a wrong password gave 401; the right one gave 200 and four cookies,
`HttpOnly; SameSite=lax; Secure`, named `__Host-hermes_session_*` (12 h access, 30 d refresh).

#### How `webapp.public_url` and `dashboard.trusted_proxies` work

- `webapp.public_url` (`gateway/webapp_listener.py:176`): an `http(s)` URL with no credentials, query or
  fragment. A non-loopback value engages the sign-in gate and names the host that the gate accepts.
  `dashboard.public_url` never applies to the Webapp. The value must not be in git (a deployment hostname):
  set `public_url: "${HERMES_WEBAPP_PUBLIC_URL}"` and put the variable in `.env.hermes`. The config loader
  expands `${VAR}` (`webapp_listener.py` `_config_document`; `config.yaml` already does it for its MCP keys).
  A malformed or empty value keeps the Webapp **off** ("Webapp stays off"), which fails closed. Build step: prove that.
- `dashboard.trusted_proxies` (`web_server_lifecycle.py:542-590`): a list of exact IPs or bounded CIDRs. It
  feeds uvicorn `forwarded_allow_ips`. `/0` and `*` are dropped. Only a trusted peer can set `X-Forwarded-Proto`
  and `X-Forwarded-For`.
- The `Secure` flag comes from the scheme that uvicorn sees (`dashboard_auth/cookies.py:256`). The public URL does not
  set it.
- **Live proof, both directions.** Peer in the list, sending `X-Forwarded-Proto: https`: `Secure` and `__Host-`
  cookies. Peer **not** in the list, sending the same header: no `Secure`, plain names. Through the scratch Caddy
  with `header_up X-Forwarded-Proto https`: `Secure` and `__Host-`. A wrong list therefore does not break
  sign-in. It silently weakens the cookies.

#### Exact proxy address (needs a decision)

Hermes sees Caddy at its address on `seshat_hermes_net` (10.209.0.0/24). Today it is **10.209.0.2**
(`docker network inspect`: Caddy .2, Hermes .3; the gateway .1). Docker hands out the lowest free address, so it
is not guaranteed. Three ways to get an exact address:

| Way | Cost |
|---|---|
| A. Pin Caddy with `ipv4_address: 10.209.0.2` **and** give the network an `ip_range` of `10.209.0.128/25`. Dynamic containers then never get `.2`. | Recreating the network (stop Hermes first, README "Stop order"). **Conflicts with `tests/scripts/test_compose_no_hardcoded_container_ips.py`** (FRE-1244: "no service declares a fixed address"). The squatting that FRE-1244 describes cannot happen when the dynamic pool excludes the pinned address, so the test needs a narrow exception: "allowed only on a network whose `ip_range` excludes the address". |
| B. Trust a bounded CIDR, for example `10.209.0.0/29`. | Fits the Hermes rules, breaks AC-2 ("the exact address, not a wide range"). The network has two members, so the range is in fact narrow. |
| C. No pin, list `10.209.0.2`, and add a start check that fails when Caddy has another address. | A recreate in the wrong order breaks the cookies silently. |

**Decision (review): way A.** Pin Caddy at `10.209.0.2` and Hermes at `10.209.0.3` (the second pin serves the bind
below). Give `seshat_hermes_net` an `ip_range` of `10.209.0.128/25`, so that containers without a pin never take
a pinned address. The FRE-1244 test gets a narrow exception for both pins, with a seeded negative.

- **Deploy check.** Read `docker network inspect seshat_hermes_net` and require **both** `IPAM.Config[0].IPRange`
  equal to `10.209.0.128/25` **and** Caddy at `10.209.0.2`. The address alone proves only the present state. The
  `IPRange` proves that the network was recreated with a pool that excludes the pinned addresses, so no container can
  take `.2` after a restart.
- **Order.** The network is recreated, so Hermes must be stopped first (README "Stop order"), then Caddy, then the
  network, then both services.
- **Fallback if the network cannot be recreated:** trust `10.209.0.2/31`. The /31 holds `.2` and `.3`. The network has
  two members (Caddy and Hermes), and Docker hands out the lowest free address, so Caddy always sits inside it. It also
  contains Hermes itself, which is harmless: a shell in Hermes needs no forged header. The cost: AC-2 no longer says "the
  exact address", and the deploy check must also require that the network has exactly two members.

**Do not add a second network for Caddy and Hermes.** `hermes_refuse` matches only 10.209.0.0/24. A Hermes peer on
another subnet would reach Caddy's other listeners with no guard.

**Who can reach port 9120 (review F5).** With the default bind `0.0.0.0`, `hermes-signal` and `hermes-proxy` (both on
`hermes-private`) reach port 9120 directly (200 on `/api/health`, measured), and the password is the only layer. The design binds
the Webapp to one address: `webapp.host: 10.209.0.3`, Hermes' own pinned address on `seshat_hermes_net` (way A pins it).
A listener on that address takes only connections that are addressed to it, so a peer that dials Hermes' address on
`hermes-private` is refused. The only other member of `hermes-net` is Caddy. The key takes one literal address
(`_specific_address`, `gateway/webapp_listener.py`), and the listener also gets a loopback socket for use inside the
container. Costs: a healthcheck or probe inside the container must use loopback or that address, and the start fails
if the pinned address is missing, which is the safe way to fail. **Not tested now** (the scratch run used `0.0.0.0`).
The build proves it with a seeded negative: a connection from `hermes-signal` to Hermes' `hermes-private` address on
port 9120 must be refused, and one from Caddy must work. After that, only Caddy can reach 9120 (and the cloud-sim
peers through Caddy: section 3.4).

#### Can Hermes trust the Cloudflare Access identity instead of its password?

No, in v1.0.3. I searched `hermes_cli`, `plugins` and `gateway` for `Cf-Access`, `x-forwarded-user`, `remote-user` and
"trusted header": no auth provider reads a proxy identity. The only Cloudflare Access mentions are about outgoing
headers (service tokens for Hermes' own calls). Building one is a bad idea:

- A header is a bearer claim. Caddy would have to check the signed `Cf-Access-Jwt-Assertion` first, and stock Caddy
  cannot (the PWA gateway does it in Python, FRE-1531).
- Port 9120 is reachable from `hermes-private` without Caddy with the default bind (shown above), so a header check at
  Caddy is bypassable by any container on that network.
- The docs say never to expose the Webapp without a sign-in provider, and the gate engages by itself.

Two independent layers are the point: Access (identity at the edge) and the password (a second factor that does not
depend on Cloudflare).

#### Cross-site and sibling-origin requests (review F3)

The session cookies are `SameSite=lax`. A page on a sibling host of the same zone is **same-site**, so the browser sends
the Hermes cookies with its requests. (The owner's Access session may also cover the sibling hosts, for example the
PWA, so Access does not stop a script on one of them.) Hermes must refuse such requests itself. What v1.0.3 has,
from the source (read, **not yet run** against a sibling origin):

- **HTTP writes.** For the `webapp` surface (`own_origin_cookie_writes=True`, `hermes_cli/web_server_surface.py:74`)
  the sign-in middleware refuses a request that carries the session cookies, with a method other than GET, HEAD, OPTIONS
  and TRACE, unless `cookie_origin_is_allowed` passes (`dashboard_auth/middleware.py:281-292`,
  `dashboard_auth/request_utils.py:55-94`). The rule: the Host must be accepted. With no Origin, the request passes only
  without browser Fetch Metadata (`Sec-Fetch-Site` absent or `none`). With an Origin, `Sec-Fetch-Site: same-origin` is
  required, and a browser without Fetch Metadata must send an Origin equal to the public URL. A `text/plain` POST to
  `/api/mcp/servers` from a sibling page carries an Origin and `Sec-Fetch-Site: same-site`, so it gets 403. A few read
  routes that run git are refused the same way.
- **WebSockets.** `/api/ws` (`gateway/run_api.py:623-646`), `/api/host-terminal`, `/api/pty` and `/api/console` (through
  `_ws_gate`, `hermes_cli/web_server_chat.py:151-166`) all call `ws_host_origin_reason` (`web_server_boundary.py:330`). An
  Origin that is present must name the accepted host (the bound host and the host of `webapp.public_url`), so a sibling
  Origin gets `origin_mismatch` (close code 4403). Each socket also needs a one-use ticket from
  `POST /api/webapp/socket-ticket`, which is a cookie write behind the check above.
- **Gaps.** A request with no Origin and no Fetch Metadata passes. A non-web Origin (`file:`, `app:`, `null`) passes the
  WebSocket check. A page cannot produce either one, because they are the Desktop and tool paths. So the check does not
  replace the credential, and it fails open for non-browser clients.
- **Proposed second layer, in the new Caddy block** (small, testable offline): answer 403 when the request has an `Origin`
  that starts with `https://` and names a host other than the request host, for every path and every method. Desktop sends
  no `https://` page Origin, so it is not blocked (the build proves that too). It does not depend on Hermes code.
- **Build tests (section 6).** With a valid cookie jar and `Origin: https://<sibling>.<zone>` plus `Sec-Fetch-Site:
  same-site`: an upgrade of each of `/api/ws`, `/api/host-terminal`, `/api/pty` and `/api/console` must fail, and a
  `text/plain` POST to `/api/mcp/servers` must fail (and must not create a server). Add a same-origin positive control for each,
  and a seeded negative (remove both layers, the sibling request must then succeed, so the test can fail).

#### Phone, including a home-screen app

- Cloudflare Access: set the session duration to the maximum (30 days) so that the phone asks rarely.
  Hermes: 12 h access token, renewed by a 30 day refresh cookie without a prompt, so the password is needed about
  once in 30 days.
- The bundle has no web manifest and no `apple-mobile-web-app-capable`. On older iOS a home-screen icon is then a
  Safari shortcut that shares Safari's cookies. I believe that newer iOS opens any added site as a web app with
  its own cookie store. **Unverified; the owner must try it.** If a standalone window loses the Access login (the
  Access login is on another origin, and iOS shows that in a sheet that does not share cookies), use the browser
  tab. This is the known weak point of Access with home-screen apps, and it is not a Hermes problem.
- HTTPS: Cloudflare ends TLS at the edge, so the browser URL is `https` and the secure-context features work
  (microphone, clipboard, notifications). Hermes needs no change for that.

### 3.4 Network route and the FRE-1839 guard (question 4)

**Pattern of the existing PWA hostname** (`docker-compose.cloud.yml`, `config/cloud-sim/Caddyfile`,
`docs/guides/CLOUD_DEPLOYMENT.md` ("Site blocks" and section 7), `docs/superpowers/specs/2026-04-16-cloudflare-tunnel-terraform-design.md`):

```
browser -> Cloudflare edge (TLS, Access) -> tunnel -> cloudflared (cloud-sim network, token tunnel, http2)
        -> http://caddy:80, Host: <hostname> -> Caddy site block `{$AGENT_HOST}:80`
           (import tunnel_only; reverse_proxy to the service)
```

The tunnel is a remote-managed tunnel (`TUNNEL_TOKEN`). The ingress rules live in Cloudflare (Terraform in the
private repo): each hostname points to `http://caddy:80`, and Caddy tells them apart by Host. `tunnel_only`
returns 403 unless the peer address is in `172.25.0.0/16` (cloudflared), and refuses the bridge gateway
`172.25.0.1`.

**New block** (add to the Caddyfile, hostname from a new env variable `HERMES_WEB_HOST` on the `caddy` service,
placeholder default in git, as for the other hosts):

```
{$HERMES_WEB_HOST:hermes.example.com}:80 {
	import tunnel_only
	reverse_proxy hermes:9120 {
		header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
		header_up X-Forwarded-Proto https
		header_up X-Forwarded-Host {http.request.header.Host}
		transport http {
			dial_timeout 10s
		}
	}
	log {
		# output as the other tunnel blocks (the same file and mode)
		format filter {
			request>headers>Cf-Access-Jwt-Assertion delete
			request>headers>Cf-Access-Client-Id delete
			request>headers>Cf-Access-Client-Secret delete
			request>headers>X-Cf-Access-Jwt-Assertion delete
			request>headers>X-Internal-Token delete
			request>headers>Cf-Access-Authenticated-User-Email delete
			request>headers>Cookie delete
			request>headers>Authorization delete
			response>headers>Set-Cookie delete
			request>uri query {
				delete ticket
				delete token
			}
			wrap json
		}
	}
	handle_errors { ...same as the API block... }
}
```

**Log filter (review F4).** The filter is the one of the OTLP block (`config/cloud-sim/Caddyfile`, about lines 250-252)
and adds three things. (a) `Cf-Access-Client-Id` and `Cf-Access-Client-Secret` are deleted: Hermes Desktop sends them on every
request (3.8), and the access log is a file of mode 644. (b) The WebSocket ticket: the sockets accept the one-use ticket
in the query string (`?ticket=`, seen in the scratch run) and a legacy `?token=` (`web_server_chat.py:354`), and the
access log records the full URI. The `query` filter removes both. A one-use ticket is worth little after the upgrade,
but the log is not the place for it. (c) `Cookie`, `Authorization` and `Set-Cookie`: Caddy 2 replaces these with
`REDACTED` by default, and the global options block of the repository does not set `log_credentials`. The explicit
deletes make that independent of a later option. Build tests: the block names every header and the `query` filter
(the Caddyfile guard test), and `caddy validate` passes on the pinned image. Then make one request that carries each
secret and grep the log for the values.

No `response_header_timeout`, no `flush_interval`: the same two decisions as the `:8600` block (a long
WebSocket and a long generation must not be cut). Caddy forwards `Host` unchanged, so the Webapp sees the public
host. `hermes` resolves on `seshat_hermes_net` (the service name is an alias there); an explicit alias
`hermes-webapp` is cleaner and I would add it.

**Guard test (scratch Caddy, repository `Caddyfile` with subnets mapped, plus the block above).** The `hermes` side
was a container on the Hermes subnet, the tunnel side a container on the cloud subnet:

| Request | Result |
|---|---|
| Tunnel side, `Host: <hermes>`: `/`, `/api/health`, `/api/config` | 302 (Hermes login), 200, 401: reaches Hermes |
| Tunnel side, a login through Caddy | 200, cookies `Secure` and `__Host-` |
| **Hermes side**, `:80`, `Host: <hermes>` (the new block) | **403** |
| Hermes side, `:80`, `Host: <agent>` (PWA block) | 403 |
| Hermes side, `:80`, default host | 403 |
| Hermes side, `:80`, forged `Host: localhost` | 308 (the known FRE-1839 case: the target `https://localhost` is guarded) |
| Hermes side, `:443` localhost site | 403 |
| Hermes side, `:8601` | 403 |
| Hermes side, `:8600/other` | 403 |
| Hermes side, `:8600/health` | 502 here (the upstream does not exist in the test). The path is allowed, as before |

The route is **to** Hermes (Caddy dials `hermes:9120`). The FRE-1839 guard refuses traffic **from** the Hermes
subnet, and the new block adds a listener that the guard does not need to name, because `tunnel_only` already refuses
that subnet. The route reaches only port 9120: the block names one upstream.

**Build step for the tests.** `tests/scripts/test_hermes_signal.py` ("Caddyfile guard", about line 409) scans listeners.
Extend it: the new block imports `tunnel_only` first, proxies only to `hermes:9120`, and the Hermes subnet never
passes `tunnel_only`. Add a seeded negative.

**AC-1 holds only from the internet (review F5).** `tunnel_only` admits any peer in 172.25.0.0/16, not only cloudflared.
Every container on `cloud-sim` (the gateway, the datastores, the PWA, the collector) can send `Host: <hermes-hostname>` to
`caddy:80` and reach the Hermes sign-in with **no Access check**. For these peers the password is the only layer, and the
rate limit is weak: Hermes takes the client address from `X-Forwarded-For`, which the block builds from the
`CF-Connecting-IP` header, and such a peer can set that header to any value, so it can rotate the address. The PWA and API
blocks trust the same header today. Options: (a) accept: a `cloud-sim` container is already inside the trust zone, and an
attacker needs a compromised container and the password; (b) pin cloudflared's address with the IPAM technique of
3.3 and add a `remote_ip` match to this block only. I recommend (a) for now and a note in the runbook. The owner decides.
Peers on `hermes-private` are closed by the specific bind of 3.3. The AC-1 wording should say "from the internet".

**Cloudflare objects for the owner's Terraform session** (by role and setting; no hostnames, ids or emails here).
The Terraform lives in the private repo, `infrastructure/terraform-cloudflare`, and a Claude session on the owner's Mac
applies it.

1. **DNS record.** A proxied (orange cloud) CNAME for `<hermes-hostname>` to the same tunnel target as the PWA
   hostname (`<tunnel-id>.cfargotunnel.com`). Same zone as the PWA.
2. **Tunnel ingress rule.** In the existing tunnel configuration add: hostname `<hermes-hostname>`, service
   `http://caddy:80`. Put it before the catch-all (`http_status:404`). No origin-request overrides: no
   `httpHostHeader` (Caddy needs the real Host), no TLS settings (plain HTTP to Caddy), default timeouts.
   Same setting as the PWA rule.
3. **Access application.** Type self-hosted, domain `<hermes-hostname>`, covering the whole hostname (all paths).
   **No bypass rule for any path.** Settings: session duration 30 days; the identity provider(s) that the PWA
   application uses; leave "binding cookie" off (it ties the session to one browser instance and can break a
   home-screen app); leave CORS and OPTIONS pass-through off (the Webapp is same-origin).
4. **Access policy 1, Allow, owner only.** Include: the owner's identity only (one rule, the same selector as the PWA
   policy). No "everyone", no domain-wide rule. Require nothing else, so a phone is not blocked.
5. **Access policy 2, Service Auth, for Hermes Desktop.** A service token named for this use, one policy that
   includes only that token. The token id and secret go to the owner's Mac (Desktop "Extra gateway headers", 3.8).
   Without it, Desktop cannot pass Access (it is not a browser session that Access knows). Scope the token to this
   application only. Set a token lifetime that the owner will keep up (for example six months) and rotate it on that
   schedule. **Add a `Require` rule for the Mac's egress IP range or the owner's country, if Access allows it on a Service
   Auth policy.** I could not confirm that from the Cloudflare documentation: the policy page marks the Service Token
   selectors as needing the Service Auth action and says nothing about combining them with IP or country selectors.
   The Terraform session must try it, and test a request with the token from an address outside the range (it must be
   refused). If Access refuses the combination, accept the token alone and rely on the Hermes password.
6. **Zone settings for the hostname (config or cache rules).** (a) Bypass cache, so that no response is stored.
   The Webapp serves per-user JSON and the static bundle; Access is checked before the cache, but a bypass is
   one line of insurance. (b) Rocket Loader, Auto Minify and Email Obfuscation off (they rewrite HTML and JavaScript,
   and can break the bundle). (c) WebSockets stay on (this is the zone default; the Webapp chat is a WebSocket).
7. **Nothing else.** No gRPC toggle (ADR-0136), no new WARP route (FRE-1244 retired them).

**Check for the master after this:** from outside, `curl -I https://<hermes-hostname>/` must answer a redirect to the
Access login and show no Hermes content. A request with the service token must reach the Hermes login page.

### 3.5 Sessions (question 5)

- Listing: the session list excludes only the sources `kanban`, `tool` and `oneshot`
  (`persistence/conversation/sessions.py:131`, `tui_gateway/methods_session.py:131-148`). A `signal` session is listed.
- Live (scratch): I wrote a session with `source=signal` and two messages into the scratch state database. It
  appeared in `GET /api/sessions` (with `"source":"signal"`), in `GET /api/sessions/search`, and
  `session.resume` over the chat socket returned both messages and the same session id. The RPC `session.list` returned an
  empty list in the same run: I do not know why (probably it needs the live-session registry). The REST list is
  the one the Messaging view most likely uses. **This is not proof for a real Signal session**, because a real one has
  a session key, a chat id and an origin, and I did not create those.
- Continuation: the Signal side loads the history from the store on every turn
  (`gateway/run_turn_prepare.py:946`, `load_transcript(session_entry.session_id)`). A turn that the Webapp adds to the
  same session id is therefore visible to the next Signal turn, unless an in-memory agent cache keeps a copy. I did not
  find a cache that skips this load, and I could not run a turn.
- **Live check for AC-4 (master, with the owner's go):** send "remember the word <x>" on Signal, open the session in the
  Webapp, ask for the word, answer from the Webapp, then ask the same on Signal. The owner can also see whether
  Hermes shows the session as "running" while the other side talks.
- Risk: two clients on one session at once (a Signal turn and a Webapp turn) share one transcript. The Webapp has a
  "session busy" refusal (`methods_session.py`, code 4009). Not measured.

### 3.6 WebSocket, streaming, timeouts, HTTPS (question 6)

- The chat streams over a WebSocket (`/api/ws`, ticket from `POST /api/webapp/socket-ticket`), not SSE. The terminal,
  the voice streams and the relay are WebSockets too. Downloads and media are plain streamed HTTP.
- Caddy `reverse_proxy` upgrades a WebSocket by itself. The repository already does it (`/ws/*` of the PWA, Bolt on the
  graph host). I tested it end to end only to the point of an upgraded `/api/ws` and `/api/host-terminal` directly on
  Hermes, not through the scratch Caddy. The Caddy path adds no new mechanism. Build step: one WebSocket test
  through Caddy.
- Idle limit: the Hermes source itself says "under the ~100 s tunnel cap" and sets a server ping every 20 s with a 20 s
  timeout on a non-loopback bind (`hermes_cli/config_defaults.py:1000-1001`, `web_server_keepalive.py`). That is inside
  Cloudflare's idle limit. Do not raise `ws_ping_interval` above about 40 s.
- A bind to 0.0.0.0 inside the container counts as non-loopback, so the ping is on (the scratch run used it). A literal
  non-loopback address counts the same.
- The upload limit is 16 MiB per file in the Webapp, far below Cloudflare's request size limit.
- HTTPS and secure contexts: see 3.3, phone. The Webapp needs HTTPS for the microphone, clipboard reads and notifications.

### 3.7 RAM (question 7, AC-8)

Measured with `docker stats` on the same host, same image, same limit (3 GiB):

| Container | State | Memory |
|---|---|---|
| Production `hermes` (Signal on, Webapp off) | idle, 19 minutes up | 395 to 399 MiB |
| Scratch (Webapp on, Signal off, no model) | after the start and a series of probe requests (sign-ins, a terminal, config writes) | 416 MiB (peak), 393 MiB (idle, after a restart) |

The two differ in what else they run (Signal adapter, MCP connections), so this is not a clean subtraction, but it shows
that the listener and the web app add little: **no more than about 20 MiB in the idle gateway.** A Webapp chat
session adds an in-process agent (not measured: it needs a model call) and a PTY shell if the owner opens one.

The larger cost is the sandboxes. `docker/hermes/README.md` ("Worst case for the whole host") counts at most two
sandboxes (one Signal session, one job), 2 GB. A Webapp chat is one more session and can start its own sandbox
(1 GB). Then the bound is three sandboxes, 3 GB. That is too much for this host without a user-level limit.

**The per-sandbox flags are not a bound (review F2).** Hermes probes once per process whether `--cpus`, `--memory` and
`--pids-limit` work. If the probe fails because cgroups are not delegated, it drops all three with a warning
(`terminal_backends/docker.py:475-515`). Rootless Podman has no cgroup delegation unless the host sets it up. So a
sandbox could run with no memory limit, and nothing in Hermes would stop it. A shell in the container can also start a
container with no flags at all. The only bound that holds is a limit on the Podman **user**: FRE-1841 condition 5
(memory, task and disk limits for that user, for example a systemd slice with `MemoryMax` and `TasksMax` for the user
and a size limit on its container storage), sized below the RAM that the host can spare. This section and risk R4 rely on that limit,
not on `terminal.container_memory`. Build checks: the probe warning is absent from the Hermes log (the per-sandbox
limits are active); a process in a container that allocates past the user limit is killed while the host stays up;
three Webapp sessions that each run a command stay inside the limit. Optional on top: cap the sessions
(`max_concurrent_sessions`, `gateway/run.py:3771`, unset today; **unknown** whether Webapp sessions count against it).

### 3.8 Hermes Desktop on the Mac (question 8)

- Settings, Machines, Saved connections, Add connection, Remote machine: a unique name, the gateway URL
  (`https://<hermes-hostname>`), an authentication method, then Test (it checks HTTP and WebSocket).
- Authentication: "Sign in" for a username and password backend. It opens the backend's `/login` page in an app
  window and the form there takes the username and password (desktop docs, "Authentication methods"). The other methods
  are "Session token" (not used) and "Sign in with <provider>" (OAuth).
- Cloudflare Access: the saved connection has **Extra gateway headers**: "Sent with every HTTP and WebSocket request to this
  gateway, for access proxies such as Cloudflare Access (CF-Access-Client-Id / CF-Access-Client-Secret). Values are stored
  encrypted" (`apps/desktop/src/i18n/en.ts:1418-1421`). The Electron request hook adds them to every request to that URL,
  including the login window (`electron/remote-ws-headers.ts`, `attachRemoteRequestHeaderListener`,
  `oauthLoginLoadUrlOptions`). So the service token of Access policy 2 and the Hermes password together give two layers on
  the Mac too. Not tested here (no Mac, no Access).
- Docs warning, in the signed-in remote backend: it can read and write `.env` and run agent commands. Same conclusion as 3.1.

## 4. Design

### 4.1 The decision: what "signed in" means

Today the `hermes` container holds `/var/run/docker.sock` (accepted by the owner on 2026-12-13). With it, a signed-in
Webapp caller has root on the host, through a rail that no setting can turn off. After FRE-1841 the container holds only a
rootless Podman socket. **That removes the host power only under five conditions.** The Webapp shell can start any
container through that socket, with any flag, so the owner of the socket and the limits on that owner are the whole
boundary. FRE-1841 asks for "a dedicated unprivileged user" and, in its AC-4, that no Seshat container, volume or Docker
resource is reachable from that user. That is not enough. FRE-1841 must carry these five conditions, and each has a
probe that runs **through the Podman socket** after FRE-1841:

| # | Condition | Why | Probe (must show nothing of value, or a refusal) |
|---|---|---|---|
| 1 | The Podman user is dedicated (not the main VPS user) | The main user owns `pass`, SSH keys and the repository | `id` of the user; no shared home with the main user |
| 2 | It is **not** in the `docker` group | A member could mount `/var/run/docker.sock` into a container: root again | `id` lacks `docker`; a container with `-v /var/run/docker.sock:/s` sees no socket |
| 3 | It cannot read Seshat's files | The application directory and its `.env` must not be readable by the sandbox user. A container with `-v /opt/seshat:/s` would read `.env` (Seshat keys and database passwords). Tighten the modes or deny the user the path | A container with `-v /:/host` finds no `.env`, no `pass` store, no SSH keys |
| 4 | A **uid-based firewall drop** on every connection that the user's processes open (review F1) | With `--network host`, a container shares the host's network. It then reaches every loopback port (Elasticsearch 9200 has no authentication; Postgres, Neo4j, Redis, the gateway, Caddy) and the addresses of all Docker bridges (the `cloud-sim` containers). The sandboxes use `--network none`, so the drop costs them nothing | A container with `--network host` (and one with the default network) cannot connect to `127.0.0.1` on 9200, 5432, 7687, 6379, 9001, 80 and 8600, to a `cloud-sim` container address, to a `hermes-net` address, or to an external address |
| 5 | **User-level memory, task and disk limits** (review F2) | Hermes drops its per-sandbox limits when cgroups are not delegated (3.7). A shell can also start containers without flags | A container that allocates, forks or writes past the limit is stopped, and the host stays up |

Notes on condition 4. The rule must match the Podman user's uid **and its sub-uid range** (for example an nftables
`meta skuid` set), because a process inside a rootless container runs as a sub-uid on the host unless it is the
container's root. The probe therefore runs as container root and as a non-root container user. A drop also blocks image
pulls by that user, so the sandbox image must be loaded by an admin step (for example `podman load`). FRE-1841 must add
conditions 4 and 5 to its text, its acceptance criteria, `docker/hermes/check-bump.py` and its runbook.

**If FRE-1841 uses the main VPS user, a user in the `docker` group, or leaves condition 4 or 5 out, the AC-6 wording
below does not hold, and the Webapp must not ship.**

With all five in place, a shell in the container can do the following, and nothing more:

- read and change all Hermes data: memory, sessions, `config.yaml`, skills;
- read the process environment: the Exa and Brave keys, the Signal account number
  and the allow-list;
- send and read Signal messages as the bot, through `hermes-signal` on `hermes-private` (the daemon has no authentication);
- start sandboxes (unprivileged, rootless, no network, inside the user limits);
- reach the model through Caddy `:8600` (inference paths only), and the four proxy hosts.

Through Hermes' own networks it cannot reach Seshat's datastores (`seshat_cloud-sim` is not attached), nor Caddy's other
listeners (guard). Through the Podman socket it **could** (host networking), and condition 4 is what closes that. The
shell has the reach that the owner already has when working through Signal, plus a shell.

**Proposed wording for AC-6 (for the owner and the review to confirm):** "Every command that the model runs goes to the
sandbox with the shipped configuration. A signed-in Webapp user has a shell in the `hermes` container. That shell controls
the Signal account and all Hermes data. A container started through the Podman socket reads no Seshat file,
opens no connection (loopback or external), and stays inside the memory and disk limits of the Podman user. Each point has
a probe."

**If the owner does not accept that**, the options are weaker, not stronger:

- *Path filter at Caddy.* Closes nothing (3.1.1), so it is only hygiene.
- *Second Hermes container without a socket for the Webapp.* Its chat would have no sandbox, so the terminal tool would run
  in that container. It also shares the data volume. This moves the problem.
- *Do not ship the Webapp.* The owner chose it, and the Signal-only path stays.

### 4.2 Parts and changes (all in the build phase)

```
phone / Mac --HTTPS--> Cloudflare (Access: owner + service token) --tunnel--> cloudflared
   --http--> caddy:80 [site <hermes-host>: tunnel_only] --http, hermes-net--> hermes:9120 (Webapp)
                                                       Hermes sign-in: basic (scrypt) -> session cookies
```

`docker/hermes/config.yaml` (no secret, no hostname):

```yaml
webapp:
  enabled: true
  host: 10.209.0.3                    # Hermes' own pinned address on seshat_hermes_net (3.3); not 0.0.0.0
  port: 9120
  public_url: "${HERMES_WEBAPP_PUBLIC_URL}"
dashboard:
  trusted_proxies: ["10.209.0.2"]     # Caddy, pinned (3.3, way A)
  session_token_auth: {enabled: false}
platform_toolsets:
  cli: [web, terminal, file, memory, session_search, skills, todo, cronjob, clarify]
```

`docker/hermes/docker-compose.yml`, service `hermes`: env `HERMES_MANAGED: "true"`; a read-only mount of a managed
overlay at `/etc/hermes/config.yaml` that pins `terminal.*` and `approvals.*`; `HERMES_DASHBOARD_FILES_ROOT` pointing at a
directory that holds nothing of value (a tmpfs); the alias `hermes-webapp` on `hermes-net`; a start period. No port is
published.

`docker/hermes/write-env.sh`: three new names from `pass` (`HERMES_DASHBOARD_BASIC_AUTH_USERNAME`,
`HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH`, `HERMES_DASHBOARD_BASIC_AUTH_SECRET`) and `HERMES_WEBAPP_PUBLIC_URL`. The hash
is made once with the Hermes function (`plugins.dashboard_auth.basic.hash_password`) in a one-off container. Never print
the password or the hash. Note that the secret must be stable, or every restart signs the owner out.

`docker-compose.cloud.yml`: the Caddy `ipv4_address` (`10.209.0.2`) and the network `ip_range` (`10.209.0.128/25`) of
`seshat_hermes_net` (3.3, way A); `HERMES_WEB_HOST` in the Caddy environment. `docker/hermes/docker-compose.yml`: the
`hermes` pin (`10.209.0.3`) on `hermes-net`. `config/cloud-sim/Caddyfile`: the block of 3.4, with the log filter and the
optional Origin check. Tests as listed in the build plan.

### 4.3 Hardening that is cheap and kept even though it is not the control

1. `HERMES_MANAGED=true` and the managed overlay (3.1.3): the model's sandbox cannot be switched off from the browser.
2. `HERMES_DASHBOARD_FILES_ROOT` on an empty tmpfs: the file browser shows nothing of the data volume.
3. The specific `webapp.host` bind (3.3): the Webapp is not reachable from `hermes-private`. This is part of the design, and
   the build proves it.
4. `platform_toolsets.cli` pinned.
5. Optional: Caddy refuses `/api/host-terminal`, `/api/pty` and `/api/console` on this host. It removes the rail for the owner
   too. Say so in the PR if it is built, and do not call it a control.
6. The Caddy Origin check of 3.3: a second layer behind the Hermes Origin gate.

### 4.4 What the owner accepts

A signed-in Webapp user (the owner, or anyone who has both sign-ins) can do the following. The list starts with the most
serious. It assumes FRE-1841 with all five conditions.

| Rank | What the owner accepts | Why it ranks here | Limit |
|---|---|---|---|
| 1 | **Control of the Signal account.** Send and read messages as the bot, read the allow-list, and change the Hermes settings that decide who may talk to it | The account is a person's number, so a message is a statement in the owner's name, and it is the only path to the owner's phone | The daemon has no authentication, by FRE-1839 design. The owner is the only user |
| 2 | **Hermes memory, sessions, skills, hooks and MCP servers.** Read all of it, and add code that runs again at each start (a hook, an MCP stdio server, a skill) | Persistence inside the container, and a view of every conversation | Confined to the container and the Podman user limits. A rebuild from the image does not clear the data volume |
| 3 | **Model inference** through the local model server | Compute and queue time on the owner's Mac, not money | Caddy `:8600` allows inference paths only |
| 4 | **Exa and Brave cost.** The two search keys are in the process environment | Direct spend, but small and capped by the vendors' plans | Spend alerts at the vendors. The owner confirms the plan limits |

**Hermes holds no Linear key** (removed under FRE-1839, owner decision of 2026-12-13: "Don't give Hermes linear for now"), so a Webapp shell cannot move tickets. A restricted key may return later only on the owner's go, and this section must then be reviewed.

What the owner does **not** accept, and the five conditions make sure of: a file of Seshat, a Seshat datastore, a connection
to the loopback ports or to Docker networks, or root on the host.

## 5. Risks and unknowns

| # | Risk or unknown | Size | What to do |
|---|---|---|---|
| R1 | A signed-in Webapp user has a shell in the `hermes` container (root on the host until FRE-1841; after it, only as safe as the Podman user and its firewall and limits: 4.1) | High before FRE-1841, and after it unless all five conditions hold | Gate the build on FRE-1841 with the five conditions and their probes. The review decides the AC-6 wording |
| R2 | Two sign-in layers, one owner. A stolen phone with an open Access session and a saved password gives a shell | Medium | The access-token life is configurable (`session_ttl_seconds`), the 30 day refresh is fixed. Use the device lock. `hermes webapp --sign-out` rotates the browser credential |
| R3 | The `10.209.0.2` and `10.209.0.3` pins conflict with the FRE-1244 test, and the network must be recreated | Medium | Way A (decided) with a narrow test exception, and a deploy check of `IPAM.Config.IPRange`. Fallback `10.209.0.2/31` if the network cannot be recreated. Recreate in the quiet-time window, Hermes stopped |
| R4 | Sandbox RAM: three sandboxes do not fit the host, and Hermes drops the per-sandbox limits when cgroups are not delegated | Medium | 3.7: the bound is the user-level limit of FRE-1841 condition 5. Check that the probe warning is absent, and measure in the build |
| R5 | Home-screen app and Access login (iOS) | Low | Use the browser tab if the app loses the login. The owner tests |
| R6 | `session.list` empty in my run; no proof for a real Signal session | Low | The live check of 3.5 |
| R7 | Agent Screen starts a container through the socket, with flags I did not read | Closed | Read in the build (section 0, item 16): it runs in the same sandbox as a `terminal` call; the gateway placement fails because the image has no Xvnc. Same exposure as the shell |
| R8 | The Webapp is a large surface (444 routes, one owner), reachable only after two sign-ins. A bug before sign-in in Hermes would meet only the Access layer | Medium | Access first, so an anonymous caller never reaches Hermes. Pin the version (already pinned). Watch Hermes' security notes at each bump |
| R9 | Hermes' own docs say the password provider is "not suitable for direct public-internet exposure" | Low here | It is behind Access. Rate limit needs the real client IP: the trusted proxy and `CF-Connecting-IP` give it. A `cloud-sim` peer can set that header and rotate the address (3.4) |
| R10 | Startup of three to four minutes; Caddy shows 500 meanwhile | Low | Document it. Do not restart Hermes when the owner is using it |
| R11 | `HERMES_MANAGED=true` also disables `hermes update` and other writes | Low | Intended. The image is pinned and updated by rebuild |
| R12 | `${HERMES_WEBAPP_PUBLIC_URL}` expansion in the Webapp's own config read | Low | Prove in the build; the failure mode is "Webapp off" |
| R13 | A sibling host of the same zone sends cookie-carrying requests (same-site). The Hermes Origin gate is read from source, not run | Medium | The build tests of 3.3, with a seeded negative, and the Caddy Origin check as a second layer |
| R14 | `cloud-sim` peers reach the Hermes sign-in with no Access check (AC-1 is "from the internet") | Low to medium | 3.4: accept and document, or pin cloudflared. The owner decides |
| R15 | The Cloudflare Access service token for Desktop leaks through the log or the Mac | Medium | Log filter (3.4), token lifetime, an IP or country `Require` rule if Access allows it (3.4, item 5) |

## 6. Build plan (after FRE-1841 and the review)

1. Worktree branch, tests first. Extend `tests/scripts/test_hermes_signal.py`: the new Caddy block (guard first, one
   upstream, 9120, the log filter of 3.4 with the `Cf-Access-Client-*` deletes and the `query` filter, the Origin check),
   a seeded negative; the Origin tests of 3.3 (four upgrades and the `text/plain` POST with a sibling Origin must fail,
   same-origin controls must pass, a seeded negative); `platform_toolsets.cli` equals the Signal list; `webapp.public_url`
   holds no literal host; `trusted_proxies` is one exact address that equals the pinned Caddy address, `webapp.host` is the pinned Hermes address and
   not `0.0.0.0`; the managed overlay pins
   `terminal.backend`; the three new variable names are in `write-env.sh` and never printed. Add the narrow exception for both pins to
   `test_compose_no_hardcoded_container_ips.py` (allowed only on a network whose `ip_range` excludes the address), with a
   seeded negative.
2. `config.yaml`, `docker-compose.yml`, `docker-compose.cloud.yml`, `Caddyfile`, `write-env.sh`, `check-bump.py` (add the
   `cli` key to check 1 and check 2), README ("Where code runs": add the Webapp rows of 3.1; live checks AC-16 and on),
   `CLOUD_DEPLOYMENT.md` (site blocks: nine). Update the FRE-1839 design doc, "Non-goals" (A web UI) and AC-5.
3. Rerun the guard test of section 3.4 on the pinned Caddy image (`docker-compose.cloud.yml`), because the scratch
   run used `caddy:2-alpine`. Offline scratch run as in this document (the scripts are short; keep them in the PR description, not in the repo): sign-in,
   cookies, the specific-bind test (a peer on `hermes-private` is refused), WebSocket through the scratch Caddy, the Origin tests,
   a log grep for the secrets, `${HERMES_WEBAPP_PUBLIC_URL}` expansion, the three-session
   sandbox count.
4. PR with the evidence. Master merges.
5. Deploy order (master): (a) the owner's Terraform session applies the Cloudflare objects of 3.4 (it can go first: until the
   Caddy block exists, the hostname reaches the existing `:80` site, which answers 308, not 404, and only behind Access); (b) stop the Hermes project (`down`, not `-v`); (c) recreate the network with the `ip_range` and the pins, then Caddy, at a quiet time (the PWA is down for seconds), and run the
   `IPAM.Config.IPRange` check; (d) run `write-env.sh` after the owner stores the
   password hash and secret in `pass`; (e) `up -d`; wait four minutes; (f) the checks below.

## 7. Acceptance checks

| AC | Check | Evidence now (phase 1) | After the deploy (master) |
|---|---|---|---|
| 1. Only through Access (from the internet) | No Access login, no Hermes page. **Not claimed for `cloud-sim` peers** (3.4) | The Caddy block imports `tunnel_only`: a request that does not come from cloudflared gets 403 (scratch test). Port 80 on the host loopback arrives with the bridge gateway as peer and is refused | `curl -I https://<hermes-hostname>/` gives a redirect to the Access login with no Hermes content. From the VPS: `curl -H 'Host: <hermes-hostname>' http://127.0.0.1/` gives 403. With the service token: the Hermes login page. From `hermes-signal` or `hermes-proxy`: a connection to Hermes' `hermes-private` address on 9120 is refused. From a `cloud-sim` container, the sign-in is reachable: expected and documented |
| 2. Hermes sign-in, exact proxy | `webapp.public_url` and `dashboard.trusted_proxies` exact | Scratch: gate on, `basic` only, wrong password 401, `Secure` cookies only for the trusted peer | `/api/status` (public) shows `auth_required: true`, `auth_providers: ["basic"]`. The cookie names start with `__Host-`. `docker network inspect seshat_hermes_net` shows Caddy at `10.209.0.2`, Hermes at `10.209.0.3` **and** `IPAM.Config[0].IPRange` equal to `10.209.0.128/25` |
| 3. Streaming chat, tables, code, tool calls | A live turn | Not possible without a model call. Source: the chat is a WebSocket stream | The owner opens a chat on the phone with a table request and a `terminal` call. **Needs the owner's OK for a live turn** |
| 4. Signal session continues | Same session in the Webapp | Seeded `signal` session listed, searchable, resumable (3.5) | The live check of 3.5, with the owner |
| 5. Desktop connects | Machines, Remote, Test passes | Extra headers and password sign-in exist in the source (3.8) | The owner adds the connection with the service token and presses Test (HTTP and WebSocket) |
| 6. Commands in the sandbox or off | See 4.1 (wording proposed there) | Model tools: same set as Signal (3.1.2). Webapp features: shell, MCP stdio, hooks, `cli.exec`, config write proven live **in the container**. They cannot be turned off, so the criterion needs the new wording | (a) The five FRE-1841 conditions, each with its probe through the Podman socket (4.1): dedicated user, not in `docker`, no Seshat file, no connection (loopback, bridge or external; as container root and as a non-root user), limits hold. (b) `docker inspect` of `hermes` shows no Docker socket. (c) **Config write paths**, each tried, each followed by a read of the effective config (`docker` expected): `PUT /api/tools/terminal/backend`, `config.set` over `/api/ws`, `cli.exec` with `config set terminal.backend local`, and a direct edit of `config.yaml` from the Webapp terminal. A test that expects only the 409 of `PUT /api/config` cannot fail on the other paths and is not accepted. (d) Then a model `terminal` call from a Webapp chat (needs the owner's OK for a live turn) starts a sandbox: the host shows a new container owned by the Podman user, and the Docker daemon shows none. (e) The host-side sandbox checks of the README still pass |
| 7. Caddy guard holds | The new route reaches only the Webapp port | Scratch Caddy table in 3.4: every Hermes-side request except the model path is refused, including the new host | From the Hermes container (`docker exec`, as README AC-4b), `http://caddy:80` with the new Host answers 403 (README AC-4b, add the new host). The updated test file passes in CI. The log holds none of the secrets of the build test. A sibling-Origin request is refused (3.3) |
| 8. RAM | Measured and within budget | 3.7: the gateway adds about 20 MiB or less. Sandboxes are the issue | Master reads `docker stats` and `free -m` with one Webapp session open. The bound is the user-level limit (3.7): the Hermes log has no cgroup-limit warning, and the limit is read from the user slice |

## 8. For the review

Open points for the owner and the next review:
(1) the AC-6 wording of 4.1 and the ranked list of 4.4; (2) the five conditions of FRE-1841, which that ticket must now carry;
(3) accept or fix the `cloud-sim` exposure of the sign-in (3.4); (4) whether to build the Caddy Origin check (3.3) and the optional
path refusal (4.3, item 5); (5) whether R7 (Agent Screen) must be closed before the build or only before the deploy;
(6) the FRE-1244 exception for the two pins (3.3).
