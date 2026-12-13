# Hermes Webapp behind Cloudflare Access — design (FRE-1842, phase 1)

Date: 2026-12-13 · Status: DRAFT for the `second-opinion` review. Nothing in this document is built.
Phase 1 is investigation and design only. The build waits for FRE-1841 (sandboxes on rootless Podman) and for
the review. · Author: builder of FRE-1842, from the ticket and the evidence below.

Related: `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md` (FRE-1839), `docker/hermes/README.md`.

## 1. Summary

**The goal is feasible. One acceptance criterion cannot be met as written, and that needs a decision.**

1. **AC-6 cannot be met by turning features off.** Every Webapp feature that runs a command, writes a file
   or changes a setting runs in the `hermes` container, as the `hermes` user. No setting turns them off.
   Which surfaces exist is a fixed table in the source (`hermes_cli/web_server_surface.py:72-76`), and the
   only gate is the sign-in. I proved it on a scratch copy of the image (section 3.1):
   a signed-in caller got an interactive `bash` in the container, started a command through an MCP test, added
   a shell hook, ran `hermes` sub-commands through the chat socket, and switched `terminal.backend` to `local`.
   Today that container holds the Docker socket, which is root on the host.
   **Therefore: do not ship the Webapp before FRE-1841.** FRE-1841 can remove the host power, but only under
   conditions that FRE-1841 does not state yet (section 4.1): the Podman user must be dedicated, outside the
   `docker` group, and unable to read Seshat's files. I found that `/opt/seshat` is world-readable and
   `/opt/seshat/.env` has mode 664, so a dedicated user could read Seshat's secrets today through a container
   mount. Without those conditions, a Webapp shell can still reach the host's secrets. With them, the proposed rule
   is: "a signed-in Webapp user is the owner, with a shell in an unprivileged container with no host power". The
   decision on the wording is for the owner and the review.
2. **The image holds a built bundle.** `hermes webapp` is a launcher, not a server, and the Webapp needs no
   build step, no Node and no network (section 3.2). The config key `webapp.enabled: true` is enough.
3. **Sign-in:** use Hermes' `basic` provider (username and scrypt password hash) behind Cloudflare Access. Hermes
   v1.0.3 cannot trust the Cloudflare Access header, and it should not (section 3.3).
4. **Route:** Caddy to `hermes:9120` over `seshat_hermes_net`. A new Caddy site block that imports `tunnel_only`
   keeps the FRE-1839 guard whole. I tested it on a scratch Caddy (section 3.4). The exact proxy address needs
   one network change, and that change conflicts with a repo test (FRE-1244). See section 3.3, "Exact proxy
   address".
5. **Sessions:** a Signal session is listed and resumable in the Webapp (proved with a seeded session). Whether
   the next Signal turn sees what the Webapp added needs one live check (section 3.5).
6. **Desktop:** Hermes Desktop has "Extra gateway headers", made for Cloudflare Access service tokens. It signs
   in with the same password (section 3.8).
7. **RAM:** the gateway with the Webapp on uses about the same as the production gateway (section 3.7). The
   sandboxes are the cost: each Webapp session can start a 1 GB sandbox, and the host has little free RAM.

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
| **Agent Screen** (`display.start`) | Starts a desktop sandbox through the configured terminal backend, so through the Docker socket from the gateway process | No | `tui_gateway/methods_display.py:81-90`, `bots/desktop/runtime.py:681`. I did not test it. Its container flags are unknown |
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
FRE-1841: only what an unprivileged container can do (section 4.1).

#### 3.1.2 Model-driven tools in a Webapp chat

The Webapp chat agent reads `platform_toolsets.cli` (`tui_gateway/agent_factory.py:447`), and the production
`config.yaml` sets only `signal` and `cron`. I resolved it on the image with the production config:
the enabled toolsets are `clarify, context7, cronjob, file, linear, memory, session_search, skills,
terminal, todo, web`. That is the Signal list plus the two MCP servers. It is right only because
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
  loaded host: the bundled skills are synced first). Caddy answers 502 until then. The build plan adds a start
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
  expands `${VAR}` (`webapp_listener.py` `_config_document`; `config.yaml` already does it for the Linear key).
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

**Recommendation: A**, with a check at deploy time (`docker network inspect` shows Caddy at the pinned
address) and the test exception. **Do not add a second network for Caddy and Hermes.** `hermes_refuse` matches only
10.209.0.0/24. A Hermes peer on another subnet would reach Caddy's other listeners with no guard.

The Webapp also listens on `0.0.0.0` inside the container by default, so `hermes-signal` and `hermes-proxy` (both on
`hermes-private`) can reach port 9120 (I saw 200 on `/api/health` from a peer on the same network). They face the
sign-in only. For a smaller exposure, `webapp.host` can be one literal address (`_specific_address`,
`webapp_listener.py`), for example Hermes' own pinned address on `seshat_hermes_net`. Then `hermes-private` peers cannot
connect, and the listener also gets a loopback socket. I did not test a specific bind: it is a build step with a test.

#### Can Hermes trust the Cloudflare Access identity instead of its password?

No, in v1.0.3. I searched `hermes_cli`, `plugins` and `gateway` for `Cf-Access`, `x-forwarded-user`, `remote-user` and
"trusted header": no auth provider reads a proxy identity. The only Cloudflare Access mentions are about outgoing
headers (service tokens for Hermes' own calls). Building one is a bad idea:

- A header is a bearer claim. Caddy would have to check the signed `Cf-Access-Jwt-Assertion` first, and stock Caddy
  cannot (the PWA gateway does it in Python, FRE-1531).
- Port 9120 is reachable from `hermes-private` without Caddy (shown above), so a header check at Caddy is bypassable
  by any container on that network.
- The docs say never to expose the Webapp without a sign-in provider, and the gate engages by itself.

Two independent layers are the point: Access (identity at the edge) and the password (a second factor that does not
depend on Cloudflare).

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
	log { ...same credential filter as the other tunnel blocks... }
	handle_errors { ...same as the API block... }
}
```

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
   application only. Rotate it on a schedule that matches the other service tokens.
6. **Zone settings for the hostname (config or cache rules).** (a) Bypass cache, so that no response is stored.
   The Webapp serves per-user JSON and the static bundle; Access is checked before the cache, but a bypass is
   one line of insurance. (b) Rocket Loader, Auto Minify and Email Obfuscation off (they rewrite HTML and JavaScript,
   and can break the bundle). (c) WebSockets stay on (this is the zone default; the Webapp chat is a WebSocket).
   (d) Do **not** add a WAF skip or bypass rule. The managed WAF rules may refuse a request body that holds a shell
   command (for example a terminal or MCP call): that is acceptable and a small extra layer.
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
- A bind to 0.0.0.0 inside the container counts as non-loopback, so the ping is on (the scratch run used it).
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
(1 GB). Then the bound is three sandboxes, 3 GB. At the time of the measurement the host had 520 MB free and about
1.5 GB available (`free -m`), and no swap. That does not fit three sandboxes. The build must either lower
`terminal.container_memory`, or cap the concurrent sessions (`max_concurrent_sessions`, `gateway/run.py:3771`, unset
today; **unknown** whether Webapp sessions count against it), or serialize the sessions. Build step: open three
sessions that each run a command, count the sandboxes, and then set the bound that holds.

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

Today the `hermes` container holds `/var/run/docker.sock` (accepted by the owner on 2026-12-13). With it, a signed-in Webapp
caller has root on the host, through a rail that no setting can turn off. After FRE-1841 the container holds only a
rootless Podman socket (FRE-1841). **That removes the host power only if the socket belongs to the right user.**
FRE-1841 says "a dedicated unprivileged user (for example `hermes-sandbox`)" and, in its AC-4, that no Seshat
container, volume or Docker resource is reachable from that user. It does not say the following, and the Webapp makes
each point matter, because the Webapp shell can start any container through that socket:

- The user must be dedicated, and must **not** be in the `docker` group. A member of that group could start a rootless
  container that mounts `/var/run/docker.sock`: root again.
- The user must not read Seshat's files. Observed on the host today (modes only, no content): `/opt/seshat` is
  `drwxr-xr-x`, `/opt/seshat/.env` is `-rw-rw-r--` (world-readable), `.env.hermes` and `.env.caddy` are `-rw-------`.
  A rootless container started with `-v /opt/seshat:/s` as an unrelated user would read `.env`, which holds Seshat's
  keys and database passwords. So FRE-1841 needs a requirement: either tighten those modes, or deny the Podman user
  the path (for example a mode `750` directory with a group that the Podman user is not in).
- The check is a probe, not a statement: from a container started through the Podman socket, `-v /:/host` and
  `-v /var/run/docker.sock:/s` must show nothing of value (no `.env`, no `pass` store, no SSH keys, no socket).

**If FRE-1841 uses the main VPS user, or a user with the `docker` group, the post-FRE-1841 wording of AC-6 does not
hold, and the Webapp must not ship.** Given those conditions, a shell in the container can do the following, and
nothing more:

- read and change all Hermes data: memory, sessions, `config.yaml`, skills;
- read the process environment: the Exa and Brave keys, the Linear key with write access, the Signal account number
  and the allow-list;
- send and read Signal messages as the bot, through `hermes-signal` on `hermes-private` (the daemon has no authentication);
- start sandboxes (unprivileged, rootless);
- reach the model through Caddy `:8600` (inference paths only), and the four proxy hosts.

It cannot reach Seshat's datastores (`seshat_cloud-sim` is not attached), nor Caddy's other listeners (guard), nor the
host. That is the same reach that the owner already has when working through Signal, plus a shell.

**Proposed wording for AC-6 (for the owner and the review to confirm):** "Every command that the *model* runs goes to the
sandbox. A signed-in Webapp user can run commands in the `hermes` container, which holds no host power (FRE-1841, with the three conditions above). That is
accepted, and the Webapp stays behind two sign-ins. No Webapp route reaches the host."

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
  host: 0.0.0.0                       # or Hermes' pinned hermes-net address (tested in the build)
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

`docker-compose.cloud.yml`: the Caddy `ipv4_address` and the network `ip_range` (3.3, way A); `HERMES_WEB_HOST` in the
Caddy environment. `config/cloud-sim/Caddyfile`: the block of 3.4. Tests as listed in the build plan.

### 4.3 Hardening that is cheap and kept even though it is not the control

1. `HERMES_MANAGED=true` and the managed overlay (3.1.3): the model's sandbox cannot be switched off from the browser.
2. `HERMES_DASHBOARD_FILES_ROOT` on an empty tmpfs: the file browser shows nothing of the data volume.
3. A specific `webapp.host` bind, if it works: the Webapp is not reachable from `hermes-private`.
4. `platform_toolsets.cli` pinned.
5. Optional: Caddy refuses `/api/host-terminal`, `/api/pty` and `/api/console` on this host. It removes the rail for the owner
   too. Say so in the PR if it is built, and do not call it a control.

## 5. Risks and unknowns

| # | Risk or unknown | Size | What to do |
|---|---|---|---|
| R1 | A signed-in Webapp user has a shell in the `hermes` container (root on the host until FRE-1841; after it, only as safe as the Podman user: 4.1) | High before FRE-1841, and after it unless the Podman user is dedicated, outside `docker`, and cannot read Seshat's files | Gate the build on FRE-1841. The review decides the AC-6 wording |
| R2 | Two sign-in layers, one owner. A stolen phone with an open Access session and a saved password gives a shell | Medium | The access-token life is configurable (`session_ttl_seconds`), the 30 day refresh is fixed. Use the device lock. `hermes webapp --sign-out` rotates the browser credential |
| R3 | The 10.209.0.2 pin conflicts with the FRE-1244 test, and the network must be recreated | Medium | Way A with a narrow test exception, or way B with the owner's agreement. Recreate in the quiet-time window, Hermes stopped |
| R4 | Sandbox RAM: three sandboxes do not fit the host | Medium | 3.7: bound the sessions, measure in the build |
| R5 | Home-screen app and Access login (iOS) | Low | Use the browser tab if the app loses the login. The owner tests |
| R6 | `session.list` empty in my run; no proof for a real Signal session | Low | The live check of 3.5 |
| R7 | Agent Screen starts a container through the socket, with flags I did not read | Medium before FRE-1841 | Read `bots/desktop/runtime.py` in the build. Same exposure as the shell |
| R8 | The Webapp is a large surface (444 routes, one owner), reachable only after two sign-ins. A bug before sign-in in Hermes would meet only the Access layer | Medium | Access first, so an anonymous caller never reaches Hermes. Pin the version (already pinned). Watch Hermes' security notes at each bump |
| R9 | Hermes' own docs say the password provider is "not suitable for direct public-internet exposure" | Low here | It is behind Access. Rate limit needs the real client IP: the trusted proxy and `CF-Connecting-IP` give it |
| R10 | Startup of three to four minutes; Caddy shows 502 meanwhile | Low | Document it. Do not restart Hermes when the owner is using it |
| R11 | `HERMES_MANAGED=true` also disables `hermes update` and other writes | Low | Intended. The image is pinned and updated by rebuild |
| R12 | `${HERMES_WEBAPP_PUBLIC_URL}` expansion in the Webapp's own config read | Low | Prove in the build; the failure mode is "Webapp off" |

## 6. Build plan (after FRE-1841 and the review)

1. Worktree branch, tests first. Extend `tests/scripts/test_hermes_signal.py`: the new Caddy block (guard first, one
   upstream, 9120, credential filter), a seeded negative; `platform_toolsets.cli` equals the Signal list; `webapp.public_url`
   holds no literal host; `trusted_proxies` is one exact address that equals the pinned Caddy address; the managed overlay pins
   `terminal.backend`; the three new variable names are in `write-env.sh` and never printed. Add the narrow exception to
   `test_compose_no_hardcoded_container_ips.py`, with a seeded negative.
2. `config.yaml`, `docker-compose.yml`, `docker-compose.cloud.yml`, `Caddyfile`, `write-env.sh`, `check-bump.py` (add the
   `cli` key to check 1 and check 2), README ("Where code runs": add the Webapp rows of 3.1; live checks AC-16 and on),
   `CLOUD_DEPLOYMENT.md` (site blocks: nine). Update the FRE-1839 design doc, "Non-goals" (A web UI) and AC-5.
3. Rerun the guard test of section 3.4 on the pinned Caddy image (`docker-compose.cloud.yml`), because the scratch
   run used `caddy:2-alpine`. Offline scratch run as in this document (the scripts are short; keep them in the PR description, not in the repo): sign-in,
   cookies, the specific-bind test, WebSocket through the scratch Caddy, `${HERMES_WEBAPP_PUBLIC_URL}` expansion, the three-session
   sandbox count.
4. PR with the evidence. Master merges.
5. Deploy order (master): (a) the owner's Terraform session applies the Cloudflare objects of 3.4 (it can go first: until the
   Caddy block exists the hostname answers 404 behind Access); (b) stop the Hermes project (`down`, not `-v`); (c) recreate Caddy
   with the network change, at a quiet time (the PWA is down for seconds); (d) run `write-env.sh` after the owner stores the
   password hash and secret in `pass`; (e) `up -d`; wait four minutes; (f) the checks below.

## 7. Acceptance checks

| AC | Check | Evidence now (phase 1) | After the deploy (master) |
|---|---|---|---|
| 1. Only through Access | No Access login, no Hermes page | The Caddy block imports `tunnel_only`: a request that does not come from cloudflared gets 403 (scratch test). Port 80 on the host loopback arrives with the bridge gateway as peer and is refused | `curl -I https://<hermes-hostname>/` gives a redirect to the Access login with no Hermes content. From the VPS: `curl -H 'Host: <hermes-hostname>' http://127.0.0.1/` gives 403. With the service token: the Hermes login page |
| 2. Hermes sign-in, exact proxy | `webapp.public_url` and `dashboard.trusted_proxies` exact | Scratch: gate on, `basic` only, wrong password 401, `Secure` cookies only for the trusted peer | `/api/status` (public) shows `auth_required: true`, `auth_providers: ["basic"]`. The cookie names start with `__Host-`. `docker network inspect` shows Caddy at the pinned address |
| 3. Streaming chat, tables, code, tool calls | A live turn | Not possible without a model call. Source: the chat is a WebSocket stream | The owner opens a chat on the phone with a table request and a `terminal` call. **Needs the owner's OK for a live turn** |
| 4. Signal session continues | Same session in the Webapp | Seeded `signal` session listed, searchable, resumable (3.5) | The live check of 3.5, with the owner |
| 5. Desktop connects | Machines, Remote, Test passes | Extra headers and password sign-in exist in the source (3.8) | The owner adds the connection with the service token and presses Test (HTTP and WebSocket) |
| 6. Commands in the sandbox or off | See 4.1 | Model tools: same set as Signal (3.1.2). Webapp features: shell, MCP stdio, hooks, `cli.exec`, config write proven live **in the container**. They cannot be turned off, so the criterion needs the new wording | After FRE-1841: `docker inspect` of `hermes` shows no Docker socket and no root-equivalent mount; the Podman user is dedicated, not in the `docker` group, and reads nothing of `/opt/seshat`, `.env`, `pass` or SSH keys; a container started through the Podman socket with `-v /:/host` and with `-v /var/run/docker.sock:/s` shows nothing of value; a command in the Webapp terminal cannot start a privileged container or reach the host; the host-side sandbox check of the README still passes; `terminal.backend` stays `docker` after a `PUT` (managed overlay) |
| 7. Caddy guard holds | The new route reaches only the Webapp port | Scratch Caddy table in 3.4: every Hermes-side request except the model path is refused, including the new host | From the Hermes container (`docker exec`, as README AC-4b), `http://caddy:80` with the new Host answers 403 (README AC-4b, add the new host). The updated test file passes in CI |
| 8. RAM | Measured and within budget | 3.7: the gateway adds about 20 MiB or less. Sandboxes are the issue | Master reads `docker stats` and `free -m` with one Webapp session open, and with the sandbox bound in place |

## 8. For the review

Please judge in particular: (1) the wording of AC-6 and whether the owner should accept a shell in an unprivileged
container behind two sign-ins; (2) way A for the proxy address and the test exception; (3) whether to build the optional
Caddy path refusal (4.3, item 5); (4) the sandbox bound for Webapp sessions; (5) whether R7 (Agent Screen) must be closed
before the build or only before the deploy.

