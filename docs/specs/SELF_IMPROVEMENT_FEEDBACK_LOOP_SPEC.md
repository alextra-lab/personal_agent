# Self-Improvement Feedback Loop Specification

**Version**: 0.2  
**Date**: 2026-04-04 (status update)  
**Status**: Phases 1–2 implemented (April 2026). Phase 3: `analyze_feedback_patterns` was never wired (FRE-1611) and was removed in FRE-1982. Section 2 "What's missing" is the April 2026 starting point.  
**ADR**: ADR-0040 (Linear as Async Feedback Channel)  
**Extends**: ADR-0030 (Captain's Log Dedup & Self-Improvement Pipeline)  
**Event Bus**: ADR-0041 — internal processing is event-driven (see ADR-0040 addendum)

> **Reading note (FRE-1611).** The design sections below (3–11) keep the April 2026 wording, which assumed the Docker MCP gateway. The Linear client has called the Linear API directly with `AGENT_LINEAR_API_KEY` since FRE-243. The code is the authority where the two differ. The operational guide is `docs/guides/LINEAR_FEEDBACK_LOOP.md`.

---

## 1. Purpose

Wire the existing Captain's Log promotion pipeline to Linear (replacing dry-run mode) and build a feedback loop where the project owner reviews agent proposals via Linear labels and the agent responds, learns, and improves.

**Scope boundary**: This spec covers analysis, proposal creation, human feedback, and agent response. It explicitly does **not** cover autonomous implementation — the agent proposes and refines, the human decides and implements.

---

## 2. Current State

### What works

| Component | Location | Status |
|-----------|----------|--------|
| Captain's Log reflection | `captains_log/reflection.py` | Generates `CaptainLogEntry` with `ProposedChange` after each task |
| Categorization + dedup | `captains_log/models.py`, `manager.py` | `ChangeCategory`, `ChangeScope`, fingerprint fields exist (ADR-0030) |
| Promotion pipeline | `captains_log/promotion.py` | `PromotionPipeline` scans, filters, formats — but `create_issue_fn=None` (dry-run) |
| Promotion trigger | `events/pipeline_handlers.py` (`build_consolidation_promotion_handler`) | Calls `PromotionPipeline.run()` on each `consolidation.completed` event. `promotion_pipeline_enabled=false` stops it (FRE-1611) |
| Insights engine | `insights/engine.py` | Runs on each `consolidation.completed` event. `insights_enabled=false` stops the analysis. `insights_wiring_enabled=false` keeps the analysis but stops the bus events and the Captain's Log proposals (FRE-1611) |
| Linear client | `captains_log/linear_client.py` (`LinearClient`, API key `AGENT_LINEAR_API_KEY`) | Creates and updates issues, comments, and labels through the Linear GraphQL API. The MCP gateway is not used |

### What's missing

1. `PromotionPipeline` has no `create_issue_fn` — promotions are logged but never sent to Linear
2. No feedback labels exist in Linear for the agent to read
3. No scheduler job reads Linear for human responses
4. No mechanism for the agent to re-analyze or refine a proposal based on feedback
5. No feedback metrics in the insights engine

### Reflection inputs (Stream 1, FRE-1608)

The reflection model must receive only inputs that production telemetry carries. On 2026-10-14 a
30-day read of production `agent-logs-*` showed seven false inputs. FRE-1608 corrected them.

| Input | Source | Rule |
|-------|--------|------|
| LLM calls | `model_call_completed` | Count only. Duration is a Tempo span attribute (ADR-0129), so the summary states "duration: not available". It never prints `0ms`. |
| Tool calls | `tool_call_completed.tool_name` | The old `tool_executed` event does not exist. |
| Tool failures | `tool_call_failed` and `tool_call_completed success=false` | A failed call counts once. A call refused before it ran logs only the second event (ADR-0156 D6.3). |
| Errors | events with "error" in the name | The text comes from `error` and `error_type`. |
| Degraded turn | `planner_failed`, `fallback_planner_used`, `graceful_degradation_triggered`, `turn_degraded`, the two `*_exceeded_mid_call` events, `expansion_controller_complete degraded=true`, `status=failed` | Listed beside the tool failures, never as a tool call. |
| Failure path | `failure_path_reflection_enabled` (default `true`) | `had_errors` is true when the trace holds any failure above. The flag stays as a kill switch. The structured excerpt goes to the DSPy path only. The manual fallback prompt gets the same facts through the `Tool Failures`, `Errors` and `Degraded` lines of the telemetry summary. |
| Prompt components | `prompt_component_ids` on `model_call_completed` | Only the `orchestrator.primary` callsite records named components. An empty list renders "not recorded for callsite X", not "(none)". |
| User rating | none | The per-callsite mean is not an input. 2,276 of 2,317 ratings are 2, so the mean carries no signal. A turn's own rating does not exist when reflection runs. |
| Eval turns | `eval_mode` | Reflection runs, and the cadence gate is bypassed on purpose (FRE-523). Two writes are closed. The read-before-emit check is skipped, because it increments or inserts a production sysgraph row. A Captain's Log entry merges only into a file of the same `eval_mode`, so an eval sighting cannot raise a production `seen_count`. |

---

## 3. Linear Budget Constraints

> **Update 2026-06-26 (FRE-598):** the workspace is on a **paid Linear plan** — there is **no
> hard non-archived-issue cap** (the free tier's 250-issue limit no longer binds). The promotion
> budget gate is therefore **not** a billing constraint; it is a **self-imposed review-bandwidth
> backpressure** so the agent never auto-files more *open* work than a human can triage. It now
> counts **open (non-terminal) issues** — excluding Done/Canceled/Duplicate — because Linear keeps
> terminal issues non-archived while their project is open, so a raw non-archived count would wedge
> the gate shut on completed work. The threshold (200 at that date; retired by the 2026-09-02 update below) was a
> tunable review-bandwidth knob, not a plan limit.

> **Update 2026-09-02 (FRE-1354):** the gate counted the wrong **population**, not the wrong
> number. Counting *all* non-terminal team issues put it at 259 against a bar of 200 — shut — on
> volume Seshat never produced: 81 `Backlog` notes and the entire human queue. Owner ruling: *"the
> count should be based on the Self-Recommended count. Don't let Seshat create more than 10 self
> help tickets."* `issue_budget_threshold` is retired; `seshat_open_ticket_cap` (default 10) is
> its replacement. The gate refuses at or above the cap and **fails closed** when the count
> cannot be read; `count_open_pipeline_issues` replaces `count_open_issues`.

> **Update 2026-10-16 (FRE-1611):** the count used the `agent-filed` marker, which **both**
> creation paths apply. The in-turn tool filed FRE-359..362 and the owner approved them, so four
> approved tickets filled a cap of 4 and stopped the pipeline. The cap exists to throttle the
> pipeline, so it now counts only issues that carry `pipeline-filed`. Only
> `captains_log/promotion.py` applies that label (`linear_labels.PIPELINE_FILED_LABEL`). The
> in-turn tool (`tools/linear.py`) honors the same cap over the same count and refuses to file
> with the code `ticket_cap_reached`. Both build the filter with
> `linear_labels.open_pipeline_issues_filter`, so they cannot disagree. Tickets that were open
> before this change and lack the label are not counted.

**Historical context (free tier)**: the original design targeted the free tier — 250 non-archived
issues, 2 teams, 5,000 API requests/hour — where archived issues didn't count toward the 250 limit.
The history-preservation strategy below remains valuable independent of plan.

### The core tension

Feedback history (labels applied, comments, re-evaluation threads) is valuable training data for the
meta-learning layer. Even though a paid plan removes the archival pressure, we still don't treat
archived issues as disposable — they contain the human signal that makes this loop useful.

### History preservation strategy

> **One-time reset, 2026-10-14 (FRE-1609).** Owner decision: *"Captains log - so much has changed
> it evolved. I vote we clear the file history and let the process start from zero."* The
> reflections that produced the old proposals read fields that no longer existed (FRE-1608), so
> their corroboration was false. This one reset overrides the preservation rule below. It
> deletes the live `CL-*.json` files, the reflections archive and the sysgraph proposal state
> (proposals, tickets, `promoted_to`, outcomes, signals), after a verified backup. It keeps the
> ES indices (ILM ages them out), the Linear tickets (the canceled ones stay as Guard 3
> tombstones) and the Guard 2 suppression file. The rule below applies again from that date.

Before archiving any issue, the agent captures its full feedback metadata to a local file:

**Location**: `telemetry/feedback_history/<issue_identifier>.json` (gitignored)

**Schema**:

```python
class FeedbackRecord(BaseModel):
    """Preserved feedback history for an archived Linear issue."""

    issue_id: str
    issue_identifier: str
    title: str
    category: ChangeCategory | None
    scope: ChangeScope | None
    fingerprint: str | None
    feedback_label: str
    feedback_date: datetime
    comments: list[dict[str, str]]
    created_at: datetime
    seen_count: int
    time_to_feedback_hours: float | None
    original_description: str
```

This means the insights engine can analyze feedback patterns from local history even after the Linear issue is archived. The Linear archive remains available for reference, but the agent doesn't depend on it for analytics.

### Budget rules

- **Capture before cancel**: The `Rejected` handler captures feedback metadata locally, then cancels the issue. It does not archive: the Linear client has no archive call, and `Canceled` is terminal, so the issue leaves the count.
- **Rejected cancels**: The issue moves to `Canceled`, and its fingerprint is suppressed for `AGENT_FEEDBACK_SUPPRESSION_DAYS`.
- **Duplicate sets the state**: The `Duplicate` handler moves the issue to `Duplicate` of the original, found by fingerprint. It does not suppress.
- **Approved moves the state**: The `Approved` handler moves the issue to the `Approved` state. Nothing archives it.
- **Deferred stays active**: The `Defer` handler records the date only. The revisit window (`AGENT_FEEDBACK_DEFER_REVISIT_DAYS`, default 90) has no consumer.
- **The cap**: Promotion refuses at or above `AGENT_SESHAT_OPEN_TICKET_CAP` (default 10) open `pipeline-filed` tickets. The count excludes `completed`, `canceled` and `duplicate` states (FRE-598). The daily feedback poll logs `issue_budget_warning` from 80 % of the cap.
- **Initial promotion cap**: 5 issues per pipeline run (`AGENT_PROMOTION_INITIAL_CAP`).
- **Plan**: paid Linear plan (unlimited issues). The cap is review-bandwidth backpressure, not a billing limit. Tune it to match human triage capacity.

---

## 4. Label Protocol

### 4.1 Label taxonomy

Create a parent label group **AgentFeedback** in Linear with child labels:

```
AgentFeedback (group, color: #95A2B3)
├── Approved    (#0E7D1C, green)    — human: "valuable, track it"
├── Rejected    (#EB5757, red)      — human: "noise, suppress it"
├── Deepen      (#F2C94C, amber)    — human: "re-analyze with stronger model"
├── Too Vague   (#F2994A, orange)   — human: "be more specific"
├── Duplicate   (#95A2B3, gray)     — human: "already proposed"
└── Defer       (#6B7280, slate)    — human: "right idea, wrong time"
```

Agent-set response labels (not in AgentFeedback group):

```
Re-evaluated  (#2F80ED, blue)   — agent posted deeper analysis
Refined       (#9B51E0, purple) — agent posted more specific proposal
```

### 4.2 Label creation

Use `create_issue_label` MCP tool at setup time. The spec implementation should include a one-time setup function that creates these labels if they don't exist (idempotent check via `list_issue_labels` first).

```python
FEEDBACK_LABELS = {
    "AgentFeedback": {"color": "#95A2B3", "is_group": True},
    "Approved": {"color": "#0E7D1C", "parent": "AgentFeedback"},
    "Rejected": {"color": "#EB5757", "parent": "AgentFeedback"},
    "Deepen": {"color": "#F2C94C", "parent": "AgentFeedback"},
    "Too Vague": {"color": "#F2994A", "parent": "AgentFeedback"},
    "Duplicate": {"color": "#95A2B3", "parent": "AgentFeedback"},
    "Defer": {"color": "#6B7280", "parent": "AgentFeedback"},
}

RESPONSE_LABELS = {
    "Re-evaluated": {"color": "#2F80ED"},
    "Refined": {"color": "#9B51E0"},
}
```

---

## 5. Architecture

### 5.1 Data flow

```
┌──────────────────────────────────────────────────────────────────────┐
│                         Brainstem Scheduler                          │
│                                                                      │
│  On consolidation.completed:      Daily:                             │
│  ┌─────────────────────┐          ┌──────────────────────────┐      │
│  │ Promotion Pipeline   │          │ Feedback Polling Job      │      │
│  │ (scan CL → promote)  │          │ (read Linear → respond)   │      │
│  └──────────┬──────────┘          └──────────┬───────────────┘      │
│             │                                 │                      │
└─────────────┼─────────────────────────────────┼──────────────────────┘
              │                                 │
              ▼                                 ▼
┌──────────────────────┐          ┌──────────────────────────┐
│  Linear API           │          │  Linear API               │
│  save_issue()         │◄────────►│  list_issues()            │
│  (create proposal)    │          │  get_issue()              │
│                       │          │  save_comment()           │
│                       │          │  save_issue() (update)    │
└──────────┬───────────┘          └──────────┬───────────────┘
           │                                  │
           ▼                                  ▼
┌──────────────────────────────────────────────────────────────┐
│                          LINEAR                               │
│                                                               │
│  ┌─────────────────┐     Human reviews      ┌─────────────┐ │
│  │ Proposal Issue    │ ──────────────────────► │ Label added  │ │
│  │ (Needs Approval)  │   on phone/desktop     │ (feedback)   │ │
│  └─────────────────┘                         └─────────────┘ │
└──────────────────────────────────────────────────────────────┘
              │
              ▼
┌──────────────────────────┐
│  Insights Engine          │
│  (meta-learning from      │
│   acceptance/rejection    │
│   patterns)               │
└──────────────────────────┘
```

### 5.2 Component responsibilities

| Component | File | Responsibility |
|-----------|------|----------------|
| `PromotionPipeline` | `captains_log/promotion.py` | Scan CL entries, create Linear issues |
| `FeedbackPoller` | `captains_log/feedback.py` (new) | Poll Linear for label changes, dispatch handlers |
| `FeedbackHandler` | `captains_log/feedback.py` (new) | Per-label response logic (approve, reject, deepen, etc.) |
| `BrainstemScheduler` | `brainstem/scheduler.py` | Host both promotion and feedback polling jobs |
| `InsightsEngine` | `insights/engine.py` | Consume feedback metrics, detect meta-patterns |
| `LinearClient` | `captains_log/linear_client.py` (new) | Thin wrapper around `MCPGatewayAdapter` Linear tools for type safety |

---

## 6. Implementation Details

### 6.1 Wiring the promotion pipeline

**New file**: `src/personal_agent/captains_log/linear_client.py` — Thin typed wrapper around the `MCPGatewayAdapter` for Linear-specific calls. Uses the Docker MCP toolkit's Linear tools (no Cursor dependency).

```python
class LinearClient:
    """Type-safe wrapper around MCPGatewayAdapter for Linear tools.

    Args:
        gateway: MCPGatewayAdapter instance (reuses the agent's existing gateway).
    """

    def __init__(self, gateway: MCPGatewayAdapter) -> None: ...

    async def create_issue(self, title: str, team: str, description: str,
                           priority: int, labels: list[str], state: str,
                           project: str) -> str | None:
        """Create a Linear issue. Returns identifier (e.g. "FF-123") or None."""
        ...

    async def get_issue(self, issue_id: str) -> dict[str, Any]: ...
    async def list_issues(self, **filters: Any) -> list[dict[str, Any]]: ...
    async def update_issue(self, issue_id: str, **fields: Any) -> None: ...
    async def add_comment(self, issue_id: str, body: str) -> None: ...
    async def list_comments(self, issue_id: str) -> list[dict[str, Any]]: ...
    async def create_label(self, name: str, color: str, **kwargs: Any) -> None: ...
```

**Configuration prerequisite**: The Linear MCP in the Docker toolkit must be authorized with a Linear API key. ~~This is a one-time setup in the Docker MCP config.~~ **Done** — already authorized.

**Change**: In `brainstem/scheduler.py`, create a `LinearClient` from the existing `MCPGatewayAdapter` and inject its `create_issue` method as `create_issue_fn` into `PromotionPipeline`.

Update `PromotionPipeline` defaults in `promotion.py`:
- Change default `state` from `"Backlog"` to `"Needs Approval"`
- Add `"PersonalAgent"` to default labels
- Reduce `max_existing_linear_issues` to 5 for initial rollout

### 6.2 Feedback poller

**New file**: `src/personal_agent/captains_log/feedback.py`

```python
@dataclass
class FeedbackEvent:
    """A detected label change on a Linear issue."""

    issue_id: str
    issue_identifier: str
    label: str
    issue_title: str
    updated_at: str


class FeedbackPoller:
    """Polls Linear for feedback labels on agent-created proposals.

    Args:
        linear_client: Wrapper for Linear MCP calls.
        state_path: Path to persist last-processed timestamps.
    """

    async def check_for_feedback(self) -> list[FeedbackEvent]:
        """Query Linear for recently-updated PersonalAgent issues.

        Returns:
            Feedback events for issues with new AgentFeedback labels.
        """
        ...

    async def process_feedback(self, events: list[FeedbackEvent]) -> None:
        """Dispatch each feedback event to the appropriate handler.

        Args:
            events: Detected feedback events to process.
        """
        ...
```

**Feedback label detection**: The poller calls `list_issues(team="FrenchForest", label="PersonalAgent", updatedAt=<since_last_check>)`. For each returned issue, it checks whether any AgentFeedback label is present that hasn't been processed yet.

**State persistence**: Store `{issue_id: last_processed_label}` in a JSON file at `telemetry/feedback_poller_state.json` (gitignored). This prevents re-processing on restart.

### 6.3 Feedback handlers

Each handler is a function that receives a `FeedbackEvent` and the `LinearClient`:

#### Approved

```python
async def handle_approved(event: FeedbackEvent, client: LinearClient) -> None:
    """Move issue to Approved state. Record positive signal."""
    await client.update_issue(event.issue_id, state="Approved")
    # Record in insights engine: positive feedback for this category
    ...
```

#### Rejected

```python
async def handle_rejected(event: FeedbackEvent, client: LinearClient) -> None:
    """Cancel the issue. Suppress similar proposals for configured duration."""
    issue = await client.get_issue(event.issue_id)

    # 1. Extract fingerprint from issue description (embedded at creation time)
    fingerprint = _extract_fingerprint(issue)

    # 2. Write to suppression file (Guard 2 in §6.4)
    if fingerprint:
        _add_suppression(
            fingerprint=fingerprint,
            issue_id=event.issue_identifier,
            duration_days=settings.feedback_suppression_days,
        )

    # 3. Capture feedback metadata locally (§3 history preservation)
    _save_feedback_record(issue, feedback_label="Rejected")

    # 4. Move to Canceled (terminal, so it leaves the cap count; no archive call exists)
    await client.update_issue(event.issue_id, state="Canceled")

    # 5. Record negative signal in insights engine
    ...
```

#### Deepen

```python
async def handle_deepen(event: FeedbackEvent, client: LinearClient) -> None:
    """Re-analyze with stronger model. Post richer analysis as comment."""
    # 1. Read the original proposal from the issue description
    issue = await client.get_issue(event.issue_id)

    # 2. Re-evaluate using insights_role (stronger model)
    #    - Pull more telemetry context
    #    - Generate a more detailed analysis
    deeper_analysis = await _reanalyze_proposal(issue, model_role="insights_role")

    # 3. Post as structured comment (see ADR-0040 §6 for format)
    await client.add_comment(event.issue_id, _format_deepened_comment(deeper_analysis))

    # 4. Update labels: remove Deepen, add Re-evaluated
    await client.update_issue(
        event.issue_id,
        labels=_replace_label(issue.labels, remove="Deepen", add="Re-evaluated"),
        state="Needs Approval",
    )
    ...
```

#### Too Vague

```python
async def handle_too_vague(event: FeedbackEvent, client: LinearClient) -> None:
    """Refine proposal with specific files/configs. Post as comment."""
    issue = await client.get_issue(event.issue_id)

    # Search codebase for relevant files based on proposal scope
    refined = await _refine_proposal(issue)

    await client.add_comment(event.issue_id, _format_refined_comment(refined))
    await client.update_issue(
        event.issue_id,
        labels=_replace_label(issue.labels, remove="Too Vague", add="Refined"),
        state="Needs Approval",
    )
    ...
```

#### Duplicate

```python
async def handle_duplicate(event: FeedbackEvent, client: LinearClient) -> None:
    """Find original, link, and close as duplicate."""
    issue = await client.get_issue(event.issue_id)

    # Search for related issues by title/description similarity
    original = await _find_original_issue(issue, client)

    if original:
        await client.update_issue(
            event.issue_id,
            state="Duplicate",
            duplicateOf=original.id,
        )
    else:
        await client.add_comment(
            event.issue_id,
            "Could not find the original issue automatically. "
            "Please link it manually or add more context.",
        )
    # Record dedup miss for fingerprint tuning
    ...
```

#### Defer

No immediate action. The issue stays in its current state. The poller records the deferral timestamp. A future enhancement could revisit deferred issues after a configurable period (default 90 days).

### 6.4 Proposal re-emergence prevention

**Problem**: The original write-time fingerprint dedup (`manager._find_entry_by_fingerprint()`) only matched `AWAITING_APPROVAL` entries. Once an entry was promoted (status → `APPROVED`) or rejected and archived, a future reflection with the same fingerprint created a new CL entry, accumulated `seen_count`, and got promoted again — producing a duplicate Linear issue.

```
Reflection: "add retry logic" (fingerprint: abc123)
  → CL entry (AWAITING_APPROVAL) → merged 5x → promoted → APPROVED
  → Rejected in Linear → archived

Two weeks later: reflection "add retry logic" again
  → _find_entry_by_fingerprint() finds nothing (old entry is APPROVED, or archived)
  → New CL entry created → accumulates → promoted again
  → DUPLICATE Linear issue
```

**Solution**: Three complementary guards, each catching what the previous one misses, plus one
rule in sysgraph (Guard 1b).

#### Guard 1: CL write-time dedup over every status, live and archived

`_find_entry_by_fingerprint()` in `manager.py` matches an entry of **any** status that has the
same fingerprint and the same `eval_mode` (FRE-1608: an eval sighting never merges into a
production entry, and the reverse). It reads the live directory first. On a miss it reads the
reflections archive (FRE-1609).

The lifecycle job (`telemetry/lifecycle_manager.py`) gzips a CL file that is older than 14 days
into `<telemetry>/archive/captains_log_reflections/YYYY-MM/`. Before FRE-1609, a re-sighting of an
archived entry created a fresh promotable entry: `CL-20261003-084335` carried FRE-1378's
fingerprint. Now a matching archived entry is restored to the live directory
(`captains_log/archive.py`, no-clobber), and the sighting merges into it. The archive is a storage
tier, not a decision: the restored entry keeps its `entry_id`, status and `linear_issue_id`.

`_merge_into_existing()` increments `seen_count` and never resets the status. An `APPROVED`
(promoted) entry stays promoted. The agent keeps noticing the pattern without triggering
re-promotion. `PromotionPipeline._mark_promoted()` also restores the entry from the archive if
the lifecycle job moved it between the scan and the write.

The promotion scan itself reads only the live directory. An awaiting entry that ages out
without a new sighting stays in the archive until a new sighting restores it.

#### Guard 1b: no sysgraph reinforcement after promotion (FRE-1609)

`SysgraphRepository.read_before_emit()` groups proposals by `(source, category, scope)`. The
group lookup, the reinforcement `UPDATE` and the `ON CONFLICT (fingerprint)` branch of the
generation upsert all exclude a proposal that has a `promoted_to` edge. Before FRE-1609, a
promoted row stayed the newest match of its group and kept gaining corroboration: FRE-1378's row
rose from 143 at promotion to 197. That count was stamped onto every later sighting.

After a promotion, a new sighting of the same group starts a new row at `seen_count` 1. A
sighting whose fingerprint equals the promoted row's fingerprint writes nothing
(`proposal_id` is `None`), and Guard 1 absorbs it into the promoted CL entry. Gating of decided
kinds is Guard 4 (FRE-1610).

#### Guard 2: Suppression file for rejected proposals

When a proposal is `Rejected`, the feedback handler writes to a suppression file:

**Location**: `telemetry/feedback_history/suppressed_fingerprints.json`

```python
{
    "abc123deadbeef01": {
        "suppressed_until": "2026-05-15T00:00:00Z",
        "reason": "Rejected via Linear feedback",
        "issue_id": "FF-234",
        "rejected_at": "2026-04-15T10:30:00Z"
    }
}
```

The CL manager's `save_entry()` checks this file **before** the fingerprint scan. If the fingerprint is suppressed and the suppression hasn't expired, the entry is silently dropped (or logged and discarded):

```python
# In save_entry(), before the fingerprint dedup scan:
if fingerprint and self._is_suppressed(fingerprint):
    log.info(
        "captains_log_proposal_suppressed",
        fingerprint=fingerprint,
        reason="rejected_via_feedback",
    )
    return None  # or return a sentinel path
```

Suppression duration is configurable (`feedback_suppression_days`, default 30). After expiry, the proposal can re-emerge — this is intentional, because the codebase may have changed enough that the proposal is now valid.

**A cancel suppresses its fingerprint (FRE-1610).** The `Rejected` label is not the only trigger. The owner
and master cancel tickets directly, so `run_outcome_ingestion()` writes the same suppression entry for any
ticket in state `Canceled`, with or without the label. It writes the entry before it records the outcome, so
a failed write leaves the ticket in the queue for a retry. State `Duplicate` does not suppress, because the
canonical ticket keeps the idea alive. The `Defer` label does not suppress either.

The promotion scan also reads this file. An entry that is already awaiting on disk is skipped when its
fingerprint is suppressed. The write-time check in `save_entry()` alone cannot stop such an entry.

#### Guard 3: Promotion-time Linear search (last resort)

Before creating a Linear issue, the promotion pipeline queries Linear for an existing issue whose
description contains the fingerprint (`PromotionPipeline._existing_linear_issue_for_fingerprint()`):

```python
issues = await self._linear_client.list_issues(
    team=settings.linear_team_name,
    descriptionQuery=fingerprint,  # FRE-1354: `query=` filtered titles and matched nothing
    includeArchived=False,
    limit=50,
)
```

The promotion pipeline includes the fingerprint in the Linear issue description. If a match is
found, the pipeline links the CL entry to the existing issue instead of creating a new one. A
canceled issue is still returned, so it stays a permanent tombstone for its fingerprint.

#### Guard 4: a decided skip is bounded (FRE-1610)

A kind is `decided` when it has a terminal outcome other than `deferred` (ADR-0105 D7). The skip that
follows has a written scope and an expiry:

1. **Scope.** The skip covers one `(source, category, scope)`. A proposal with another scope is not skipped.
   A missing scope (`NULL`) is a scope of its own, the same group key that `read_before_emit()` uses for
   awaiting proposals. `record_promotion()` now stores the scope, so a row created at promotion is not
   scope-less.
2. **Expiry.** The skip lasts `decided_skip_days` (default 90, equal to `signal_window_days`) from
   `outcome.observed_at`. After that, nothing is skipped.
3. **New evidence.** A skipped proposal writes no row. So the evidence that follows the window, or comes
   from another scope, starts at `seen_count` 1 and must earn the normal bar: `promotion_min_seen_count`
   (3) sightings and `min_age_days` (7).
4. **Where it runs.** `read_before_emit()` applies the rule at generation. `PromotionPipeline` applies it
   again at promotion, before ranking, to entries already on disk. If sysgraph cannot be read, the entry
   stays promotable (ADR-0105 D9, fail-open).

Not changed: the outcome weights (ADR-0105 D7) and the category-level cooldown
(`signal_suppression_min_n`, default 5). The fingerprint rule and the bounded skip act on a single
cancellation. The category-level cooldown does not need to.

#### Summary of guards

| Guard | Where | Catches | Cost |
|-------|-------|---------|------|
| Fingerprint match, any status, live and archived | `manager.save_entry()` | Re-emergence after promotion or archival | Disk scan; archive read only on a live miss |
| No reinforcement after promotion | `SysgraphRepository.read_before_emit()` | Corroboration that keeps growing on a filed idea | Same query, one extra `NOT EXISTS` |
| Suppression file | `manager.save_entry()`, `PromotionPipeline.scan_promotable_entries()` | Re-emergence after a rejection or a cancel; an awaiting entry on disk | JSON file read (very cheap) |
| Bounded decided skip | `SysgraphRepository.read_before_emit()`, `PromotionPipeline._drop_decided_kinds()` | A new proposal in a kind that has a recent terminal outcome | One indexed query |
| Linear search | `promotion.run()` | Anything that slipped through guards 1-2 | 1 API call per promotion (negligible at daily rate) |

### 6.5 Re-evaluation loop guard

To prevent infinite feedback loops (Deepen → Re-evaluated → Deepen → Re-evaluated → ...), cap re-evaluations at **2 per issue**. Track the count in comments or a dedicated field. After 2 re-evaluations, the agent posts a comment: "Maximum re-evaluation depth reached. Please provide specific guidance in a comment or approve/reject."

### 6.5 Scheduler integration

Add a daily feedback check to `BrainstemScheduler._lifecycle_loop()`, running once per day (same pattern as the daily insights analysis):

```python
# Daily feedback polling (ADR-0040)
if (
    getattr(settings, "feedback_polling_enabled", True)
    and now.hour == self.feedback_polling_hour_utc
    and (
        self._last_feedback_date is None
        or self._last_feedback_date.date() != today
    )
):
    try:
        events = await self.feedback_poller.check_for_feedback()
        if events:
            await self.feedback_poller.process_feedback(events)
        self._last_feedback_date = now
        log.info(
            "feedback_polling_completed",
            events_count=len(events),
        )
    except Exception as poll_err:
        log.warning(
            "feedback_polling_failed",
            error=str(poll_err),
            exc_info=True,
        )
```

### 6.6 Issue budget monitoring

`PromotionPipeline._ticket_cap_headroom()` runs before `run()` creates anything. It counts the open tickets that the pipeline filed and returns the room left under `seshat_open_ticket_cap`.

```python
count = await self._linear_client.count_open_pipeline_issues(settings.linear_team_name)
if count >= settings.seshat_open_ticket_cap:
    # log throttled_budget, index a throttled_budget funnel event, return None (no creation)
    ...
return settings.seshat_open_ticket_cap - count
```

- The filter is `linear_labels.open_pipeline_issues_filter(team)`: team, state type not in `completed`/`canceled`/`duplicate`, and the label `pipeline-filed`.
- A count that cannot be read also returns `None`. The gate fails closed and indexes a `throttled_budget` event with `current_count=-1`.
- The in-turn tool (`tools/linear.py`) calls the same filter and refuses with the code `ticket_cap_reached` at the cap.

### 6.7 Meta-learning integration

Add to `InsightsEngine`:

```python
async def analyze_feedback_patterns(self, days: int = 30) -> list[Insight]:
    """Analyze human feedback on agent proposals.

    Reads the feedback records in telemetry/feedback_history/*.json
    (written by the Rejected handler) and correlates them with proposal
    categories to detect systematic patterns.

    Args:
        days: Lookback window.

    Returns:
        Insights about proposal quality and feedback patterns.
    """
    # Metrics to compute:
    # - acceptance_rate_by_category: {category: approved/(approved+rejected)}
    # - deepen_frequency: how often proposals need re-analysis
    # - refinement_success_rate: after Too Vague → Refined, what % get Approved?
    # - time_to_review: median time between creation and first feedback label
    # - rejection_clusters: common themes in rejected proposals
    ...
```

---

## 7. Configuration

Add to `config/settings.py`:

```python
# Feedback loop (ADR-0040)
feedback_polling_enabled: bool = Field(
    default=True,
    description="Enable Linear feedback polling in scheduler",
)
feedback_polling_hour_utc: int = Field(
    default=7,
    ge=0,
    le=23,
    description="UTC hour for daily feedback polling (default 7 AM UTC)",
)
feedback_suppression_days: int = Field(
    default=30,
    ge=1,
    description="Days to suppress re-promotion of rejected proposals",
)
feedback_max_reevaluations: int = Field(
    default=2,
    ge=1,
    description="Max re-evaluations per issue (Deepen/Too Vague)",
)
feedback_defer_revisit_days: int = Field(
    default=90,
    ge=7,
    description="Days before a Deferred issue is captured and archived",
)
seshat_open_ticket_cap: int = Field(
    default=10,
    ge=1,
    le=100,
    description="Max open tickets the promotion pipeline may have outstanding; counts the pipeline-filed label only (FRE-1354, FRE-1611)",
)
promotion_min_seen_count: int = Field(
    default=3,
    ge=1,
    description="Corroboration bar shared by promotion and read-before-emit retention",
)
promotion_initial_cap: int = Field(
    default=5,
    ge=1,
    description="Max issues created per promotion pipeline run",
)
```

---

## 8. Telemetry

### Events

| Event | When | Fields |
|-------|------|--------|
| `promotion_issue_created` | Issue sent to Linear | `issue_id`, `title`, `category`, `scope`, `seen_count` |
| `feedback_polling_check` | Each poll cycle | `issues_checked`, `events_found` |
| `feedback_event_processed` | Handler completes | `issue_id`, `label`, `handler`, `success`, `duration_ms` |
| `feedback_deepen_completed` | Deepen re-analysis done | `issue_id`, `model_used`, `confidence_delta` |
| `feedback_refine_completed` | Too Vague refinement done | `issue_id`, `files_identified`, `specificity_score` |
| `feedback_rejection_recorded` | Rejection suppression set | `issue_id`, `fingerprint`, `suppression_until` |
| `feedback_history_captured` | Metadata saved before cancel | `issue_id`, `feedback_label`, `category` |
| `feedback_issue_archived` | Rejected issue canceled (the name is historical; no archive call exists) | `issue_id`, `note` |
| `issue_budget_warning` | Open `pipeline-filed` count at or above 80 % of the cap | `current_count`, `threshold` |
| `throttled_budget` | Promotion refused at the cap, or the count was unreadable (`current_count=-1`). Also indexed in `agent-captains-funnel-events-*` | `current_count`, `threshold`, `reason` |

### Dashboards (Grafana)

Kibana is retired (ADR-0129 D6, FRE-1214). Grafana is the only dashboard UI. The dashboard is `config/grafana/dashboards/self_improvement_funnel.json` (uid `fre1072-self-improvement-funnel`). It opens on the last 30 days.

It holds six panels. FRE-1612 built the first five in the Grafana UI with the `create-visualization` skill:

| Panel | Reads | Datasource |
|-------|-------|------------|
| **Funnel by stage**: reflections, proposals, eligible, throttled, filed, outcome | Reflection documents, `promotion_run` and `throttled_budget` events, outcome stamps | `es-captains-reflections`, `es-captains-funnel-events`, `es-captains-reflections-outcomes` |
| **Proposal quality: outcomes by category**: per day, by category and outcome (`shipped`, `owner-rejected`, `canceled-as-noise`) | `ticket_outcome`, dated by `ticket_outcome_at` | `es-captains-reflections-outcomes` |
| **Feedback latency: filing to first outcome**: average and longest `hours_to_outcome` per day | `filed_at` to `ticket_outcome_at` | `es-captains-reflections-outcomes` |
| **Open pipeline tickets against the cap**: `open_pipeline_count` and `cap` per day | `promotion_run` events | `es-captains-funnel-events` |
| **Reflection inputs health**: the share of reflections with `had_errors=true`, and the share with `telemetry_available=false` | Reflection documents | `es-captains-reflections` |
| **Missing-skill gaps seen in the last 7 days** (FRE-1322) | Insights Engine records | `es-agent-insights` |

How to read the funnel panel:

- *Eligible* sums, over every run, the entries that passed the filters. An entry that waits for a free slot counts again on each run. The bar counts attempts, not distinct proposals.
- *Filed* counts only tickets that the pipeline created. A link to an existing ticket adds to `linked` and sets no `filed_at`.
- *Outcome seen* needs `AGENT_FEEDBACK_POLLING_ENABLED=true`. While it is false, the outcome and latency panels are empty. Each panel description says so.
- The `promotion_run`, `had_errors`, `telemetry_available`, `filed_at`, `ticket_outcome_at` and `hours_to_outcome` fields exist only for documents that the deployed code wrote. The panels are empty for earlier days.
- `filed_at` is stored on the entry, so a merge keeps it. `ticket_outcome`, `ticket_outcome_at` and `hours_to_outcome` exist only on the Elasticsearch document. A merge that re-indexes the document after an outcome erases them. The outcome is never stamped twice, so that ticket drops out of the outcome panels.
- A repeated proposal merges into its first reflection document (`CaptainLogManager._merge_into_existing`). It adds no document, so the health shares count documents, not turns.

The `promotion_run` event is one document per non-dry run in `agent-captains-funnel-events-*`: `eligible`, `filed`, `linked`, `cap`, and `open_pipeline_count` when the run read it. A run that finds no candidate does not read the count.

---

## 9. Error Handling

| Failure | Behavior |
|---------|----------|
| Linear MCP unavailable | Skip polling/promotion cycle, log warning, retry next cycle |
| Issue creation fails | Log error, do not mark CL entry as promoted, retry next run |
| Feedback handler fails | Log error for specific event, continue processing remaining events |
| Re-analysis LLM call fails | Post comment explaining failure, keep original label, retry next cycle |
| State file corrupted | Reset to empty state (may re-process some events, handlers are idempotent) |

---

## 10. Testing Strategy

### Unit tests

- `test_feedback.py`: Label detection, handler dispatch, state persistence, loop guard
- `test_promotion_wired.py`: `create_issue_fn` integration (mock MCP response)
- `test_fre_1611_cap_population.py`: the cap counts pipeline-filed tickets only; `test_fre_1611_tool_cap_and_dedup.py`: the tool honors the cap and the dedup
- `test_feedback_metrics.py`: Acceptance rate calculation, deepen frequency

### Integration tests

- Promotion → Linear: create real issue (or mock MCP), verify state and labels
- Deepen flow: create issue → add Deepen label → verify comment posted and labels updated
- Budget pause: set `AGENT_SESHAT_OPEN_TICKET_CAP` to the open `pipeline-filed` count → verify promotion skipped with the `throttled_budget` event
- Rejection suppression: reject → verify same fingerprint blocked for configured days

### Manual validation

- Create 3–5 real proposals via the promotion pipeline
- Apply each feedback label from the Linear mobile app
- Verify agent responses within one scheduler cycle
- Review comment quality (Deepen, Too Vague responses)

---

## 10a. Implementation Status (as of 2026-04-04)

### Phase 1: Wire and ship — **DONE**

All steps (0–5c) are implemented:

- `captains_log/linear_client.py` — `LinearClient` wrapper (Step 1)
- `service/app.py` — `LinearClient` created from `AGENT_LINEAR_API_KEY` (no MCP gateway), injected into scheduler and event bus consumers (Step 2)
- `captains_log/promotion.py` — accepts `create_issue_fn` + `linear_client`, defaults updated (Step 3)
- `captains_log/suppression.py` — fingerprint suppression registry (Steps 5a–5c)
- `brainstem/scheduler.py` — daily feedback polling integrated (Step 5)
- Budget monitoring in `FeedbackPoller.process_feedback()` (Step 5)

### Phase 2: Feedback loop — **DONE**

All steps (6–12) are implemented:

- `captains_log/feedback.py` — `FeedbackPoller` with state persistence, all 6 handlers (Approved, Rejected, Deepen, Too Vague, Duplicate, Defer), re-evaluation loop guard (Steps 6–12)
- `events/pipeline_handlers.py` — event bus consumers for `feedback.received` (insights + suppression) and `promotion.issue_created` (captain-log reflection)
- `brainstem/scheduler.py` — `_publish_feedback_events()` publishes `FeedbackReceivedEvent` after processing

### Phase 3: Meta-learning — **PENDING**

- `build_feedback_insights_handler()` in `pipeline_handlers.py` is a stub (logs signal only)
- `InsightsEngine.analyze_feedback_patterns()` existed (`insights/engine.py`, removed in FRE-1982) and read `telemetry/feedback_history/*.json`. No job calls it, so it produces no insight yet
- The Grafana dashboard above (FRE-1612) replaces the Kibana dashboards, which were never built

### Phase 4: Evaluate — **NOT STARTED**

Requires Phase 3 + 4 weeks of real data.

### Event Bus integration (ADR-0041)

Promotion and insights are triggered by `consolidation.completed` events (not a weekly schedule). Each stage checks its own flag first (FRE-1611). Feedback side-effects flow through `stream:feedback.received` to decoupled consumers. See ADR-0040 addendum.

---

## 11. File Changes Summary

| File | Change |
|------|--------|
| `src/personal_agent/captains_log/feedback.py` | **New**: `FeedbackPoller`, `FeedbackHandler`, handlers, `FeedbackRecord` |
| `src/personal_agent/captains_log/linear_client.py` | **New**: Thin wrapper around `MCPGatewayAdapter` for Linear tools |
| `src/personal_agent/captains_log/promotion.py` | Modify: accept MCP-backed `create_issue_fn`, default state → `Needs Approval`, add Linear-side dedup check |
| `src/personal_agent/captains_log/manager.py` | Modify: expand `_find_entry_by_fingerprint()` to match any status; add suppression file check |
| `telemetry/feedback_history/suppressed_fingerprints.json` | **New** (gitignored): rejected proposal suppression registry |
| `src/personal_agent/brainstem/scheduler.py` | Modify: inject `create_issue_fn`, add daily feedback polling job |
| `src/personal_agent/insights/engine.py` | Modify: add `analyze_feedback_patterns()` using local history |
| `src/personal_agent/config/settings.py` | Modify: add feedback loop settings |
| `telemetry/feedback_history/` | **New directory** (gitignored): preserved feedback records |
| `tests/personal_agent/captains_log/test_feedback.py` | **New**: unit + integration tests |
| `tests/personal_agent/captains_log/test_promotion_wired.py` | **New**: wired promotion tests |

---

## 12. Implementation Sequence

### Phase 1: Wire and ship

| Step | Task | Effort | Test |
|------|------|--------|------|
| 0 | ~~Configure Linear MCP authorization in Docker MCP toolkit~~ | — | **Done** — already authorized |
| 1 | Create `linear_client.py` wrapper around `MCPGatewayAdapter` | S | Unit: mock MCP responses |
| 2 | Wire `create_issue_fn` into scheduler/promotion | S | Unit: verify issue creation call |
| 3 | Update `PromotionPipeline` defaults (state, labels, cap) | S | Unit: verify defaults |
| 4 | Create feedback labels in Linear (one-time setup) | S | Manual: verify in Linear UI |
| 5 | Add issue budget monitoring | S | Unit: threshold logic |
| 5a | Expand `_find_entry_by_fingerprint()` to match any status (not just AWAITING_APPROVAL) | S | Unit: verify merge into APPROVED entry doesn't re-promote |
| 5b | Add suppression file check to `save_entry()` | S | Unit: suppressed fingerprint → entry silently dropped |
| 5c | Add Linear-side dedup check in promotion pipeline | S | Unit: mock duplicate found → skip creation |

### Phase 2: Feedback loop

| Step | Task | Effort | Test |
|------|------|--------|------|
| 6 | Build `FeedbackPoller` with state persistence | M | Unit: detection, idempotency |
| 7 | Implement `Approved` handler | S | Unit + integration |
| 8 | Implement `Rejected` handler (cancel + suppress) | S | Unit + integration |
| 9 | Implement `Deepen` handler (model escalation + comment) | M | Unit + integration |
| 10 | Implement `Too Vague` handler (refinement + comment) | M | Unit + integration |
| 11 | Implement `Duplicate` handler | S | Unit + integration |
| 12 | Add feedback polling to scheduler | S | Integration |

### Phase 3: Meta-learning

| Step | Task | Effort | Test |
|------|------|--------|------|
| 13 | Add `analyze_feedback_patterns()` to insights engine | M | Unit: metric calculation |
| 14 | Feed feedback metrics into the insights analysis | S | Integration |
| 15 | Add Grafana dashboard panels | S | Manual verification |

### Phase 4: Evaluate (4+ weeks)

| Step | Task | Effort | Test |
|------|------|--------|------|
| 16 | Run pipeline with real proposals | — | Manual: review quality |
| 17 | Measure acceptance rate, deepen frequency | — | Dashboard review |
| 18 | Decide: tune model tier, adjust criteria | — | ADR amendment |

---

## 13. Open Questions

1. ~~**MCP invocation from scheduler**~~: **Resolved.** Linear MCP is available in the Docker MCP toolkit. The agent's `MCPGatewayAdapter` (`src/personal_agent/mcp/gateway.py`) can invoke Linear tools directly from background processes without Cursor. The `linear_client.py` wrapper calls Linear tools through the gateway adapter. Authorization config for the Linear MCP in the Docker toolkit needs to be set up (API key in Docker MCP config).

2. **Model for Deepen re-analysis**: Use `insights_role` (currently same tier as `captains_log_role`), or explicitly escalate to a higher tier? The spec assumes escalation but the exact model should be configurable.

3. **Feedback on non-agent issues**: Should the poller ignore issues that weren't created by the promotion pipeline? Yes — filter by `Improvement` + `PersonalAgent` labels to avoid processing manually-created issues.

4. **Comment parsing**: Phase 3+ could parse freeform comments from the owner as additional feedback. Deferred — labels are sufficient for v1.

5. ~~**Linear API from background process**~~: **Resolved.** Linear MCP runs in the Docker MCP toolkit, authenticated via its own config (not Cursor's session). The agent service can call Linear tools independently.

---

## 14. Success Criteria

After 4 weeks of operation:

- [ ] At least 10 proposals promoted to Linear via the pipeline
- [ ] Project owner has applied feedback labels to at least 5 proposals
- [ ] Acceptance rate is tracked and visible in insights output
- [ ] At least 1 Deepen cycle has produced a noticeably better re-analysis
- [ ] No `issue_budget_warning` events (open `pipeline-filed` tickets stay under 80 % of the cap)
- [ ] The project owner can articulate whether the proposals are useful

---

## 15. Links

- ADR-0040: `docs/architecture_decisions/ADR-0040-linear-async-feedback-channel.md`
- ADR-0030: `docs/architecture_decisions/ADR-0030-captains-log-dedup-and-self-improvement-pipeline.md`
- Promotion pipeline: `src/personal_agent/captains_log/promotion.py`
- Scheduler: `src/personal_agent/brainstem/scheduler.py`
- Insights engine: `src/personal_agent/insights/engine.py`
- Captain's Log models: `src/personal_agent/captains_log/models.py`
- Cognitive Architecture Redesign v2 §7: `docs/specs/COGNITIVE_ARCHITECTURE_REDESIGN_v2.md`
