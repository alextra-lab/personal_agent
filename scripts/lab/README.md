# Model lab (FRE-2040)

A reusable harness to run an experiment between two local models, to watch it, and to guide it.
Stage 1 holds the shared core and driver 1 (the two-model experiment). Stage 2 adds web search
with a spend guard (section "Search and spend"). The stages that follow (watch page, driver 2,
real runs) are tracked on FRE-2040.

The lab writes nothing to Postgres, Elasticsearch, Neo4j or the Captain's Log. It forces the test
environment before it imports any Seshat module (`scripts/lab/core/isolation.py`, FRE-375).
Run data lives outside the repository: the default is `~/seshat-lab-runs/<name>`.

## Layout

| Path | Content |
|------|---------|
| `scripts/lab/core/` | Shared core: event log, control files, wire forms, caller, file boxes, score helpers |
| `scripts/lab/two_models/` | Driver 1: plan language, runner, phases, exam, report, dry run |
| `tests/scripts/test_lab_*.py` | Tests (an injected call function; no model server is reached) |

## Commands

```bash
# A dry run with a fake call function, from phase 0 to the report. No model server is reached.
uv run python -m scripts.lab.two_models dry-run --run-dir <new empty folder>

# Write every prompt that a model can see to a folder, for a human to read before a run.
uv run python -m scripts.lab.two_models render --scenario <scenario folder> --out <folder>

# Load a scenario and run the self-checks of its keys.
uv run python -m scripts.lab.two_models check --scenario <scenario folder>

# A real run. Needs the owner's go. The server is an origin without /v1, and the lock file is
# the one that the other Mac tests use, so that two tests never run at the same time.
uv run python -m scripts.lab.two_models run --scenario <folder> --server <origin> --lock-file <path>
```

The model server address comes only from `--server`. It is never in the code.

## The run folder

```
events.jsonl       append-only log: one JSON event per line, stamped with run_id, seq, ts
blobs/<sha>.txt    every prompt, reply and payload, named by the hash of its text
writer.lock        one writer at a time (flock)
models/<name>/     the file box of one model: the only place its file tools can reach
notes/*.json       notes from people: {"author": "...", "text": "...", "kind": "..."}
PAUSE STOP HOLD    control files (empty files)
REPORT.md          written at the end
exam_b/, key.json  the blind packet and its key (exam B), outside both model folders
```

The log is the truth. A second start reads it, skips each finished item (`ItemDone`) and
goes on. It does not deliver a note again and it does not run a finished item again. Remove
`STOP` before a second start.

## Control

* `PAUSE` and `STOP` are read before EACH model call (each part of a long read too).
  `PAUSE` waits until the file goes. `STOP` ends the run.
* `HOLD` and the notes are read at the end of each round and of each phase.
* A phase end waits ten minutes (`--phase-wait`) and then goes on, unless `HOLD` exists.
* Nothing ends a run except `STOP`, the final proposal of the models, the scenario time limit,
  and a model call that failed on every attempt (`call_failed`, recorded as `run_ended`).
* The time limit counts active time only. A pause, a hold, the wait at a phase end and the gap
  between two starts do not count (`waited` events).
* A note reaches a model only when its `author` is `owner`. A note from another author is
  recorded and not delivered. A note without an author is refused. A `time` note may carry
  `time_limit_s`.

## Cooling rests

The Mac does not stay at full load for hours (`core/cooling.py`). After `cool_work_min` minutes
(default 20) of model work, the lab rests `cool_rest_min` minutes (3). When a call runs more
than `slow_ratio` (0.30) below the usual speed of that model for that input size (a running
median for each model and size band), the lab rests `slow_rest_min` minutes (5) and then sends
one short test call before the next real call. The test call is recorded and not scored. After
`notice_after` (3) extra rests in a row, a `cooling_notice` event tells the owner (the watch page
shows it), and the rests are doubled until a call runs at its usual speed again. The run never
stops for heat. Each rest is a `rested` event. It does not count against the time limit, and
`STOP` ends it. The numbers are the `cooling` object of `scenario.json`.

The speed of a call (`tok_per_s`) is its output tokens over the time of its LAST request after
the first token. The time that the parts read the prompt does not count. A call with no
first-token time has the speed 0, and the rests ignore it.

## Options of one call

`Caller.call` takes `marker` (`"new"` is the default and puts a random first line in the system
message, `"none"` sends the messages as they are, any other string is a marker that calls may
share), `retries` (default 2, `0` makes one attempt) and `temperature` (replaces the catalog
value). The event records the marker, the retry count, the temperature and the raw `usage`
object of the final response (as a blob when it is large).

Stage 4a adds these options and fields (`test_lab_core_4a.py`):

* `mode` names a catalog mode (`worker`, `fast`, `default`, `deep`, ...) in place of `setting`.
  Give one of the two. The event records `mode` (the name, or none when an effort was chosen).
* `tools` is a list of tool definitions. They go into every request of the call, after the
  messages, as they are. The event keeps them by hash (`tools_hash`).
* A `Message` can have the role `tool` (with `tool_call_id`), and an assistant message can carry
  `tool_calls` and `reasoning_content`. `Message.to_wire()` is the one wire form: a plain message
  is still `{"role", "content"}`.
* The result holds `tool_calls` (streamed deltas joined by index), `reasoning` (the text, for a
  replay; the event keeps it inline up to 2,000 characters, else as a blob), `ttft` (the time to
  the first text, reasoning or tool-call delta; `ttfb` is still the first `data:` line), and
  `parts`: the usage (in, cached, seconds, raw usage) of each request of a read in parts, the
  last one included. `tokens_read` is the sum of in less cached over the parts.
* `encode_body` is the one encoding of a request body. Two calls with the same messages, the
  same tools and `marker="none"` send the same bytes.
* A message with reasoning or tool calls is never cut by a read in parts. A prefix can end on an
  assistant message whose calls have no result yet, or inside the first result.

## Plans

A model writes its plan as JSON: at most 8 steps, at most 12 model calls for one task,
at most 120,000 tokens read for one task, `repeat` at most 3 times, exactly one `answer` step.
The script checks the limits twice: when it accepts the plan (worst case), and during the run
(a plan that passes a limit is stopped mid-task and scored on what it gave). The text of a
plan is also checked against the practice pages: no number, name or rare word of a page. A scenario
may name a curated list instead (`plan_terms_file` in `scenario.json`, one term on each line, a
path relative to the scenario folder or absolute). Then the check refuses only the terms of the
list, as whole words and with any case. It refuses no other number or word. The file is part of
the scenario hash.

**Baselines.** `baseline_plan("full")` is one Glimmer step that sees the request and the full
results. Its answer size is the scenario field `baseline_answer_tokens` (default 6000, inside the
plan limits), so that the seed FULL of the scenario and the lab's `full` can be one plan with one
digest. A seed plan with the digest of the baseline is not run again. The exam takes the answer
settings of the winner when the winner's answer step is Glimmer's, else this size.

## Wire forms

One request body per model, built from the model catalog fields (`config/models.yaml`) and the
public `declared_chat_template_kwargs`. Qwen4 gets the full `chat_template_kwargs` on every
request. Glimmer gets a top-level `reasoning_effort` and no penalty. Every body has a unit test
(`test_lab_wire.py`). A prompt longer than the part size (`part_tokens`, 40,000 new tokens
by default) is read in parts: prefix requests with `max_tokens=1`, each one gated by the control
files. The parts do not change the messages of the last request.

## Token counter, hold point, compaction events (stage 4a)

* `core/tokens.py`: `ServerTokenCounter(post, catalog)` renders the request with `/apply-template`
  and counts it with `/tokenize`. When the server refuses or cannot be reached, it returns an
  estimate with `exact=False`, and a report must show that mark. The VPS router of the Seshat
  server answers both paths with HTTP 403, so the exact count works only where the server
  answers them (untested against the Mac: no test reaches it). `HttpPostFn(server)` is the real
  HTTP function.
* `Control.hold(where)`: a driver waits here while `HOLD` stands, for example between arms.
* `core/cache.py`: `predicted_cached(first_changed_token)` (steps of 32 tokens),
  `record_compaction` (event `compaction`: in and cached of the first part, the prediction, the
  gap, the tokens read again) and `mark_contamination` (event `contaminated`: cached above the
  prediction, a call after a retry, a call after a restart; `Run.restarted`).

## File tools

A model writes files with a JSON `file_ops` directive in its reply (`write_file` and
`read_file`). The script runs it inside the file box of that model. A path outside the box is
refused: absolute, `~`, `..`, a symlink, an empty or NUL path. Every OS-level error is a refusal too. The text that one reply reads is
capped at 30,000 characters. The refusal goes back to the model
and into the event log. Plan steps and exam tasks have no file tools.

## Probes

A probe is at most 8,000 tokens. A probe may attach one whole practice page by its id. Then its
limit is the size of the page plus 8,000 tokens, and a model may send at most 5 such probes.

## Scenario folder

`scenario.json` and `tasks/*.json`, outside the repository. `scenario.json` has fields that
reach a model prompt (`server_note`, `present_jobs`, `owner_rule`, `cues`, `goals_text`,
`score_text`, `seed_plans`) and run parameters that no model sees (speeds, limits, noise, exam
rule, `part_tokens`). `part_tokens` is the most new tokens of one request of a read in parts
(default 40,000, at least 2,000). It is part of the scenario hash when the file names it.
The sheet of the configuration lists catalog fields only (id, quantization, window, output cap,
concurrency, function calling, vision, and the values of each setting). Unknown fields are an error, so a private section cannot reach a prompt by accident.
Every prompt is built from this allow-list by `two_models/view.py`, and the neutral script
texts are all in `two_models/texts.py`. Tests use invented tasks only.

## Search and spend (stage 2)

A scenario with a `search` section gives the models web search. A scenario without it behaves
as in stage 1.

```jsonc
"search": {
  "spend_file": "/abs/path/spend.jsonl",   // ONE file for the experiment, every run uses it
  "copy_file": "/abs/path/copy.seq",       // master's copy step writes its last sequence number
  "notice_usd": 5.0, "hard_limit_usd": 10.0,
  "max_per_model_phase": 5, "copy_max_age_s": 900,
  "reserve_margin": 2.0, "max_results": 6, "hit_chars": 700
}
```

**Where.** Search is offered only in the discussion prompts of phase 1 and phase 2
(`SEARCH_PROMPTS` in `two_models/view.py`). A model asks in the field `searches` of its reply
(a list of `{"query": "..."}`, at most two in one reply). Phase 0, the ranking, the handoffs, the
final plan of a round, the exam and every step of a plan never offer it. The plan runner and the
exam runner hold no search tool. A search asked for where it is not offered gets a neutral
refusal and a `search_refused` event. No page is fetched.

**Gates**, in this order: not offered, empty or long query, query check, the control gate
(`PAUSE` waits, `STOP` ends the run, as before a model call), the copy gate, the ledger. A
cooling rest always ends inside the model call before it, so no search starts in a rest.

* **Query check.** A query must not hold a run of five words from an exam A or exam B task, and
  no number or name that such a task owns. The refusal counts in the cap of the model and the
  phase, like a search, and its text is the text of the cap (`SEARCH_LIMIT`), so a model cannot
  probe the check for free or tell a refusal of the check from the cap. The event holds the hash
  of the query, not its text. The same holds for a query that is refused before the check
  (`not_offered`, `empty`, `too_long`, `too_many`): the log keeps a hash only.
* **Ledger** (`core/spend.py`). The total is the sum of the settled costs plus the reservation
  of each intent with no result. Before each paid call, under an exclusive `flock`, the guard
  reserves the worst price (Exa list price plus Brave list price, times `reserve_margin`) and
  refuses when the total plus the reservation passes `hard_limit_usd`. It writes the intent with
  fsync, then the call runs, then the real cost goes in (Exa: `costDollars.total` when present,
  else the list price; Brave: the list price). A crash after the call leaves an intent that
  counts at its reserved price. A spend file that cannot be read refuses the call.
  A provider with a key that ends with no HTTP status (a timeout, a connect error) may have
  billed: the guard settles it at its reserved share (its list price times the margin), marks
  `billing_unknown` in `search_paid`, and writes a `search_failed` event. A provider with no key
  costs nothing and gets one `search_no_key` event for each run.
* **Start of the ledger.** A search never creates the spend file. The first line is `init`, and
  only `uv run python -m scripts.lab.two_models spend-init --scenario <folder>`, or the first start
  of a run whose log holds no `search_intent`, writes it. With a missing or empty file, or with a
  file that lacks an intent that the log of the run holds, every search refuses (`ledger`).
  `settle` cuts a broken last line of another process before it appends.
* **Copy gate.** A paid call goes ahead only when `copy_file` exists, holds a number, and is
  younger than `copy_max_age_s` (15 minutes). So no spend happens that the owner cannot see. The
  file is read after any pause, and the text to the model does not name the page.
* **Limits.** `max_per_model_phase` counts the paid searches of one model in one phase of one
  run. At the hard limit the tool answers "budget reached" and makes no paid call. The run goes
  on. The code never raises a limit: the owner edits `notice_usd` or `hard_limit_usd` in the
  scenario file (at most 50 dollars each; `inf` and `NaN` are refused). Each start writes a
  `search_limits` event with the limits, the spend file, the prices and the reservation, and
  `changed` is true when a limit moved since the last start. These two fields are not part of the scenario hash, so a second start of a run
  still goes on. The paths and the caps are in the hash: a new spend file would reset the spend.
* **Events.** `search_intent` (before the call), one `search_paid` for each provider that billed
  (time, model, provider, query, cost, total), `search_refused`, `search_failed` (each intent
  that ends with no clean result), `search_no_key`, `search_limits`, and `spend_notice` (once at
  the notice level). All are written with fsync.
* **No cost row.** The lab never writes to `api_costs` (owner, 2027-01-01). The search goes
  through `personal_agent.tools.web.search_providers`, which writes no cost row and sends no
  alert. The lab never names `web_search_executor` or `record_vendor_cost` (a test scans for it).
  The provider keys come from the settings of Seshat.
* **Dry run.** It uses a fake search function and a fake copy step. It reaches no provider.

## Not built yet

The watch page and master's copy step, driver 2 (compaction) and real runs.
