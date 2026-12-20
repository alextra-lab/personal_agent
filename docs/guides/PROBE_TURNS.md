# Probe turns

> **Ticket:** FRE-1888 (stage 3 of 3). Stage 1 is FRE-1886 (a probe turn never reaches the owner's
> memory). Stage 2 is FRE-1887 (a Cloudflare Access service token that the gateway maps to the probe
> user). **Pinned:** aiohttp 3.14.5, asyncpg 0.32.0 (`uv.lock`).

A probe turn is a real chat turn that master sends as the probe user. It checks what a deploy
changed, without the owner's phone. Two commands do the work:

| Command | What it does |
|---|---|
| `make probe-turn MSG="..."` | Sends one turn to the public hostname. Prints the result. |
| `make probe-read TRACE=<trace_id>` | Reads the turn back with read-only credentials. |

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
