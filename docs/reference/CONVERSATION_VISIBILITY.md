# Conversation visibility (FRE-674)

Each signed-in user finds only what comes from their own conversations, and what a user shared
on purpose. This page holds the rules, the deploy order and the stored-data script. The decision
is in ADR-0064 (update 2026-12-25).

## The rules

- A conversation has one value: `private` (default) or `group`. It lives in `sessions.visibility`
  (migration 0062). The user chooses it before the first message with the `visibility` form field
  of `POST /chat/stream`. After the first message it is fixed. A different value answers 409
  `conversation_visibility_fixed`. When two devices send the first message together, the first
  one wins and the second one reads the row.
- The consolidator writes the value on every node of the conversation, as a mark in the property
  `visibility`: `private:<user_id>` (private), `group`, or `private:none` (the user is not known:
  nobody reads it). Turn, Session and the entities that the conversation creates carry it. No
  writer gives `group` or `public` by itself.
- A signed-in user reads `public`, `group` and `private:<own id>`. A node with no mark is read by
  nobody. `MemoryService._build_visibility_filter` is the one gate.
  `tests/personal_agent/memory/test_fre674_filter_guard.py` fails for a method that reads Turn,
  Session or Entity nodes without it.
- An entity carries the mark of the conversation that created it. Only a conversation with the same
  mark writes its description, and the duplicate check compares entities with the same mark. A
  private description never becomes readable to the group. When user A creates a name privately
  first, user B does not read that entity and does not change it. B finds their own turns.
- Stances belong to the user: they sit on the Person node of the user that asserted them. A call
  with no user writes and reads nothing. Claims were already per user.
- `group` shares the memory only. The conversation stays in the session list of its user.
- A probe turn and an eval turn keep what they had (`FRE-1886`): a probe turn reads no memory.

## Deploy order

1. Apply `docker/postgres/migrations/0062_sessions_visibility.sql` as the `agent` superuser
   (`AGENT_DATABASE_ADMIN_URL`). It is idempotent. Do it BEFORE the gateway rebuild: the session
   model names the column.
2. Run the script for the stored data in dry run and read the counts (next section). With the
   owner's yes, run `--apply`. The old filter already reads `private:<own id>`, so the owner keeps
   the recall of their own conversations while the old code still runs.
3. Rebuild the gateway. From this point new nodes carry the marks of their conversation and the
   filter has no grace for unmarked nodes.
4. Run `--apply` once more. It is idempotent and marks the turns that the old code wrote between
   step 2 and step 3.

## The script for the stored data

```
uv run python -m scripts.backfill_turn_user_id            # dry run: counts only
uv run python -m scripts.backfill_turn_user_id --apply    # write
uv run python -m scripts.backfill_turn_user_id --revert   # way back
```

It reads `sessions.user_id` and `sessions.visibility` (read only) and writes in Neo4j:
`Turn.user_id` where NULL; the mark of the conversation on `Turn`, `Session` and `Entity` (the old
value is kept in `visibility_before`); and the stance edges of other users, which move from the
owner node to the Person node of that user. A turn with no session in Postgres gets `private:none`.
An entity with no origin and no turn that discusses it is seed data and gets `group`. It is
idempotent, runs in batches of sessions, and prints counts only.

## What this change does not close

Raw readers that take no user: the observation API, the sub-agent capture API, the route-trace
API, the `read` tool on the log and capture files, the `bash` read commands, the `curl` read of
Elasticsearch and `skills/graph-inspection`. They read logs and capture files of every user. They
are not marked owner-only yet (only the calendar tools are). See the ticket for the list.
