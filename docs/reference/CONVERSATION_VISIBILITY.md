# Conversation visibility (FRE-674)

Each signed-in user finds only what comes from their own conversations, and what a user shared
on purpose. This page holds the rules, the deploy order and the stored-data script. The decision
is in ADR-0064 (update 2026-12-25).

## The rules

- A conversation has one value: `private` (default) or `group`. It lives in `sessions.visibility`
  (migration 0062). The user chooses it before the first message with the `visibility` form field
  of `POST /chat/stream`. After the first message it is fixed. A different value answers 409
  `conversation_visibility_fixed`. When two devices send the first message together, the first
  one wins and the second one reads the row. The `/chat/stream` answer of a NEW conversation
  holds the value that the turn will write. The value that is STORED comes as the state event
  `session_visibility` (`{"visibility": "private" | "group"}`): it is sent when the turn creates
  the row, and when the stored value differs from the launch value (a row with no valid value
  reads as `private`). A message that waits in the queue carries the value of the turn before it,
  so a first "group" turn that failed before the row existed does not turn the conversation
  private.
- The consolidator writes the value on every node of the conversation, as a mark in the property
  `visibility`: `private:<user_id>` (private), `group`, or `private:none` (the user is not known:
  nobody reads it). Turn, Session and the entities that the conversation creates carry it. No
  writer gives `group` or `public` by itself.
- A signed-in user reads `public`, `group` and `private:<own id>`. A node with no mark is read by
  nobody. `MemoryService._build_visibility_filter` is the one gate.
  `tests/personal_agent/memory/test_fre674_filter_guard.py` fails for a method that reads Turn,
  Session or Entity nodes without it.
- An entity carries the mark of the conversation that created it, and `Entity.description` belongs
  to that mark. Other marks are handled as follows.
  - **Name and type.** A user reads the name and the type of an entity when its mark allows it, or
    when a turn that the user may read discusses it (edge `DISCUSSES`;
    `_build_entity_read_filter`). The owner keeps every entity that another user named first.
  - **Description.** A user sees the description of their own mark, else the description of the
    entity when its mark allows it, else a description whose mark is `group` or `public`. In every
    other case the description is left out, never replaced by a guess. The description that a
    conversation of another mark writes is stored per mark, in an `EntityMarkDescription` node
    (`(e)-[:HAS_MARK_DESCRIPTION]->(d {visibility, text, confidence})`), under the same confidence
    rule as `e.description`. `properties`, the vector, the place and the sources of the entity are
    written by the conversation of the entity's own mark only, and are shown only to readers whose
    mark allows them (`_entity_view`).
  - **Search by meaning.** The vector index holds one vector per entity, built from the
    description of its own mark. A user finds an entity through the vector arm only when its mark
    allows the reader. An entity that the user reads through their own turn only is found by the
    name and word arms (the full-text index holds names and messages, not descriptions) and by
    the entity-name recall. The description that decides the rerank order is the one the reader
    may see.
  - **Duplicates.** The duplicate check compares entities with the same mark, so a near name of
    another mark may stay a separate entity. The same name is always one entity.
  - **Relationships between entities** carry the mark of the conversation that stated them and a
    list `marks` of every such mark. A user reads one when the mark or one entry of `marks`
    allows it (`_build_relationship_read_filter`). No recall path returns them today.
- Stances belong to the user: they sit on the Person node of the user that asserted them. A call
  with no user writes and reads nothing. Claims were already per user.
- `group` shares the memory only. The conversation stays in the session list of its user.
- A probe turn and an eval turn keep what they had (`FRE-1886`): a probe turn reads no memory.

## Deploy order and commands

The old filter already reads `private:<own id>`, and the old consolidator writes nodes with the
old marks. Consolidation stays paused from step 2 to step 6, so that no node is written between
the first `--apply` and the deploy. Master does every step. Each step names the counts to read.

1. **Migration.** Apply `docker/postgres/migrations/0062_sessions_visibility.sql` as the `agent`
   superuser (`AGENT_DATABASE_ADMIN_URL`). It is idempotent. Do it BEFORE the gateway rebuild: the
   session model names the column. Check: `sessions.visibility` exists and every row has `private`
   or `group` (the column default is `private`).
2. **Pause consolidation.** Check that no `consolidation_completed` log line appears after the
   pause.
3. **Dry run.** `uv run python -m scripts.backfill_turn_user_id`. Read, and write on the ticket:
   - `turns with no owner` (the part `no owner: N` of the line `turns marked`). Production expects
     5 or fewer. More means a session row is missing: stop and look.
   - `entities with no origin and no turn: K`. Look at them (they are seed data or a fault). Only
     then add `--seed-entities K` to step 4. Without it they stay unmarked, readable by nobody.
   - `entities group/public with no turn: M`: look at them. They are readable by every signed-in
     user today.
   - `stances not movable`: must be 0, or a Person node is missing (the stance stays on the owner).
4. **Apply.** `uv run python -m scripts.backfill_turn_user_id --apply --max-unowned-turns 5`
   (add `--seed-entities K` after step 3). The run stops with an error, before any write, when
   more than 5 turns have no owner or when K is not the count. Check: run the dry run again. It
   must print `turns marked: 0`, `sessions marked: 0`, `entities marked: 0`, `facts marked: 0`,
   `stances moved: 0`, `stances reopened: 0`, and `entities left unmarked` equal to the orphan
   count of step 3 (0 after `--seed-entities`).
5. **Rebuild the gateway** (`make build`). From this point new nodes carry the marks of their
   conversation and the filter has no grace for unmarked nodes. Check `/health`, then a probe turn
   read (`make probe-read`) for the owner: the owner recalls the entities of step 4.
6. **Apply once more** (same command as step 4). It is idempotent. With consolidation paused,
   the counts must be 0 (turns marked, sessions marked, entities marked). A count above 0 means a
   writer ran between step 4 and step 5: read it, then go on.
7. **Resume consolidation.** After the next run, the dry run prints `turns marked: 0` again.

The way back is `--revert`: it writes the old marks, the `user_id` the script wrote, the moved
stances (with their old validity) and removes the descriptions it created.

## The script for the stored data

```
uv run python -m scripts.backfill_turn_user_id                                  # dry run: counts only
uv run python -m scripts.backfill_turn_user_id --apply --max-unowned-turns 5    # write
uv run python -m scripts.backfill_turn_user_id --revert                         # way back
```

It reads `sessions.user_id` and `sessions.visibility` (read only) and writes in Neo4j:

- `Turn.user_id` where NULL.
- The mark of the conversation on `Turn` and `Session` (the old value is kept in
  `visibility_before`). A turn or session with no session row takes `private:<its own user_id>`
  when it has a user, else `private:none`. Session ids are compared in the normalised form.
- The mark of each `Entity`: the turn that wrote the current description (the newest
  `EntityDescriptionVersion` names its turn), else the turn that created the entity, else the
  first turn that discusses it. When the turn that created the entity has another mark, the first
  description is kept for that mark in an `EntityMarkDescription` node, so both users keep their
  text. The users of the other turns read the name through their own turns.
- An entity with no origin, no mark and no turn is counted and stays unmarked. Only
  `--seed-entities K` (K equal to the count) marks them `group`.
- The mark of each `Fact` (FRE-2002).
- The stance edges of other users, which move from the owner node to the Person node of that
  user. A stance that a moved edge had superseded is reopened (or ends at the next stance of its
  node), and its old validity is kept for `--revert`.

It is idempotent, runs in batches of sessions, and prints counts only.

## Other readers

- The memory CLI (`agent memory search|entities|sessions`) needs `--user <uuid>` and reads as that
  user. `agent memory stats` returns counts only.
- The insights job (`insights/engine.py`) reads mention counts of the top entities and names no
  entity.

## What this change does not close

Raw readers that take no user: the observation API, the sub-agent capture API, the route-trace
API, the `read` tool on the log and capture files, the `bash` read commands, the `curl` read of
Elasticsearch and `skills/graph-inspection`. They read logs and capture files of every user. They
are not marked owner-only yet (only the calendar tools are). FRE-2007 owns them.
