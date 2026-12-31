# Facts check (FRE-2011, FRE-2010)

The facts check looks up the checkable statements of a finished answer on the web. It is an aid. The page of
the app says once: "This is a help. Please review important facts yourself." The method comes from the study
of FRE-2009. This page describes the server part.

## What it does

1. An answer ends well. The gateway queues one job. The job runs in the background, in one worker task for each
   process, never beside a running turn: it waits while a chat turn holds the local model, and every model call
   uses the background slot of the inference controller.
2. The local model (`AGENT_FACT_CHECK_MODEL_KEY`, chat, no thinking) reads the whole answer and lists its
   checkable statements, the main claim first, each with an exact quote and a relevance (see "Rounds", FRE-2031).
   Nothing to check keeps a `done` row with reason
   `nothing_to_check` and no item, for the automatic check and for "Check this conversation" (owner, 2026-12-28).
   **The icon in the header is always there** while the server switch is on: a grey magnifying glass when no check ran,
   a turning ring during a check, else the status of the last check: red triangle with the number to review, green
   check mark (main fact confirmed), amber question mark (not clear, or the check did not finish), ring with a dash
   (no fact to verify). The line under the answer and the Facts view say when the check ran.
3. **Privacy guard.** Before it writes a query, the local model answers one question for each statement: is the
   statement about a private person or the user's own life (family, friends, health, work, home, plans), and not
   about a public person, place, work, product or event? At a probability of yes of `AGENT_FACT_CHECK_PRIVATE_AT`
   (0.3) or more, the statement is dropped: no query, no search, no cost, nothing stored but a count (the log line
   `fact_check_completed` has `private_dropped`). The guard fails closed: when the model gives no valid answer, no
   search follows and the check ends `failed`. "Check this" asks the same question about the selected text and
   answers 409 `private_text` ("This looks private, so it is not searched on the internet."). The person can send
   it anyway with `confirm_private: true`, because a selection is their own decision. If the guard does not
   answer, "Check this" answers 503 `private_check_failed`, and nothing is searched.
4. For each statement the model writes a query. One search runs through the web search code (Exa and Brave, cost
   recorded with purpose `fact_check`). The best passage of 250 words from each of at most 6 different sites is
   kept. Archive hosts and links that are not http or https are dropped. Among equal matches a newer page comes
   first.
5. The judge (`AGENT_FACT_CHECK_JUDGE_MODEL_KEY`, `POST /v1/systemone`, a new `cache_salt` for each call) reads
   passages 1 to 3 with the statement. The state holds the passage and the statement and nothing else (a date in the
   state made the judge worse on the live check). The rule gives the verdict:
   * `wrong`: two sites contradict (probability at least `AGENT_FACT_CHECK_AGAINST`) and none supports
     (probability at least `AGENT_FACT_CHECK_FOR`). Before `wrong` stands, passages 4 to 6 can only remove it.
   * `values_differ`: the same, but the statement holds a quantity with a tolerance, a range or a rule of thumb
     (the type rule). Such a statement is never `wrong`.
   * `confirmed`: one source supports and none contradicts. `no_source`: nothing found. Else `unclear`.
6. For `wrong` and `values_differ` the chat model picks the deciding sentence from a contradicting passage. The
   quote stays only if it is in that passage. The verdict never changes here.

Page text is untrusted data. It goes only into the `passage` field of the judge request and into the
`<passage>` block of the user message of the chat judge. It never goes into a system prompt. Links are http(s)
only.

## Rounds (FRE-2031)

The check reads the whole answer, lists the statements that matter, and checks them three at a time.

* **The list** (`pipeline.list_statements`, prompt `prompts/list.txt`, no thinking). An answer of up to 3,500
  characters costs one model call. A longer one is cut at blank lines into sections of at most 3,000 characters
  (only the first 16,000 characters are read). Each section gets one call. Then a code step merges the same quote
  and near copies (same numbers, 85 percent of the same words), and for a long answer one more call
  (`prompts/dedupe.txt`) names the groups that say the same thing. A group of more than half of the list is not
  believed. The main claim comes first. Each statement has a **relevance**: `core` (the main point depends on it),
  `act` (the person would act on it or repeat it), `detail`. The prompt leaves out opinions, definitions, common
  knowledge, the same fact twice, a careful summary of many voices, and the details of an invented or pasted text.
  Every model call waits while a chat turn runs.
* **The cap.** `min(AGENT_FACT_CHECK_SEARCHES_PER_ANSWER, 3 + characters // 1000)`: 3 for a short answer, one more for
  about each 1,000 characters, at most 12. One statement is one search, so the cost of one answer never passes the
  cap times one search (at most USD 0.144 at 12). `AGENT_FACT_CHECK_SEARCHES_PER_ANSWER` is the ceiling of the
  cap (default and top 12, was 3 with top 10). There is no second cap setting.
* **The limit of relevance** `AGENT_FACT_CHECK_MIN_RELEVANCE` (`core`, `act` default, `detail`). A statement below
  it is not searched. The main claim always is. The statements that were listed and not checked are counted by
  relevance in `fact_checks.not_checked` under `cap`, `private`, `below_limit` or `quote_not_in_answer` (a count, no text).
* **The quote guard** (FRE-2032, `quote.quote_in_answer`, `runner._make_plan`). First step of the plan, before the guard and
  before any query: a listed statement whose quote is not in the stored answer is left out. The model had changed the
  sentence, and a search for the changed sentence could give a false mark. Marks, white space, the form of quotes and
  dashes, link syntax (`[text](url)`) and list or heading marks do not count in the comparison, so a quote across a
  link stays. The statements are counted under `not_checked.quote_not_in_answer` and in the log line
  `fact_check_completed` (`quote_not_in_answer`, a count, no text). The check of a selection ("Check this") has no
  guard.
* **The privacy guard** runs on the list, in order, before any query, until the cap is filled. A private
  statement is dropped and counted. A statement that did not pass the guard is not stored.
* **Rounds.** `ROUND_SIZE = 3` statements for each round. After each round the check stores the items (with
  `relevance`, `round`, the cost and the seconds of each), saves the list that waits (`fact_checks.plan`), sends
  the `fact_check` event while another round follows, and waits for an idle model before the next round. With
  further judges, each further judge reads after each round, so its model loads once for each round.
* **Stops and how it goes on.** A check never stays `running`. A restart (`CancelledError`), a model that stays busy
  for 900 s, `daily_limit`, `search_unavailable` and `not_allowed` end the row `failed` with that reason, and the
  list that waits stays in `plan`. Nothing resumes by itself. **"Check this conversation" (FRE-2017) goes on**: it
  takes the row back, keeps the items, the `searches` count and the cost, and checks only the statements of `plan`
  that have no item. It never lists again and never starts at statement 1. Such an answer counts as unchecked, and
  its cost text counts only the searches that are left.
* **Stored for a later decision** (migration 0068): for each item `relevance`, `round`, `cost_usd`, `seconds` and
  its verdict; for each check `listed` (the count of the list), `rounds`, `not_checked`, `plan`. The JSON of a
  check has `pending` (statements that wait), `listed`, `rounds`, `not_checked`; an item has `relevance`, `round`.
* **Display.** Red items stay open. Confirmed and unclear items are folded with their number. During the rounds the
  line says `3 of 9 facts`. At the end it says `3 facts · 2 confirmed · 1 unclear · 21:27` as before.
* The log line `fact_check_round` (counts, seconds, no text) goes out after each round. `fact_check_completed`
  adds `listed`, `rounds` and `pending`.

## Trial of further judges

The main judge (Qwen4, `AGENT_FACT_CHECK_JUDGE_MODEL_KEY`) alone decides the verdict, the links and the deciding
sentence of an item. The owner runs a trial in which further judges read the same passages and note their own
verdict (FRE-2011, FRE-2023). The trial judges are d1-2B (`d1-2b`, model name `LiquidAI/d1-2B`, 1.7 GB, context of
8192 tokens for one request) and, in week 2, Nemotron 3.5 Decision 8B (`nemotron-3.5-decision-8b`, model name
`nvidia/nemotron-3.5-decision-8b`). Both have `kind: decision` in `config/models.yaml`: they answer only
`POST /v1/systemone`, so no chat role binds them and no picker offers them. The judges start when
`AGENT_FACT_CHECK_FURTHER_JUDGES` names them. With the default (empty) the check is the one above.

* **The setting** is one JSON list. Each entry has the catalog `key` and its own two limits:
  `AGENT_FACT_CHECK_FURTHER_JUDGES='[{"key":"d1-2b","against":0.64,"for":0.95}]'`. The limits of the main judge
  do not fit a small judge: d1-2B finds the false statements at 0.64 against (and 0.95 for), not at 0.9. The list
  is read at the start of each run, so an edit in the settings menu holds from the next run (no restart).
* **Each judge applies the whole rule alone**, with its own thresholds: passages 1 to 3, the type rule and the
  safe loop on passages 4 to 6, for its own red cases only. A further judge reads the same passages as the main
  judge. It makes no query and no search and takes nothing from the budget.
* **Verdict of the item.** The main judge alone decides. A red verdict of a further judge on an item that the
  main judge confirms leaves the item `confirmed`: the verdict of the further judge goes only into
  `fact_items.judges`. The earlier rule "one alarm of two raises the item" is removed (FRE-2023, owner 2026-12-31):
  with three judges, single alarms would add up.
* **Order of the calls.** In each round (3 statements, see "Rounds") the main judge reads every statement (query,
  search, passages, readings). Then each further judge in turn reads the passages of the round (one model loads at
  a time). Then the items are made, with the deciding sentence, and stored. With further judges the items of a
  round are stored together at the end of the round. A fault of the main judge in the middle still stores the
  statements that it had read. `seconds` of an item adds the time of each judge that read it.
* **A further judge does not answer or is late.** It has 10 s for its first call (the model sleeps after 60 s
  idle) and 5 s for each call after it. At the first failure that judge stops for this check. The other further
  judges still read, the main judge decides, and the check does not fail. One log line
  `fact_check_further_judge_down` for each failed judge (`judge`, reason code, count of statements that it read,
  no text) is written.
* **An entry that is not usable** (unknown key, not local, no endpoint) writes `fact_check_further_judge_unusable`
  (`judge`, reason code) and is left out. The other entries stay. A key that repeats an earlier entry and the key
  of the main judge are left out the same way (reason `duplicate`, `main_judge`), so that an item never holds two
  entries with the same name.
* **Log line of the run.** `fact_check_completed` has `further`: for each judge that read, `{"items", "calls"}`.
  No statement and no page text.
* **Stored data.** `fact_items.judges` (migration 0065, nullable JSONB): one entry for each judge that read the
  item, the main judge first, with `name` (the key of the deployment), `verdict` (of that judge alone), `against`,
  `for`, `readings` (probabilities `[supported, contradicted, not_settled]` of passages 1 to 3) and `more` (passages
  4 to 6). No text. The main judge is stored also when no further judge is set, so the report works in week 1. An
  item of before the migration has `NULL`. A judge that is absent from an item means "did not read it" (off, down),
  never "did not raise".
* **JSON of an item.** `judges: [{"name", "verdict"}]`, one entry for each judge that read the item, the
  verdict of that judge alone. A judge "raised" the item when its verdict is `wrong` or `values_differ`. An item
  of before the migration has `judges: []`. No probabilities go to the client.
* **Trial report (owner, read only).** `uv run python scripts/diag/fact_check_judges.py [--from D] [--to D]
  [--by day|week|none] [--json|--sql]`. It counts the items by the judges that read them (`read_by`, names in
  alphabetical order joined by `+`), by the exact combination of judges that raised an alarm (`raised_by`: `none`,
  `<judge> only`, `<judge>+<judge> only`, and so on, for one, two or three judges) and by the decision of the user
  (`open`, `corrected`, `kept`, `unimportant`). The range is `[from, to)` in UTC days on the creation of the item.
  It runs one SELECT in a READ ONLY transaction and prints counts: no statement, quote, page text or id. `--sql`
  prints the query for `seshat-diag pg`. An item that only some judges read is a separate row, so a judge that was
  down never looks like a judge that did not raise.
* **Size of a request.** A decision call holds the fixed question (about 500 characters in the JSON body), the
  statement (at most 400 characters) and one passage: the title (at most 200 characters) and a window of at most 250
  words. d1-2B accepts 8192 tokens for one request. A window of 250 words of 15 characters each gives a body of
  5,101 characters (measured by a test), which is under 8192 tokens even at one token for each character, and about
  1,300 tokens at a typical 4 characters for each token. A window has no limit in characters (a "word" is any run
  without a space), so a page with a very long run without spaces can pass the context. The server then refuses the
  call and that judge stops for the check, as for any failure.

## Switch, settings, limits

| Name | Default | Meaning |
|------|---------|---------|
| `AGENT_FACT_CHECK_ENABLED` | `false` | The one switch (restart). Off: no job, no route but `GET /api/facts`, which says `enabled: false`. |
| `AGENT_FACT_CHECK_SEARCHES_PER_ANSWER` | `12` | The most searches, so the most checked statements, for one answer (1 to 12). The ceiling of the cap that grows with the text (see "Rounds"). |
| `AGENT_FACT_CHECK_MIN_RELEVANCE` | `act` | `core`, `act` or `detail`: the least relevance of a statement that is searched. Next turn. |
| `AGENT_FACT_CHECK_ASK_SEARCHES_PER_DAY` | `10` | Checks on demand (one search each) for one conversation and UTC day. The automatic check does not count. |
| `AGENT_FACT_CHECK_DAILY_USD_PER_USER` | empty | Search cost for one user and one UTC day, automatic and on demand together. **Empty (the default, owner 2026-12-28) means no limit** during the trial: `limits.daily_usd` and `limits.paused` are `null`, and the day is only counted. With a number, the check pauses at it (`failed`, reason `daily_limit`). A blank environment value reads as empty. |
| `AGENT_FACT_CHECK_MODEL_KEY` | `qwen4-35b-a3b` | Chat deployment (split, query, deciding sentence). Must be local. |
| `AGENT_FACT_CHECK_JUDGE_MODEL_KEY` | `qwen4-35b-a3b` | Judge deployment. Must be local. The key is stored with each check. |
| `AGENT_FACT_CHECK_AGAINST` | `0.5` | Probability at which a passage counts as against. |
| `AGENT_FACT_CHECK_FOR` | `0.9` | Probability at which a passage counts as for. |
| `AGENT_FACT_CHECK_FURTHER_JUDGES` | empty | Further judges of the trial (below), a JSON list of `{"key", "against", "for"}`. Empty: one judge and nothing changes. Each key is a local `kind: decision` entry of `config/models.yaml`. Next turn. |
| `AGENT_FACT_CHECK_PRIVATE_AT` | `0.3` | Privacy guard: a statement at this probability of yes or more is not searched. Lower is stricter. |

The study fixed 0.9 and 0.9. The 20 fixtures give the same verdicts at 0.5 against and at 0.9 against. Compare other judges by changing the key and the thresholds. No code changes.

Each user has a lookup setting: `on` (check each answer), `on_demand` (default: only when the person asks) or
`off`. A probe identity, an eval
conversation and a turn of the probe are never looked up. The server decides all of this, at the queue, at the
start of the job and in `POST /api/facts/check`.

## Routes and event

See the PR of FRE-2011 for the exact JSON. In short: `GET /api/facts?session_id=`, `GET /api/facts/open`,
`GET|POST /api/facts/settings`, `POST /api/facts/items/{id}/decision`, `POST /api/facts/check`, `POST /api/facts/conversation`. The state event
`fact_check` goes out on the session stream when a check starts and when it ends. Every route serves only the rows
of the caller.

## Check this conversation (FRE-2017)

One tap checks the answers of an old conversation that have no finished check. The app has a row "Check this
conversation" in the menu of an open conversation. It opens `/facts?session=<id>`, where one button starts the run.

* `POST /api/facts/conversation` with `{"session_id"}` answers 202 with `run` (`total`, `done`, `stopped`, `active`)
  and `unchecked` (`count`, `max_usd`). `GET /api/facts?session_id=` carries the same two fields. 404: the switch is
  off, the conversation is not the caller's, or it is an evaluation conversation. 403: a probe identity, or
  `lookup_off` (the setting `off`). The setting `on_demand` permits the run. 409 `daily_limit`: the day is spent (only when the daily limit has a number).
* **Unchecked answer.** An assistant message with a trace id and a text, and no check row, or a row `failed` for a
  reason outside the answer (`daily_limit`, `restart`, `not_allowed`, `search_unavailable`, `model_*`) with no
  item, or with items and a list that waits (`plan`): the run goes on with the statements that are left. A row
  with items and no list that waits is a result and stays (its decisions too). A `running` row is not unchecked.
  `done` rows, including `nothing_to_check`, are checked.
* **Highest cost** (`max_usd`): for each unchecked answer, the cap of its length (3 + 1 for each 1,000 characters,
  at most `AGENT_FACT_CHECK_SEARCHES_PER_ANSWER`) minus the searches that it already used, times the price of one
  search (the per-call prices of Exa and Brave from the settings, because one search calls both). It is an upper
  bound: the text says "at most". A daily limit, when set, can stop the run sooner. The app shows the server number and holds no price.
* **Order.** The jobs go on the queue behind every new answer and every "Check this" (a priority queue, FIFO inside a
  priority), newest answer first. A waiting answer has no row, so a gateway restart or the daily limit leaves it
  unchecked and the next tap continues. The run lives in memory in the one gateway process (one uvicorn worker).
  A second tap during a run queues nothing. The claim of an answer is one SQL statement, so two jobs never check
  one answer twice.
* **Same path as the automatic check:** the list, the rounds of three, the privacy guard (fail closed), the judges,
  the cap of an answer, the daily limit (when set), the wait while a chat turn runs. Items have the origin `auto`.
* **Stops.** A job that ends for a reason outside the answer stops the run (the waiting jobs are dropped with no
  model call). The daily limit is tested before an answer starts, so the answer that the limit stops gets no row.
  One that the limit stops in the middle ends `failed` with reason `daily_limit`, and counts as unchecked while it
  holds no item.
* **Nothing to check.** The run writes a `done` row with reason `nothing_to_check` and no item, so that the answer
  does not count again. The automatic check writes the same row since 2026-12-28. An answer that it passed before
  that date stays "unchecked" until a run marks it (one local model call, no search).
* A `nothing_to_check` row does not hide the offer "Nothing was checked here" of the page: the app asks whether a
  check has an item.

## Data

Migration `0064_fact_checks.sql` (mirrored in `init.sql`): `fact_settings`, `fact_checks`, `fact_items`,
`fact_check_spend`. Migration `0065_fact_item_judges.sql` adds `fact_items.judges` (nullable JSONB, see the trial of
further judges). Migration `0068_fact_rounds.sql` (FRE-2031) adds `fact_checks.plan` (JSONB, the statements that wait,
text of statements that passed the guard), `listed`, `rounds`, `not_checked` (JSONB counts) and `fact_items.relevance`,
`round`, `cost_usd`, `seconds`. The app role has no DELETE. A session delete cascades. The retention soft-prune of sessions
(`purged_at`) does not touch these rows: the list stays. No statement text goes into a log line. One line
`fact_check_completed` holds counts, seconds and cost.

## Correction and the memory

`corrected` needs a correction text in the body (the route answers 422 `correction_needed` when it is empty). The
app shows the `found` text of the item and pre-fills it. A sentence of a web page reaches the memory only after
the person saw it and saved it: a tap on "Correct it" or an edit sends it as `correction`. The server never uses
`found` by itself. Both `found` and the correction are cleaned (no control characters, no Markdown, no links, at
most 200 characters). The route stores the correction on the item. The stored message is not rewritten.

The memory gets the correction in two places:

* At once: of the `:Fact` nodes of that turn, ONE takes the correction as its text. It is the fact with the
  highest share of the words of the statement (at least 60 percent and two words). When two facts tie, none
  changes. The match reads `coalesce(content_before_correction, content)`, so a second correction finds the same
  fact and replaces the first. The old text stays in `content_before_correction`, and the fact keeps the item id
  in `corrected_by`. When the decision leaves "corrected" (`kept`, `unimportant`, `open`), the old text comes back.
* Later: the consolidator, which writes the facts of a turn after it, applies the same choice and the same
  composition to the extracted facts before it writes them.

A bare value (at most three words, such as "1889") does not become the whole fact. When the fact holds exactly one
number and the value starts with a number, the value replaces that number in the sentence. Otherwise the fact
becomes "<statement> Correction: <value>".

A correction that comes before the consolidation is written with the extracted text in
`content_before_correction` and the item id in `corrected_by` (FRE-2016). A later "kept" then gives the text back,
as it does for a fact that was corrected after the write.

It does not reach: the summary and assistant text of the `Turn` node, embeddings, entity descriptions, facts of
other turns that repeat the claim, a fact worded so differently that fewer than 60 percent of the statement words
are in it, and the stored text of the conversation. The next three parts show the correction beside the old text
instead (FRE-2016).

### The conversation

The model reads a decision in the next request as a harness tool exchange named `user_corrections`. It sits after
the user message and after the memory exchange, once per turn, never inside the text of the user message and
never in the middle of a turn. Earlier messages do not change, so the prefix cache stays warm.

* A line has the item id, the old statement and the value of the person: `- [<item id>] The user corrected your
  statement "…". The value of the user: "…".` A withdrawal says that the user withdrew the correction. The text is
  cut to 200 characters. A provenance paragraph opens the result, because the statement can come from a web page.
* The note holds only what changed against the last line of the same item in the messages in view: a new
  correction, a new value, or a withdrawal (`kept`, `open` or `unimportant` after `corrected`). A withdrawal is
  written only when a correction line of that item is in view. At most 20 lines. A line that did not fit comes in
  a later turn.
* An item counts only when the answer that holds its statement is in view (its assistant message carries the
  trace id).
* No state of the process: the note comes from Postgres (`fact_items` with a `decided_at`) and from the messages in
  view. A turn that is stored as sent replays the note byte for byte. A turn whose messages were rewritten (a
  compaction) is not stored as sent, so the next turn writes the line again. With
  `conversation_keep_tool_results` off nothing is replayed, so each turn writes the lines of the answers in view.
* The history limit never turns the note into a stub. The compressor keeps the note of the turn verbatim. A paid
  reader, which gets no replayed exchange, gets the line again.
* Off for a probe turn, with `AGENT_FACT_CHECK_ENABLED` off, and for a conversation without a durable record.
  A failed read gives no note and never fails the turn. No log line and no log preview holds a statement or a value.

A compaction is local to one turn: each turn builds its history from the stored rows. The summary step of the
compressor gets no new input (not in version 1).

### The memory search

`search_memory` adds `user_correction` (a list of `statement` and `value`) to a matched turn and to a passage of
the assistant when the person corrected a statement of that turn, and one `user_correction_note` for the result.
The recall episodes that the gateway adds by itself show the sentence "The user corrected the statement … to …"
after the old text. Both read the rows of the caller only, and only items that are `corrected` now. A failed read
gives the result without the mark.

Not in version 1: the input of the summariser, a rewrite of turn summaries or embeddings, the session digest, the
same claim in other turns, marks for other readers of a Group conversation.

## Live check of the judge

`scripts/eval/fact_check_live_fixtures.py <path of fixtures.jsonl>` runs the 20 fixtures of the study (not in the
repo) on the live local judge and prints the verdicts that differ from the
expected ones. With `--guard` it also prints the probabilities of the privacy guard for a few invented statements.
It makes 60 judge calls on the local model and nothing else.

## Deploy order

1. Merge. Apply `docker/postgres/migrations/0064_fact_checks.sql`, `0065_fact_item_judges.sql` and
   `0068_fact_rounds.sql` as the `agent` superuser (`AGENT_DATABASE_ADMIN_URL`; each can run again without harm).
   Apply 0068 BEFORE the new image runs: the queries read `plan`, `relevance` and the other new columns.
2. Set `AGENT_FACT_CHECK_ENABLED=true` and restart the gateway. A start sweeps every `running` check to `failed`
   (reason `restart`).
3. Check `GET /api/facts/settings` and one answer of the owner on demand.
4. Week 1 of the trial: set `AGENT_FACT_CHECK_FURTHER_JUDGES='[{"key":"d1-2b","against":0.64,"for":0.95}]'` (next
   turn, no restart). Check that the model server serves `LiquidAI/d1-2B`. Week 2: add an entry for
   `nemotron-3.5-decision-8b`, with its own two limits, to the list. Check that the model server serves
   `nvidia/nemotron-3.5-decision-8b`.

## Known weaknesses

* A page can be old and still confirm an old value. Among equal matches a newer dated page comes
  first. It is not a guarantee.
* One model call can still overlap a new turn: the check waits for an idle model before each call, but a turn
  can start during the call.
* Only the streaming chat path queues a check, and only after an answer that the model gave (not after a caught error, an output cap or a broken tool call). The synchronous `/chat` path does not queue one.
* The user setting is read again before each search, so "off" stops a running job at its next search.
* "Check this" has its own counter (one search each, at most 10 for a conversation and day). Only the daily USD limit of the user (when set) also stops it.
* The list can still hold a trivial or a near-duplicate statement, and an invented or pasted scenario can still give
  statements. The relevance limit `act` keeps most of the trivial ones out.
* A stop in the middle of a statement (after its search, before its item) means that the next run searches that statement
  again. The cap absorbs the cost, so the cap is never passed, and the answer can end with one item less.
* One job holds the worker for the whole answer (about 2 minutes for 12 statements). A new answer waits behind it.
* No fact-check search goes through the cost gate (`CostGate.reserve`): the cost is recorded with
  `record_vendor_cost` (purpose `fact_check`) and no lane of `config/governance/budget.yaml` names it. The cap and
  the daily limit are the only limits.
