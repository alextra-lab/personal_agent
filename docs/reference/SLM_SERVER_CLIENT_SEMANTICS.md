# SLM server — client semantics for Qwen3.6-35B and Qwen3.8-Flash-Next

> **Status (FRE-1970, 2026-12-23):** this document describes models that are not served now. Both left the catalog. Qwen4-35B-A3B was the served primary. Since FRE-2028 (2026-12-28) the bound primary is Muse Glimmer 1.5, and Qwen4 is the bound `sub_agent`.

> **Source:** measured by the slm_server session against a live server on 2026-09-03/04.
> llama.cpp build 10770 (pinned, PR #28243), MTP depth 1, temperature 0.
> Relayed to Seshat 2026-09-04. **Measurements, not inference** — do not re-derive them
> from configuration, and do not extend them to a model or build they were not taken on.

This is the client-side contract for the local SLM. Seshat's own catalog decisions that
follow from it are in the last section; everything above it is the server's behaviour.

## Model IDs

| Model ID | Port | State |
|---|---|---|
| `unsloth/qwen3.8-flash-next` | 8502 | **enabled** — 3 slots, ctx 262144 |
| `unsloth/qwen3.6-35-A3B` | 8502 | disabled (shares the port) |
| `unsloth/qwen3.6-35-A3B-subagent` | 8503 | disabled |

Only one of the two 8502 entries can run at a time. `/v1/models` lists enabled entries
only — so an id absent from that listing is not necessarily gone, it may be the other
half of a shared port.

## 1. Thinking control — one portable form

```json
{"chat_template_kwargs": {"enable_thinking": false}}
```

Identical on both models, and the only reasoning parameter that is safe to send.

- **It must be nested.** A top-level `enable_thinking` is inert on both. It worked on
  mtplx, so code ported from there loses the setting silently.
- Absent or `true` means thinking is on. Only an explicit `false` disables it.
- Client kwargs **merge** over the server's launch kwargs — sending one key leaves the
  others intact. Verified on both chat templates.

## 2. `reasoning_effort` — do not send it

| Value | Qwen3.6 | Flash-Next |
|---|---|---|
| `low` / `medium` / `xhigh` | silently ignored | works |
| `high` | silently ignored | silently rewritten to `xhigh` |
| `none` | silently ignored | accepted, **does not disable thinking** |
| `"default"`, `"minimal"`, anything else | silently ignored | **HTTP 500** |

The same request succeeds on one model and 500s on the other, and OpenAI's own
`reasoning_effort: "default"` is among the values that fail. Both the top-level field
and `chat_template_kwargs.reasoning_effort` reach the template, as does the Responses
shape `reasoning: {effort: ...}`; all three carry the same risk.

Effort is **pinned server-side to `medium`**. Leave it there. If a per-request override
is ever unavoidable, send only `low`, `medium` or `xhigh`, and only to Flash-Next.

Measured on Flash-Next, 600-word essay: `low` 89 reasoning tokens, `medium` 177,
`xhigh` 3032. The template default when the key is absent is `xhigh`, so the server-side
pin is doing real work — this is the lever on reasoning depth, and it lives on the server.

## 3. `max_tokens` — the empty-response trap

Reasoning shares the budget with the answer. If the budget runs out during reasoning,
`content` is **empty** and `finish_reason` is `length`. Not a partial answer — nothing.

- Omitting `max_tokens` is safe; the backend default is `--n-predict 49152`.
- A client value overrides that in both directions. There is no server cap; the real
  ceiling is the context window.
- Thinking on, **Qwen3.6**: use >= 4000 (see the cache-state defect below).
- Thinking on, **Flash-Next at `medium`**: about 1077 tokens for a 600-word answer.
- Thinking off: no floor problem — truncation degrades gracefully into usable text.
- Qwen4: a mode can declare `thinking_budget_tokens` to bound the reasoning, so the answer keeps
  the rest of `max_tokens` (FRE-1928; see the measurement below, after section 10).

Minimum reasoning spend even on trivial prompts:

| Model | "What is 2+2?" | "Capital of France?" |
|---|---|---|
| Qwen3.6 | 154 tokens | 143 |
| Flash-Next | 23 | 20 |

Qwen3.6 with `max_tokens: 32` returns empty. Flash-Next does not.

## 4. Response shape

`message.content` is the answer; `message.reasoning_content` is the reasoning, separate,
and empty or absent when thinking is off. Streaming delivers `delta.content` and
`delta.reasoning_content` as distinct fields — no tag parsing needed.

Time to first content on Flash-Next: 0.48 s thinking off, 4.53 s thinking on.

## 5. Tool calls

Work on both models, thinking on or off. `finish_reason: "tool_calls"`, arguments parse
as JSON. No special handling required.

## 6. Vision

Flash-Next is multimodal **and** MTP-accelerated at the same time: an image request
returned the correct answer with speculative decoding still active and decode speed
unchanged (41.5 vs 41.9 tok/s). Send images as `image_url` with a
`data:image/png;base64,...` URL.

Tested with one synthetic image only — validate against representative images before
relying on it.

## 7. Measured performance

Same binary, same prompts, temperature 0, MTP depth 1:

| Prompt | Qwen3.6 tokens / tok/s / wall | Flash-Next tokens / tok/s / wall |
|---|---|---|
| "What is 2+2?" | 158 / 86.9 / 1.97 s | 27 / 41.1 / **0.95 s** |
| "Capital of France?" | 153 / 77.1 / 2.09 s | 31 / 44.7 / **0.92 s** |
| Algebra word problem | 1585 / 81.8 / 19.57 s | 480 / 39.7 / **12.50 s** |
| 600-word essay | 2373 / 79.8 / **29.88 s** | 1104 / 37.2 / 29.99 s |

Two opposing effects: **per token Qwen3.6 is ~2.1x faster** (77-93 vs 36-45 tok/s), but
**per answer Flash-Next emits 2-6x fewer tokens**. Net — Flash-Next wins short prompts by
about 2x and ties on long-form. Agent-shaped traffic favours Flash-Next.

This is why turn wall-clock, not tok/s, is the screening metric for a local primary.

MTP depth (decode tok/s, 400 tokens, thinking off):

| Depth | Qwen3.6 | Flash-Next |
|---|---|---|
| off | 73.2 | 29.8 |
| **1** | **91.7** | **41.3** |
| 2 | 93.1 | 37.2 |
| 3 | 90.2 | 30.7 |

Depth 1 is the operating point; accept rates fall from 92% at depth 1 to 62% at depth 3.
Unsloth's README suggests depth 2 for Flash-Next — depth 1 measured better on this
hardware.

## 8. Known defects

**Qwen3.6 cache-state swing.** The identical request at temperature 0 returns either 1788
or 3330 reasoning tokens depending on which request preceded it. Repeating one request is
stable; an intervening different prompt flips it. This is why `max_tokens >= 4000` is
required with thinking on — the smaller branch fits in 2373 tokens, the larger needs 3846.
Observed on build 10621, not re-probed on 10770.

**Flash-Next 500s on an invalid `reasoning_effort`.** See section 2.

**Teardown assert in the pinned build.** `GGML_ASSERT([rsets->data count] == 0)` in
`ggml-metal-device.m` fires on process exit — after serving, not during inference. Likely
an artefact of the draft PR.

## 9. Client setup (litellm)

```python
litellm.completion(
    model="openai/unsloth/qwen3.8-flash-next",   # "openai/" prefix required
    api_base="http://127.0.0.1:8000/v1",          # MUST end in /v1, else 404
    api_key="none",
    messages=msgs,
    extra_body={"chat_template_kwargs": {"enable_thinking": False}},
)
```

Without `/v1` litellm posts to `/chat/completions` and the router returns 404.
`drop_params=True` does **not** strip `chat_template_kwargs` (verified). Both `extra_body`
and a direct `chat_template_kwargs=` kwarg work; prefer `extra_body`.

The thinking flag should never be defaulted at a call site. A caller that forgets it gets
2168 tokens and 24 s instead of 985 and 11 s, with no error to signal it.

## 10. Inert configuration — ignore these fields

`reasoning_parser` and `tool_call_parser` in the **server's** `models.yaml` are emitted
only for MLX backends. `llama-server` has no such flags (it has `--reasoning-format`), and
neither appears on the running command line. The value `"qwen3"` on the Flash-Next entry
is misleading — its architecture is `qwen4exp` — but changing it has no effect, and
`qwen4` is not a valid value for anything. Reasoning splitting is done by the chat
template, extracted from the GGUF itself.

## 11. Server-side facts the client should not re-derive

- 3 slots, `--kv-unified`. Each slot reports the full 262144 context; the cache is
  **pooled, not partitioned**, so a single request can use the whole window. Do not divide
  `--ctx-size` by `--parallel`.
- Flash-Next needs the pinned build. Homebrew's llama.cpp fails with
  `unknown model architecture: 'qwen4exp'`.
- Metal ceiling on this machine is 107.5 GB of 128 GB (84%). Flash-Next uses 68.9 GB.

---

## What this means for Seshat's catalog

Consequences for `config/models.yaml` and `config/model_roles.yaml`, derived from the
above rather than restating it.

**`enable_thinking` is the only working client lever, and we use it correctly.**
`llm_client/adapters.py` emits it nested under `chat_template_kwargs`. As of ADR-0141 T2
(FRE-1365) the local path dispatches through litellm, whose SDK flattens `extra_body`, so
the key arrives top-level on the wire as required. Before T2 it was wrapped one level too
deep and inert — the defect that ADR-0141 exists to fix.

**We must never send `reasoning_effort` to a local deployment, and two layers enforce it.**
FRE-1007's `reasoning_vocabulary_mismatch` finding rejects `reasoning_effort` on any
local-placement deployment. Section 2 shows that rejection is not merely tidy: an invalid
value returns HTTP 500 on Flash-Next. Verified 2026-09-04 — both local deployments resolve
with `reasoning_effort=None`. Since ADR-0145 D3a (FRE-1440) the client cannot send one
either: `llamacpp_qwen`'s accepted field set has no `reasoning_effort`, so a call site that
passes one raises `DialectParameterRejected` before dispatch.

**The one exception is `llamacpp_qwen4` (FRE-1804).** The Qwen4 template reads its effort from
`chat_template_kwargs.reasoning_effort` and answers HTTP 500 for any combination it does not
accept: an effort outside `xhigh`, `high`, `low`, `off`; thinking off with an effort; thinking on
with `off`. That dialect sends the whole control set on every request, in the two forms measured
on llama.cpp b13000: `{preserve_thinking: false, enable_thinking: true, reasoning_effort:
<xhigh|high|low>}` and `{preserve_thinking: false, enable_thinking: false}` with no effort key.
`declared_chat_template_kwargs` in `llm_client/litellm_client.py` builds the block, for the client
and for the generation probe. The catalog refuses a mode outside the two forms at load, and the
builder raises on one that skipped validation. A call-site `reasoning_effort` on the local branch
is never read. The server must start with no default effort for Qwen4.

**The second exception is `llamacpp_nemochonk` (FRE-1909).** Mistral 5 Nano Preview (NemoChonk)
has no `enable_thinking`. Its only control is `chat_template_kwargs.reasoning_effort`, with the
values `low`, `high` and `max`. The wire block is exactly `{"reasoning_effort": <value>}`: no
`enable_thinking` and no `preserve_thinking`. The dialect accepts no `top_k`, because
`ModeSpec.top_k` is at least 1 and the model wants 0, which the server flag `--top-k 0` sets.
`max` is valid in this dialect only; every other dialect keeps its own effort domain and refuses
it. The model has no off form, so the `worker` mode is effort `low`, not thinking off. The
`nemochonk` entry in `config/models.yaml` is a study entry for FRE-1903. The Mac router serves
the id `nemochonk` behind the same base URL as Qwen4, and no role binds it.

**The third exception is `splash_glimmer` (FRE-2020).** Muse Glimmer 1.5 (UD-IQ4_XS) runs on the
Splash server (1.9.2) of the owner's Mac, beside Qwen4, behind the same base URL. The server picks
the model by id. The wire form that was measured: `reasoning_effort` at the TOP level of the body
(`low`, `medium`, `high`), `temperature` 1.0, `top_p` 0.95, `top_k` 64, streaming, and every tool
definition with `"strict": true` (FRE-1971). The dialect sends none of the llama.cpp keys:
no `chat_template_kwargs`, `cache_prompt` (Splash caches by itself and ignores it), `return_progress`,
`min_p`, penalty or `preserve_thinking`. It accepts no penalty and no `min_p`, because Splash
documents that a penalty can make Glimmer write stray call tags and drop tool calls. The catalog
modes are `default` medium, `fast` low, `deep` high and `worker` low. The `muse-glimmer-1.5` entry
is the bound primary since FRE-2028 (2026-12-28, the first trial of the models baseline), and it
stays selectable. `sub_agent` binds `qwen4-35b-a3b` in `worker` mode, so the helpers and the writer of
the short versions of tool results run on Qwen4 whatever primary the owner picks. The picker offers the entry only while `/v1/models` of the server lists
`unsloth/muse-glimmer-1.5-ud-iq4-xs`. A call for a model that the server does not serve gets an HTTP 404,
which the client reports as "the model is not loaded on the model server".

*What Seshat must send back, from the chat template.* The Glimmer template renders the
`reasoning_content` (or `reasoning`) of EVERY assistant message, at every position, as a message
to `self`. It has no `preserve_thinking`, and no rule about the last user turn, so a new user
message never drops the reasoning of the earlier rounds (unlike the Qwen templates with
`preserve_thinking` off). The prompt of a later request is therefore byte-equal to the earlier one
when each assistant message carries the same `reasoning_content`, `content` and `tool_calls` in
every later request. The orchestrator keeps the `reasoning_content` of each round in the turn,
and the sent form of the stored exchanges (FRE-1990) keeps it across turns, with no key that
depends on the dialect. `tests/personal_agent/llm_client/test_glimmer_dialect.py` sends the messages of two real
orchestrator turns through the real client and compares the serialized wire messages. Four
things still move the prefix, and none is a defect of the replay:

* The template writes `Reasoning strength: N` (low 8, medium 32, high 256) into the system
  block, after the tools. A request in another mode, so another effort, prefills the whole history
  again (about 40 s for 15,000 tokens). Keep one effort for one conversation. A change of the
  Seshat effort level (Fast, Deep) is such a change, and `wire_start_hash` covers it.
* The system block holds `Current date` from the server clock at render time. The first request
  after midnight on the Mac misses the cache once, for every conversation.
* A result that the history evicts loses the reasoning of its call (FRE-1990); the bytes change
  once, at the eviction, and stay the same after it.
* A `web_search` call of an earlier turn that asked for `size` full shows no `size` to the model (FRE-2036,
  `session_history._render_exchange`); the stored message keeps it. Glimmer copies its older calls, so a
  `size="full"` in the history makes it ask for full again. A call with `size="brief"` keeps its stored text
  byte for byte, because Glimmer writes it often. The rule is a pure function of the stored text, so every later
  turn and the early read send the same bytes. A turn that asked for full sent that call with `size`, and the
  next request reads it without: the cache of the server holds up to that call and the text after it is read
  again, once. A turn with brief calls only has no such break.

**The client builds this block from the dialect, not from placement (ADR-0145 D3a,
FRE-1440).** `_dialect_params` in `llm_client/litellm_client.py` is the single builder for
both dispatch branches. The two branches keep their transport differences — streaming, the
split httpx timeout, the local error taxonomy — and share their parameter vocabulary. The
wire keys this section documents are unchanged by that migration, `repetition_penalty`
included: the config field is now named `repeat_penalty`, but correcting the wire name is
FRE-1438.

**`thinking_budget_tokens` was inert, and the gap it left is now closed (ADR-0145 D3a,
FRE-1439).** Probed against Flash-Next 2026-09-04 (recorded on FRE-1362): a declared
`thinking_budget: 256` left about 924 tokens of reasoning untouched. FRE-1430 F2
reproduced the same inertness independently and the field has been retired from the
catalog: it is no longer a config field at all. A thinking-**on** local deployment now
satisfies FRE-1007's guard by declaring `enable_thinking: true` on its mode — a real,
effective lever (FRE-1430 F16) — rather than the dead `thinking_budget_tokens` field this
section used to describe as the only option.

**`thinking_budget_tokens` works on the Qwen4 server (FRE-1928, 2026-12-22).** The paragraph above
is true of the old Flash-Next server and stays true of `llamacpp_qwen`: that dialect does not
accept the field. On the Qwen4 server (`qwen4-35b-a3b`) the request field ends the
reasoning at the given count and the model goes on to the answer. Probed with the real builder
prompt at effort `high`, `max_tokens` 3000 to 4500, one call each:

| `thinking_budget_tokens` | reasoning tokens | then |
|---|---|---|
| not sent | 2,964 (the whole 3,000 cap) | no answer at all |
| 300 | 299 | answer starts |
| 1000 | 994 | answer starts |
| 2048 | 2,021 | answer starts |

So the reasoning has its own hard bound, and the answer keeps the rest of `max_tokens`. The field is
a top-level request key, not a `chat_template_kwargs` key. `llamacpp_qwen4` modes may declare it as
`thinking_budget_tokens`; every other dialect refuses it at load. `reasoning_budget_tokens: 300`
gave 295 reasoning tokens as well. `reasoning_budget: 300` gave 52 and is not used.

**The artifact builder (FRE-1928).** The first live build on `qwen4-35b-a3b` in `default` mode (effort
high) used the whole 16,384-token limit: 37,843 characters of reasoning, and a page with no
`</html>`. The same builder prompt (about 1,900 prompt tokens, a short plan), one call per mode, limit
raised to 32,768 so that the natural size shows:

| Mode | Reasoning tokens | Page tokens | Time |
|---|---|---|---|
| `default` (effort high) | 12,149 | 12,097 | 387 s |
| `worker` (thinking off) | 0 | 9,677 | 139 s |
| `fast` (effort low) | 101 | 6,249 | 95 s |

The token columns count streamed chunks, one per token on this server (9,677 chunks against 9,684
completion tokens on the `worker` call). At the 16,384 limit the `default` call is cut off in the page. The `builder` mode (effort low and
`thinking_budget_tokens: 2048`) is the mode the artifact builder asks for
(`artifact_builder_mode` in `orchestrator/constraint_options.py`); a deployment without a `builder`
mode builds in its own default mode. A build that still stops at its limit logs
`artifact_draft_output_cap_hit` with `reasoning_chars`, `content_chars`, `finish_reason` and `cause`,
and fails as `malformed_html` with the cause in the message.

**The `max_tokens >= 4000` floor belongs to Qwen3.6, not to Flash-Next.**
Flash-Next needs about 1077 tokens for a 600-word answer at `medium` and spends 20-23
tokens of reasoning on trivial prompts, against Qwen3.6's 143-154. The entry `qwen4-35b-a3b` sets
`max_tokens: 16384` (`config/models.yaml`). The instruct entry was deleted
(FRE-1445), and a non-thinking preset replaced it, where section 3 says there is no floor problem. Both are safe. Anyone
citing "4000" against the current model is quoting a retired one.

**Context is pooled across concurrent requests.** Section 11 is why `context_length` is 131072 on
both flash-next entries (FRE-1427, down from 262144) and not `262144 / 3`. The model's native window is 262144. The binding constraint is aggregate KV across
concurrent requests, which a per-deployment integer cannot express.

## The prompt start and the warm-up (FRE-1815)

Measured on 2026-12-05 on Qwen4-35B-A3B (build b13000, read from `system_fingerprint`): prefill takes
about 1 ms per token, and a cold Fast turn of about 12,400 tokens spends 12 s on it. A warm turn
reads only its new tail and takes about 2 s. The cache is cold for the first turn at an effort level,
because the Qwen4 template writes the effort early, so each level has its own prompt start. It is
also cold after a deploy that changes the prompt or the tools. A slot of the server does not expire
with time, so a session that has turns keeps its cache while the server keeps its slot.

What the gateway sends first is the tool definitions and then the static system prompt. Nothing in
that part belongs to one session. Memory, the date and the recalled items ride the user turn. The one
per-session element was a revealed skill tool: it sat in the middle of the tool array and moved every
tool after it. It now follows the base tools (`orchestrator/prompt_prefix.py`). The
`prompt_static_prefix_hash` covers the system prompt only, not the tools, so it cannot show this.
`wire_start_hash` (FRE-1955) can: see the next section.

When a page attaches to a session, or a session changes its effort level, the gateway sends one
prefill-only request (`max_tokens` 1) with the prompt start of that level
(`orchestrator/prefix_warmup.py`). The request is built by the same builders as a turn. An attach of
a session that already has turns sends nothing on llama.cpp: that session holds its own slot with its
history, and a warm-up would match the slot and cut the history. (On Splash it reads the conversation:
see the section on the early read below.) A level change is still warmed. It is skipped
for a cloud primary, while any call runs on the deployment, when a turn or a warm-up used the same
deployment and mode within `AGENT_PREFIX_WARMUP_WINDOW_MINUTES`, and when as many other sessions are
active as the deployment has slots. A real user-facing call cancels a running warm-up. It takes no
concurrency slot and emits no `model_call_completed`; its events are `prefix_warmup_started`,
`prefix_warmup_completed` (with `input_tokens` and `cache_read_tokens`), `prefix_warmup_skipped` and
`prefix_warmup_failed`. Turn it off with `AGENT_PREFIX_WARMUP_ENABLED=false`.

Why the slot rule: llama.cpp gives a request to the idle slot with the longest common prefix (above
`--slot-prompt-similarity`), else to the least recently used idle slot. This is from memory of the
server source and was not checked on b13000. A warm-up with the start that an active session holds would land in
that slot, and a hybrid model cannot keep its state past the cut. So a prompt start that was used in
the window is never warmed again. This is the gateway's estimate of the server's cache, not a reading
of it, and the server's `--parallel`, `--cache-ram` and `--cache-idle-slots` settings are the owner's.

## The early read of a conversation on Splash (FRE-2033)

Glimmer on Splash reads new text at 300 to 400 tokens per second, so a conversation of 60,000
tokens that the server no longer holds takes 150 s or more before the first token. Splash caches
by content (the longest common prefix), not by slot; a read of text that is cached costs about
0.3 s (measured on 1.9.2). The gateway therefore reads the conversation before the next question
(`orchestrator/early_read.py`). It does so for the `splash_glimmer` dialect only. The llama.cpp rules
above stay for the other dialects.

**When.** (a) `after_answer`: after an answer ended, once the writer of the short versions and the
fact check of that turn ended (each wait has the bound `_AFTER_ANSWER_WAIT_S` of 300 s, and the jobs
are never cancelled by it; with the fact check off, nothing is waited for). (b) `open_history`: a page
attaches to a session that has turns. The read does not guess whether the cache is cold. A limit
against repeats serves the open: one read for each session at a time, none for
`AGENT_PREFIX_WARMUP_WINDOW_MINUTES` after the last one, and a new answer always allows a new read.
A paid primary, a llama.cpp primary, a probe user, a probe turn and a turn that ended with an error
send nothing.

**What.** The request holds the history exactly as the next turn builds it, then one short user
message (`ready`) where the question will stand. It uses the functions of the turn:
`_history_for_orchestrator` (with an empty question, so the removal limit is the one of a turn that
searches the removed results; the load stores the marks of the results that it removes, in one
transaction, so a turn never sees half a change), `history_with_turn_notes` and `stamp_replayed_turns`
(the two steps of `step_init`), `_build_start` with the tools that the session revealed, the role fixer,
and the one builder of the local wire request. `tests/personal_agent/orchestrator/test_fre2033_early_read_bytes.py`
sends the early read and the next real turn through the real client and compares every wire message
before the new user message, whole, for plain history, several calls in a round, notes, a history over
the limit (with the search on and off), short versions and a revealed tool. The request also carries
`priority: background` in the body (the router accepts `foreground`, `normal` and `background`, and
answers HTTP 400 for another value); no other request carries it. It is `max_tokens` 1, takes no
concurrency slot, and emits no `model_call_completed`, no cost row and no turn row. The events are the
`prefix_warmup_*` ones with `trigger` `after_answer` or `open_history`; `prefix_warmup_completed` carries
`input_tokens` and `cache_read_tokens`. No text of the conversation is logged.

**A question wins.** Every turn calls `note_turn_start`: a read that still waits or builds is cancelled
at once, and a read that finds a newer turn is not sent. A read that was sent runs until the primary
call of the turn cancels it (`PrefixWarmState.cancel_warmups`, in `_respond_local`). The stop stays at
the primary call, not at the start of the turn, because the read helps while the turn prepares. A
cancelled read keeps the parts that the server finished, in steps of 4,096 tokens. Without the stop a
question beside a running read is slow (measured). A call in flight (a job of the memory) delays the
read, with the bound of 240 s, and does not end it. The timeout of the request is
`AGENT_PREFIX_WARMUP_TIMEOUT_SECONDS`, 300 s since FRE-2033: 70,000 tokens at 300 tokens per second
take about 240 s.

**What can still make the next turn differ from the read** (the read is then less useful, never
wrong):

* The first call of a turn can compact or evict replayed results inside the turn when the history and
  the new message are large. The read skips when the compaction trigger would fire with a margin of
  2,000 tokens (`skipped_compaction_expected`); the margin is an estimate, so it is not proved.
* The read is skipped when the last stored row is not an assistant row, because the role fixer would
  merge the question into it.
* A probe turn sends another tool list; it is not read.
* The gateway path of a turn does not reach `apply_context_window` or the frozen reset, so the read
  does not reproduce them either.
* A writer of short versions that ends after the bound changes bytes only at an eviction, and the read
  has marked the eviction first (the guard of `add_short_version`).
* The `Current date` line of the system block comes from the server clock: the first request after
  midnight misses once.
* An `effort_change` of a session with history still reads only the static start (the caller passes no
  `has_history`).
* Not proved offline: that the router honours `priority` in the body as measured; that a read of
  70,000 tokens finishes inside the tunnel; whether a request with no `X-Session-Id` header changes
  anything on Splash; the share of cached history tokens of a live turn after a read (the check after
  a deploy: the `cache_read_tokens` of the first `model_call_completed` after a read is at least 90%
  of its `input_tokens` minus the new message).

## The hosted fallback while the Mac is down (FRE-2048)

`muse-glimmer-1.5` and `qwen4-35b-a3b` each declare `fallback:` in `config/models.yaml`: the key of
their Nextbit entry. A role binding in `config/model_roles.yaml` may carry `fallback: true`. Only `primary`
and `sub_agent` do. The four roles that read whole conversations (`compressor`, `session_summary`,
`entity_extraction`, `captains_log`) do not, and the fact check is not part of it (Nextbit answers 404
on `/v1/systemone`).

* **The signal: a confirmed `down`.** `verdict_is_confirmed_down()` (`observability/slm_health/cache.py`): a
  stored `down`, and the last TWO consecutive observations said `down`. One failed probe is often one slow
  answer: on the stored probes of 2026-12-02 to 2027-01-01, 14 of 33 runs of `down` were one single failed probe
  (mostly "timeout after 3.0s") with an `up` at the next probe. So one `down` sends no text to a paid provider.
  * An observation is a probe or a real call. A failed call and then a failed probe count as two. The retries of
    one call share a trace id and count once. The same observation written twice, and an older one, do not count.
  * A probe `down` over a call-written `down` is not stored (the call's provenance stays), but it counts.
  * Any observation that clears the `down` (the rule of `_clears_down`: a completed call, or a probe whose
    generation check worked) resets the count. A liveness-only `up` over a call-written `down` clears nothing, so
    it resets nothing.
  * `verdict_is_down()` keeps its meaning (a stored `down`, from the first one) for its other readers: the
    provider-health check of the Mac, the 60 s probe interval after a `down`, and the health hint.
  * An empty slot (the first minutes after a start), an `up`, a `degraded` and an expired verdict all mean "no
    fallback". Today only the probe writes the verdict (no call publishes one yet), so in practice the two
    observations are two probes.
  * **Time to the switch.** The probe runs every 60 s (`slm_health_probe_interval_seconds`, 60 since
    2027-01-02, was 300) and every 60 s after a `down` too. The lifecycle loop ticks every 60 s and sleeps
    before its first tick. With the Mac down at a gateway start: the first probe at about 60 s, the second at
    about 120 s, so the switch comes at about 2 minutes after the start. With the Mac failing while the
    gateway runs: the first failed probe comes within 60 to 65 s (about 30 s usual), the second 60 s later, so the
    switch comes at about 90 s usual and 130 s at most (each failed probe takes up to 3 s to time out), plus the
    time of any long job in the same tick. The thinking canary, when enabled, keeps its own rate of 300 s.
  The scheduled probe and the thinking canary read the bound Mac entry by key and never fall back.
* **The credential.** The fallback needs the credential of its provider (`ProviderDefinition.has_credential`, the
  same test as `is_provider_available` for a cloud provider; no network call). Without `AGENT_NEXTBIT_API_KEY` the
  local key stays, in dispatch, in the picker list and in the picker mark: one function,
  `active_fallback_target`, answers for all three.
* **The switch.** One place: `resolve_role_route` in `config/model_loader.py` (`resolve_role_target` wraps it).
  It replaces the resolved KEY, so the whole Nextbit entry answers: dialect, modes, limits, prices, placement
  and cost gate. The role's mode and budget then apply to that entry, so the mode of the turn stays (the mode names
  are the same on both sides) and the `max_timeout` of 180 s lowers the 600 s of `sub_agent`. The early read, the
  warm-up (it skips a hosted deployment), the context length, the vision check, the stored attribution and the cost row all
  resolve through it, so they name the deployment that answers. `get_llm_client_for_key` never falls back: it has
  no role, and the lane `main_inference` is shared by `primary` and `compressor`, so neither is a permission.
* **Readers that must not follow the fallback.** `resolve_role_target(..., allow_fallback=False)` reads the bound
  entry. The time limit of a page build (`tools/artifact_tools.py::_draft_timeout_s`) uses it: the 180 s of the
  hosted entry must not cut a build that the artifact builder writes. The health hint of a failed call
  (`_with_slm_health_hint`) is skipped when the deployment that answered is not local: an error of Nextbit is
  not an error of the Mac.
* **One reading per turn.** `pin_turn_fallback()` (`config/selection.py`) reads the confirmed verdict once where a turn sets
  its selection (`service/app.py`). A flip during the turn changes the next turn, not the rest of this one.
  Sub-agent tasks inherit the value. Outside a turn the live verdict applies, so the next call after an `up` uses
  the Mac again, with no restart. The stored selection stays the Mac key.
* **The log.** Each switched call logs `model_fallback_call` (`from_deployment`, `to_deployment`, `role`,
  `trace_id`). The cost row and the stored turn name the Nextbit provider and model id.
* **The picker.** While the confirmed verdict is down, a local model with a usable fallback (role permission, key,
  credential, available provider, listed model) stays in the candidates, and its view carries `in_fallback: true` and
  `fallback_provider`. The PWA draws the orange ringed dot and the text "Nextbit fallback" from that field.
* **Known limits.** A fallback turn reads a window of 1,048,576 tokens, so the compaction that is sized to the
  Mac's 131,072 tokens does not fire, and a long session can send more than that at a cost. Calls cost money on the lane
  `main_inference`; a refused call shows the normal budget message. `muse-glimmer-1.5-nextbit` and
  `qwen4-35b-nextbit` have no vision: an image goes to the `vision` role as for any model without vision.
  The writer of short tool results starts only for a local primary, so it does not run in fallback.

## References

slm_server session measurements, 2026-09-03/04 · ADR-0141 (one dispatch path) ·
FRE-1365 (the cutover that made `enable_thinking` reach the wire) · FRE-1007 (the
reasoning-declaration guard) · FRE-1362 (the `thinking_budget` probe verdict) ·
FRE-1363 (the model A/B this data largely pre-answers)

### The warm-up at gateway start, and `wire_start_hash` (FRE-1955)

The attach rule above never fired in production: 886 attaches were skipped with
`session_has_history`. FRE-1952 found that 16 of 29 cold first calls came from our own deploys: each
changed the system prompt or a tool text, and the next question of the owner paid the full read of
about 15 s.

**The hash.** `wire_start_hash` is on every local `model_call_completed`. It covers the built wire
request up to the first user message: the deployment, the messages before the first user message
(the system prompt), the tool definitions in their order, and `chat_template_kwargs` (the effort
level). It does not cover the user message, the history or the sampler values. A turn and the warm-up
build the request with one function (`LiteLLMClient._build_local_request`) and hash it with one
function (`derive_wire_start_hash`), so they cannot drift. `prompt_static_prefix_hash` is unchanged.
The Elasticsearch template maps the new field as `keyword`. A template applies to a new monthly index
only, so until then the field is dynamically mapped.

**The check.** Twenty seconds after the gateway has started, a background task builds the start of
the owner's Standard level (the owner's operator stanza, the owner's tool list, the binding default
primary) and compares its hash with the record `telemetry/prefix_start_record.json`. The file lies
on the volume that the gateway mounts over `/app/telemetry`, so it survives a rebuild. Equal: nothing
is sent. Different: one prefill-only request. No record: the hash is recorded and nothing is sent.
The record holds the last hash that a start-up warm-up completed or that an owner's real call
confirmed. A real call confirms only a start that equals the one that the check computed, so a probe
turn, a turn with a revealed tool and the turn of another user never write the record.

**Why it cannot cut the slot of a live chat.** The warm-up is sent only when the new start N differs
from the last confirmed start O. The model is hybrid, so the server restores a state only at a
checkpoint, and its checkpoints sit at user messages and near the end of the prompt, all after the
end of O. N and O differ before the end of O, so no old slot gives a request that begins with N
anything to reuse, and every request of this version begins with N. When N equals O, the warm-up
would match the live slots, so it is not sent. `test_fre1955_startup_warmup.py` pins both halves.

**Rules.** The flag `AGENT_PREFIX_WARMUP_ENABLED`, a local primary and the native tool strategy
still apply; it never runs in a test or in the eval stack (`AGENT_DEPLOYMENT_PROFILE=eval`). It
skips when a call is in flight, takes no concurrency slot, and a real call cancels it. It reads only
the Standard level: in the 30 days to 2026-12-23 the owner started 574 Standard, 21 Deep and 6 Fast
sessions. Each more level costs one read of about 15 s and one saved state of about 23 for each deploy
that changes the start. If the Mac is off, the read fails once (one `prefix_warmup_failed` warning,
trigger `startup`, with `retry_in_s`), and the check tries once more 5 minutes later; the failure of
that try is a debug line. There is no loop. A real call that succeeds confirms the start in the record
only after it has finished, so a failed call never does. Events carry `trigger: startup`.
`prefix_warmup_started`, `prefix_warmup_completed` and `prefix_warmup_skipped` carry
`wire_start_hash`, and a skip or a failure also carries `recorded_start_hash` when the record held
one. `prefix_warmup_skipped` names the reason (`start_unchanged`, `start_recorded`, `no_owner`,
`identity_unavailable`, `eval_stack`, and the older ones). The live check after a deploy that changes
the start: the `wire_start_hash` of `prefix_warmup_completed` equals the `wire_start_hash` of the
owner's first `model_call_completed` (the deployment of the bound primary, mode `default`), and that call has a
large `cache_read_tokens`.
