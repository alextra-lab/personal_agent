# The living outline (FRE-2004, stage 1: the server)

One document that the owner and Seshat extend over many conversations. The outline holds small
entries, not one text. The model never writes the whole document: it adds, corrects, moves or
retires one entry at a time. The program renders the document. Reason: study FRE-1986 showed that a
model that rewrites a whole notebook loses most of it (6.5 of 39 answers kept, against 25 of 39 for
small separate entries).

Switch: `AGENT_OUTLINE_ENABLED` (`outline_enabled`, default off, class `next_restart`). With the
switch off there is no tool, no skill line, no name in the `read_skill` list, and every route except
the list answers 404 (the list answers `{"enabled": false}`).

## Deploy order

1. Apply `docker/postgres/migrations/0063_living_outline.sql` as the `agent` superuser
   (`AGENT_DATABASE_ADMIN_URL`). It is idempotent. The numbers 0062 and 0063 must have no gap in `main`.
2. Set `AGENT_OUTLINE_ENABLED=true` and restart the gateway.

With the switch on and no tables, each route answers 500.

## Tables

| Table | Holds |
|-------|-------|
| `outlines` | One outline: owner, title, `visibility` (always `private`: a CHECK allows no other value), the next entry number. |
| `outline_entries` | One entry: kind (`entry`, `question`, `contradiction`), section, position, title, text, period (`when_text`, `when_from`, `when_to`), people, places, certainty (`sure`, `to_check`), state (`active`, `retired`, `resolved`), links, version. |
| `outline_changes` | Append only. The full old and new value of each change, who changed it (`owner` or `assistant`), conversation id, trace id, one-line reason, time. |

The app role has no DELETE on any of the three tables and no UPDATE on `outline_changes`. A deleted
conversation does not delete an entry: `outline_changes.session_id` becomes empty. The nightly
`pg_dump` of the whole database holds the tables (no exclusion list), and its restore check compares
the row count of every dumped table.

## Rules (in `src/personal_agent/outline/engine.py`, not in the prompt)

- One operation changes one entry. One call holds at most 12 operations, in one transaction. A refused
  operation changes nothing and the others go on.
- Each change names the version that it read (`v`). A stale version is refused with the current entry.
- Operations: `add`, `correct`, `move`, `retire`, `ask`, `contradict`, `resolve`.
- The assistant says its `basis` on `add`, `correct`, `retire` and `resolve`: `said` (the person said
  it) or `inferred`. An inferred `add` is kept as `to_check`. An inferred `correct`, `retire` or
  `resolve` is refused.
- Statements that disagree become a contradiction, and both entries stay. `contradict` takes one
  existing entry (`a`) and the new statement (title, text, when, from, to, people, places): the program
  makes the second entry and links both. Two existing numbers (`a`, `b`) stay possible. The assistant
  cannot link two entries that share no person, place or word (`not_related`).
- `add` still stores an entry that is near another one (same person or place, or a shared word, and
  another date or another place). The result line names it: "Near: #19 Married in September 2008
  (2008-09). If both cannot be true, send contradict now." The program does not block. A pair that
  nobody answered is derived from the entries (no table) and shown in the overview as
  `possible_contradictions` and in `GET /api/outlines/{id}` as `possible`. A `contradict` with `a`, `b`,
  `text` and `note` (the words of the person: both can be true) is stored as `resolved` and closes it.
- `correct` by the assistant that replaces a stored value (a date, a place or person name, a
  statement of the text) needs `quote`: the exact words of the person in this turn that take the old
  value back. The program checks that the quote is in the user message of the turn (the tool reads it
  from `turn_message_context`, set by the executor), that it holds a sign of a correction (EN, FR, DE)
  and that it is about the entry. Without it the call is refused with `not_a_correction`, and the way
  is `contradict`. A detail that fills a gap needs none. The result line says what was taken out and
  what was put in.
- The program builds the whole range of an entry (`outline/periods.py`). When `when`, `from` or `to`
  comes in an `add`, `correct` or `contradict`, the range is set again in full and no half of the old one
  stays. The program reads `when` (English, French, German): a year, a month, a day, a season ("summer
  1988"), a decade, or two dates with a word between ("2003-2007", "from March 2003 to June 2005"). An
  explicit `from` or `to` wins. A lone `from` stands for the whole month or year that it names, or for
  the end that the words give. When the words cannot be read, the range is empty and the entry keeps
  them (the result says so). The model does not have to send `from` and `to`.
- A refused operation changes nothing and does not stop the others. Its result repeats what was sent
  (`sent`, at most 1500 characters) and the call says to send only the refused ones again, so that no
  word of the person is lost. A refusal tells the model to add a new fact as its own entry.
- `outline_read` lists the near pairs that nobody answered as `possible_contradictions`, each with both
  texts (`a_says`, `b_says`), so that the next conversation asks the person. The JSON export holds them
  as `possible`.
- An open contradiction blocks only the replacement of values of its two entries, not a detail, and
  `retire` of them. A contradiction that links two entries with nothing in common (a mistaken link) is
  taken back with `retire` of the contradiction entry. Only the owner (the routes) settles a true one.
- A retired entry stays readable (`retired=true`, or by number).
- Undo is a new change that restores the old value. It is refused when the entry changed again.

## Tools (skill `living-outline`, shown only with the switch on)

`outline_read` has four modes: the overview (counts, open questions, open contradictions, one line for
each entry of a section), one section, entries by number, a search. A long result comes in pages and
says what it does not show. `outline_change` takes the list of operations.
Both tools are `private` for the words of the person: the arguments are masked in logs, and no log line
holds an entry. The result stays one turn. Helpers get neither tool.

### A list that arrives as text, and one bad operation

A model sometimes sends `ops` as a string that holds JSON, and one key of it lacks its opening quote
(`places": ["Wick Street"]`). The execution layer (`tools/executor.py`, next to `coerce_whole_numbers`,
through `read_json_text` in `tools/schema_validator.py`) parses each array or object parameter that arrives as
text, for every tool. It repairs one fault only: a key that lacks its opening quote directly after `{` or
`,`, outside a string (`tools/json_text.py`, a scanner, not a pattern over the text). It guesses nothing
else. A text that is still not JSON is refused with the reason and the position ("... Expecting ',' delimiter
at character 312, near `places": [`"). The excerpt goes to the model only: the log record and the capture
hold the reason and the position, not a word of the text.

`ops` has `items_checked_by_tool=True`: the schema check keeps only the outer shape (a list of 1 to 12). Each
operation is checked by `parse_ops`, so a lone `v: 0` refuses that operation ("v must be a whole number of at
least 1") and the others apply. The model still reads the full schema.

## Routes (`/api/outlines`, `service/outline_router.py`)

| Route | Use |
|-------|-----|
| `GET /api/outlines` | The outlines of the user. |
| `POST /api/outlines`, `PATCH /api/outlines/{id}` | Create; rename (owner). The body accepts `visibility: "private"` only; `group` gives 422. |
| `GET /api/outlines/{id}` | The whole outline: sections and every entry. |
| `POST /api/outlines/{id}/changes` | A change by the owner (same operations, no `basis`). |
| `GET /api/outlines/{id}/entries/{n}/history` | The changes of one entry. |
| `POST /api/outlines/{id}/changes/{change_id}/undo` | Undo the latest change of an entry (owner). |
| `GET /api/outlines/{id}/export?format=md\|json` | Download. The JSON holds every entry and every change. |

An outline is always private. Only its owner reads it and changes it. For anyone else it does not
exist: each route answers 404. There is no group outline: the words of the assistant in a group
conversation become group memory, so the tools refuse such a conversation (see below).

## Where the words of the person go

- **Capture and Elasticsearch.** The turn capture holds, for each outline call, the tool name, the status
  and a mask in place of each private argument and of the result (`[private:str:12]`: type and length).
  The model still reads the whole result in the conversation. Masking is at the capture boundary
  (`_capture_view` in `orchestrator/executor.py`), so the capture has no reader that needs the text.
- **Group conversation.** `outline_read` and `outline_change` refuse any conversation that the session row
  does not mark `private`, and any call that no turn started. The result is the sentence "The outline is
  private. Open a private conversation for it." The page of the app has no conversation and is not
  affected.
- **Errors and logs.** No error text holds a title. A wrong or missing outline name returns the list of
  outlines as a normal result, which the capture masks. The database engine sets `hide_parameters`, so a
  failed write puts no bound value in a traceback or a span.

## Render as text

Every text in an outline (a title, a section, the text of an entry, a name) is data, never markup. A
reader of this data renders it as text:

- The page shows each text as a React text node. It never sets inner HTML.
- The Markdown export turns each run of white space (a line break too) into one space, writes `&`, `<`
  and `>` as entities, and puts a backslash before each Markdown character, so an entry cannot make a
  heading, a list item, an element or a link in the file.
- A one-line field (title, section, the words of a date, a name, a reason) refuses a line break and a tab at
  the write. The text of an entry, a note and a quote may hold line breaks.
- The JSON export holds the stored text as it is. A program that shows it must render it as text.

## The page in the app (stage 2)

The PWA has the pages `/outlines` (the list, and a form for a new outline) and `/outlines/{id}` (one
outline). The "Outlines" link sits in the drawer, under the search box of the conversation list
(`SessionList.tsx` via `OutlinesNavLink`). It shows only when `GET /api/outlines` answers `enabled: true`.

- Tab "Outline": the sections open and close (the first is open), each entry shows its date and the marks
  "To check" and "Retired". A tap on an entry shows the text, and Edit, History and Retire.
- Tab "Open (N)": each open contradiction shows both statements side by side, with "This one is right"
  (a `resolve` of the contradiction and a `retire` of the other entry, in one request). Each open question
  has a field for the answer (a `resolve`). Each possible contradiction (`possible` of the whole outline)
  shows its two entries side by side with "Both can be true" (a `contradict` with a `note`: stored as
  settled, so the pair is not asked again) and "They disagree" (a `contradict`: an open contradiction,
  answered as above). A group outline of another person shows the pair and no button.
- Add entry, edit (only the changed fields go out, with the version that the page read), retire (after a
  second tap), history of an entry with Undo of the newest change, Export as a Markdown file.
- A stale version (`stale_version`) shows the person's words and the saved words side by side. The person
  chooses "Keep mine" (sent again with the saved version) or "Use the saved one".
- An outline that is shared with the person (`mine: false`) is read-only: no Add, Edit, Retire, Undo or answer.
- Every change goes through `POST /api/outlines/{id}/changes` with the reason "Changed in the app."
- The page keeps the text in memory only. It never writes it to localStorage, sessionStorage, IndexedDB
  or the Cache API. Every request is `no-store`, and the service worker lets `/api/` pass.
- Phone layout (390 px): targets of 44 px or more, fields of 16 px (no zoom on iOS), no sideways scroll, the
  sheet follows the visual viewport so that the keyboard does not cover the field.

The outline is not copied to the knowledge graph.

Offline check: `scripts/eval/fre2004_outline/` (an invented life story, a scorer, and `run.py`, a driver that plays the story as a 15-turn interview against a model and the test Postgres; usage in its README).
