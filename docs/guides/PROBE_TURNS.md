# Probe turns

> **Ticket:** FRE-1888 (stage 3 of 3). Stage 1 is FRE-1886 (a probe turn never reaches the owner's
> memory). Stage 2 is FRE-1887 (a Cloudflare Access service token that the gateway maps to the probe
> user). The browser probe is FRE-1919 (see "Browser probe"). **Pinned:** aiohttp 3.14.5, asyncpg
> 0.32.0 (`uv.lock`); Playwright 1.60.0 (`seshat-pwa/package-lock.json`).

A probe turn is a real chat turn that master sends as the probe user. It checks what a deploy
changed, without the owner's phone. Two commands do the work:

| Command | What it does |
|---|---|
| `make probe-turn MSG="..."` | Sends one turn to the public hostname. Prints the result. |
| `make probe-read TRACE=<trace_id>` | Reads the turn back with read-only credentials. |
| `make probe-browser MSG="..."` | Sends one turn through the real PWA in a headless browser. See "Browser probe". |

The runner needs stage 1 and stage 2 on the host. Without stage 2, the gateway answers 401. Without
stage 1, a probe turn reaches memory. Master may send a probe turn only when the trust ladder in
`docs/plans/OWNER_CONSOLE.md` holds a probe-turn row with an owner-dated grant. A proposal grants
nothing (see the last section). A turn as the owner keeps the rule "never fire a live turn without
an explicit OK".

## One-time setup

Write one file on the host, mode 0600. The default path is `~/.config/seshat-probe/credentials`. Set
`PROBE_CREDENTIALS=<path>` to use another path. The runner refuses a file that is wider than 0600.

```
PROBE_BASE_URL=https://<public hostname of the gateway>
CF_PROBE_CLIENT_ID=<client id of the seshat-probe service token>
CF_PROBE_CLIENT_SECRET=<client secret of the seshat-probe service token>
# Optional. The Origin of the WebSocket upgrade. Default: the origin of PROBE_BASE_URL.
PROBE_WS_ORIGIN=https://<an origin in allowed_ws_origins>
```

The id and the secret come from `pass seshat/CF_PROBE_CLIENT_ID` and
`pass seshat/CF_PROBE_CLIENT_SECRET` (FRE-1887). Do not use `CF_ACCESS_CLIENT_ID`: that token is for
the link to the Mac model server.

The gateway checks the `Origin` of a WebSocket upgrade when `gateway_auth_enabled` is on, and it
refuses an empty one. `PROBE_WS_ORIGIN` must be in the setting `allowed_ws_origins`.

## Send a turn

```bash
make probe-turn MSG="What is the time zone of this conversation?"
make probe-turn MSG="Where am I?" TZ_NAME=Europe/Example POSITION=48.85,2.35,25
make probe-turn MSG="And tomorrow?" SESSION=<session_id from the first turn>
make probe-turn MSG="Hello" MODEL=<deployment key>
```

| Make variable | Option | Maps to |
|---|---|---|
| `MSG` | `--message` | form field `message` |
| `SESSION` | `--session` | form field `session_id`. Without it, the runner makes a new UUID. |
| `MODEL` | `--model` | form field `primary_selection`. New session only. |
| `TIMEOUT` | `--timeout <s>` | Seconds to wait for the turn after the post. Default 240. A slow local model needs more, for example 600. |
| `TZ_NAME` | `--timezone` | form field `client_timezone` (FRE-1883) |
| `POSITION` | `--position lat,lon,accuracy_m` | form field `client_position`, JSON with `captured_at` (FRE-1883) |

The server ignores `primary_selection` for an existing session, so the runner refuses `--model` with
`--session`. The new position reaches the turn only when the probe user's location consent is on. The
turn always gets its time zone.

Output (the answer is last):

```
session_id: <uuid>
trace_id: <uuid>
time_to_first_token_s: 0.842 (client)
total_time_s: 6.310
answer:
<text>
```

With `MODEL`, the output also holds two lines after `total_time_s`. They come from the answer of
`POST /chat/stream` (`primary_selection` and `selection_provenance`), not from the request:

```
model_requested: <key>
model_adopted: <key> (adopted)
```

Exit code 0 means the turn finished. Exit code 1 means it failed (authentication, cost cap, an error
event, a timeout, or a model that was not adopted). The model is not adopted when the provenance is
not `adopted`, when the key differs from `MODEL`, or when the gateway reports no selection. The
runner then prints `model_requested` and `model_adopted` and exits at once, before the WebSocket
opens. The gateway has already accepted the turn and runs it on the model it chose, so the result is
not valid for `MODEL`. A send script must stop at the first exit code 1. On a failure, the runner still prints `session_id` and `trace_id` when it knows
them. Exit code 2 means bad arguments or credentials.

### How the runner talks to the gateway

The protocol is the one of the PWA (`docs/guides/AGUI_STREAMING_REFERENCE.md`). `POST /chat/stream`
returns at once, and the answer comes over a WebSocket.

1. A session is new when no `--session` is given. The runner posts the turn first. Then it asks for a
   ticket (`POST /api/ws-ticket`) and retries on 404 until the session row exists. Then it opens
   `/ws/{session_id}` with `attach`, and the server replays the turn from its start.
2. A session is existing when `--session` is given. The runner attaches first and waits for
   `REPLAY_COMPLETE`. If that frame says a turn is still in flight, the runner stops with exit
   code 1 and sends nothing. Otherwise it posts the turn. A `DONE` that names a trace id seen before
   the post is ignored.
   If a new session's attach finds no turn in flight and no `DONE` (the turn ended before the
   socket attached), the runner reconnects without attach and replays the stored events after seq 1.
   The result then carries a `note:` line and the time to first token is `none (replayed)`. The event
   with seq 1 is not replayed.
3. `TEXT_DELTA` frames are the answer. `DONE` carries the `trace_id` and ends the turn. `RUN_ERROR` and
   `CANCELLED` end it as a failure.

The time to first token is measured at the client, from the post to the first text. For a new session
it includes the time to connect (`client+connect`). The server-side value is `first_token_ms` in the
`route_traces` row. Use `make probe-read` to read it.

The runner sends `CF-Access-Client-Id` and `CF-Access-Client-Secret` on every request, to the public
hostname. It never follows a redirect, because a redirect would send those headers to another host.
It sends a `PING` every 20 s on a fixed timer, as the PWA does. The gateway closes a socket after
60 s without a client message, however many frames it sends.

A turn can pause for a decision (a tool approval or a constraint). The probe cannot answer it. The
runner prints a `note:` line and waits until the timeout (`--timeout`, default 240 s).

## Browser probe

> **Ticket:** FRE-1919. **Pinned:** Playwright 1.60.0 and its Chromium build 1223 (the lock file of
> `seshat-pwa`; the browsers are in `~/.cache/ms-playwright`).

`make probe-browser MSG="..."` opens the real PWA on its public hostname in a headless Chromium, as the
probe user, and sends one turn through the page. The probe turn of the runner above never renders
anything. This one shows what the owner's phone would show, at the viewport of a phone.

```bash
make probe-browser MSG="Show a two-line Python code block, then a link to https://example.com"
make probe-browser MSG="And tomorrow?" SESSION=<session_id of the first run>
make probe-browser MSG="Hello" VIEWPORT=1280x800 TIMEOUT=600
```

Output (the answer is last). The screenshot path is a PNG that master reads with the Read tool:

```
session_id: <uuid>
trace_id: <32 hex>
total_time_s: 6.008
screenshot: /tmp/seshat-probe-browser-<random>/screenshot.png
websocket_opened: 1
cookies_after_load: CF_Authorization
requests_with_access_headers: 27
header_leaks: 0
other_origins_without_headers: none
console_errors: <n>
  - <text> (<origin>/<path>)
page_errors: <n>
alerts: <n>
failed_requests: <n>
  - 403 GET <origin>/api/v1/sessions
answer:
<the text of the last "Seshat said" block, as the page shows it>
```

`make probe-read TRACE=<trace_id>` reads the turn back. The trace id is the one of the `DONE` frame that
the page received. The output holds `<origin>` where the hostname would stand, so a report that
quotes it holds no hostname. Exit code 0 means a `DONE` frame came and the page shows an answer. Exit
code 1 means the run failed or a secret was found in a file it wrote. Exit code 2 means a
precondition failed (credentials, lock, owner turn, missing browser).

### One-time setup

The credentials file is the one above. The PWA and the gateway share one host, so nothing else is
needed. Add `PROBE_PWA_URL=https://<public hostname of the PWA>` only when the PWA has another host.
`seshat-pwa/node_modules` must exist (the target runs `npm ci` when it does not). That folder is not in git, and `.dockerignore` keeps it out of the PWA image build, so `make rebuild-pwa` is not affected. The Chromium of the
pinned Playwright must be in `~/.cache/ms-playwright`; if it is not, run
`cd seshat-pwa && npx playwright install chromium`.

### Before a run

* The probe row of the trust ladder applies: probe user, local model, and stop when the owner uses
  Seshat or a measurement window is open on the Mac model server. The script cannot see a
  measurement window. Master must.
* The script reads the gateway log (`docker logs` of the container whose name ends with
  `seshat-gateway`; set `PROBE_GATEWAY_CONTAINER` to name it) and refuses to start when a `CHAT`
  task without `probe_turn=True` runs, or started less than 300 s ago (`--owner-quiet`), or when any
  task is in flight. When it cannot read the log, it does not start.
* One browser at a time: an exclusive lock on `/tmp/seshat-browser-probe.lock`. A second run exits at
  once with code 2. The browser closes at the end of each run, also on an error. When the child
  hangs, the script sends SIGTERM, waits 5 s, then kills the whole process group. A check with `ps`
  after a SIGTERM and after a SIGKILL of the group found no Chromium process left. A watchdog inside
  the child stops a run that hangs.

### Where the Access headers go

| Path of a request | Gets `CF-Access-Client-Id` and `CF-Access-Client-Secret`? | How, and the proof |
|---|---|---|
| HTTP request of the page to the PWA origin or the gateway origin (exact scheme, host and port) | Yes | A route handler on the browser context (`scripts/probe/browser/run.mjs`). `scripts/probe/browser/policy.mjs` decides by exact origin. Suffix, parent, sibling host, trailing dot, `user@host`, another port and another scheme all fail (`policy.test.mjs`). |
| HTTP request to any other host | No | The handler sends it on unchanged. The run prints `other_origins_without_headers`. |
| Redirect, to the same host or to another | No | The handler answers an allowed request itself (`route.fetch` with `maxRedirects: 0`, then `route.fulfill`). The browser follows the redirect without the headers. `route.continue` with headers keeps them on a redirect in Chromium: a test shows it (`test_wire_check_catches_a_leak_when_the_handler_is_unsafe`). A same-host redirect carries only the cookie below. |
| Service worker | No | Service workers are blocked (`serviceWorkers: 'block'`): the page never requests `/sw.js` (`test_service_worker_is_blocked`). A service worker would fetch outside the route handler. The probe does not need one. |
| WebSocket upgrade | No header. The cookie. | Playwright cannot add a header to an upgrade (`WebSocketRoute.connectToServer` takes no options), and the route handler never sees it. The first HTTP answer of Cloudflare Access sets the `CF_Authorization` cookie, and the browser sends it, for that host only, on every later request including the upgrade. The run prints `cookies_after_load` and `access_cookie_host_only` (the cookie domain is the exact host, not a parent domain; `True` on the real host, trace `fe34af215ca30898faf56fb09bfbe6d2`). On the real host the socket opened and the answer came through it. |

A wire check backs the handler. For every request the browser makes, including redirect hops and
failed ones, it reads the headers as sent. A request to another origin that carries an Access header
sets `header_leaks` above 0 and fails the run. A seeded test proves that the check fires.

### Limits of the fidelity

* A request to an allowed origin goes through the request client of Playwright (`route.fetch`), not
  through the network stack of Chromium, and service workers are blocked. So this probe cannot check a
  fix of caching, of the service worker, of HTTP/2 behaviour or of anything the network stack does.
* The viewport is a size only. The browser is a desktop Chromium: no touch, no iOS.

### Secrets

* The credentials go from the Python script to the browser process on its standard input, as JSON.
  They are not in argv, in the environment, in a log line or on disk.
* The run enables no Playwright trace, no HAR file and no video. Those formats hold request headers.
  The output folder holds one file: `screenshot.png`.
* The printed report replaces the hostname with `<origin>` or `<host>`, in any scheme (`https`, `wss`).
* Every text from the page (console, errors, the answer) passes a redactor. It hides the id, the
  secret, their URL-encoded and base64 forms, and any `ticket=` value. URLs in the output carry no
  query string.
* After the run, the script scans the output folder for the id, the secret and the two encoded
  forms. A hit deletes the file and fails the run. A screenshot holds pixels, and the page never
  shows a credential.
* The cookie `CF_Authorization` is a signed token that Cloudflare issues. The run does not save the
  browser state, so the token lives only in the browser process.

### What the page shows for the probe user

The gateway lets the probe user call only the routes of `PROBE_ALLOWED_ROUTES` (`auth.py`). The PWA
calls more routes, and each of those answers 403. That is by design. Every run shows these, and they
are not findings:

* 403 on `GET /api/v1/sessions`, `/api/v1/sessions/<id>`, `/api/v1/sessions/<id>/messages`,
  `/api/v1/sessions/<id>/config`, `/api/v1/preferences/location`, and `POST /api/v1/turns/<trace>/rating`.
* 404 on the first `POST /api/ws-ticket` of a new session. The page retries.

| Check | With the probe user | Evidence |
|---|---|---|
| The answer renders: markdown, tables, lists | Yes | Runs of 2026-12-22, traces `3e8f4cacace3ad1a3b545f3ef6213584`, `8a708d9f89956d83e164e420f209c196` |
| Code block colours and the copy button | Yes. Read the screenshot. | A Python block rendered with a header bar and highlighted tokens |
| Links render and look like links | Yes. The `href` is not read; the screenshot shows it. | A markdown link rendered as an underlined link |
| The composer, the status bar, the layout at a phone size | Yes (`VIEWPORT=WxH`) | Screenshot |
| A tool call line (`tools n/50`, the turn summary) | Yes, when the turn calls a tool. A failed tool call needs a prompt that makes a probe tool fail: not shown yet. | Trace `6085fbb26eda9241e2022876a25e3fd2` (a web search turn) showed `tools 1/50` |
| Console errors and failed requests of a PWA change | Yes, minus the expected 403 and 404 above | Printed on every run |
| Reload with the history | **No.** The history comes from `GET /api/v1/sessions/<id>/messages` (403). After a reload the page is empty. | A run that reloaded the page, trace `6085fbb26eda9241e2022876a25e3fd2`: the page showed no messages. The reload option is not in the script. |
| The session list, settings, model picker, rating, location consent | **No**, the same 403 | Console errors above |
| Reconnect of a dropped socket | Not built. `context.setOffline` in `run.mjs` would do it. Not proven. | None |
| An approval card | Only if a probe turn raises one. The script clicks nothing but Send. Not shown. | None |
| Push notifications, iOS standalone mode, safe areas, the keyboard, a service worker update, "add to home screen" | **No.** A desktop Chromium, service workers blocked. These stay with the owner. | n/a |

### Pin the Playwright MCP (for the MCP tools of master and builders)

The Claude Code plugin `playwright@claude-plugins-official` starts `npx @playwright/mcp@latest`
from a file in the plugin cache (`~/.claude/plugins/cache/.../.mcp.json`). An update of the plugin
overwrites that file, and a hand edit would not last. A pin that survives needs a change to the
owner's Claude Code settings. The browser probe does not depend on it: it uses the library of
`seshat-pwa`, which the lock file pins.

`@playwright/mcp@0.0.87` is the version in the npx cache of this host, so it is the one that the plugin
runs now. (`0.0.88` has been `latest` since 2026-12-17.) It starts: a stdio handshake with `npx -y @playwright/mcp@0.0.87 --headless`
answered `initialize` with server `Playwright 1.66.0-alpha-2026-12-10` and listed 25 tools. Its two
dependencies are exact versions. `0.0.88` (2026-12-17) needs Playwright `1.67.0-alpha-2026-12-17`.

The change, for the owner's settings (master applies it, or sends it to the owner):

1. In `~/.claude/settings.json`, set `"playwright@claude-plugins-official": false` under
   `enabledPlugins`.
2. Add a user-scope MCP server that runs the pinned version:
   `claude mcp add --scope user playwright -- npx -y @playwright/mcp@0.0.87`
3. The tool names change from `mcp__plugin_playwright_playwright__*` to `mcp__playwright__*`.
   Rename the `mcp__plugin_playwright_playwright__*` entries of `.claude/settings.local.json` to
   match, or name the server `plugin_playwright_playwright` in step 2. The second keeps every
   existing rule. Not tested.

A project `.mcp.json` entry is not enough on its own. The plugin server stays enabled and keeps
running `@latest`, and the project server only adds a second one. Raise the pin on purpose, after a
read of the release notes, as for any library (`LIBRARY_UPDATES.md`). Until the owner applies the
change, the plugin runs `@latest`, and criterion 4 of FRE-1919 is open.

### Authority

The trust ladder row of "Authority" names `make probe-turn` and `make probe-read`. The owner approved
the browser probe in FRE-1919. Whether the row must also name `make probe-browser` is the owner's call.
Only the owner moves a ladder row.

## Read a turn back

```bash
make probe-read TRACE=<trace_id>
```

The output is one JSON document:

| Key | Source | Credential |
|---|---|---|
| `model_call_completed` | Elasticsearch `agent-logs-*` (`trace_id` is 32 hex characters there; the reader converts) | user `seshat_tools_ro` |
| `joinability_newest` | Elasticsearch `agent-monitors-joinability-2*` with an `outcome`, newest by `started_at` | user `seshat_tools_ro` |
| `reported` | One entry for each `model_call_completed` event: `role`, `model` (the requested name), `response_model` and `system_fingerprint` (what the response reported). A key the event lacks is left out. | user `seshat_tools_ro` |
| `route_traces` | Postgres table `route_traces` (without `user_message_preview`) | role `grafana_ro` |
| `api_costs` | Postgres table `api_costs` | role `grafana_ro` |

The index `agent-monitors-joinability-*` has no `@timestamp`, so the query sorts on `started_at`. The
pattern `agent-monitors-joinability-2*` leaves out the `-substrate-` indices, whose documents copy
`started_at` but hold no `outcome`.
A yellow `three_way_mismatch` is benign by design (`observability/joinability/walk.py`).

The two passwords come from `pass seshat/ES_TOOLS_RO_PASSWORD` and `pass seshat/GRAFANA_RO_PASSWORD`.
The Makefile writes them to the standard input of the reader, one on each line. The Elasticsearch
password is first. They are never in argv, in the environment or in the output. Elasticsearch listens
on loopback port 9200 and Postgres on loopback port 5432 of the host. Use `--es-url`, `--pg-host` and
`--pg-port` of `scripts/probe/read_back.py` to change them.

**Gap.** `grafana_ro` has no grant on `sessions` (migration 0025 grants only the cost and route tables,
because `sessions` holds conversation content). The read-back does not read it. The session of a probe
turn is visible through `route_traces.session_id`. A grant for `sessions` needs its own migration and
the owner's decision.

## Secrets

* The client id and the secret are only in the credentials file and in HTTP headers.
* The WebSocket ticket is in the URL query. It is single use and lives 30 s. It is redacted from every
  message.
* Every log line and every error message passes through a redactor that holds the secrets.
* The repository holds no hostname. Tests use `example.invalid` and a fake gateway on loopback.

## Authority

The trust ladder in `docs/plans/OWNER_CONSOLE.md` holds the grant. The owner granted probe turns on
the local model on 2026-12-20, at `standing-approved`. A probe turn on a paid model, or any turn as
the owner, still needs the owner's OK for that turn. Only the owner moves a ladder row.

## What a probe cannot test

A probe cannot test the phone. For example, it cannot see if iOS shows the location prompt again
(FRE-1883 criterion 8). Those checks stay with the owner.
