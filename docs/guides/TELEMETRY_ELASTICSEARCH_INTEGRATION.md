# Telemetry Elasticsearch Integration

**Status**: ✅ Complete (2026-01-23)

## Overview

All logs and metrics are now automatically sent to Elasticsearch in addition to file/console output. This provides:
- Centralized log aggregation
- Searchable metrics history
- Real-time monitoring via Grafana
- Correlation via trace_id

## Architecture

### Automatic Forwarding

```
structlog (application logs)
    ↓
ElasticsearchHandler (async)
    ↓
Elasticsearch (monthly indices: agent-logs-YYYY-MM)
    ↓
Grafana (visualization & search)
```

**Key Components:**

1. **ElasticsearchHandler** (`src/personal_agent/telemetry/es_handler.py`)
   - Custom logging.Handler that forwards to Elasticsearch
   - Async logging (non-blocking)
   - Graceful degradation (logs still go to files if ES unavailable)
   - Automatic JSON serialization

2. **Service Integration** (`src/personal_agent/service/app.py`)
   - ES handler connected during startup
   - Added to logging system via `add_elasticsearch_handler()`
   - All logs automatically forwarded (no manual calls needed)

### What Gets Sent

**All Events:**
- Application logs (INFO, WARNING, ERROR, etc.)
- Metrics (SENSOR_POLL, SYSTEM_METRICS_SNAPSHOT)
- Orchestrator events (TASK_STARTED, TASK_COMPLETED, etc.)
- Tool execution events
- Mode transitions
- Captain's Log events

**Fields Captured:**
- `@timestamp`: ISO timestamp
- `event_type`: Event name (e.g., "task_started", "sensor_poll")
- `trace_id`: Request trace ID for correlation
- `span_id`: Span ID (if present)
- `level`: Log level (INFO, WARNING, ERROR, etc.)
- `logger`: Logger name (e.g., "orchestrator", "sensors")
- `component`: Component name extracted from logger
- All custom fields from the log event

## Usage

### No Code Changes Required

All existing logging automatically goes to Elasticsearch:

```python
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

# Automatically sent to ES + files
log.info("task_started", task_id="123", trace_id="abc")

# Metrics automatically sent to ES
log.info(SYSTEM_METRICS_SNAPSHOT, cpu_percent=45.2, memory_percent=62.5)
```

### Querying via Grafana

1. Open Grafana: http://localhost:3000 (local compose file; the cloud stack publishes Grafana on host port `GRAFANA_HOST_PORT` (default 3001), and port 3000 is the PWA)
2. Go to Explore, select the es-agent-logs datasource (`agent-logs-*`)
3. Search by:
   - Event type: `event_type: "task_started"`
   - Trace ID: `trace_id: "your-trace-id"`
   - Component: `component: "orchestrator"`
   - Time range: Use Grafana's time picker

### Querying Programmatically

```python
from personal_agent.telemetry.es_handler import ElasticsearchHandler

es_handler = ElasticsearchHandler()
await es_handler.connect()

# Search events
events = await es_handler.es_logger.search_events(
    event_type="task_started",
    trace_id="abc",
    limit=100
)
```

## Metrics in Elasticsearch

### Sensor Polls (Background Monitoring)

```json
{
  "@timestamp": "2026-01-23T14:30:00Z",
  "event_type": "sensor_poll",
  "level": "DEBUG",
  "component": "sensors",
  "cpu_load": 45.2,
  "memory_used": 62.5,
  "gpu_load": 15.3
}
```

### System Metrics Snapshots

```json
{
  "@timestamp": "2026-01-23T14:30:05Z",
  "event_type": "system_metrics_snapshot",
  "level": "INFO",
  "component": "sensors",
  "trace_id": "abc-123",
  "cpu_percent": 45.2,
  "memory_percent": 62.5,
  "disk_percent": 78.1,
  "gpu_percent": 15.3,
  "cpu_count": 10,
  "disk_total_gb": 500.0,
  "disk_free_gb": 109.5
}
```

### Request-Scoped Metrics (RequestMonitor)

```json
{
  "@timestamp": "2026-01-23T14:30:10Z",
  "event_type": "system_metrics_snapshot",
  "trace_id": "request-abc",
  "cpu_percent": 48.1,
  "memory_percent": 63.2,
  "gpu_percent": 18.5
}
```

## Configuration

### Enable/Disable

Elasticsearch integration is enabled by default when the service starts. To disable:

```python
# In service startup, comment out:
# if await es_handler.connect():
#     add_elasticsearch_handler(es_handler)
```

### Index Configuration

Indices are named per family and partitioned by month: `<family>-YYYY-MM`. FRE-1036 moved every
family from daily indices to monthly indices. Each family has an ILM policy that deletes by
`min_age` (no rollover). Indices from before the migration can still exist with the daily shape
(`<family>-YYYY.MM.DD`) until their own deletion. Check what is live before you rely on a shape.

Index templates and per-family ILM policies: `docker/elasticsearch/`, registered by
`scripts/setup-elasticsearch.sh`.

#### Retention, per ILM policy

The `delete` phase `min_age` of each policy file in `docker/elasticsearch/`:

| Delete after | Policy files |
|---|---|
| 30 days | `slm-requests-ilm-policy.json` |
| 123 days | `ilm-policy.json` (`agent-logs`), `captains-captures-ilm-policy.json`, `captains-funnel-events-ilm-policy.json`, `caddy-access-ilm-policy.json`, `topology-ilm-policy.json`, `monitors-cache-erosion-ilm-policy.json`, `monitors-cache-reset-cadence-ilm-policy.json`, `monitors-delivery-ratio-ilm-policy.json`, `monitors-projector-health-ilm-policy.json`, `monitors-schema-reference-ilm-policy.json`, `monitors-slm-health-ilm-policy.json` |
| 180 days | `captains-reflections-ilm-policy.json`, `monitors-joinability-ilm-policy.json` |
| 365 days | `insights-ilm-policy.json`, `user-turn-ratings-ilm-policy.json` |

A monthly index keeps the current month and 3 full months. The longest run is 123 days, so the
policy deletes after 123 days. Source: the `_meta.description` of `docker/elasticsearch/ilm-policy.json`.

To check which shape a family has now:

```bash
curl -fsS 'http://elasticsearch:9200/_cat/indices?h=index' \
  | grep '^<family-prefix>-' \
  | python3 skills/log-search/scripts/es_index_granularity.py <family-prefix>
```

The script moved into the skill folder in FRE-1578, so that it ships in the gateway image. See
the [log-search skill](../../skills/log-search/SKILL.md#index-families)
for the recipe (tested classifier, guard against sibling-family name collisions) and FRE-1036's own plan
(`docs/superpowers/plans/2026-07-31-fre-1036-es-ilm-monthly-rollover.md`) for the target design.

## Benefits

### Before (File-Only Logging)

- ❌ Logs scattered across rotated files
- ❌ No centralized search
- ❌ Hard to correlate events across components
- ❌ No real-time monitoring
- ❌ Manual grep required for analysis

### After (ES Integration)

- ✅ Centralized log aggregation
- ✅ Full-text search across all logs
- ✅ Trace ID correlation (find all events for a request)
- ✅ Real-time monitoring in Grafana
- ✅ Time-series analysis of metrics
- ✅ Dashboards and visualizations
- ✅ Alerting capabilities (future)

## Testing

### Verify Logs Are Being Sent

1. Start services:
   ```bash
   docker compose up -d
   uv run uvicorn personal_agent.service.app:app --port 9000
   ```

2. Generate some logs:
   ```bash
   curl http://localhost:9000/health
   ```

3. Check Elasticsearch:
   ```bash
   curl http://localhost:9200/agent-logs-*/_search?size=10 | jq
   ```

4. Check Grafana: http://localhost:3000 (local compose file; host port `GRAFANA_HOST_PORT` (default 3001) on the cloud stack)

### Verify Metrics Are Being Sent

1. Make a request that triggers metrics:
   ```bash
   curl -X POST "http://localhost:9000/chat?message=Hello"
   ```

2. Search for metrics in Grafana:
   - Event type: `system_metrics_snapshot`
   - Component: `sensors` or `request_monitor`

## Troubleshooting

### Logs Not Appearing in Elasticsearch

1. Check ES handler connected:
   ```bash
   curl http://localhost:9000/health | jq '.components.elasticsearch'
   ```

2. Check Elasticsearch is running:
   ```bash
   curl http://localhost:9200
   ```

3. Check indices exist:
   ```bash
   curl http://localhost:9200/_cat/indices?v
   ```

4. Check service logs for errors:
   ```bash
   tail -f telemetry/logs/current.jsonl | grep elasticsearch
   ```

### High Latency

The ES handler uses async logging (non-blocking), so it should not impact request latency. If you see issues:

1. Check Elasticsearch performance
2. Reduce log verbosity (set log_level=WARNING)
3. Disable debug-level metrics logging

### Storage Growth

Monthly indices. The retention is set by the ILM policy of each family: 123 days for `agent-logs`, and 30 to 365 days across the other families (see "Retention, per ILM policy").

Monitor storage:
```bash
curl http://localhost:9200/_cat/indices/agent-logs-*?v&h=index,store.size
```

## Future Enhancements

- [ ] Metrics aggregation dashboards in Grafana
- [ ] Alerting rules for threshold violations
- [ ] Structured metrics (separate from logs) in Elasticsearch time-series data streams
- [ ] Performance metrics (P50, P95, P99 latencies)
- [ ] Cost tracking dashboard
