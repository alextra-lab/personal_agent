# Probe turn (FRE-1886)

A probe turn is an automated test turn that runs against the live gateway under its own
identity. It must never reach the memory, the Captain's Log or the location of the owner. It has
a daily cost cap. This page states what a probe turn writes, what it skips, and which tools and
routes it holds.

Stage 1 of 3. Stage 2 (FRE-1887) maps a service token of the access proxy to the probe email.
Stage 3 (FRE-1888) is the client that sends the turns.

## How a request becomes a probe turn

- The setting `probe_user_email` (`AGENT_PROBE_USER_EMAIL`) names the probe identity. Empty means
  that no probe identity exists.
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
| A WebSocket | A probe identity cannot mint a ticket, and `_authenticate_ws` refuses a ticket that names it. |

`BCOMP` incident files hold metadata only and no consumer reads them. They are unchanged.

## Memory

A probe turn reads **no** memory. The visibility filter shows `public`, `group` and unmarked nodes to
any authenticated user, so a probe turn that recalled memory would put the facts of the owner into
its prompt, its answer and its stored session. Two gates stop this:

- Stage 6 (`assemble_context`) runs no recall query. The memory status of the turn is
  unavailable (cause `probe_turn`), never "memory holds nothing".
- Each memory read of `MemoryService` that a turn can reach returns an empty result in a probe
  context, before any query (`_blind_to_probe`): `query_memory`, `query_memory_broad`,
  `suggest_proactive_raw`, `resolve_message_entity_names`, `fetch_session_discussed_entity_names`,
  the claim and stance reads, `get_user_interests`, `get_related_conversations` and
  `get_or_provision_user_person`. A new read of the service must carry the same decorator.

A probe turn reads no stored location either. It gets the position of its own request when
location is on and the request carries one, and a zone only when location is off.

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

Refused, among others: `/memory/*`, the feedback routes, the knowledge routes, `/api/ws-ticket`,
the settings routes and the location-consent routes. The `/internal/artifacts` route has its
own verifier and is not on the list.

## Tools

`probe_tools` in `config/governance/tools.yaml` is a default deny. A probe turn holds only the
tools that it names, in every mode, for the primary and its sub-agents.

- The model is offered only those tools (`primary_tool_definitions`, the sub-agent
  `_build_tool_defs`).
- A call to another tool is refused in `ToolExecutionLayer.execute_tool` with the code
  `not_available_to_probe`, even when a permission rule would allow it.

Shipped list: `web_search`, `weather`, `get_location`. `bash`, `notes_write`, `artifact_write`,
the memory tools (`search_memory`, `recall_personal_history`) and every other tool are refused. A new tool stays closed to the probe until someone adds it to the list.

`web_search` bills Exa and Brave directly, outside the cost gate. The probe cap does not cover it.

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
2. Set `AGENT_PROBE_USER_EMAIL` when stage 2 is ready. Until it is set, no identity is a probe.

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
