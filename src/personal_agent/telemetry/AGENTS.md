# Telemetry

Observability infrastructure with structured logging and tracing.

**Spec**: `../../docs/architecture/system_architecture_v0.1.md` Section 5

## Responsibilities

- Structured logging (JSON lines format)
- Trace context propagation (trace_id, span_id, session_id)
- Log queries for metrics
- Event schema definitions

## Structure

```
telemetry/
├── __init__.py      # Exports: get_logger, TraceContext, TelemetryQueries
├── logger.py        # structlog configuration
├── trace.py         # TraceContext dataclass
├── events.py        # Event name constants
├── metrics.py       # Log query utilities (Phase 2)
└── queries.py       # ES analytics for threshold tuning (Phase 2.3, FRE-11)
```

## Elasticsearch clients and credentials (FRE-361)

Build every Elasticsearch client with `telemetry/es_client.build_es_client()`. It reads
`AGENT_ELASTICSEARCH_USERNAME` and `AGENT_ELASTICSEARCH_PASSWORD` (a `SecretStr`) and passes them as
`basic_auth`. Never put a credential in a URL, a log line or an exception message. On the `cloud`
profile `require_es_credentials()` stops the gateway at start when the password is empty. A handler
or a monitor attaches with `telemetry/es_attach.retry_es_attach`, so a 401 or a restart of
Elasticsearch never blocks the start: the retry does not end (every 60 s after its first fast
tries, one log line), the container command of `seshat-gateway` waits at most 60 s for
Elasticsearch, and `/health` stays 200 with `elasticsearch: disconnected` (FRE-1851). A component that starts before the handler attaches must
not keep a copy of `es_handler.es_logger.client`: it would keep `None` for the whole run. Pass it a
getter (the brainstem scheduler takes `es_logger_getter=_connected_es_logger`, FRE-1851). The
handler owns the client and closes it at shutdown. The model never holds a credential: it reads through
`es-read:9200`, the read proxy of Caddy. Full guide: `docs/guides/ES_SECURITY.md`.

## Failed recall (FRE-1120)

A turn whose memory recall failed emits one `memory_recall_failed` event (`events.MEMORY_RECALL_FAILED`)
with `trace_id` and `cause`. The cause is the one in the turn's evidence record
(`recall_admission.memory_state_cause`). A recall that completed and found nothing emits no such event.
The embedder retries a recall query once (`memory/embeddings.py`) and skips the retry on a permanent
error such as a 401.

## Rejected log writes (FRE-1899)

When Elasticsearch rejects a log document, `es_write_failures.py` counts it per event name, error
type and field name, and writes one line per event name per minute to stdout
(`elasticsearch_write_rejected`, read with `docker logs`). The line never holds the reason text or the
document, because both can hold the rejected value. The logger of that module is in the handler's
`_SELF_DIAGNOSTIC_LOGGERS`, so the line never goes back to Elasticsearch. Once per hour the brainstem
scheduler writes the counters to `agent-monitors-es-write-failures-YYYY-MM`
(`observability/es_write_failures.py`). Search `failing_events` and `signatures`.

## Get Logger

```python
from personal_agent.telemetry import get_logger

log = get_logger(__name__)
```

## Structured Logging

```python
log.info(
    "tool_executed",       # Use events.TOOL_EXECUTED constant
    tool=name,
    success=True,
    duration_ms=123,
    trace_id=ctx.trace_id,
    session_id=ctx.session_id,
)
```

**Never** use string interpolation: `log.info(f"Tool {name} executed")`

## Trace Context

```python
from personal_agent.telemetry import TraceContext
from datetime import datetime, timezone

ctx = TraceContext(
    trace_id="trace-abc-123",
    span_id="span-def-456",
    session_id="session-xyz-789",
    timestamp=datetime.now(timezone.utc),
)

result = await execute_tool(name, args, ctx)  # Pass through chains
```

Frozen dataclass - **never** modify: `ctx.trace_id = "new"` will error.

## Event Constants

```python
# telemetry/events.py
TOOL_EXECUTED = "tool_executed"
MODE_TRANSITION = "mode_transition"
LLM_REQUEST = "llm_request"

# Use in code
from personal_agent.telemetry.events import TOOL_EXECUTED
log.info(TOOL_EXECUTED, tool=name, success=True)
```

## Log Levels

- `debug`: Verbose diagnostics
- `info`: Normal operations
- `warning`: Unexpected but recoverable
- `error`: Errors requiring attention
- `critical`: System stability threatened

## Search

```bash
rg -n "log\.(debug|info|warning|error|critical)" src/
rg -n "TraceContext" src/
rg -n "^[A-Z_]+ = \"" src/personal_agent/telemetry/events.py
```

## Critical

- Always pass TraceContext - **never** create new trace IDs mid-chain
- Use UTC timestamps: `datetime.now(timezone.utc)`
- **Never log PII/secrets** - redact before logging
- Use constants for events, not magic strings

## Delivery is not guaranteed — check it, don't assume it (FRE-1051)

ADR-0090's three corners (emit · mapping · dashboard) all presuppose that the event
*arrived*. None checks delivery, so **a zero from an Elasticsearch query has three
indistinguishable causes**: there is no such data, the field name is wrong, or the event
was emitted and lost. The third was not previously on that list.

**Measured, 2026-07-23..28:** the Postgres `api_costs` ledger held 1,303 rows while
`agent-logs-*` held 899 `api_cost_recorded` documents — 404 missing, with three of six
days losing 48–83% and three losing nothing.

**Why:** `add_elasticsearch_handler` is called from exactly one place —
`service/app.py`, inside the FastAPI lifespan, and only if `connect()` succeeds. So
**a process that does not attach the handler ships nothing to Elasticsearch**, silently.
That accounted for all 404 (a study harness and a captains-log backfill). The standalone
`gateway/app.py` builds a handler but never attaches it, so it has the same gap.

Before drawing a conclusion from an `agent-logs-*` count, run the delivery probe:

```bash
uv run python -m scripts.monitors.delivery_ratio_monitor --since 2026-07-23 --until 2026-07-28
uv run python -m scripts.monitors.delivery_ratio_monitor --json   # machine-readable
```

Exit codes are deliberately distinct, because "the probe is broken" and "delivery is
broken" need different triage: `0` passed · `1` breach **or** nothing verifiable · `2`
argparse rejected the arguments · `64` precondition failed · `70` could not measure
(substrate unreachable). An all-`UNVERIFIABLE` window exits non-zero — it proved nothing,
and silence must not read as green.

The probe attributes a zero rather than assuming it means loss. A family whose queried
field is missing from the mapping reports `FIELD-ABSENT`, not `0.0% delivered`: the query
is broken, so blaming the pipeline would send you to the wrong system. It still alarms.

**Two further hazards in `es_handler.emit()`, real but not the cause of the above:**

- **Off-loop emission is dropped.** `emit()` only ships when `loop.is_running()` in the
  *calling thread*, so anything under `asyncio.to_thread` is silently skipped. Emit such
  events from the main loop (see `reflection.emit_missing_skill_warnings`).
- **No drain on shutdown.** `disconnect()` closes the client without awaiting in-flight
  writes, and `create_task` results are discarded, so a task may be collected mid-flight.

## Secret redaction — one chokepoint, and why the index template is not it (FRE-1068)

Every write to `agent-logs-*` goes through `ElasticsearchLogger._index_agent_log`,
which applies `telemetry.redaction.redact_mapping` before indexing. **Add no new write
path to this family that bypasses it** — `test_no_agent_logs_write_bypasses_the_chokepoint`
parses this module and fails if you do.

That test exists because the FRE-1068 audit found the family had **five** write paths
(`log_event`, `log_batch`, the request-trace summary and step writes, the latency-breakdown
summary and phase writes) and four of them bypassed `log_event`, so any guarantee stated on
`log_event` was false.

**The index template cannot enforce this, and reasoning about it as if it could is the trap
the ticket itself fell into.** `dynamic_templates` govern **searchability**, not **storage**:
Elasticsearch retains the submitted value in `_source` whatever the mapping says. Two measured
consequences, both of which make an `exists`-based audit lie:

- `arguments` is `dynamic: false` → `arguments.command` returned **0** from an `exists` query
  while **262 documents** carried full shell command lines in `_source`. **43 fields** are in that
  state; **174 of 273** string fields have some gap between the two counts.
- A tool parameter marked `private=True` (FRE-1941) is stored as `[private:<type>:<length>]`, a
  string, in `arguments.*` of `tool_call_started` and in the other log records of the call. The
  turn captures and the spans are separate writers and still hold the real value. In
  `source_registry_snapshot`, `sources[].referent` of such a tool has no query string.
- `command` is `keyword`/`ignore_above: 1024` → values above that length are stored but not
  indexed (**390 of 951** documents carrying the field).

So **never conclude a field is empty from an `exists` count.** Read `_source`. The audit script
`scripts/audit/fre1068_free_text_inventory.py` does exactly this and reports the delta between
the two counts as a column; re-run it rather than trusting the committed numbers.

Redaction is **fail-closed**: a value whose redaction raises becomes `[REDACTED:error]` rather
than being forwarded intact. Detectors are deliberately high-precision and skip
environment-lookup and placeholder forms (`password=os.environ.get(...)` appears in live
telemetry and is not a secret), so a novel secret shape can pass — `detect_secrets()` over the
corpus is how that drift is measured rather than assumed.

`index_document()` is **not** routed through the chokepoint: it writes the Captain's Log named
indices, a different family under a different template and retention policy.

**The turn and helper records have their own seam (FRE-1799).** `agent-captains-captures-*`
(turns) and `agent-captains-captures-subagents-*` (helpers) hold the arguments and full output
of tool calls, and the turn record also goes to a file on disk. Each writer stores the result of
`captains_log.capture.stored_capture_doc(record, mode=...)`: `write_capture` (file and
Elasticsearch), `write_sub_agent_capture`, and the replay in `captains_log/backfill.py`.
`test_no_capture_write_bypasses_the_filter` fails when a new writer goes around it. The filter is
the same as for the logs, with one option: `keep_email=True`. **The records keep email addresses**
because the consolidation reads them and a fact such as "the address of X is ..." must reach the
memory; the logs do not keep them. **Exception:** `rounds[].code` and `rounds[].output` of a
helper record do not keep them either (FRE-1419 filters these two fields earlier, with the log
filter). A record without a secret is stored byte for byte as before.
The filter cannot sit in `index_document()`, which also serves reflections, topology and ratings.

Rules of the wider patterns, and their known limits (FRE-1799):

- A key name counts as a credential when its words do, as written (`PassWord`, `Pwd`) or in
  snake_case form: `api_key`, `api-key`, `X-API-Key`, `accessToken`, `APIToken`, `clientSecret`.
  `tokenCount`, `max_tokens` and `api_key_name` do not.
- A quoted value after a key word goes whole (spaces, escapes, the other quote), with or without a
  quote between the key word and the `=` or `:` (`"password": "x y"`, `password = "x y"`). There
  is no length bound, and a value of 8,000 characters goes whole. The key word sets the bar: a
  `token` value needs 16 characters and a digit; `secret`, `api_key` and `access_key` need 8; a
  password word needs 4 and may not be a schema word such as `string`. So `{"max_token": "4096"}`
  and `{"password": "string"}` stay.
- `Bearer <value>` and `Basic <base64>` lose the value, also after a key word (`X-Api-Token: Bearer
  <value>`). The word `Bearer` alone is kept.
- A private key goes up to its END marker (64 KiB at most). A key cut before a second key goes up
  to the second key marker. A key with neither (a text cut by a preview limit) loses its body only:
  at least 24 base64 characters after the header, then lines of 16 base64 characters or more, and
  a short last line that ends with `=`. The text after the body stays. **Limits:** a header that
  no body follows (a string literal in code, a text about key files) is not a key; the last line of
  a cut key may stay when it is short and has no `=`; text glued to the last line of the body,
  without a space, is part of the body, and so is a word of 16 base64 characters or more that
  follows the body after white space (it reads as one more line).
- A JWT is found in one pass over a run of token characters and dots, so a long header or
  signature does not lose its tail.
- **Four more forms (FRE-1800).** The detectors of `_DETECTORS` are unchanged. The forms are
  extra passes (`_EXTRA_PASSES`) that run after them and give the same marker names, so what the
  detectors remove is gone before an extra pass reads the text, and a match that an extra pass
  keeps (a safe value, a skip word, a port) cannot hide a secret that main removes. A kept match
  does not hide a later one either: the search goes on at the start of the value, or at the end of
  a head that stops at `&`. The pass list is not in the table that the Filebeat script mirrors by
  name; the script has the same passes in `EXTRA_PASSES` order (`applyExtraPasses`).
  (1) `scheme://:PASSWORD@host`, an address with an empty user name (the usual Redis form), loses
  the password. The password may hold `/` (256 characters after the first one at most) and stops at
  white space, `@`, a quote, a comma, `;`, a bracket or a brace. A value of up to five digits is a
  port and stays, and so does a port or an IPv6 end before the `/`. After a user name the password
  still holds no `/`, because `ssh://host:org/repo.git@v1` has the same shape. (2) A quoted value
  cut before its closing quote at the end of the text (`password="hunter2hunt`,
  `{"password": "hunter2hunt`, `--password 'x`) loses the value when it is one run with no space;
  a cut sentence after a key word stays. (3) String items of a list directly under a credential key
  (`{"password": ["x"]}`) take the key, as a string does; nested lists and mappings do not (this
  form has no part in the script, which reads text). (4) A value that starts like a safe one (`$A`,
  `${A}`, `process.env.T`) or a key that holds no secret (`token_count`) ends at `&`, so
  `?token=$A&password=x` and `token_count=5&password=x` still lose the second value; a key word
  inside a kept head (`${X_PASSWORD:-y}`) is not read. The new passes use explicit white space
  and ASCII digits, because Python and ECMAScript read `\s` and `isdigit()` differently.
  **Open:** the keys `passwords`, `tokens` and `db.password` are not credential keys; a password
  with `/` after a user name; a cut value with a space; `token=$A?password=x` (no `&`).
- **False positive that stays:** a normal sentence such as "The secret: patience" can lose the
  word after the colon. The master's count over 2,270 turns found none.

## Local log handlers use the same filter (FRE-1180)

`configure_logging` builds two handlers, the rotating `telemetry/logs/current.jsonl` and the console
(the container runtime keeps the console output in its own log file). Both are built by
`logger._formatter`, which puts `_redact_event_dict` (`redact_mapping`, the rule of `agent-logs-*`)
before the renderer. **Build a new handler with `_formatter`, never with a bare `ProcessorFormatter`.**
`test_every_formatter_on_the_root_logger_redacts` and `test_no_other_module_builds_a_file_handler`
(`tests/test_telemetry/test_logger_redaction.py`) fail when a handler skips it or a second module
opens a log file.

- Keys, numbers and ids keep their value and type, so `metrics._read_log_entries` and the `read`
  tool see the same shape.
- An object that JSON cannot encode is rendered with `repr`, and the repr is filtered too.
- Fail closed: if the filter raises, the file gets one stand-in record (level, logger, component,
  time, ids, event `[REDACTED:error]`) and never the raw content.
- Cost: about 0.06 ms for a short record, about 0.1 ms with 80 characters of text, about 8 ms for
  a record that holds 20 KB of text. It runs in the calling thread, on top of the filter of the
  Elasticsearch path.
- **Not covered, by design:** `telemetry/prompt_debug/` (the full model request, owner opt-in,
  mode 0600, 7 days), the Captain's Log reflection files `CL-*.json` (written by `CaptainLogManager`),
  and the structured incident files `CQ-`, `TRD-`, `WSC-`, `GQ-`, `FR-`, `BCOMP-*.jsonl`. The turn captures
  are covered since FRE-1799 (`stored_capture_doc`).

## Elasticsearch Analytics (Phase 2.3)

`TelemetryQueries` provides async ES queries for adaptive threshold tuning:

```python
from personal_agent.telemetry import TelemetryQueries

queries = TelemetryQueries(es_client=optional_client)
percentiles = await queries.get_resource_percentiles("cpu", days=7)
transitions = await queries.get_mode_transitions(days=7)
triggers = await queries.get_consolidation_triggers(days=7)
patterns = await queries.get_task_patterns(days=7)
```

Typed models: `ModeTransition`, `ConsolidationEvent`, `TaskPatternReport`. Requires `elasticsearch[async]` when creating a client (lazy import).

## Testing

- Test logger configuration (JSON output, fields present)
- Test TraceContext immutability
- Verify trace_id propagates through call chains
- Test TelemetryQueries with mocked ES (`tests/test_telemetry/test_queries.py`)

## Pre-PR

```bash
pytest tests/test_telemetry/ -v
mypy src/personal_agent/telemetry/
ruff check src/personal_agent/telemetry/
```
