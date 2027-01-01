# Tool Integration Guide — Three-Tier Model

> **ADR:** `docs/architecture_decisions/ADR-0028-external-tool-cli-migration.md`
> **Status:** Adopted (as of 2026-04-04, post CLI-First Migration FRE-170–173)

This guide documents the three-tier tool integration model for the Personal Agent. All new tools **must** follow this decision framework. MCP is no longer the default.

---

## Decision Framework

Before adding a new tool, work through this decision tree:

```
Can the capability be implemented as a pure Python function
using httpx, subprocess, or stdlib in ≤ 150 lines?
  YES → Tier 1: Native in-process Python tool
  NO ↓

Does a battle-tested CLI (curl, gh, docker, git, jq) already wrap this API?
  YES → Tier 2: CLI tool with SKILL.md documentation
  NO ↓

Does the integration require a stateful protocol, streaming,
browser automation, or bidirectional communication?
  YES → Tier 3: MCP (requires explicit justification)
  NO  → Re-evaluate: most REST APIs are Tier 1 or Tier 2
```

**The default is Tier 1.** MCP requires justification.

---

## Tier 1: Native In-Process Python Tools

### When to use
- Direct access to local infrastructure (Elasticsearch, Neo4j, PostgreSQL)
- REST API wrappers where Python can own the HTTP lifecycle
- Operations that benefit from type safety and structured error handling
- Tools called frequently (zero subprocess overhead)

### Pattern

Every Tier 1 tool consists of:

1. **`ToolDefinition`** — declares the contract (name, parameters, governance metadata,
   `error_codes`, `max_result_tokens`)
2. **Executor function** — `async def <name>_executor(...) -> dict[str, Any]`; it returns the
   success payload and raises its typed error on a failure (the tool contract, below)
3. **Registration** — added to `register_mvp_tools()` in `src/personal_agent/tools/__init__.py`
4. **Governance entry** — in `config/governance/tools.yaml`
5. **Unit tests** — in `tests/test_tools/test_<name>.py` with mocked httpx

A tool that only a skill's task needs can be **skill-provided** (ADR-0156 A5):
`ToolDefinition(skill_provided=True)`, and one or more skills name it in
`metadata.provides-tools`. The primary sees the tool only after `read_skill` loads one of
those skills, and then for the rest of the session (`sessions.revealed_tools`). Before the
reveal, a call is refused with `tool_not_revealed`, which lists the providing skills. A worker
holds the tool from its closed tool list, as any other tool.

### File layout
```
src/personal_agent/tools/
├── __init__.py          ← add import + registration here
├── web.py               ← example: web search (Exa and Brave, direct)
├── telemetry_query.py   ← example: allowlisted Elasticsearch + Tempo reads
├── perplexity.py        ← example: Perplexity AI queries
├── fetch.py             ← example: URL fetch + HTML→text
└── context7.py          ← example: library documentation
```

### The tool contract (ADR-0156 D6, FRE-1575)

The model reads every tool result in one shape:

- success: `{"ok": true, ...payload}` — the layer adds `ok`; the payload never sets `ok`,
  `success: false`, `status: "error"` or a top-level `error` (the layer refuses such a payload
  as a `contract_violation`);
- failure: `{"ok": false, "error": {"code", "message", "retryable", "next_action"}}`.
- `approval` (FRE-1917): the layer adds this field, with the text "approved once by the owner" or
  "approved for this session by the owner", to the success or failure of a call that ran because
  the owner approved its card. A later call that runs through the session rule of that approval
  carries "allowed by the owner's earlier approval for this session". A call that needed no
  approval, or that a standing allow rule permits, has no field. A tool's own
  `approval` key is replaced. A denied call carries no field: its error already says so.

Rules:

- **Typed codes.** Each tool declares `MyCode = Literal[...]` and `class MyError(ToolError[MyCode])`,
  and raises only `MyError`. mypy refuses an undeclared code. The definition sets
  `error_codes=error_codes(MyError)`; the layer refuses any other code at run time. A helper
  shared by several tools raises a shared class whose `Literal` is nested in each caller's.
- **`retryable`** is true only when repeating the same call can succeed. **`next_action`**
  names the next call that can work, or says that none exists.
- **Messages** are bounded at 2,000 characters, never clipped shorter.
- **Size.** `max_result_tokens` (at most 25,000) bounds the result; a longer one is truncated
  with `truncation_next_action`.
- **Text form (FRE-2038).** The result is written with `tools/contract.py:render_json`: the
  characters as they are (`é`, not `\u00e9`), a lone surrogate replaced with U+FFFD, and control
  characters below U+0020 still escaped. Every place that writes or rewrites the content of a tool
  message uses it (the contract, the citation markers, the repeat hint, the failure before the
  execution layer), and so does the size that `web_search` measures. The arguments of a call, the
  hashes and the keys keep `json.dumps`: their bytes feed the cache of the model server.
- **Telemetry.** Every call logs `tool_call_completed` once, with `success` equal to `ok` and
  `error_code` on a failure.
- **Description (S5).** At least 3 sentences: what it does, when to use it, when not (name the
  better tool), its limits, and 1–3 example calls written as `my_tool(query="...")`.
- **Coverage.** Every line that raises a failure is executed by a test
  (`scripts/check_tool_failure_coverage.py`, run in CI). Build each failure in a statement of
  its own: the script refuses a builder in `x or ...`, in a branch of `a if c else b`, in a
  lambda or in a comprehension, because statement coverage cannot prove that it ran. The contract test is
  `tests/personal_agent/tools/test_tool_contract.py`.

### Minimal template
```python
# src/personal_agent/tools/myservice.py
from __future__ import annotations
from typing import Any, Literal
import httpx
from personal_agent.config import settings
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

MyToolCode = Literal["missing_query", "service_unavailable", "service_timeout"]


class MyToolError(ToolError[MyToolCode]):
    """A my_tool failure."""


my_tool = ToolDefinition(
    name="my_tool",
    description=(
        "What this tool does. When to use it. When not to use it, and which tool to use "
        'instead. Its limits. Example: my_tool(query="...").'
    ),
    category="network",  # or: read_only, system_write, memory
    parameters=[
        ToolParameter(name="query", type="string", description="...", required=True,
                      default=None, json_schema=None),
    ],
    risk_level="low",          # low | medium | high
    allowed_modes=["NORMAL", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=30,
    error_codes=error_codes(MyToolError),
)

async def my_tool_executor(
    query: str = "",
    ctx: TraceContext | None = None,
) -> dict[str, Any]:
    """Execute the tool.

    Args:
        query: ...
        ctx: Optional trace context.

    Returns:
        Plain dict — ToolExecutionLayer wraps in ToolResult.

    Raises:
        MyToolError: On failure.
    """
    query = (query or "").strip()
    if not query:
        raise MyToolError(
            "missing_query", "'query' is required.",
            retryable=True, next_action="Call my_tool again with a query.",
        )
    trace_id = getattr(ctx, "trace_id", "unknown") if ctx else "unknown"
    log.info("my_tool_started", trace_id=trace_id, query=query[:80])
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(settings.my_service_url, params={"q": query})
            resp.raise_for_status()
            data = resp.json()
    except httpx.ConnectError as exc:
        raise MyToolError(
            "service_unavailable", "Cannot connect to my-service.",
            retryable=True, next_action="Call my_tool once more; if it fails, tell the user.",
        ) from exc
    except httpx.TimeoutException as exc:
        raise MyToolError(
            "service_timeout", "my-service request timed out.",
            retryable=True, next_action="Call my_tool once more with a narrower query.",
        ) from exc
    log.info("my_tool_completed", trace_id=trace_id)
    return {"result": data}
```

Then in `src/personal_agent/tools/__init__.py`:
```python
from personal_agent.tools.myservice import my_tool, my_tool_executor
# inside register_mvp_tools():
registry.register(my_tool, my_tool_executor)
```

And in `config/governance/tools.yaml` (availability per mode, limits):
```yaml
my_tool:
  allowed_in_modes: ["NORMAL", "DEGRADED"]
  risk_level: "low"
  timeout_seconds: 30
```

And a rule in `config/governance/permissions.yaml` (ADR-0156 D8). A tool with no rule asks the
user on every call, so decide it on purpose:
```yaml
allow:
  - rule: "my_tool"            # every call runs; or my_tool(param=value*) for a subset
ask:
  - rule: "my_tool(mode=write)"
    reason: "Writes to the service."
```

**Private parameters (FRE-1941).** Set `private=True` on a `ToolParameter` whose value must not
stay in the logs, such as a coordinate or the free text of a calendar event. Each log record of
the call then holds the type and the length of the value (`[private:str:12]`), not the value:
`tool_call_started`, the error text and the traceback of `tool_call_failed`, the schema errors,
and the permission and approval events. The flag acts at the log call only. The tool, the loop
gate, the permission rules, the approval card and the error text that the model reads keep the
real value, and the flag never reaches the schema that the model reads. Use it sparingly: searches, commands, dates and times
help to diagnose a turn, and stay readable. The mask is text, so a mapped log field accepts it.
It does not cover your own `log.*` calls inside the executor: do not log a private value there.
The capture of a turn and the spans are separate writers and keep their own rules.

**Whole numbers (FRE-1978).** Declare a limit, a count, a line, a page, a day, a second or a
priority as `type="integer"`. Use `type="number"` only for a value that has a fraction, such as a
coordinate. A model that reads `number` writes `82.0`. The execution layer turns `82.0` into the
`int` 82 before the call, and refuses `82.5` with a text that says what to send. Your executor
gets an `int`. `tests/test_tools/test_fre1978_integer_fields.py` fails on a `number` field that is
not in its list of fractions (`FRACTION_FIELDS`).

### Existing Tier 1 tools

| Tool | File | Replaces | ADR |
|------|------|----------|-----|
The registry is `register_mvp_tools()` in `src/personal_agent/tools/__init__.py`. Read it for
the live list. Some tools register only when a setting enables them (see the last column).

| Tool | File | Replaces | ADR / ticket | Registered |
|------|------|----------|--------------|------------|
| `web_search` | `web.py` | `mcp_search` (DDG) | ADR-0034 | always |
| `perplexity_query` | `perplexity.py` | `mcp_perplexity_ask/reason/research` | ADR-0028 Ph2 | always |
| `fetch_url` | `fetch.py` | `mcp_fetch_content` | ADR-0028 Ph3, FRE-1297 | always |
| `get_library_docs` | `context7.py` | `mcp_get-library-docs`, `mcp_resolve-library-id` | ADR-0028 Ph3 | always |
| `search_memory` | `memory_search.py` | — | ADR-0026 | always |
| `recall_personal_history` | `personal_history.py` | — | FRE-343 | always |
| `search_logs`, `measure_model_latency` | `telemetry_query.py` | `query_elasticsearch`, `self_telemetry_query` (deleted, FRE-265) | ADR-0156 A5.1, FRE-1564, FRE-1596 | always (skill-provided) |
| `probe_services` | `service_probe.py` | — | FRE-1803 (runs `skills/service-health/scripts/probe_services.py` through the FRE-1732 credential path) | always (skill-provided: the main model after it loads `service-health`; among helpers only `general`; not in the planner prompt) |
| `price_check` | `price_check.py` | — | FRE-1988 (reads the public price pages through the guarded client; `config/pricing_sources.yaml`) | always (skill-provided: the main model after it loads `spend-and-tokens`; no helper) |
| `outline` | `outline.py` | — | FRE-2015 (the numbered list of topics of one conversation; `docs/reference/CONVERSATION_OUTLINE.md`) | always (skill-provided: the main model after it loads `outline`; no helper; a worker never holds it) |
| `show_pictures` | `pictures.py` | — | FRE-2006 (pictures in the chat: `docs/reference/PICTURES.md`) | only with `AGENT_PICTURES_ENABLED` on (skill-provided: the main model after it loads `show-pictures`; no helper) |
| `create_linear_issue`, `find_linear_issues`, `list_linear_projects`, `create_linear_project` | `linear.py` | — | FRE-224 | always |
| `read_skill` | `read_skill.py` | — | ADR-0156 D3.3, FRE-1577 | always |
| `notes_write`, `notes_search` | `notes_tools.py` | — | FRE-227 | when the three `r2_*` credentials are set |
| `artifact_write`, `artifact_list`, `artifact_read`, `artifact_draft` | `artifact_tools.py` | — | FRE-368, ADR-0077 | when the three `r2_*` credentials are set |
| `workspace_publish` | `workspace_publish.py` | — | FRE-1872, ADR-0089 Addendum B | with the artifact tools. Publishes a file or folder of `/workspace`: a folder or an executable file as one zip, another single file in its own type |
| `expand_tool_result` | `tool_result_expand.py` | — | ADR-0085, FRE-475 | when R2 is set and `tool_result_compression_enabled` is true |
| `get_location` | `location.py` | — | FRE-230, FRE-1883 | when `location_enabled` is true. Returns the last stored position with `position_age_seconds`. A note says that the position is probably out of date when the time zone of the request differs from the stored one. The turn's own place is already in the volatile tail (see below) |
| `read`, `write`, `edit`, `bash`, `run_python` | `primitives/` | `read_file`, `list_directory`, `system_metrics_snapshot` (deleted, FRE-265) | FRE-261, ADR-0156 D7.1 | when `primitive_tools_enabled` is true |

**Where a turn takes place (FRE-1883).** Each PWA chat request carries `client_timezone` (always) and
`client_position` (only with location consent on) as form fields of `POST /chat/stream` (query parameters of
`POST /chat`). The gateway builds one frozen `TurnPlace` (`geo/turn_place.py`, `service/turn_place_ingress.py`) at request
ingress and carries it in `ExecutionContext.turn_place` and in every sub-agent spec, beside `turn_started_at`. The
"Current Date & Time" block in the volatile tail renders the local time and the place from it. The time zone falls back
from the request to the stored zone to `Europe/Paris`. A request without a position gives the place `unknown`: the stored
`CURRENTLY_AT` position is never the current place. The server drops a position when consent is off. The town lookup
(`geo.api.gouv.fr`, then cities500) runs only when the position moved more than 1 km from the stored one. Coordinates
stay out of logs and prompts.

**Where a turn took place, in memory (FRE-1884, ADR-0035 P2).** The place of the turn is stored with the turn, so that the
consolidation, which runs later and outside the turn, never reads the current position. `_write_task_capture` stamps
`TaskCapture.turn_place` (a `TurnPlaceRecord`: `place_status` `known` or `unknown`, town, country, the node coordinates at
the `location_precision` of the deployment, the zone that the request carried and the local time of the turn). The capture
file keeps the coordinates. The Elasticsearch copy has the town, country, zone and local time, and no coordinates. The
consolidator passes the record to `MemoryService.create_conversation(place=...)`, which sets `Turn.place_status`,
`Turn.timezone`, `Turn.local_time` and, for a known place with coordinates, links `(:Turn)-[:OCCURRED_AT]->(:Location)`.
The edge points at the `:Location` node that ingress wrote or reused (a fix within 1 km of the stored position shares the
stored node). An unknown place sets `place_status: "unknown"` and writes no edge. A capture without `turn_place` (written
before FRE-1884) gets no place property: there is no backfill. The startup creates `location_point_index` and
`location_lat_lon_index` (both `IF NOT EXISTS`).

**Passages of the original messages (FRE-2001, ADR-0098 Amendment B).** With `memory_search_passages_enabled` on,
`search_memory` returns `passages`: parts of `Turn.user_message` and `Turn.assistant_response`, found through the
full-text index `turn_message_fulltext` (built at every start; `standard-folding`, so accents do not matter). The index
brings the 40 best turns, `memory/passages.py` cuts them into passages of about 1,100 characters, ranks the passages with
BM25 and fills about 11,000 characters. Each passage has `date`, `said_by` (`user` or `assistant`), `session_id`, `turn_id`
and `text` (and `web_text_possible` when the turn called a web tool). The current conversation is left out. A caller reads a turn marked `group` or `public`, and a turn with the caller's own id in
`Turn.user_id`. A turn with no mark is read by nobody. `scripts/backfill_turn_user_id.py` fills the old turns from the session
(FRE-674). The tool
declares `result_retention="turn"`: the result holds personal text, and a later turn searches again. Trust: a passage of
the assistant makes the call `AGENT_DERIVED`, a passage of the user `USER_STATED` (`grounding/source_registry.py`). A
failed search gives `passages: []` and a note that says so. Measure: `scripts/eval/fre2001_message_search/`.

**Facts with who said them (FRE-2002, ADR-0098 Amendment C).** With `memory_facts_enabled` on, the extraction
instruction has a list `facts` (the text that the study of FRE-1986 measured: `content`, `about`, `stated_by`), the
consolidation stores each fact as a `:Fact` node (not `:Claim`; see the amendment), and `search_memory` returns `facts`
beside the passages. A fact has `date`, `stated_by` (`user` or `assistant`), `text` and `about` (and `unconfirmed` when the
label `user` is not supported by the words of the user). The node holds `fact_id`, `content`, `about`, `stated_by`,
`asserted_by` (derived in Python), `observed_at` (the turn time), `turn_id`, `session_id`, `user_id`, `visibility`,
`extractor_model`, and an `ABOUT` edge to each `:Entity` that it names (never to the Person node of a user). The index
`fact_content_fulltext` (on `Fact.content`, `standard-folding`) and the unique `fact_id` are built at every start. The
search has the guards of the passages: the caller reads a fact marked `group` or a fact of their own (`Fact.user_id`; FRE-674), a fact with
no owner and no mark is read by nobody, a probe turn reads nothing, the current conversation is left out. Facts and passages each have their own
space: up to 11,000 characters of facts and up to 11,000 characters of passages, about 22,000 together, facts first
(`memory/facts.py::fill_result`). Nothing is shared. The tool bound is `max_result_tokens=25,000`: the real renderer
measures 8,300 tokens for a full result in English, 11,200 in French and 12,800 with one accented letter in five, so the
cut of ADR-0156 D6 does not fall on the end of `passages`. A turn that reads such a result is not changed by the digest of
tool results (ADR-0085, parked and off), by the history limit (`result_retention="turn"`: a later turn never reads it), or
by the context window (48,000 tokens by setting; the served window of the model when known).
Nothing replaces an old fact in this step: the reader sees both with their dates (`replaced_by` is the place of a later
link). The write is idempotent: a turn that has facts gets no second set. The consolidation writes the facts before the Turn node (the Turn is the sign that a capture is consolidated), so a crash loses nothing; the visibility of a fact comes from `memory/facts.py::fact_visibility`. With the switch off the extraction prompt is byte
for byte the old prompt, nothing is written, and the facts that are stored are not read. Trust: a fact of the user is
`USER_STATED`, one of the assistant `AGENT_DERIVED`, an unknown shape denies. Measure: `scripts/eval/fre2002_facts/`.

**Recall by place (FRE-1884 part B).** A recalled turn carries `place` (town, country, local time, zone; never a
coordinate) when the graph stores one: `MemoryService.get_turn_places` reads it, `TurnNode.place` holds it, and the episode
line that the model reads adds `in <town>, <country>, <HH:MM> local` after the UTC time (nothing when no place is stored).
`search_memory` returns `place` on each `matched_turns` item. `recall_personal_history` returns `place` on each turn and has
a `place` parameter (a town): a stored town that matches by name (`geo.geocoding.normalize_name`) wins and nothing is looked
up; only when none matches does the name go through `geo.geocoding.lookup_place`, and the turns within `AGREE_KM` of the
place found count. Nothing matches: no turns, and `place_filter.matched_by` is `none`. The ranking: `memory/place_proximity.py`
adds to the score of a memory a gain of at most `PROXIMITY_WEIGHT` (5 percent) of the score range of the result, falling
with the distance from the place of the turn (`exp(-d / 50 km)`), and then reorders. It never adds or drops a memory, and
it never changes a relevance value that the gate reads. It runs on the multipath entity-match path after the rerank and
the gate, and on the legacy path. A turn with no place keeps today's order. `app.py` builds the place of the turn before
the gateway pipeline and binds it in `current_turn_place`, so that the recall of the pipeline can read it.

**Session workspace (FRE-1862).** In a chat session, `read`, `write`, `edit` and `run_python` share one folder, which the model
names `/workspace`. In the gateway it is `<session_workspace_root>/<session-uuid>`
(`/app/agent_workspace/sessions/<uuid>`). `run_python` mounts it as `/workspace` and starts in it, by the same volume subpath
as its per-trace `/sandbox` scratch. Rules (`primitives/session_workspace.py`):

- The folder name is the canonical form of the trusted session UUID. A call with no UUID session has no `/workspace`, and
  `run_python` runs without it. The same holds when the gateway is not root and the profile is not `local`, because the
  folders could not be kept private from `bash`, and when `session_workspace_root` is not a direct child of the workspace.
- A path that resolves into another session's folder is refused by `read`, `write` and `edit`. A `/workspace` path that
  resolves outside the own folder is refused too. FRE-1875: so is every other absolute path in the workspace volume
  (`/app/agent_workspace/**`) that is outside the own folder, for example a project folder that `bash` made
  (`/app/agent_workspace/click-counter/x`) or the volume root itself, and so is each path there from a call with no session.
  The refusal says to use `/workspace/...`. The policy check in front of the permission step applies the same rule, so no
  approval card shows for such a path. This also covers a sessions root that someone moved. One exception, for `read` alone: the `run_python`
  scratch folder of the current trace (`<sandbox_scratch_root>/<trace-id>`, after links resolve), because `scratch_files` names
  its files by host path. Another trace's folder, the scratch root and every `write` or `edit` there are refused, and a call
  with no trace id has no scratch folder. Files that must last belong in `/workspace`. Other allowed paths (`/tmp`,
  `/app/telemetry`, the repository) are unchanged.
- The sessions root and each folder are mode 0700. A folder belongs to the sandbox user (uid 1000), so the `bash` child cannot
  enter it. On the `local` profile `bash` shares the gateway account, so the folder is private there only from other
  sessions' tools, not from `bash`; the tool descriptions say so. Use `run_python` to list or run the files. At start the workspace directory is root's and sticky (mode 1777),
  so `bash` (user `nobody`) cannot rename or replace the root-owned `sessions` and `sandbox` entries.
- A `run_python(network=true)` call gets no `/workspace`: a module that the model planted there would otherwise run with
  network access. That call starts in `/sandbox`, as before.
- `session_workspace_max_mb` (default 200) limits the folder: `write` and `edit` refuse growth past it, and a sandbox process
  cannot write one file larger than it, in `/workspace` or in `/sandbox`. `session_workspace_max_files` (default 20000)
  limits the number of entries. The size walk runs in a thread and stops at either limit; a folder whose walk stopped counts as
  full, so `write` (also in append mode) and `edit` refuse growth. A run can still add files up to its
  timeout, and its result then carries `workspace_over_limit`, also when the run timed out or ran out of memory.
- `session_workspace_retention_days` (default 14) removes a folder that no call used for that long. The last use is a marker
  per session in `sessions/.used/`, in the root-owned root and out of reach of the sandbox, so a changed folder time cannot
  keep a folder alive. The gateway sweeps once an hour and does not follow a link.
- The approval rules are unchanged: `run_python` runs without a card, and `run_python(network=true)` asks.
- The sandbox image (`seshat-sandbox-python:0.3`, no npm) has `unittest` and `pytest` (pinned, FRE-1867). Its entrypoint is
  `python -P -c`, so the working directory is not on `sys.path` (FRE-1866); a child process that the script starts is not
  affected, except in a `network=true` run, where `sandbox.py` sets `PYTHONSAFEPATH=1` so that a child Python process also
  ignores `/sandbox`. It also has the Node.js LTS `node` binary (FRE-1875), so a JavaScript test runs with
  `subprocess.run(['node', 'test.js'], cwd='/workspace')`
  from `run_python`. `bash` runs in the gateway, has no `/workspace`, and is not for build or test work.

---

## Tier 2: CLI Tools with SKILL.md Documentation

### When to use
- A mature CLI already exists and is the canonical interface (`gh`, `docker`, `git`, `curl`)
- The tool is called infrequently and subprocess overhead is acceptable
- The CLI handles auth, pagination, or complex state better than a raw HTTP client

### Pattern

A Tier 2 tool is documented by a skill in the Agent Skills format (ADR-0156 D1). The system
prompt lists every skill's name and description. When a task matches a skill, the model loads
the skill with `read_skill(name)` and runs the CLI with its shell tool. Nothing in the user's
message selects a skill (ADR-0156 D2).

**No Python wrapper code is needed.** The skill is the tool's interface.

### Skill folder
```
skills/<name>/
├── SKILL.md          ← frontmatter (name, description, metadata) + instructions
├── evals.yaml        ← at least 3 scenarios
├── scripts/          ← optional tested scripts; they ship in the gateway image
└── references/       ← optional detail, loaded with read_skill(name, path)
```

### Skill template
See `skills/SKILL_TEMPLATE.md`.

### Adding a Tier 2 tool
1. Create `skills/<name>/SKILL.md` and `evals.yaml` from the template.
2. Add `<name>` to the inventory in `tests/docs/test_skill_validator.py`.
3. Run `make test-file FILE=tests/docs/test_skill_validator.py`. The validator checks the
   format, and `tests/personal_agent/governance/test_skill_commands_permissions.py` checks
   that every command is allowed or a documented ask.

---

## Tier 3: MCP Tools (Reserved)

### When to use
MCP is **reserved** for integrations that genuinely cannot be Tier 1 or Tier 2:

- **Browser automation** — requires stateful browser protocol (Playwright/CDP)
- **Bidirectional streaming** — MCP's streaming model is needed
- **Complex multi-server orchestration** — an MCP gateway's routing is essential

### Constraints
- Every new MCP tool requires an ADR section justifying why Tier 1/2 is insufficient
- MCP tools must be added to `config/governance/tools.yaml` as `allowed_in_modes: []` initially
- Enable modes only after verifying the tool works with `mcp_gateway_enabled: true`
- **No MCP gateway runs, and no MCP server is enabled** (ADR-0156 D7.5). The MCP client code in
  `src/personal_agent/mcp/` is kept for a later server that ADR-0028 justifies (ADR-0156 D6.6). It is
  off: `mcp_gateway_enabled` is `false` by default, and the service start logs no MCP line.
- To start the client, set `AGENT_MCP_GATEWAY_ENABLED=true`, a launch command in
  `AGENT_MCP_GATEWAY_COMMAND` and the servers in `AGENT_MCP_GATEWAY_ENABLED_SERVERS` in `.env`
  (see `.env.example`). `docker/mcp/run-gateway.sh` is the cloud launcher, and it exits with an
  error while the server list is empty. `docker-compose.cloud.yml` sets none of these.
- `context7` and `sequentialthinking` were removed because they copied `get_library_docs` and the
  `sequential-thinking` skill
- The MCP client maps a result with `isError: true` onto the tool contract
  (`MCPToolError`, code `mcp_tool_error`, ADR-0156 D6.6)

### Governance entries without a server
- `config/governance/tools.yaml` still holds 22 `mcp_browser_*` entries (browser automation). No
  MCP server provides these tools today.

---

## Why This Model

### Token cost comparison (measured 2026-04-04)

| Integration type | Schema tokens injected per request | Context overhead |
|------------------|------------------------------------|-----------------|
| 13 MCP tools enabled | ~4,000–6,500 tokens | High |
| 10 native tools (post-migration) | ~1,200–1,800 tokens | Low |
| Savings per request | ~2,800–4,700 tokens | ~60–70% reduction |

MCP tools inject their full JSON schema into every request. Native tools use the same schema mechanism but expose only what the LLM needs. Fewer tools = smaller context = faster, cheaper inference.

### Other benefits
- **Zero subprocess overhead** — Tier 1 tools run in-process
- **No Docker dependency** — an MCP gateway needs the Docker daemon
- **Type-safe** — Pydantic tool definitions catch errors at registration time
- **Governance integration** — `ToolExecutionLayer` applies mode/rate limits uniformly
- **Testable** — httpx can be mocked; MCP required a live Docker container for integration tests

---

## Checklist for New Tools

**Who may hold the tool (FRE-2007).** Decide this for every new tool. Ask: can a second signed-in
user reach the text of another user with it (logs, captures, telemetry files, a database, the
network inside the stack)? If yes, set `closed_to_other_users=True` on the
`ToolDefinition`. While `gateway_auth_enabled` is true, the registry then lists it only in the
owner's turn, the execution layer refuses it for any other identity or for none (a helper too), and
the skill catalog of another identity leaves out every skill that needs it. While the gateway does
not check identities (dev, the eval stack), the tool stays open, so the eval stack measures the
production tool set. A tool for the owner's own accounts (the calendar, FRE-1747) uses `owner_only=True`
instead: it is closed to every turn but a verified owner's, authentication on or off. One predicate,
`owner_context.tool_is_hidden`, decides both. A tool of another identity needs no flag when it is
scoped by `ctx.user_id`.
`tests/personal_agent/tools/test_fre2007_second_user_tools.py` holds the table of all tools and fails
for a tool that is in neither set. An argument that only the owner may set (the network of
`run_python`) goes in `OWNER_ONLY_ARGUMENTS` (`owner_context.py`).

Before submitting a new tool:

- [ ] Justified the tier (Tier 1 vs 2 vs 3) in ADR or PR description
- [ ] For Tier 3: documented why Tier 1/2 is insufficient
- [ ] `ToolDefinition` has correct `risk_level`, `allowed_modes`, `timeout_seconds`
- [ ] Executor raises its own typed `ToolError` subclass with a declared code, and the
      definition sets `error_codes` (ADR-0156 D6); every raise line has a test
- [ ] Description has at least 3 sentences, when not to use it, and an example call (D6.5)
- [ ] Executor uses `from personal_agent.config import settings` (never `os.getenv`)
- [ ] Executor logs `started` / `completed` events with `trace_id`
- [ ] Registered in `register_mvp_tools()` in `tools/__init__.py`
- [ ] Governance entry added to `config/governance/tools.yaml`
- [ ] Unit tests written with mocked external calls
- [ ] `uv run mypy src/`, `uv run ruff check src/`, `uv run pytest` all pass
