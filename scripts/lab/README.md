# Model lab (FRE-2040)

A reusable harness to run an experiment between two local models, to watch it, and to guide it.
Stage 1 holds the shared core and driver 1 (the two-model experiment). It has no web search and
no spend. The stages that follow (search and spend guard, watch page, driver 2, real runs) are
tracked on FRE-2040.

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

## Options of one call

`Caller.call` takes `marker` (`"new"` is the default and puts a random first line in the system
message, `"none"` sends the messages as they are, any other string is a marker that calls may
share), `retries` (default 2, `0` makes one attempt) and `temperature` (replaces the catalog
value). The event records the marker, the retry count, the temperature and the raw `usage`
object of the final response (as a blob when it is large).

## Plans

A model writes its plan as JSON: at most 8 steps, at most 12 model calls for one task,
at most 120,000 tokens read for one task, `repeat` at most 3 times, exactly one `answer` step.
The script checks the limits twice: when it accepts the plan (worst case), and during the run
(a plan that passes a limit is stopped mid-task and scored on what it gave). The text of a
plan is also checked against the practice pages: no number, name or rare word of a page.

## Wire forms

One request body per model, built from the model catalog fields (`config/models.yaml`) and the
public `declared_chat_template_kwargs`. Qwen4 gets the full `chat_template_kwargs` on every
request. Glimmer gets a top-level `reasoning_effort` and no penalty. Every body has a unit test
(`test_lab_wire.py`). A prompt longer than 40,000 new tokens is read in parts: prefix requests
with `max_tokens=1`, each one gated by the control files.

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
rule). The sheet of the configuration lists catalog fields only (id, quantization, window, output cap,
concurrency, function calling, vision, and the values of each setting). Unknown fields are an error, so a private section cannot reach a prompt by accident.
Every prompt is built from this allow-list by `two_models/view.py`, and the neutral script
texts are all in `two_models/texts.py`. Tests use invented tasks only.

## Not in stage 1

Web search and page fetch, the spend guard and budget display, the watch page, driver 2
(compaction) and real runs.
