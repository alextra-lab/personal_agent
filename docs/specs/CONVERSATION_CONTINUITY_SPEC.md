# Conversation Continuity Spec

**Date**: 2026-02-22
**Status**: Implemented (orchestrator path since 2026-03-xx). Orchestrator path: `context_window.py` implements token-aware truncation with LLM-based rolling summarization (ADR-0038); evicted turns compressed by `context_compressor.py`; structured context assembly via `state_document.py`. The standalone cloud gateway path (`gateway/chat_api.py`, extended by FRE-235, 2026-04-26) was retired by FRE-1261 (2026-08-15) — no deployment served that router. PWA surfaces cross-device resume via `GET /api/v1/sessions/{id}/messages` hydration on mount and permanent `/c/{sessionId}` URLs. See `CONTEXT_INTELLIGENCE_SPEC.md` Phase 4 for context-window details; see FRE-235 plan at `plans/let-s-analyze-and-wisely-stateless-tome.md` for the retired cloud-path design (historical).
**Phase**: 2.6 Conversational Agent MVP
**Related**: ADR-0018 (Seshat), Architecture Assessment 2026-02-22, `CLI_SERVICE_CLIENT_SPEC.md`

---

## Purpose

Enable true multi-turn conversations through the Personal Agent service. Today the service persists messages in PostgreSQL but creates a fresh in-memory orchestrator per request, so the model never sees prior turns. This is the **foundational gap** blocking the project's core thesis: a collaborator that gains knowledge along the journey.

Without conversation continuity:
- The agent cannot reference what was discussed earlier in the same session.
- The Captain's Log reflects on isolated single-turn traces, not rich conversations.
- The memory graph (Neo4j) receives shallow, disconnected conversation nodes.
- Seshat (ADR-0018) would curate an impoverished knowledge base.

**Conversation continuity is not a feature — it is the prerequisite for the entire memory and learning architecture.**

---

## Scope

### In Scope

1. **Session hydration**: Load conversation history from PostgreSQL into the orchestrator's in-memory session before each request.
2. **Context window management**: Prevent prompt overflow by applying a message budget (token-aware truncation with optional summarization).
3. **Session-scoped orchestrator**: Reuse or properly initialize the orchestrator so it has the session's full message history available to `step_init`.
4. **Configuration**: New settings for max conversation tokens, summarization toggle, and message retention window.
5. **Observability**: Log context window usage (messages loaded, tokens used, messages truncated) per request.

### Out of Scope

- Conversation summarization via LLM (deferred to Seshat; use simple truncation for MVP).
- Cross-session context (handled by memory graph / Seshat).
- Session expiration or archival policies (future).
- Changes to the CLI service client script (separate spec, `CLI_SERVICE_CLIENT_SPEC.md`).

---

## Design

### 1) Session hydration in `/chat` handler

**File**: `src/personal_agent/service/app.py`

The `/chat` endpoint currently creates a new `Orchestrator()` per request and creates an empty in-memory session. The fix: after creating the orchestrator session, load the DB session's message history into it.

```python
# After creating orchestrator session (line ~275-277):
session_manager.create_session(
    Mode.NORMAL, Channel.CHAT, session_id=str(session.session_id)
)

# NEW: Hydrate from DB — load prior messages into orchestrator session
db_messages = session.messages or []
if db_messages:
    session_manager.update_session(
        str(session.session_id), messages=db_messages
    )
```

This is the critical change. Once the in-memory session has messages, `step_init` (line 776-778 of `executor.py`) already does `ctx.messages = list(session.messages)`, so the LLM will see the full conversation history.

**Important**: The current user message is appended to the DB *before* the orchestrator call (line 259). So `db_messages` already includes the current user message. However, `step_init` also appends the user message (line 781). To avoid duplication, either:
- (a) Load DB messages **excluding** the just-appended current message, or
- (b) Load DB messages **before** the `append_message` call, or
- (c) Skip the `step_init` append when messages are pre-loaded.

**Recommended**: Option (b) — load DB messages before appending the current user message. This keeps `step_init` logic unchanged.

### 2) Context window management

**File**: `src/personal_agent/orchestrator/context_window.py` (new)

As conversations grow, the full message history will exceed the model's context window. Apply a **token budget** to the conversation history before sending to the LLM.

Strategy (MVP — no LLM summarization):

1. Reserve tokens for system prompt (~500), tools (~2000), and response (~2000).
2. Remaining budget = model context window - reserved tokens.
3. Always keep the **first message** (system prompt / session opener) and the **last N messages** (recent context).
4. If history exceeds budget, truncate from the middle (oldest non-system messages first).
5. Insert a `[Earlier messages truncated]` marker so the model knows context was trimmed.

```python
def apply_context_window(
    messages: list[dict[str, Any]],
    max_tokens: int,
    reserved_tokens: int = 4500,
) -> list[dict[str, Any]]:
    """Trim conversation history to fit within token budget.

    Keeps first message (system/opener) and most recent messages.
    Truncates from the middle when history exceeds budget.

    Args:
        messages: Full message history (OpenAI format).
        max_tokens: Model's total context window size.
        reserved_tokens: Tokens reserved for system prompt, tools, response.

    Returns:
        Trimmed message list that fits within budget.
    """
```

Token counting: Use a simple heuristic (chars / 4) for MVP. Can upgrade to tiktoken or model-specific tokenizer later.

### 3) Configuration

**File**: `src/personal_agent/config/settings.py`

New fields on `AppConfig`:

```python
# Conversation continuity
conversation_max_history_messages: int = Field(
    default=10,
    ge=1,
    description="Maximum number of messages to load from DB into orchestrator session",
)
context_window_max_tokens: int = Field(
    default=2048,
    ge=500,
    description="Token budget for conversation history in LLM prompt (excluding system prompt and tools)",
)
conversation_context_strategy: str = Field(
    default="truncate",
    description="Context window strategy: 'truncate' (drop oldest) or 'summarize' (future: LLM summary)",
)
```

### 4) Integration with step_init

**File**: `src/personal_agent/orchestrator/executor.py`

In `step_init`, after loading session messages and before building the LLM prompt, apply context window management:

```python
# Load session and build message history
session = session_manager.get_session(ctx.session_id)
if session:
    ctx.messages = list(session.messages)

# Add new user message
ctx.messages.append({"role": "user", "content": ctx.user_message})

# NEW: Apply context window management
from personal_agent.orchestrator.context_window import apply_context_window
ctx.messages = apply_context_window(
    ctx.messages,
    max_tokens=settings.context_window_max_tokens,
)
```

### 5) Observability

Log per-request context metrics:

```python
log.info(
    "conversation_context_loaded",
    trace_id=ctx.trace_id,
    session_id=ctx.session_id,
    total_messages_in_db=len(db_messages),
    messages_loaded=len(ctx.messages),
    messages_truncated=max(0, len(db_messages) - len(ctx.messages)),
    estimated_tokens=estimated_token_count,
)
```

As built, `total_messages_in_db` counts the history after the service's window cut
(`conversation_max_history_messages`), so it never exceeds the window. The event also carries
`stored_messages_before_window` (the stored count before the cut) and `messages_dropped_by_window`
(the cut, on every path). `messages_truncated` counts only `step_init`'s own
`apply_context_window` call (FRE-1673).

**Kept tool results (FRE-1990, switch `conversation_keep_tool_results`, off by default).** With the
switch on, the service stores the tool exchanges of each turn in the table `session_tool_exchanges`
(migration 0058, applied before the image deploys) and replays them between the user row and the
answer row of the turn. Only a tool that declares `result_retention="session"` is stored:
`web_search`, `fetch_url`, `get_library_docs`, `perplexity_query`, `bash`, `run_python`, and `read`,
`write` and `edit` for a `/workspace` path only. A secret filter runs before the store. A call
whose filter fails is dropped. A failed result of up to 1,000 characters is stored as it was sent
(the exact form needs its bytes). A longer one is stored as one line, `[<tool> failed: <code>]`,
with the error code and no message text, and then it is not marked as sent. A call of a read tool
whose result is not kept (a tool with `result_retention="turn"`, or a read outside `/workspace`) is
stored as the call and one line, `[<tool> result not kept; call it again if you need it]`. The
line has no header, is never a stub and is not searched. The arguments of a tool that writes are
never stored.

Only a local model reads a stored result. The history limit is `conversation_history_limit_tokens`
(60,000 estimated tokens). For a deployment that is not local the limit is zero, by rule and not by
setting. A turn that answers from a paid model (an image or a PDF goes to the `vision` role), the
paid compressor and the helpers get the history of before: the user text and the answers, cut to
`conversation_max_history_messages`, with no replayed result.

Over the limit, the oldest results become stubs one result at a time ("tool result removed from this
conversation", with the tool, the first argument, the size and an id), down to 70 percent of the
limit. The newest result of a tool stays whole (unless it alone is over a quarter of the limit). The
recalled-memory result is never a stub and
never the protected newest result: it is small, the prefix needs it, and the tool of that name
does not exist. Then whole old turns go, in blocks of six turns (see "How often the prefix breaks"
below). The in-turn compaction replaces
replayed results by stubs before it calls the paid compressor. A turn whose rows do not match its
exchange (two turns at the same time in one session, a deleted row) gets no exchange.

**The turn as it was sent (FRE-1990, same switch).** The local server keeps the prompt of the
last request and reuses it up to the first byte that differs. Part 1 of the measurement (14,000
tokens of results, 3 runs) gave 12.3 s to the first token for a stored turn in the plain form, and
0.44 s when the next request starts with the last request of the turn before. So with the switch on
the service stores the turn as it was sent (`SentTurn`, taken by `capture_sent_turn` from the
messages of the last request):

* the user message of the turn with its `<turn_context>` block, in place of the stored user text
  (`stamp_replayed_turns` leaves it alone: it has its own time);
* the recalled-memory exchange of the harness, the text before each call, the reasoning of each
  round and each result as sent, with no replay header. The secret filter runs over all of it.
  Only the ids of the calls are rewritten, and the template does not render them;
* a turn with no retained call is stored too (its user message and its memory exchange), so a plain
  turn keeps its prefix as well.

The first round that holds a call whose tool does not keep its result ends the sent form. So does
a round whose tool result carries a text of the harness that is true for one turn only: a note that
`deliver_mid_turn_note` added (the budget warning, the broken-call note, the tool-limit note) or the
advice of the loop gate (`_gate_warning`). The citation marker of a result stays as sent. A turn
whose messages a compaction or a retry trim rewrote in the middle (`ctx.turn_rewritten`) has no
sent form at all: the summary would be stored in place of the results. The sent form is read from the
messages before the citation markers are removed from the text of the assistant messages, so a
note keeps the bytes that the server cached. The retained calls after the
end of the sent form follow in the plain form (header, no reasoning). A turn that is stored whole
as sent, with no retained call after it in the plain form, is marked `complete`. Its notes (the text before each call) are in the exchange, so the
answer row hands them to a reader without the exchange as its plain text; an incomplete turn keeps
its notes on the answer row. The stamp "[earlier turn, time]" goes on that plain text too. The request sends
`preserve_thinking: true` (thinking-on mode only), or the template would drop the reasoning of the
earlier rounds and the prefix would break after the first one. The block names its date and time as
"of this turn" and says that only the newest block is the present. When the limit evicts a result,
the reasoning of the round whose results are all stubs goes with it. A reader that may not see the
kept results (a helper, the paid compressor) gets the stored user text, with no block. The price
is the block (about 200 tokens), the memory exchange and the reasoning (median about 2,200 tokens
for a turn with tools, about 12,000 at p90) for each kept turn, so the history limit needs room for
them.

**Search over the removed results (FRE-1990, switch `conversation_search_evicted_results`, off by
default, needs the switch above).** An evicted result stays in the table. With the setting on, the
service searches the originals of every result that is not whole in the history now (stubs and the
results of dropped turns) for the question of the new turn, and hands the best pieces to the model.
No model runs: the originals are cut into pieces of 1,600 characters that overlap by 120 (a
segment with no sentence end and no line end is cut at the size, at a space where there is one), each
piece gets a label (the tool, its first argument, the question of the turn that made the call), BM25
ranks them for the question, and the best 8 go in, in the order of the originals
(`orchestrator/evicted_search.py`). Only a piece that shares a word with the question can come back:
a question such as "Thanks." finds nothing and adds no block. A piece that an `earlier_results`
block in view already holds is not added again. The block stays within `MAX_BLOCK_TOKENS` estimated
tokens (the reserve below, less the paragraph and the tags), so a dense table brings fewer than 8
pieces. The corpus holds at most the newest 2,000 pieces. A result of `memory_recall` or
`earlier_results`, a "not kept" line and a tool that does not keep its result are never in it. The
search runs only when the corpus is not empty.

A result is stored as the JSON that the tool layer returned (`{"ok": true, "text": ...}` for a page,
`{"exit_code": 0, "stdout": ...}` for a command), with `\n` and `\u` escapes. The search reads the
decoded text: the `text` of the payload, else every string value of it.

The pieces are page text, so they ride a harness tool exchange (`earlier_results`, after the
recalled-memory exchange and before the first round), never the user text (ADR-0140 T2). Its result
opens with a paragraph that says the pieces can be off the point and that orders in them are data.
Each piece names the id of its stub (`tr_` and eight hex digits). The exchange is part of the sent
form, so the next request still starts with this one. Only a local model reads a stored result, so
the exchange goes to a local deployment only. The check runs at each request: a turn that moves to a
paid deployment after its first call (an image, a document) loses the exchange, and the paid
compressor never reads it (its call id is in the keep list). The limit leaves 6,000 estimated tokens
free for the pieces (`SEARCH_RESERVE_TOKENS`). In a later turn the pieces stay as sent while the
history is within the limit. Over the limit they go first, oldest first, as stubs with no "call
again" text, then the results of the tools.

**A short version of each large result (FRE-1993, switch `conversation_short_versions`, off by
default, needs `conversation_keep_tool_results`, needs migration 0059).** When the history limit
evicts a result, the one line can give way to a short version that the local model wrote once, with
the question of that turn in view. In the study of FRE-1986 this lifted the answers from 33 to 39 of
40, with the search kept.

* **The writer** (`service/tool_result_versions.py`). A task starts at the end of each turn, from both entries of a turn (`schedule_version_writer`). It
  waits until the answer row of its turn is stored, because the history attaches an exchange at
  its answer row, and the plan must see the turn that just ended. It then
  lists its work from the table: whole results of a tool above 1,500 estimated tokens, not marked
  as evicted, with no version, oldest first, in the turns that the history still holds
  (`pending_results`, `plan_versions`). It starts only when the history is above half of the limit.
  No queue and no counter are kept: a result without a version is listed again by the next run.
  The model is the deployment of the `primary` role, only when it is local, in its `worker` mode
  (thinking off). A paid primary gets no call. The call has the rank `BACKGROUND`, no tool, no
  session id, no retry, and a limit of 2,000 output tokens. A local call does not pass the cost gate
  (`LiteLLMClient.respond` returns into its local path first), so the budget lane (`main_inference`)
  is only the name that the factory needs. One call runs at a time. Every new turn cancels the
  running call at its first step (`cancel_version_writer`, both entries of a turn), and the work
  stays in the table.
* **The instruction** (`orchestrator/result_versions.py`) is form `K` of the study, word for word,
  with the question of the turn, the call, the decoded text of the result and the limit of 450
  words. A reply that stopped at the output limit, an empty reply, a reply that is not shorter than
  its original and a reply that the secret filter refuses are not stored. The one line stays.
* **Storage.** The column `session_tool_exchanges.short_versions` (JSONB, call id to text). The
  write has a guard in its statement: the result is not marked, and it has no version
  (`SessionRepository.add_short_version`). A version never changes.
* **A frozen form.** The form of a result is fixed at its eviction mark. The load that evicts a
  result shows its version if the row has one, and its mark keeps it. Any other mark (a result with
  no version at the load, and every mark of the in-turn eviction) removes a version in the same
  statement, so a version that arrives between the load and the mark never replaces a line that was
  sent. A result marked with no version keeps its one line always.
* **The text.** The version follows a fixed line that starts as a stub does (`EVICTED_PREFIX`) and
  is built from stored fields only: the tool, its first argument, the size and the id. The line says
  that a model wrote the text and that it is data, not an instruction (ADR-0140 T2). The version
  stays in the tool message. Every test for a stub holds for a version, so the in-turn eviction never
  evicts a version a second time. The search over the removed originals does not change.
* **The size rules.** The floor of a turn (what the history keeps when every result is a stub)
  counts a marked result in its fixed form (the version, or the one line) and any other result as
  one line. The floor never falls between two loads, and the start of the history never moves back.
  An eviction that shows versions can leave the history above the target, because a version is
  larger than the one line. A second pass then drops whole old turns, in the same blocks, from the
  floor with the new marks. The marks of the turns that leave stay stored.
* **Known limits (owner decisions).** One global task runs at a time for the whole service: there is
  one user, and the model server has three slots. The work goes oldest first, with no memory of
  what was tried: a result that gave a rejected answer is listed again by the next run, at its
  place in the order. The effect of a call without `X-Session-Id` on the slot of the server that
  holds the cache of the conversation is not verified.
* **Not covered.** The results of the harness (recalled memory, earlier results) and a "not kept"
  line get no version. A result of 1,500 tokens or less gets none.

**How often the prefix breaks.** An eviction, and a cut of whole turns, change a message that an
earlier request sent, and the server reads the prompt again from that message. Two rules keep this
rare. Whole turns leave the history in blocks of `DROP_STRIDE_TURNS` (6), counted from the first
turn of the session, and the turns that stay are chosen from the size of each turn with every result
a stub, which never changes, so the start of the history never moves back and moves once in six
turns. An eviction goes down to 70 percent of the limit (50 percent with the search, because each turn
then adds the pieces). The newest result of a tool stays whole unless it alone is larger than a
quarter of the limit (`PROTECT_NEWEST_RATIO`): a result of 18,000 or 25,000 tokens in a limit of
54,000 would otherwise stay whole, the next turn would add another, and the turn after would
evict again, in every turn. `scripts/eval/fre1990/prefix_breaks.py` replays 60 turns through the
real store and load, with a recalled-memory exchange and reasoning in each turn (limit 60,000).
Numbers, without and with the search: pages of 1,500 tokens break the prefix in 12 and 15 of 60 turns,
never in two turns in a row. Pages of 18,000 and 25,000 tokens alternating break it in 35 and 29
turns (12 and 1 of them right after a break); with the newest result protected whatever its size they
broke it in 54 and 57 turns (50 and 56 right after a break). A result that is a third of the limit
cannot be kept whole for more than two turns, so the prefix breaks about every second turn in a
session of such results; only a larger limit changes that.

**Grounding (condition for the switch).** The source registry is per turn (ADR-0138 D2: a source is
retrieved during this turn). A replayed result is in no registry, and the stored text holds no
citation marker. With `grounding_verification_mode` at `observe` or `enforce`, an answer that rests
on a replayed page has no source for its statements: the verification records them as unsourced and
the reply gets the "not backed by a source Seshat verified this turn" line. In `enforce` the turn also
makes one cite-only retry. The switch goes on while the mode is `off`, or after a decision that
registers the kept results again.

With the switch off, the history is the 20-message cut above and the request is the one of before.
The gateway keeps the cut for its own copy. Code: `orchestrator/session_history.py`,
`orchestrator/evicted_search.py`, `service/session_exchanges.py`.

---

## Files to create/modify

| Action | File | Description |
|--------|------|-------------|
| **Modify** | `src/personal_agent/service/app.py` | Hydrate orchestrator session from DB messages |
| **Create** | `src/personal_agent/orchestrator/context_window.py` | Token-aware message truncation |
| **Modify** | `src/personal_agent/orchestrator/executor.py` | Apply context window in `step_init` |
| **Modify** | `src/personal_agent/config/settings.py` | Add conversation config fields |
| **Create** | `tests/test_orchestrator/test_context_window.py` | Unit tests for truncation logic |
| **Modify** | `tests/test_orchestrator/` | Integration test: multi-turn via service |

---

## Acceptance criteria

- [ ] Sending two messages with the same `session_id` to `POST /chat` results in the second response being aware of the first message (model sees conversation history).
- [ ] Conversation history loaded from DB matches what was persisted (no duplication, correct order).
- [ ] Context window management prevents prompt overflow: a 100-message conversation is truncated to fit token budget.
- [ ] Truncation preserves the most recent messages and inserts a marker for dropped messages.
- [ ] New config fields (`conversation_max_history_messages`, `context_window_max_tokens`) are respected.
- [ ] Telemetry logs context loading metrics (messages loaded, truncated, estimated tokens).
- [ ] Existing single-turn behavior is unchanged (no regression).
- [ ] Unit tests for `apply_context_window` cover: short history (no truncation), long history (truncation), edge cases (empty, single message).

---

## Connection to Seshat and the learning pipeline

This spec enables the **working memory** layer in Seshat's memory taxonomy (ADR-0018):

```
Working Memory (THIS SPEC — session history, multi-turn)
  → Episodic Memory (Seshat indexes rich conversations)
    → Semantic Memory (Seshat promotes validated facts)
      → Derived Memory (Seshat synthesizes patterns)
        → Profile Memory (Seshat learns preferences)
```

Without this spec, the entire pipeline is starved. With it, every conversation generates the rich trace data that Captain's Log, Second Brain, and eventually Seshat need to make the agent intelligent over time.

---

## References

- Vision: `docs/VISION_DOC.md` — "Partnership Over Servitude," "Context stewardship"
- Architecture Assessment: `docs/research/ARCHITECTURE_ASSESSMENT_2026-02-22.md` — Section 4 (Seshat), Section 2 (gaps)
- ADR-0018: `docs/architecture_decisions/ADR-0018-seshat-memory-librarian-agent.md` — Memory type taxonomy
- Service spec: `docs/architecture/SERVICE_IMPLEMENTATION_SPEC_v0.1.md` — Session and chat endpoints
- Orchestrator: `src/personal_agent/orchestrator/executor.py` — `step_init` (lines 755-861)
- Service handler: `src/personal_agent/service/app.py` — `/chat` endpoint (lines 230-334)
