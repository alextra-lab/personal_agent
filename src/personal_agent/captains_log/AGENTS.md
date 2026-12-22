# Captain's Log

Self-reflective learning system for the Personal AI Agent.

**Spec**: `../../docs/architecture/CAPTAINS_LOG_SPEC_v0.1.md`
**ADR**: `../../docs/architecture_decisions/ADR-0010-structured-llm-outputs-via-pydantic.md`
**Linear feedback (promotion + polling)**: `../../docs/specs/SELF_IMPROVEMENT_FEEDBACK_LOOP_SPEC.md`, ADR-0040, operator guide `../../docs/guides/LINEAR_FEEDBACK_LOOP.md`, env vars in `.env.example` (sections *Insights* and *Captain's Log → Linear*).
**History**: DSPy generated the reflection until FRE-1938 (2026-12-22); ADR-0010 holds the status note.

## File Naming Convention

Entries are stored as JSON files with sortable, traceable filenames:

**Format**: `CL-<TIMESTAMP>-<TRACE_PREFIX>-<SEQ>-<TITLE>.json`

- **TIMESTAMP**: `YYYYMMDD-HHMMSS` for chronological sorting
- **TRACE_PREFIX**: First 8 chars of trace_id for scenario grouping (enables test comparison)
- **SEQ**: 3-digit sequence number for same-second entries
- **TITLE**: Sanitized task title (max 50 chars)

**Examples**:
```
CL-20260117-170613-a9e965fb-001-task-what-is-python.json
CL-20260117-170614-b2c45de8-001-task-system-health-check.json
CL-20260117-170614-b2c45de8-002-task-system-health-check-retry.json
```

**Benefits**:
- ✅ **Chronological sorting**: Files sort by timestamp automatically
- ✅ **Scenario tracking**: Group by trace_id prefix for test comparison
- ✅ **Sequence clarity**: No more duplicate `001` numbers
- ✅ **Test analysis**: Compare multiple runs of same scenario

**Querying entries by scenario**:
```bash
# Find all entries for a specific trace/scenario:
ls telemetry/captains_log/ | grep "a9e965fb"

# Group by scenario for analysis:
for trace in $(ls telemetry/captains_log/ | cut -d'-' -f4 | sort -u); do
  echo "Scenario: $trace"
  ls telemetry/captains_log/ | grep "$trace"
done
```

## Responsibilities

- Generate LLM-based reflections on task execution
- Identify patterns, inefficiencies, and improvement opportunities
- Propose concrete, actionable changes to system behavior
- Track proposed changes through approval workflow

## Structure

```
captains_log/
├── __init__.py           # Exports: CaptainLogManager
├── manager.py            # Log entry management, file I/O
├── archive.py            # Find/restore archived entries for dedup + promotion (FRE-1609)
├── models.py             # Pydantic models (CaptainLogEntry, ProposedChange)
├── reflection.py         # Reflection generation: one structured call, basic fallback
├── reflection_output.py  # ReflectionOutput schema, input texts, system prompt (FRE-1938)
└── AGENTS.md             # This file
```

## Reflection Generation (ADR-0010)

A reflection is **one call** through `LiteLLMClient` on the `captains_log` role (FRE-1938). The
client gives the cost gate, the egress guard, tracing and retries. The model answers in plain
text: one section per output field, each opened by a `[[ ## name ## ]]` marker, in the order of
the former `GenerateReflection` signature, with a free `reasoning` section first and a closing
`[[ ## completed ## ]]` marker. The prompt is the one DSPy's `ChatAdapter` rendered for that
signature. A forced tool call or a JSON schema is not used: two revisions of that form stored a
placeholder as the rationale (the thinking model analyses in its reasoning channel, then fills a
form carelessly).

### Architecture

```
orchestrator/executor.py
  └─ reflection.py:generate_reflection_entry()
       ├─ trace events → telemetry summary, failure excerpt, prompt manifest, metrics
       │    (computed by code, never by the model)
       ├─ reflection_output.py: render_reflection_prompt(ReflectionInputs)
       ├─ get_llm_client_for_key(<captains_log key>, budget_role="captains_log", mode=<binding mode>)
       │    .respond(system_prompt=REFLECTION_SYSTEM_PROMPT, priority=BACKGROUND)
       ├─ parse_reflection_text() → ReflectionOutput;  check_substance() refuses a placeholder
       │    refused → one more call; refused twice → basic reflection
       └─ _entry_from_output()        → CaptainLogEntry
  failed call or two refused answers → _create_basic_reflection_entry() (task metadata only)
```

Thinking counts toward `max_tokens`, so the ceiling is 16384.

### Output schema and the placeholder check

`ReflectionOutput` carries the output field texts of the former signature: `rationale`,
`proposed_change_what/why/how/category/scope`, `impact_assessment`, `failure_path_fix_what`,
`failure_path_fix_location`, `missing_skill_names`. Every field is a string. A stand-in for
"nothing" ("None", "N/A", "x", ...) is read as the empty string. `null` and a list are read as
text. A category or scope outside its vocabulary keeps the proposal without it.

`check_substance()` is a production check, not a test aid. The `rationale` must be at least
`MIN_RATIONALE_CHARS` (80) characters and no placeholder. A proposal (`proposed_change_what` set)
needs a `why` and a `how` of at least `MIN_PROPOSAL_CHARS` (20) characters each.

### Usage Pattern

```python
from personal_agent.captains_log.reflection import generate_reflection_entry

entry = await generate_reflection_entry(
    user_message=user_message,
    trace_id=trace_id,
    steps_count=len(state_machine.states),
    final_state=state_machine.current_state,
    reply_length=len(reply),
)
```

### Fallback Strategy

1. **The call** — the reflection with insights. An answer that is no reflection (no sections, a
   cut-off reply, a placeholder) gets **one more call**.
2. **Basic reflection** — when the call raises (model down, budget denied, egress blocked,
   timeout; these are not repeated) or the second answer is refused as well. Task metadata only,
   no model. `had_errors` and `telemetry_available` are set on both paths (FRE-1612).

### Telemetry

```python
log.info("attempting_reflection", trace_id=trace_id)
log.warning("reflection_answer_rejected", attempt=1, attempts_allowed=2, reason="placeholder or too short: rationale")
log.info("reflection_succeeded", has_proposal=..., metrics_count=..., attempts=1)
log.warning("all_reflection_methods_failed_fallback_basic", error_type=..., error_message=...)
log.warning("missing_skill_requested", requested_name=..., session_id=...)
```

Count the placeholders with `reflection_answer_rejected` (one event per refused answer, with the
attempt) and the fallbacks with `all_reflection_methods_failed_fallback_basic`. The first is not
in the error-monitor allowlist: a single refusal that the retry fixes is not an incident. The
second is (ADR-0056). The reason names the fields and never carries the model's text.

## Testing

```bash
flock /tmp/seshat-pytest.lock make test-file FILE=tests/test_captains_log/test_fre1938_reflection_one_call.py
```

`tests/_helpers/reflection_call.py` stubs the trace fetch, the role resolution and the client, so
the prompt, the parse and the entry run for real. No test calls a model.

## Debugging Reflections

```bash
# A refused answer, and a reflection that fell back to the basic entry
rg "reflection_answer_rejected|all_reflection_methods_failed_fallback_basic" telemetry/events.jsonl
```

Read the model call of a reflection in Tempo or in `model_call_completed` events by the
reflection's trace (`captains_log_reflection`).

## Deterministic Metrics Extraction (ADR-0014)

Captain's Log entries include **both** human-readable and structured metrics for analytics.

### Problem Statement

**Before ADR-0014:**
- LLM generates metrics as comma-separated strings (e.g., `"cpu: 9.3%, duration: 5.4s"`)
- Non-deterministic formatting (LLM may vary output)
- ~2-5% parse failures
- No structured format for analytics/queries

### Solution: Deterministic Extraction

Metrics are extracted **deterministically** from `metrics_summary` dict (no LLM involved):

```python
# metrics_summary comes from RequestMonitor (ADR-0012)
metrics_summary = {
    "duration_seconds": 20.9,  # Already typed/validated
    "cpu_avg": 9.3,
    "memory_avg": 53.4,
    "gpu_avg": 3.2,
    "samples_collected": 4,
}

# Deterministic extraction (metrics_extraction.py)
from personal_agent.captains_log.metrics_extraction import extract_metrics_from_summary

string_metrics, structured_metrics = extract_metrics_from_summary(metrics_summary)

# string_metrics (human-readable)
["duration: 20.9s", "cpu: 9.3%", "memory: 53.4%", "gpu: 3.2%", "samples: 4"]

# structured_metrics (analytics-ready)
[
    Metric(name="duration_seconds", value=20.9, unit="s"),
    Metric(name="cpu_percent", value=9.3, unit="%"),
    Metric(name="memory_percent", value=53.4, unit="%"),
    Metric(name="gpu_percent", value=3.2, unit="%"),
    Metric(name="samples_collected", value=4, unit=None),
]
```

### Metric Model

```python
from personal_agent.captains_log.models import Metric

class Metric(BaseModel):
    """Structured metric with typed value and optional unit."""

    name: str  # e.g., "cpu_percent", "duration_seconds"
    value: float | int | str  # Typed value (prefer numbers)
    unit: str | None  # e.g., "%", "s", "ms", "MB"
```

### CaptainLogEntry Fields

```python
class CaptainLogEntry(BaseModel):
    # ... other fields ...

    # Human-readable (backward compatible)
    supporting_metrics: list[str] = Field(
        default_factory=list,
        description="Human-readable metrics (e.g., 'cpu: 9.3%')"
    )

    # Machine-readable (ADR-0014, optional for backward compatibility)
    metrics_structured: list[Metric] | None = Field(
        None,
        description="Structured metrics for analytics"
    )
```

### Example Entry (JSON)

```json
{
  "entry_id": "CL-20260118-173000-abc12345-001",
  "type": "reflection",
  "title": "Task: Check system health",
  "rationale": "Task completed efficiently with low resource usage...",

  "supporting_metrics": [
    "duration: 20.9s",
    "cpu: 9.3%",
    "memory: 53.4%",
    "gpu: 3.2%",
    "samples: 4"
  ],

  "metrics_structured": [
    {"name": "duration_seconds", "value": 20.9, "unit": "s"},
    {"name": "cpu_percent", "value": 9.3, "unit": "%"},
    {"name": "memory_percent", "value": 53.4, "unit": "%"},
    {"name": "gpu_percent", "value": 3.2, "unit": "%"},
    {"name": "samples_collected", "value": 4, "unit": null}
  ]
}
```

### Benefits

✅ **100% Deterministic**: Same input → same output (no LLM variability)
✅ **0% Parse Failures**: Direct extraction from typed dict
✅ **Analytics-Ready**: Query by metric name/value ranges
✅ **Backward Compatible**: Old entries without `metrics_structured` load fine
✅ **Faster**: No LLM call for metrics (~2s saved)
✅ **Consistent Format**: Standardized metric names (see ADR-0014)

### Standardized Metric Names

| Metric | Name | Unit | Type |
|--------|------|------|------|
| Duration | `duration_seconds` | `s` | `float` |
| CPU Usage | `cpu_percent` | `%` | `float` |
| Memory Usage | `memory_percent` | `%` | `float` |
| GPU Usage | `gpu_percent` | `%` | `float` |
| Samples | `samples_collected` | `null` | `int` |
| Violations | `threshold_violations` | `null` | `int` |
| CPU Peak | `cpu_peak_percent` | `%` | `float` |
| Memory Peak | `memory_peak_percent` | `%` | `float` |
| GPU Peak | `gpu_peak_percent` | `%` | `float` |

### Analytics Examples

**Query by metric name:**
```python
# Find all CPU metrics across entries
cpu_metrics = [
    m for entry in entries
    for m in entry.metrics_structured or []
    if m.name == "cpu_percent"
]
```

**Query by value range:**
```python
# Find entries with CPU > 80%
high_cpu_entries = [
    entry for entry in entries
    if any(
        m.name == "cpu_percent" and m.value > 80
        for m in entry.metrics_structured or []
    )
]
```

**Time-series analysis:**
```python
# Calculate CPU trend over time
cpu_timeline = [
    (entry.timestamp, m.value)
    for entry in sorted(entries, key=lambda e: e.timestamp)
    for m in entry.metrics_structured or []
    if m.name == "cpu_percent"
]
```

### Integration with the reflection call

The schema has no metrics field. The metrics reach the model as a pre-formatted input
(`metrics_summary`: `"cpu: 9.3%, duration: 5.4s"`), and the entry takes them from
`extract_metrics_from_summary()`.

**LLM now focuses on:**
- Analyzing what happened (rationale)
- Proposing improvements (proposed_change)
- Assessing impact (impact_assessment)

**LLM no longer:**
- ❌ Formats metrics as strings
- ❌ Extracts metric names from telemetry
- ❌ Calculates averages (already done by RequestMonitor)

### Testing

```bash
# Test deterministic extraction
pytest tests/test_captains_log/test_metrics_extraction.py -v

# Test Metric model
pytest tests/test_captains_log/test_models_adr_0014.py -v

# Verify backward compatibility
pytest tests/test_captains_log/test_manager.py -v
```

### Migration

**Gradual, non-breaking:**
- New entries: Include both `supporting_metrics` and `metrics_structured`
- Old entries: Load fine (missing `metrics_structured` = `None`)
- No backfilling required

### Related Files

- `metrics_extraction.py`: Deterministic extraction functions
- `models.py`: `Metric` model definition
- `reflection.py`: builds the entry with deterministic extraction
- `reflection_output.py`: the schema and the prompt texts

## Dependencies

- `pydantic`: Data validation (CaptainLogEntry, ProposedChange, Metric)
- `personal_agent.llm_client`: `LiteLLMClient` through `get_llm_client_for_key`
- `personal_agent.telemetry`: Structured logging
- `personal_agent.brainstem.sensors`: RequestMonitor (metrics_summary source)

## Pre-PR Checklist

```bash
pytest tests/test_captains_log/ -v
mypy src/personal_agent/captains_log/
ruff check src/personal_agent/captains_log/
```

## Critical

- **Basic fallback required**: A failed call or an invalid answer still stores a basic reflection
- **Trace all reflections**: Every reflection must have trace_id for debugging
- **Monitor parse failures**: Alert if failure rate >5% (should be 0% with deterministic extraction)
- **Never block on reflection**: Use async, don't fail task if reflection fails
- **Telemetry is essential**: Reflection quality depends on good telemetry summary
- **Deterministic metrics**: Always use `extract_metrics_from_summary()` (no LLM for metrics)

## Related

- `llm_client/AGENTS.md`: client usage patterns
- `brainstem/sensors/AGENTS.md`: RequestMonitor and sensor caching
- ADR-0010: Structured outputs via Pydantic (status note: DSPy removed 2026-12-22, FRE-1938)
- ADR-0012: Request-Scoped Metrics Monitoring (metrics_summary source)
- ADR-0014: Structured Metrics in Captain's Log (deterministic extraction)
- ADR-0015: Tool Call Performance Optimization (sensor caching motivation)
- E-008: Prototype evaluation results
