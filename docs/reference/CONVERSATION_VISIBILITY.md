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
old marks. Consolidation stays paused from step 2 to step 8, so that no node is written between
the first `--apply` and the deploy. Master does every step. Each step names the counts to read.
Write the counts on the ticket. Never write a name, a text or an id.

`OWNER` below is the user id of the owner (the `users.user_id` of the owner row). Run the commands
from `/opt/seshat`.

1. **Migration.** Apply `docker/postgres/migrations/0062_sessions_visibility.sql` as the `agent`
   superuser (`AGENT_DATABASE_ADMIN_URL`). It is idempotent. Do it BEFORE the gateway rebuild: the
   session model names the column. Check: `sessions.visibility` exists and every row has `private`
   or `group` (the column default is `private`).
2. **Pause consolidation.** The switch is `AGENT_ENABLE_SECOND_BRAIN`. Set it to `false` in
   `/opt/seshat/.env` (the line is edited, never printed), then recreate the gateway only:
   ```
   sed -i 's/^AGENT_ENABLE_SECOND_BRAIN=.*/AGENT_ENABLE_SECOND_BRAIN=false/' /opt/seshat/.env
   ENV=cloud make up SERVICE=seshat-gateway
   ```
   Check: after the recreate, `docker logs --since 15m seshat-gateway 2>&1 | grep -c
   consolidation_completed` prints `0`. Then run the dry run of step 3 twice, five minutes apart:
   the sum `turns already set + turns matched to a user + turns with no session` must be equal.
3. **Dry run.** `uv run python -m scripts.backfill_turn_user_id`. It computes every future mark
   from Postgres and the graph. It writes nothing, and the counts are known before step 5. Read,
   and write on the ticket:
   - `turns marked ... no owner: N`. Production expects 5 or fewer. More means a session row is
     missing: stop and look.
   - `entities marked`: how many entities change their mark.
   - `entities per user (counts, largest first)` and `entities group/public`: the marks after the
     run. The owner holds the largest count.
   - `entities with a writer that no turn names (left unmarked)`: U. Their current text has no
     known writer. They lose a `group`/`public` mark and are not given the mark of the origin
     turn.
   - `entities with no origin and no turn`: K. Look at them (seed data or a fault). They stay
     unmarked. Only `--seed-entities K` (step 5) marks them `group`.
   - `entities group/public with no turn`: M. Nobody chose Group for them: they lose the mark.
     Keep them only with `--keep-open-entities` (step 5).
   - `old texts with no known writer (stored for nobody)`: T. Just a count.
   - `entities left unmarked`: L, the projection. It must equal K (or 0 with the seed) + U + M
     (0 with `--keep-open-entities`) + the entities that are unmarked now and have no writer.
   - `stances not movable`: must be 0, or a Person node is missing (the stance stays on the owner).
   - **Check the owner's recall before the write**, with counts only (the owner's words, one query
     with a capitalised name that the owner knows):
     ```
     uv run agent memory search "<Name>" --user OWNER --days 0 --json | python3 -c "import json,sys; print(len(json.load(sys.stdin)['turns']))"
     uv run agent memory entities --user OWNER --days 0 --limit 100000 --json | python3 -c "import json,sys; print(len(json.load(sys.stdin)['entities']))"
     ```
     Write the two numbers: `turns_before` and `entities_before`.
4. **Dump of Neo4j.** The run stops Neo4j for about a minute: no turn may run.
   ```
   sudo systemctl start seshat-backup.service && journalctl -u seshat-backup -n 40
   ```
   Check: the log says `store neo4j: ok` and `docker ps` shows Neo4j healthy. The way back after a
   bad write is `--revert` (step 5 below), and the dump is the way back after a bad `--revert`.
5. **Apply.** `uv run python -m scripts.backfill_turn_user_id --apply --max-unowned-turns 5`
   Add `--seed-entities K` only after you looked at the K entities, and `--keep-open-entities`
   only when you decide to keep the M entities. The run stops with an error, before any write,
   when more than 5 turns have no owner or when K is not the count. Check: run the dry run again.
   It must print `turns marked: 0`, `sessions marked: 0`, `entities marked: 0`, `facts marked: 0`,
   `stances moved: 0`, `stances reopened: 0`, and the same `entities per user` and `entities left
   unmarked` as the dry run of step 3.
   - **When `entities left unmarked` is higher than the projection of step 3:** do not rebuild.
     Run `uv run python -m scripts.backfill_turn_user_id --revert`, write the counts, and stop.
   - **When it is higher than `K + U + M`** (the projection and the sum differ): read `U`. Entities
     with a writer that no turn names stay unmarked on purpose; the others have a fault. Do the
     same: `--revert`, counts on the ticket, stop.
6. **Rebuild the gateway** (`make build`). From this point new nodes carry the marks of their
   conversation and the filter has no grace for unmarked nodes. Check `/health`. Then check the
   owner's recall again with the two commands of step 3: `turns_after` must equal `turns_before`,
   and `entities_after` must not be lower than `entities_before` minus `U + M`. The entities that
   the owner's own turns discuss never drop.
7. **Apply once more**, with the same arguments as step 5 but WITHOUT `--seed-entities`:
   `uv run python -m scripts.backfill_turn_user_id --apply --max-unowned-turns 5`. It is
   idempotent (the seeded entities keep `group`). With consolidation paused, the counts must be 0
   (turns marked, sessions marked, entities marked). A count above 0 means a writer ran between
   step 5 and step 6: read it, then go on.
8. **Resume consolidation.**
   ```
   sed -i 's/^AGENT_ENABLE_SECOND_BRAIN=.*/AGENT_ENABLE_SECOND_BRAIN=true/' /opt/seshat/.env
   ENV=cloud make up SERVICE=seshat-gateway
   ```
   After the next run (`consolidation_completed` in the log), the dry run prints `turns marked: 0`
   again.

The way back is `--revert`: it writes the old marks, the `user_id` the script wrote, the moved
stances (with their old validity), removes the descriptions it created and the seed flag.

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
- The mark of each `Entity`: the mark of the turn that wrote its current text. The origin turn
  wrote the oldest text. The `source_trace_id` of an `EntityDescriptionVersion` names the turn that
  wrote the text that replaced it, so the newest version names the writer of the current text.
  An entity with no version takes the mark of its origin turn, else of the first turn that
  discusses it. A claim that no turn resolves (the writer of a version, or an origin turn that
  does not exist) leaves the entity unmarked: there is no fall back to the origin turn, because
  that could show the text of one user to another. The old `group` or `public` mark of such an
  entity is removed.
- Each user keeps their newest own old text: an `EntityMarkDescription` node holds, for each
  mark other than the entity's, the newest text that a turn of that mark wrote (also a middle
  version). A text whose writer is not known is stored for nobody and counted.
- An entity with no origin, no writer and no turn is counted (`K`). It stays unmarked. Only
  `--seed-entities K` (K equal to the count) marks them `group`. If it is `group`/`public`
  already (not seeded), it loses the mark, because nobody chose Group for it. `--keep-open-entities`
  keeps it.
- A dry run computes all of this from Postgres and the graph. It writes nothing and still prints
  the future counts: entities per user, `group`/`public`, left unmarked.
- The mark of each `Fact` (FRE-2002).
- The stance edges of other users, which move from the owner node to the Person node of that
  user. A stance that a moved edge had superseded is reopened (or ends at the next stance of its
  node), and its old validity is kept for `--revert`.

It is idempotent, runs in batches of sessions, and prints counts only.

## The app (`seshat-pwa`)

- **New conversation, no message yet.** A small control, "Private" (selected) and "Group". One
  line shows under it only while Group is chosen: "Every signed-in user can find what Seshat
  remembers from this conversation. The conversation itself stays in your list only." The control
  lives in the empty message area, so it never moves the composer. Its targets are 44 px.
- **The value goes with the first `/chat/stream`** (form field `visibility`), and with every send
  until the server confirms it: a first message that was queued and then goes out as an ordinary
  send, or a send again after a network error, carries it too. Send waits for the session GET, so
  an existing conversation never gets a value from the control.
- **After the first message** the control is gone. The header shows a fixed small mark: a lock for
  Private, a group sign for Group, each with an accessible name ("Private conversation",
  "Group conversation"). It takes the stored value from the session (`GET /api/v1/sessions/{id}`,
  field `visibility`), so it holds after a reload and on another device. The state event
  `session_visibility` replaces the choice when the server stored another value. An old
  conversation, or an older server that sends none, shows Private. While the app does not know the
  value (the GET failed), it shows no mark and sends no value.
- **409 `conversation_visibility_fixed`** shows one line under the header with the stored value
  ("This conversation is already Group. The value is fixed after the first message. Your message
  was not sent.") and puts the message back in the composer.
- **The conversation list** shows the group sign next to the title of a Group conversation only.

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
