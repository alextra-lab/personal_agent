# Queued messages (FRE-1997)

The owner can send a message while a turn runs. The server keeps it. This page holds the rules of
stage 1 (the message waits for the end of the turn) and of stage 2 (the running turn reads the
message at its next safe point). Stage 2 needed no migration.

Switch: `AGENT_QUEUED_MESSAGES_ENABLED` (`queued_messages_enabled`, default off, class
`next_restart`). With the switch off, no statement names the table, `/chat/stream` has no turn
guard, and the PWA shows no Send button beside Stop.

## Deploy order

1. Apply `docker/postgres/migrations/0061_session_queued_messages.sql` as the `agent` superuser
   (`AGENT_DATABASE_ADMIN_URL`). It is idempotent.
2. Set `AGENT_QUEUED_MESSAGES_ENABLED=true` and restart the gateway.

The order matters. With the switch on and no table, the startup recovery fails (it is wrapped, and
it logs), and every queue route answers 500.

## States of a message

| State | Meaning | Next |
|-------|---------|------|
| `waiting` | The server starts a turn with it when the running turn ends well. | `delivered`, `draft` |
| `draft` | Kept. It does not start by itself. | `waiting` (the owner taps Send) |
| `delivered` | A turn took it. The row stays (it makes a retry safe) and is pruned after 7 days. | none |

A turn that ends well starts the next turn. All waiting messages go in one turn, as one user
message, oldest first, joined by a blank line. The owner adds thoughts to one request, so one turn
for each message would run the model on half-formed input and cost more.

Waiting messages become drafts when the turn ends with: Stop, an error or a time-out, a
`CANCELLED`, `RUN_ERROR` or `INTERRUPT` event, a card that nobody answered (constraint, question,
approval), or a pending confirmation or document continuation of the session. A following "yes"
would answer the question, and a waiting message must never answer a card. A gateway restart turns
every waiting message into a draft.

## No loss, no double run

- One mark per session says that a turn is open (`queued_messages.try_open`). A second
  `/chat/stream` while a turn is open gets `409 turn_running` and the PWA queues the message.
- A send at the end of a turn: the end of the turn and the queue route take the same per-session
  lock. A message that arrives in the gap waits for the next turn or, when no turn is open, gets
  `409 no_turn_running` and the PWA sends it as an ordinary message.
- The take of the rows is one `UPDATE ... RETURNING`, so two takers never share a row.
- The client sends a key (`client_msg_id`). One row exists for each key and session, also after
  delivery, so a double tap and a retry after a lost connection store one message.
- A turn that ends before it stored its user message gives its rows back as drafts. After a crash,
  a delivered row whose user message is not in `sessions.messages` (matched by trace id) becomes a
  draft again.

## The turn ends well only when its body ran to the end

`turn_ran_to_end` is the last statement of the `try` of the turn body. A cancel (Stop, a gateway
shutdown) leaves no stamp on the request record, so "no stamp" alone would read as "ended well".
Cancel and shutdown give drafts and start nothing.

## Place

Each message carries the place of its send, as an ordinary send does: `client_timezone` always,
`client_position` only with consent on and from a fresh fix. The server keeps both in `meta`. The
turn that takes a batch uses the place of the newest message that has one. The position goes through
the same consent check (`build_turn_place`) as for an ordinary send. A zone that no message carries
falls back to the zone of the turn that ended. A position is never copied from the turn that ended.
No log line holds a position.

## API

All routes are under `/api/sessions/{session_id}/queued-messages`, need the owner of the session,
and answer 404 with the switch off (the list answers `enabled: false`). A probe identity gets 403
from the allow-list in `service/auth.py`.

| Route | Purpose |
|-------|---------|
| `GET` | `{enabled, turn_open, midturn_enabled, items}`; turns waiting rows with no open turn into drafts. `items` also holds a message that a turn took and no model call has returned for yet (`state: "delivered"`, `read: false`) |
| `POST` | Queue one message (`client_msg_id`, `text`, `attachments`, optional `mode`). 409 `no_turn_running`, `queue_full` (20 open rows) |
| `PATCH /{id}` | Change the text, the `mode`, or both. 409 `delivered` after the take, 409 `attachments` for `running_turn` on a message with a file, 409 `mode_unavailable` when stage 2 is off |
| `DELETE /{id}` | Delete. 409 `delivered` after the take |
| `POST /send` | Drafts become waiting. With no turn open, one turn takes them |

`POST` also takes `client_timezone` (64 characters) and `client_position` (512 characters). A session that is deleted meanwhile answers 404 and stores nothing; its rows leave with it (cascade).

Limits: 20000 characters, 10 attachments, 20 open rows for each session. Every answer holds the
whole open list.

## Events (AG-UI `STATE_DELTA`, persisted and replayed)

- `queued_messages`: `{items}`. Sent when the server turns waiting rows into drafts. The PWA does not take the list from the event (a reconnect replays old events): the event only makes it fetch the list with `GET`.
- `queue_turn_started`: `{trace_id, message_ids, text, items}`. Sent after the turn is open and before
  its first text. The PWA appends the user message, starts to show the turn, and fetches the list.
  The turn has its own trace id (a fresh root span), not the id of the turn that started it. The PWA
  ignores a `DONE` that names another trace id while this turn runs (a stale `DONE` of the earlier
  turn can wait in the session queue of the socket).

## Stage 2: a message for the running turn (FRE-1997)

The design is on the ticket (comment "Design of stage 2"). The code is in `orchestrator/executor.py`
(safe point), `service/queued_messages.py` (take) and `service/app.py` (`_midturn_feed`).

**Mode.** `POST` writes `deliver_mode`: `running_turn` (the default) or `after_turn`. The server forces
`after_turn` for a message with a file, and for every message when `conversation_keep_tool_results`
is off (the in-turn cache of the local model would break). The owner can switch a waiting message
with `PATCH`. A `PATCH` with a text and a mode is ONE SQL statement. The PWA sets `after_turn` when
the editor opens (the turn cannot take a message under the owner's hands) and sends the text with the
old mode on save; on cancel it sets the old mode. A save that gets `409` keeps the typed text on the
screen. `GET` says `midturn_enabled`. The probe identity reaches no queue route, so the live
check of stage 2 needs the owner.

**Safe point.** One place: in `step_llm_call`, after the in-turn compaction and the forced-answer and
budget notes, before the request is built. `step_tool_execution` opens it only at its normal exit.
No take happens when the answer is forced or a retry, when compaction gave up, after Stop, when the
turn stopped early, when no time is left, when a card of the turn ended unanswered, or in the helper
loop. A take also waits when `llm_append_no_think_to_tool_prompts` is on (the suffix would change the
bytes of the last user message), and, for a local primary, when its template would drop the reasoning
of the earlier rounds (thinking on and `preserve_thinking` not sent as true; the thinking-off mode is
fine). The turn then keeps the message for the end of the turn, as in stage 1. The turn must have inlined its `<turn_context>` block already (it is added once per turn).

A second safe point serves a turn where the gateway starts helpers (repair of 2027-01-01). Its first call of the main model
follows the helpers and does not follow a tool round. `step_init` opens the mark when the helper reports are in the
request (a Stop, a pause with a composed reply, and a planner that declined or failed leave it clear). The block of the
turn is not inlined at the top of that call, and the inline step targets the newest user message, so that call takes
after the inline step and after the memory and correction exchanges. The request then ends with: the request and the
synthesis instruction (one user message, with the block), the `worker_reports` exchange, the memory exchange, the
message of the owner. Every call that has inlined its block takes at the place above, as before.

**Take.** `take_running_turn` is one transaction: it marks the `waiting` `running_turn` rows with no
file as `delivered` (with the trace id of the turn and `meta.mid_turn`), and it appends ONE user row
to `sessions.messages` (oldest first, joined by a blank line, `mid_turn: true`,
`metadata.queued_message_ids`). The recovery query of stage 1 therefore never sees a delivered row
whose text is not stored. A crash before the commit leaves the row `waiting` (a draft after the
restart). A retry with the same `client_msg_id` returns the old row. The batch is bounded by the room
under the compaction trigger; a message that does not fit waits for the next turn. The take is
under the ownership filter (`user_id`) in every statement. No log line of the queue code holds a
message text. The existing debug preview of user messages (`llm_call_messages_debug`, 100 characters)
stays as it is. After a take the client gets the new list (`queued_messages`, best effort: a fault
never fails the take).

**Read.** The message stays in the list as "Sent to Seshat" until the model call that held it
returns. Then `mark_read` sets `meta.read_at` and the `queued_message_read` event (`read: true`) moves
it into the conversation as "Seshat read this". When the turn ends first (Stop, an error, a time-out),
`settle_unread` sets `meta.closed_at` (never `read_at`), the list drops the row, and the client gets the
same event with `read: false` (one for each take) and a new list. The bubble then says "Sent during the
answer". The recovery after a restart closes rows the same way. The history route
(`GET /api/sessions/{id}/messages`) adds `read` to each `mid_turn` row from the queue row (`read_at`
set; a row that the queue pruned counts as read), so a reload does not claim a read that did not
happen. The PWA shows a message once: a list item whose id the conversation holds is hidden.

**History.** The stored exchange of the turn holds the mid-turn message at its place (a mark with
`mid_turn: true`, zero size in the size accounting), and `capture_sent_turn` goes on past it. The next
turn renders the rows of the exchange in order, puts the mid-turn row at the place of its mark (once),
and a reader with no exchange (or an incomplete one) renders the row alone, after the request. So the
rounds that the model saw stay a byte prefix of the next turn. The fact check takes the question of an
answer as the request plus the mid-turn texts of the same trace; `turn_count` leaves the rows out. Compaction in the turn keeps a mid-turn message word for word. Capture,
memory extraction and reflection read the request and the mid-turn texts as the owner's words.

**Cost.** The message becomes the last user message of the request, so the history-end cache
breakpoint of a paid model moves with it; the local cache prefix stays whole.

## Events (stage 2)

- `queued_message_read`: `{trace_id, message_ids, text, read}`. `read: true` is sent after the model
  call that held the messages returned. `read: false` is sent at the end of a turn whose call never
  returned. The PWA adds the bubble after the request message, once (it keeps the ids).
