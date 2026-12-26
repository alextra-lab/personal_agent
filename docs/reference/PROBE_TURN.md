# Probe turn (FRE-1886)

A probe turn is an automated test turn that runs against the live gateway under its own
identity. It must never reach the memory, the Captain's Log or the location of the owner. It has
a daily cost cap. This page states what a probe turn writes, what it skips, and which tools and
routes it holds.

Stage 1 of 3 (FRE-1886) is the isolation. Stage 2 (FRE-1887) maps a service token of the access
proxy to the probe email. Stage 3 (FRE-1888) is the client that sends the turns.

## How a request becomes a probe turn

- The setting `probe_user_email` (`AGENT_PROBE_USER_EMAIL`) names the probe identity. Empty means
  that no probe identity exists.
- The setting `cf_access_probe_client_id` (`AGENT_CF_ACCESS_PROBE_CLIENT_ID`) is the client id of
  the service token of the probe. It is not a secret. Set both settings, or neither: with only one
  set, the gateway refuses to start. The secret of the token is never given to the gateway.
  Both go into the `.env` file of the deployment, which the gateway reads through `env_file`.
  Compose has no environment entry for the client id: an interpolated entry would override
  `env_file` with an empty value when compose runs from another directory, and the pair check
  would then stop the gateway.
- A request is a probe turn when its **verified** identity equals that address. The address is the
  email of the verified access token, or, in dev mode, the access email header.
- `RequestUser.is_probe` is a derived property of the resolved email. It is not a field. No
  constructor argument, form field, query parameter or header sets it. A test covers both chat
  endpoints.
- The gateway refuses to start when `probe_user_email` equals `agent_owner_email` (ignoring
  case).
- At ingress, `/chat` and `/chat/stream` bind a context variable (`probe_context.is_probe_turn()`).
  It is bound before the gateway pipeline and the place build, and it is reset in a `finally`.
  Background tasks, threads and sub-agents of the turn inherit it by context copy. Every log line
  of the turn carries `probe_turn=true`.
- `Orchestrator.handle_user_request` has a required keyword `probe_turn`. A call from a marked
  context cannot unmark itself: the orchestrator sets the flag and logs
  `probe_turn_flag_mismatch`.

## How the service token becomes the probe identity (FRE-1887)

The caller sends the client id and the secret of the service token to the public hostname. The
access proxy checks them and signs a JWT for the main application. That JWT has no `email` claim.
The main-app verifier (`get_main_app_verifier`) accepts it as the probe only when all of these hold:

- the signature, `exp`, `iat` and the main audience are valid (unchanged);
- `iss` equals `https://<cf_access_team_domain>` (the team domain, with or without the scheme);
- there is no `email` claim;
- `common_name` is a string equal to `cf_access_probe_client_id`, and that setting is not empty;
- `sub` is the empty string. A missing `sub` is not the probe.

The resolved email is then `probe_user_email`. Every other token without an `email` gets 401. A
token with an `email` claim is that email, whatever else it carries.

- The `iss` check applies to every token, the owner token included. A token without `iss` gets 401.
- The probe is an opt-in argument of the verifier class (`probe_client_id`), and only the main-app
  verifier sets it. The artifact verifier (`get_verifier`) refuses a probe-shaped token.
- All applications of the team share one JWKS, so the audience keeps the other service tokens out
  (for example the token of the model link). The `common_name` pin keeps out any other token that
  a broad policy on the main application lets in.
- Revocation: delete the service token in the access proxy. The gateway needs no change.
- A refused token is never logged. The log line holds the error class and the claim names only.

## What a probe turn writes

| Write | Where |
|---|---|
| The reply and the stream events | The caller. |
| Its own session row and its own messages | The session store, under the probe user id. |
| Spend | The cost gate, against the caller's lane, `_total` and the `probe` cap. |
| Request, turn and trace telemetry | Logs and traces. Each log line carries `probe_turn=true`. |

## What a probe turn skips

| Skipped | Gate |
|---|---|
| The task capture file (the consolidator reads capture files by date) | `_write_task_capture` returns early. |
| Entity extraction and every graph write that follows from a capture | No capture exists. The consolidator also skips a capture with `probe_turn=true`. |
| The `request.captured` event (it starts consolidation) | Not published. |
| The Captain's Log reflection | Gated before the `eval_mode` cadence bypass. |
| The sub-agent capture record in Elasticsearch | `write_sub_agent_capture` returns early. |
| Every memory read (recall, proactive memory, stances, claims, interests, the operator profile facts) | Stage 6 context assembly runs no query for a probe turn. Every memory service read that a turn can reach returns empty in a probe context, before any query. |
| The consent read, the stored position, the Person location write and the VISITED edge | `turn_place_ingress` builds the place from the request alone. `update_person_location` returns early. |
| The `memory.accessed` events (they feed the freshness consumer) | Not published for a probe turn. |
| The compaction-quality incident file and its Captain's Log handler event | `record_incident` only counts the incident in memory. |
| Tool-result digest persistence (flag off by default) | Skipped. |
| Log lines in error monitoring and the insights engine | The log queries exclude `probe_turn=true`. |

`BCOMP` incident files hold metadata only and no consumer reads them. They are unchanged.

## Memory

A probe turn reads **no** memory. The visibility filter shows `public` and `group` nodes, and the nodes that carry the
user's own id, to any authenticated user (FRE-674; a node with no mark is shown to nobody), so a probe turn that recalled memory would put the facts of the owner into
its prompt, its answer and its stored session. Two gates stop this:

- Stage 6 (`assemble_context`) runs no recall query. The memory status of the turn is
  unavailable (cause `probe_turn`), never "memory holds nothing". The prompt line for this cause
  is "Memory: not read on this turn by design (test identity).", not the "could not be reached"
  line of a real failure (FRE-1895, `memory_state_line`). It is plain text in the
  `<turn_context>` fence of the current user turn, so it is in the volatile tail and not in the
  cached prompt start. A probe turn gets no `memory_recall` tool result (FRE-1900): the turn read
  no memory, and a tool result made the model say that it had tried a recall. A profile or a
  recalled item would still ride a tool result, because graph content is untrusted (ADR-0140 T2),
  and the line would then ride that result, once. The turn-evidence record keeps the state
  `unavailable` and the cause `probe_turn`.
- Each memory read of `MemoryService` that a turn can reach returns an empty result in a probe
  context, before any query (`_blind_to_probe`): `query_memory`, `query_memory_broad`,
  `suggest_proactive_raw`, `resolve_message_entity_names`, `fetch_session_discussed_entity_names`,
  the claim and stance reads, `get_user_interests`, `get_related_conversations` and
  `get_or_provision_user_person`. A new read of the service must carry the same decorator.

Context assembly reads no stored location for a probe turn. The turn gets the position of its own
request when location is on and the request carries one, and a zone only when location is off. The
`get_location` tool is the exception: it reads the consent and the stored position of `ctx.user_id`,
which is the probe identity itself. No write path reaches that state (the consent routes are refused
and `update_person_location` returns early), so it holds none unless someone seeds it by hand. The
tool never reads the owner's state.

## Routes

The resolver, `resolve_request_email`, enforces the list. The main app and the three routers that
bypass `get_request_user` (sessions, feedback, knowledge) all call it. A probe identity gets 403
on every other route. The list matches the request path and the method, and not the route
template, because the template of a mounted router lacks its prefix.

| Method | Path |
|---|---|
| POST | `/chat` |
| POST | `/chat/stream` |
| POST | `/sessions` |
| GET | `/sessions` |
| GET, PATCH | `/sessions/{id}` |
| POST | `/api/ws-ticket` |

Refused, among others: `/memory/*`, the feedback routes, the knowledge routes,
the settings routes and the location-consent routes. The `/internal/artifacts` route has its
own verifier and is not on the list.

## WebSocket (FRE-1887)

`/chat/stream` only starts a turn. The answer comes over `/ws/{session_id}`, after
`POST /api/ws-ticket`. A probe identity may do both, for its own session only:

- The ticket route mints a ticket only for a session of the caller (`repo.get` with the caller id,
  404 otherwise). The probe gets 404 for a session of any other user.
- The ticket binds to that session. `consume_ws_ticket` refuses it on another `/ws/{id}`, and it is
  single use.
- `ws_session` checks the ownership of the session once more at the handshake, before it evicts
  or attaches any connection.

What a client can send over the socket, and what each message acts on:

| Message | Acts on |
|---|---|
| `PING` | A `PONG` to the same socket. |
| `APPROVAL_DECISION`, `INTERRUPT_RESPONSE` | The approval waiter of the socket's own session. A `request_id` of another session finds no waiter. The answer can add a session rule (in memory, keyed by the session) and writes one `tool_approval_decisions` row (keyed by the session). Nothing global. A probe turn raises a card only for a tool of `probe_tools`, because the refusal in `execute_tool` runs before the permission ask. |
| `CONSTRAINT_DECISION` | The constraint waiter of the socket's own session. `remember` writes a constraint preference under the user id of the turn, which is the probe's own. |
| `USER_CANCEL` | The cancel event and the waiters of the socket's own session. |
| `DEV_JOB_BUDGET_DECISION` | A dev-agent job budget. The answer checks the job's user and session. It is also refused for a probe in `handle_budget_decision`, because it is an owner control and a probe starts no job. |
| any other type | Ignored. |

## Tools

`probe_tools` in `config/governance/tools.yaml` is a default deny. A probe turn holds only the
tools that it names, in every mode, for the primary and its sub-agents.

- The model is offered only those tools (`primary_tool_definitions`, the sub-agent
  `_build_tool_defs`).
- A call to another tool is refused in `ToolExecutionLayer.execute_tool` with the code
  `not_available_to_probe`, even when a permission rule would allow it.
- The system prompt names only those tools (FRE-1892). The tool-awareness block and the tool-use
  rules list the tools of the turn, and the skill catalogue is added only when the turn holds
  `read_skill`. `prompt_tool_names` builds the list for the turn and for the warm-up. The probe
  prompt start is stable like the owner's, because the list comes from the config file only. A test
  (`test_fre1892_prompt_names_usable_tools.py`) fails if the prompt names a tool that the turn does
  not pass. A skill description names tools in free text, and the test does not check it.
- The skill catalogue of a probe turn lists only the skills whose tools the turn can get, also
  after a reveal (FRE-1900, `catalog_tool_names`, the rule of `skills_for_tools`): every tool in a
  skill's `provides-tools` and in its `requires-tools` must be on the allow-list and open in the
  mode. A skill with neither field stays. With the shipped list only `sequential-thinking` stays.
  An owner turn lists every skill, as before (FRE-1815).
- A sentence of a tool description that names a tool which the probe does not hold is cut from the
  probe's tool definitions (`_CROSS_REFERENCES` in `prompt_prefix.py`): in `web_search` the
  sentence for `search_memory` and `recall_personal_history`, and the sentence for `fetch_url`. A
  test fails if a probe tool definition names a registered tool that the probe does not hold. An
  owner turn gets the description as registered. An owner turn in ALERT mode, which does not hold
  `fetch_url`, still reads that sentence: a known gap.

Shipped list: `web_search`, `weather`, `get_location`, `read_skill`. `bash`, `notes_write`, `artifact_write`,
the memory tools (`search_memory`, `recall_personal_history`) and every other tool are refused. A new tool stays closed to the probe until someone adds it to the list.

`web_search` bills Exa and Brave directly, outside the cost gate. The probe cap does not cover it.

`read_skill` (FRE-1890) reads the checked-in skill files, and only a file that the skill folder
lists. A skill can reveal a skill-provided tool (for example `search_logs`) for the session. In a
probe turn the reveal is recorded on the probe's own session row (`sessions.revealed_tools`, keyed
by the session and the probe user), but the model is not offered the tool and a call to it is
refused with `not_available_to_probe`. A reveal opens nothing for the probe.

## Cost cap

- A probe model call reserves against every cap that its role has, **and** against the caps of
  the role `probe`. This happens in `CostGate.reserve`, so it covers every call site and every
  background call of the turn.
- `probe` is a cap-only role: it appears in `caps:` of `budget.yaml` and not in `roles:`. No
  schema change is needed: the counter role is free text.
- With no `probe` cap in the budget file, a probe reservation is denied. A missing cap does not
  mean no limit.
- At ingress, a probe turn whose cap is spent gets 429 with `Retry-After` (seconds to the next
  UTC midnight) before any session, gateway pipeline or model call. Without a cost gate it gets
  503.

## What the operator does

1. Add `- {time_window: daily, role: probe, cap_usd: 1.00}` to the production `budget.yaml`
   (the file is not in git; `budget.yaml.example` shows the line).
2. Set `AGENT_PROBE_USER_EMAIL` and `AGENT_CF_ACCESS_PROBE_CLIENT_ID` together, once the service
   token exists. With only one set, the gateway refuses to start. Until both are set, no identity
   is a probe and no service token is accepted.
3. Before the deploy, check that the `iss` claim of a live owner token equals `https://` plus
   `CF_ACCESS_TEAM_DOMAIN`. Every token must now carry that issuer.

## Tests

`tests/personal_agent/probe/`:

- `test_probe_isolation_stack.py`: a probe turn, then a consolidation pass, on the test stack.
  The capture files, the Captain's Log files and the graph node count do not change. The same
  test for a normal user shows each write.
- `test_probe_identity.py`: the marker source, the route lists, the startup check.
- `test_probe_tools.py`: the tool lists and the refusal.
- `test_probe_cost_cap.py`: the 429, and the `probe` cap on the reservation.
- `test_probe_gates.py`: each skipped write, each with a negative.
- `test_probe_reads_no_memory.py`: Stage 6 and every memory read are closed. A seeded `group`
  node reaches a normal turn and never a probe turn.
