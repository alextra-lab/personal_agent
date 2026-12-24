# LLM Client

Unified LLM dispatch layer for local and cloud model calls (ADR-0141). Every
call — local (the model server on the Mac, via the SLM tunnel) and cloud (Anthropic, OpenAI,
OVH) — dispatches through `LiteLLMClient` / `litellm.acompletion()`. There is
one client class, not one per placement.

## Responsibilities

- Single dispatch path for every provider and placement
- Egress guard on every outbound call (ADR-0132)
- Cost-gate reservation for cloud placement; skipped for local (self-hosted, free)
- Process-wide inference concurrency control (ADR-0029/ADR-0141 D3)
- Emit telemetry for all LLM calls
- Handle retries and error recovery

## Structure

```
llm_client/
├── __init__.py          # Public exports
├── factory.py            # get_llm_client() / get_llm_client_for_key() — the construction door
├── litellm_client.py      # LiteLLMClient — the one dispatch class, both placements
├── concurrency.py         # InferenceConcurrencyController + process-wide singleton
├── inflight.py            # In-flight local-call registry: dispatch + last-byte stamps (FRE-1433, ADR-0144 D4)
├── adapters.py            # Response/request adapters
├── history_sanitiser.py   # tool_call/tool_result consistency before dispatch
├── prompt_identity.py     # Prompt identity derivation (ADR-0078)
├── cost_tracker.py        # Cost/telemetry recording
├── cost_estimator.py      # Pre-call cost estimation
├── models.py              # Model/provider configuration types
├── telemetry.py           # Canonical model_call_started/completed emit helpers
└── types.py                # Response types, ModelRole, error taxonomy
```

## Usage

### Standard LLM Calls

```python
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.types import ModelRole
from personal_agent.telemetry.trace import TraceContext

client = get_llm_client(role_name="primary")  # resolves placement + endpoint from the catalog
trace_ctx = TraceContext.new_trace()

response = await client.respond(
    role=ModelRole.PRIMARY,
    messages=[{"role": "user", "content": "Analyze this task: ..."}],
    trace_ctx=trace_ctx,
)
```

Use `get_llm_client(role_name=...)` for a factory role name resolved through
the current selection + binding (`config/model_roles.yaml`). Use
`get_llm_client_for_key(model_key, budget_role=...)` for a **trusted-config**
key already resolved elsewhere (it skips the user-selection guardrail and
fails loudly on an unknown key).

### Structured Outputs (ADR-0010)

A structured answer is one `respond` call with a Pydantic model behind it, validated after the
call. There is no library beside the client (DSPy was removed in FRE-1938). Three request forms:

- **A forced tool** whose `parameters` are `Model.model_json_schema()`. Every dialect accepts a
  tool. A deployment that refuses a forced `tool_choice` gets `"auto"` with the same tool
  (`forced_tool.can_force_tool`). `session_summary` uses this form.
- **`response_format`** with a JSON schema, for the dialects in `LANDING_ACCEPTS_JSON_SCHEMA`
  (`models.py`). The planner and the worker report use this form.
- **Marked text sections** parsed into a Pydantic model, for a thinking model that must write
  long prose fields. The Captain's Log reflection uses this form (`captains_log/reflection_output.py`):
  a forced tool or a schema made the model fill the form carelessly (FRE-1938).

Read the answer from `response["tool_calls"][0]["arguments"]` (or `content`), validate it with
`Model.model_validate_json`, and treat a failure as a failed call. A reply with
`finish_reason == "length"` is cut off: thinking counts toward `max_tokens`.

## Placement (ADR-0141)

Placement decides parameter shape and cost-gate applicability, not which
client class handles the call:

| | Local | Cloud |
|---|---|---|
| Dispatch | litellm's OpenAI-compatible route (`openai/{model_id}`, `api_base` set) | litellm's native provider route |
| Sampler params | catalog values flattened onto the wire via `extra_body` | provider-native kwargs |
| `max_tokens` | omit-means-unbounded if the catalog declares none (D5) | `or 8192` default applies |
| Cost gate | skipped — self-hosted, free | reserve/commit/refund (ADR-0065) |
| Concurrency | process-wide controller, GPU sub-limit | process-wide controller, cloud safety-valve ceiling |

The catalog/telemetry provider name (`slm_local`) and the litellm dispatch
prefix (`openai/`) are different things — the prefix never leaves the client.

A local request sends every tool as `function.strict: true` (FRE-1971). Splash holds a model to
the declared field names only for a strict tool; llama.cpp ignores the key and renders the same
prompt. `_build_local_request` sets it on copies, so a turn, a sub-agent, the session summary
and the prefix warm-up send the same start, and `wire_start_hash` covers the strict form. A cloud
request never gets it: the paid providers have their own rules for strict schemas. The tool
schemas stay as they are. Splash forces only the `required` fields, in the order of
`properties`, and can leave out an optional one.

## Egress Guard (ADR-0132 D2)

Every dispatch route is guarded: a pre-dispatch check
(`check_egress_or_raise`, raises `EgressBlockedError` directly) plus a
per-route injected hook (`AsyncOpenAI(http_client=create_guarded_http_client())`
on the OpenAI-SDK route). See `tests/personal_agent/llm_client/test_local_via_litellm.py::TestEgressGuardOnTheLocalRoute`
and `tests/test_security/test_egress_seams.py::TestLlmClientSeam` for the
seeded-negative proofs.

## Retries

```python
MAX_RETRIES = 3

for attempt in range(MAX_RETRIES):
    try:
        response = await client.respond(role=role, messages=messages, trace_ctx=trace_ctx)
        break
    except LLMClientError as e:
        if attempt < MAX_RETRIES - 1:
            wait_time = 2 ** attempt
            await asyncio.sleep(wait_time)
        else:
            raise
```

`max_retries` is also accepted directly by `respond()` — most producers pass
it explicitly rather than looping themselves.

On the local path, litellm retries a failure that happens before the response
starts and never one that happens while the stream is read. A tunnel drop is the
second kind. When `max_retries >= 1`, `_respond_local` sends the same request once
more after a connection reset or an incomplete body during the stream (FRE-1602).
`max_retries=0` means exactly one request.

## Telemetry

Canonical `model_call_started` / `model_call_completed` events are emitted by
the client itself (`telemetry.py`), not by callers — see
`emit_model_call_started` / `emit_model_call_completed`.

`model_call_completed` names the engine that answered (FRE-1588). `system_fingerprint`
is the build the response reported. `response_model` is the model name the response
reported. The event's own `model` is the requested name, and cost rows join on it.
Each engine field is `null` when the response reported nothing. Configuration never
fills them.

A retried local call emits `model_call_retried` (warning) with `error_shape` and
`attempt`. `model_call_completed` carries `attempts`: 1 for a clean call, 2 after a
retry. The first attempt does not emit `model_call_error`. Only the final failure does.

Limit: on the local (streamed) path `response_model` is always `null`. litellm
replaces each streamed chunk's `model` with the requested model, so the engine's
value cannot be observed. Do not "fix" this by reading the chunk `model`. That value
is configuration.

`inference_server` (FRE-1972) names the server that the provider entry expects
(`providers.<name>.server` in `config/models.yaml`: `llama.cpp` or `splash`). It is
configuration, so it is a field of its own beside the reported `system_fingerprint`.
The one never fills the other. A local provider with a server that is not named stays
`null`. When the report names the other server (`b<number>-<hash>` is llama.cpp,
`splash-<version>-<hash>` is Splash), the emit adds one `inference_server_mismatch`
warning (`llm_client/inference_server.py`). A missing report, or one in a form that
no server uses, is unknown and gives no warning. The provider key stays `slm_local`:
stored data and cost rows use it. A second local server at the same time is a second
provider entry (FRE-1972 part 4, not built).

Caution for a new cloud provider: litellm pre-sets a non-streamed response `model` to
`<provider>/<requested model>` for any OpenAI-SDK-route provider other than `openai`
(`litellm/llms/openai/openai.py`). If the response omits `model`, `response_model`
would then hold configuration. Check this before a new provider joins
`_OPENAI_SDK_ROUTE_PROVIDERS`.

## Config

- Local endpoint: the deployment's declared `endpoint`, or the provider's
  `base_url` (`config/models.yaml`) — no default (ADR-0132 D4)
- Cloud credentials: the provider's declared `auth_env` (`config/models.yaml`),
  resolved from settings — never passed manually per call

## Dependencies

- `litellm`: unified dispatch to every provider
- `openai`: SDK used on the OpenAI-compatible route (local + `openai` cloud)
- `telemetry`: Logging
- `pydantic`: Response validation

## Background role failure alert (FRE-1292)

`LiteLLMClient.respond` carries `@counts_role_outcome` (`role_failure_alerts.py`). It counts one outcome
per call, on the local and the cloud path. After 3 failures in a row of one background role
(`WATCHED_ROLES`) the owner gets one ntfy message. A success re-arms it. A cancel, a cost-gate refusal
and an inference slot timeout do not count. The message holds the role, the model, the error class
chain and the HTTP status, never an error text. A call that bypasses `respond` does not count.

## Search

```bash
rg -n "get_llm_client|LiteLLMClient" src/
rg -n "LLMClientError" src/
```

## Critical

- Timeout handling — LLM calls can be slow; the role timeout is a
  **generation** budget, not a connect/write/pool one (see `litellm_client.py`)
- **Never send secrets/PII** in prompts
- Never call `litellm.acompletion()`/`litellm.completion()` outside this
  package (ast-grep tombstone, ADR-0141 AC-6) — dispatch through the factory
  or `LiteLLMClient` directly

## Testing

- `tests/personal_agent/llm_client/test_local_via_litellm.py` — local-placement
  dispatch parity, through the real litellm path (transport-level mocking only)
- `tests/personal_agent/llm_client/test_litellm_*.py` — cloud-placement dispatch,
  egress guard, cost-gate wiring
- Mock at the `litellm.acompletion` boundary, or the transport
  (`httpx.AsyncHTTPTransport.handle_async_request`) for wire-shape assertions
- Test error handling (timeout, connection refused, 5xx)
- Test retry logic

## Pre-PR

```bash
pytest tests/personal_agent/llm_client/ tests/test_llm_client/ -v
mypy src/personal_agent/llm_client/
ruff check src/personal_agent/llm_client/
```
