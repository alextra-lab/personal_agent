# Queued messages (FRE-1997)

The owner can send a message while a turn runs. The server keeps it. This page holds the rules of
stage 1 (the message waits for the end of the turn) and the places where stage 2 (a message for the
running turn) will fit with no second migration.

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
| `GET` | `{enabled, turn_open, items}`; turns waiting rows with no open turn into drafts |
| `POST` | Queue one message (`client_msg_id`, `text`, `attachments`). 409 `no_turn_running`, `queue_full` (20 open rows) |
| `PATCH /{id}` | Change the text. 409 `delivered` after the take |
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

## For stage 2

`deliver_mode` (`after_turn` now, `running_turn` later) and `meta` (JSONB) are in the table. Stage 2
adds a safe point in the running turn that reads `waiting` rows with `deliver_mode = 'running_turn'`.
It needs no migration. `meta` already holds the place of the send; stage 2 may add its own keys.
