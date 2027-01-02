/**
 * AG-UI event types mirroring the Seshat backend wire format.
 *
 * Backend source: src/personal_agent/transport/agui/adapter.py
 * Internal events: src/personal_agent/transport/events.py
 *
 * See: docs/architecture_decisions/ADR-0075-websocket-transport.md
 */

// --------------------------------------------------------------------------
// AG-UI event envelope (server → client)
// --------------------------------------------------------------------------

export type AGUIEventType =
  | 'TEXT_DELTA'
  /** The full current answer text; the client replaces its answer with it (FRE-675). */
  | 'TEXT_SNAPSHOT'
  /** A text before a tool call that stays in the conversation (FRE-1953). */
  | 'TEXT_NOTE'
  /** Live-only chunk of the model's reasoning (FRE-675). Never persisted, so `seq` is null. */
  | 'THINKING_DELTA'
  | 'TOOL_CALL_START'
  | 'TOOL_CALL_END'
  | 'PHASE_START'
  | 'PHASE_END'
  | 'STATE_DELTA'
  | 'INTERRUPT'
  | 'tool_approval_request'
  /** An approval card was answered, in the app or from the phone (FRE-1998 part C). */
  | 'tool_approval_resolved'
  | 'CONSTRAINT_PAUSE'
  | 'CONSTRAINT_RESOLVED'
  | 'CANCELLED'
  | 'RUN_ERROR'
  | 'DONE'
  | 'PONG'
  | 'REPLAY_GAP'
  /** Terminates a reconnect's replay — "that is everything above your watermark" (FRE-1040). */
  | 'REPLAY_COMPLETE'
  /**
   * The server answers a Stop that finds no turn on the session (FRE-2034). Live-only, so `seq` is
   * null. A reconnect with a watermark gets the same fact as `turn_running` on `REPLAY_COMPLETE`.
   * An old server sends neither.
   */
  | 'TURN_STATE';

export interface AGUIEvent {
  type: AGUIEventType;
  data: Record<string, unknown>;
  session_id: string;
  /** Per-session sequence number for reconnect replay. Null for PONG/REPLAY_GAP/REPLAY_COMPLETE. */
  seq: number | null;
  /** Present on TURN_STATE events: `false` when the server runs no turn on the session. */
  turn_running?: boolean;
  /** Present on REPLAY_GAP events — the oldest seq still available. */
  oldest_available_seq?: number;
  /** Present on tool_approval_request events. */
  request_id?: string;
  trace_id?: string;
  tool?: string;
  args?: Record<string, unknown>;
  risk_level?: 'low' | 'medium' | 'high';
  reason?: string;
  expires_at?: string;
}

// --------------------------------------------------------------------------
// Client → server messages
// --------------------------------------------------------------------------

export type ClientMessageType =
  | 'CONNECT'
  | 'PING'
  | 'APPROVAL_DECISION'
  | 'CONSTRAINT_DECISION'
  | 'USER_CANCEL'
  | 'INTERRUPT_RESPONSE'
  | 'DEV_JOB_BUDGET_DECISION'
  | 'DEV_JOB_STOP';

export interface ClientMessage {
  type: ClientMessageType;
  /** Last received seq (CONNECT only). */
  last_seq?: number;
  /** Target request (APPROVAL_DECISION, CONSTRAINT_DECISION, INTERRUPT_RESPONSE). */
  request_id?: string;
  /** Decision value (APPROVAL_DECISION, DEV_JOB_BUDGET_DECISION, or action_id for CONSTRAINT_DECISION). */
  decision?: string;
  /** The dev-agent job (DEV_JOB_BUDGET_DECISION, DEV_JOB_STOP). */
  job_id?: string;
  /** The budget step that the card showed (DEV_JOB_BUDGET_DECISION). */
  step?: number;
  /** Choice value (INTERRUPT_RESPONSE). */
  choice?: string;
  /** The id of the turn that the Stop is for (USER_CANCEL, FRE-2034). An old server ignores it. */
  client_msg_id?: string;
  /** Optional reason (APPROVAL_DECISION). */
  reason?: string;
  /** "Remember this choice" flag (CONSTRAINT_DECISION). */
  remember?: boolean;
  /** The model chosen on a card that offers a choice (APPROVAL_DECISION, FRE-1824). */
  model?: string;
  /** The answers to a question card, one for each question in order (APPROVAL_DECISION, FRE-1874). */
  answers?: QuestionAnswer[];
}

// --------------------------------------------------------------------------
// Typed data payloads for each AG-UI event type
// --------------------------------------------------------------------------

/** TEXT_DELTA payload — streaming text chunk from LLM. */
export interface TextDeltaData {
  text: string;
}

/** TOOL_CALL_START payload — tool invocation has begun. */
export interface ToolCallStartData {
  tool_name: string;
  args: Record<string, unknown>;
  /** The call's id (FRE-1551); absent on events from an emitter that sends none. */
  tool_call_id?: string;
}

/** TOOL_CALL_END payload — tool invocation completed. */
export interface ToolCallEndData {
  tool_name: string;
  result: string;
  /** The id of the call that ended (FRE-1551); absent when the start carried none. */
  tool_call_id?: string;
  /** The failure of a failed call (FRE-1930): the contract's code and message, never the arguments. */
  error?: { code: string; message: string };
}

/**
 * The closed set of inference / human-wait phases the transport announces
 * (ADR-0123 §1-§2). Mirrors `personal_agent.transport.events.Phase`.
 */
export type PhaseName =
  | 'planning'
  | 'synthesis'
  | 'artifact_build'
  | 'expansion'
  | 'sub_agent'
  | 'waiting_for_choice';

/** PHASE_START payload — an inference / human-wait phase began (ADR-0123 §2). */
export interface PhaseStartData {
  phase: PhaseName;
  phase_id: string;
  /**
   * ISO-8601 UTC server timestamp of the phase start. Held verbatim by the
   * client — never reparsed/reserialized — so a reconnect can assert
   * byte-equality against the persisted event (ADR-0123 AC-3(b)).
   */
  started_at: string;
  detail: string | null;
  /** The parent's phase_id when this is a concurrent child (AC-8). */
  parent_id: string | null;
}

/**
 * One entry in a `phase_state` full-state snapshot — a currently-active phase
 * (ADR-0123 §6, FRE-986). Same fields as PHASE_START's data minus the routing
 * `session_id`; `started_at` is held verbatim (AC-3(b)).
 */
export interface PhaseSnapshotEntry {
  phase: PhaseName;
  phase_id: string;
  started_at: string;
  detail: string | null;
  parent_id: string | null;
}

/**
 * `phase_state` STATE_DELTA payload — the complete set of currently-active phases
 * for the session, a full-state replacement (ADR-0123 §6). The newest one wins, so
 * a reconnecting client converges from it alone and self-corrects a dropped PHASE_END.
 */
export interface PhaseStateData {
  active: PhaseSnapshotEntry[];
}

/** PHASE_END payload — an inference / human-wait phase ended (ADR-0123 §2). */
export interface PhaseEndData {
  phase: PhaseName;
  phase_id: string;
  parent_id: string | null;
  /**
   * `false` when the phase ended because the wrapped work raised (FRE-936 /
   * AC-9(b)) — `phase_span`'s pairing guarantee means PHASE_END fires on
   * every exit, success or exception, so this is what distinguishes them.
   * Absent on events persisted before this field shipped; treated as `true`.
   */
  ok?: boolean;
  /**
   * ISO-8601 server stamp of the phase end (ADR-0142). The client uses it as the
   * end, so a phase replayed after a reload keeps its real duration (FRE-1543).
   */
  ended_at?: string;
}

/** Job states of the development agent (ADR-0159 D9.2). */
export type DevJobState =
  | 'queued'
  | 'running'
  | 'awaiting_budget'
  | 'checking'
  | 'delivering'
  | 'succeeded'
  | 'failed'
  | 'failed_check'
  | 'cap_reached'
  | 'cost_unknown'
  | 'timed_out'
  | 'cancelled'
  | 'stopped_by_owner';

/** One step of the publish check (ADR-0159 D7), as stored in `dev_jobs.check_result`. */
export interface DevJobCheckStep {
  name: string;
  passed: boolean;
  messages?: string[];
}

/** `dev_jobs.check_result`: the publish check's result. */
export interface DevJobCheckResult {
  passed: boolean;
  steps?: DevJobCheckStep[];
}

/**
 * The open budget question of a job at `awaiting_budget` (ADR-0159 Amendment 1, A1.5).
 * Backend source: `dev_agent/job_card.py::_budget`. Amounts are decimal USD strings.
 */
export interface DevJobBudget {
  /** The step number. The answer names it, so an answer to an old card does nothing. */
  step: number;
  /** The cap that did not fit the refused call. */
  binding_cap: 'job' | 'month';
  /** What that cap lacked for the call. */
  needed_usd: string;
  /** What Extend adds (to the job, or to the month when only the month lacked room). */
  extend_usd: string;
  /** What Extend adds to the job cap. Absent on cards before the review of FRE-1826. */
  job_amount_usd?: string;
  /** What Extend adds to the month ceiling; "0" when the month had room. */
  month_amount_usd?: string;
  /** ISO instant at which the job stops if nobody answers. */
  answer_by: string;
}

/** The server's result for an owner's answer to a budget step. */
export interface DevJobBudgetAnswer {
  step: number;
  result: string;
}

/** The server's result for the owner's Stop request (ADR-0159 Amendment 2, FRE-1948). */
export interface DevJobStopAnswer {
  result: string;
}

/**
 * `dev_job` STATE_DELTA payload — the complete state of the job card (ADR-0159 D10.6, FRE-1688).
 *
 * Every payload is the full card, so the newest wins. Spend and cap are decimal strings of the
 * `dev_jobs` row, in USD. Backend source: `dev_agent/job_card.py::card_payload`.
 */
export interface DevJobCardData {
  event: 'state' | 'step' | 'end';
  job_id: string;
  mode: 'build' | 'fix';
  /**
   * A3: every kind but `page` builds a program with its own tests and publishes no page. Absent on
   * older cards. `rust` and `go` come with ADR-0159 Amendment 2 (FRE-1963).
   */
  kind?: 'page' | 'python' | 'rust' | 'go';
  state: DevJobState;
  ended: boolean;
  /** The latest step of the OpenCode event stream; null when none arrived. */
  step: string | null;
  spend_usd: string | null;
  cap_usd: string | null;
  failure_reason: string | null;
  check_result: DevJobCheckResult | null;
  /** The repo name, for the delete button (FRE-1976). Absent on older cards. */
  repo?: string | null;
  /** FRE-1976: when the owner deleted the repo. Then `repo_url` and `branch_url` are null. */
  repo_deleted_at?: string | null;
  repo_url: string | null;
  /** A2.5: the job branch on GitHub, when the gateway pushed a head. Absent on older cards. */
  branch_url?: string | null;
  /** A2.2.4: `save_too_large` or `save_failed` when the save step gave no save commit. */
  save_problem?: string | null;
  result_artifact_id: string | null;
  /** D8.9: true when main moved to the result, false when it did not, null when unknown. */
  main_moved: boolean | null;
  /** A1.5: the open question while the state is `awaiting_budget`; null otherwise. */
  budget?: DevJobBudget | null;
  /**
   * What the server did with the owner's last answer (FRE-1826 review, note 3). `accepted` keeps
   * the buttons off. Any other result (`busy`, `no_supervisor`, `error`, ...) turns them on again.
   */
  budget_answer?: DevJobBudgetAnswer | null;
  /**
   * What the server did with the owner's Stop request (FRE-1948). `accepted` and `already_stopped`
   * mean that the job is stopping. Any other result changed nothing and turns the button on again.
   */
  stop_answer?: DevJobStopAnswer | null;
  /**
   * FRE-1975: the programs to download. Absent on older cards and empty for a job that offers none,
   * so the card shows no download either way.
   */
  programs?: DevJobProgram[];
  /**
   * FRE-1975: why a job that succeeded offers no program (`no_program`, `too_large`, `not_a_program`,
   * `not_linux_x86_64`, `not_darwin_arm64` or `unavailable`), or null.
   */
  program_note?: string | null;
}

/**
 * One program that a finished Rust or Go job offers for download (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975,
 * FRE-1968). A job can hold one for each system (`linux-x86_64`, `darwin-arm64`). The server sends it only for a job that succeeded and whose repo
 * is not deleted. It holds no storage key.
 */
export interface DevJobProgram {
  /** The system that the program runs on, for example `linux-x86_64`. */
  system: string;
  /** The name of the download. */
  file_name: string;
  size_bytes: number;
  /** The SHA-256 of the file, in hex. */
  sha256: string;
  /** The lowest glibc version that the program needs, or null when it names none. */
  libc_floor: string | null;
}

/**
 * STATE_DELTA payload — agent state change.
 *
 * The key ``context_window`` carries a float in [0, 1] representing
 * context budget consumed (used by ContextBudgetMeter).
 */
export interface StateDeltaData {
  key: string;
  value: unknown;
}

/** INTERRUPT payload — HITL approval request. */
export interface InterruptData {
  context: string;
  options: string[];
}

/** One model that an approval card offers (ADR-0159 Amendment 1, Q2). */
export interface ModelChoiceOption {
  /** The catalog key. Sent back in the decision. */
  id: string;
  label: string;
  /** Catalog price per million input tokens, in USD. */
  input_usd_per_mtok: string;
  /** Catalog price per million output tokens, in USD. */
  output_usd_per_mtok: string;
}

/** The models that an approval card offers, and the one that is selected at first. */
export interface ModelChoice {
  options: ModelChoiceOption[];
  default: string;
}

/**
 * tool_approval_request payload — primitive tool awaiting human approval.
 *
 * The agent has paused execution and will not proceed until the user
 * sends an APPROVAL_DECISION message over the WebSocket connection.
 * The request expires at ``expires_at``; the UI should auto-deny on timeout.
 */
export interface ToolApprovalRequestData {
  request_id: string;
  trace_id: string;
  tool: string;
  args: Record<string, unknown>;
  risk_level: 'low' | 'medium' | 'high';
  reason: string;
  /** ISO-8601 UTC timestamp after which the backend auto-denies. */
  expires_at: string;
  /** The worker type that asks, or null for the primary agent (ADR-0156 D8.3). */
  worker: string | null;
  /**
   * Whether the card offers "Allow for this session". Only a call that matched no
   * permission rule offers it; an explicit ask rule never does (ADR-0156 D8.3).
   */
  session_option: boolean;
  /**
   * The models that the card lets the owner choose from (ADR-0159 Amendment 1, Q2). Absent on
   * a card with no choice; the decision then names no model.
   */
  model_choice?: ModelChoice;
  /**
   * True after a decision that did not leave on an open socket (FRE-1914). The card stays open
   * and says so. The PWA sets it. The server never sends it.
   */
  send_failed?: boolean;
}

/** An approval card that the owner answered from the phone (FRE-1998 part C). */
export interface PhoneAnsweredApproval {
  request_id: string;
  /** What the owner chose. Any approval counts as "allowed". */
  decision: 'approve' | 'approve_session' | 'deny';
}

/** One choice of a question (FRE-1874). */
export interface AskOwnerChoice {
  label: string;
  description?: string;
}

/** One question of an `ask_owner` card. The card always adds a free-text "Other". */
export interface AskOwnerQuestion {
  text: string;
  choices: AskOwnerChoice[];
  multi_select: boolean;
}

/** The owner's answer to one question: the chosen labels and the free text. */
export interface QuestionAnswer {
  selected: string[];
  other: string | null;
}

/** An `ask_owner` card that waits for the owner. */
export interface PendingQuestion {
  request_id: string;
  /** ISO-8601 UTC timestamp after which the backend gives the model a "no answer" result. */
  expires_at: string;
  questions: AskOwnerQuestion[];
  /**
   * True once nothing waits for the answers on the server: the turn ended (DONE or RUN_ERROR).
   * The card then sends the answers as a chat message.
   */
  late: boolean;
  /** True after a send that did not leave on an open socket. The card tells the owner. */
  send_failed: boolean;
}

/** An `ask_owner` card that the owner answered. The card shows it read-only. */
export interface AnsweredQuestion {
  request_id: string;
  questions: AskOwnerQuestion[];
  answers: QuestionAnswer[];
}

// --------------------------------------------------------------------------
// UI-layer domain types
// --------------------------------------------------------------------------

export interface ToolCall {
  /** Tool name as reported by the backend. */
  name: string;
  /** The call's id, when the backend sent one (FRE-1551). Pairs an end with its own start. */
  callId?: string;
  /** ``running`` while executing; ``completed`` once TOOL_CALL_END received. */
  status: 'running' | 'completed';
  /** Human-readable result summary (populated on completion). */
  result?: string;
  /** The contract's failure code of a failed call (FRE-1930). */
  errorCode?: string;
  /** The contract's failure message of a failed call (FRE-1930). */
  errorMessage?: string;
}

/**
 * A phase instance in the live turn-progress surface (ADR-0123 T3, FRE-936).
 *
 * `running` resolves to `completed`/`error` on its own PHASE_END (keyed by
 * `ok`). As a backstop — when no matching PHASE_END arrives, e.g. a dropped
 * best-effort emission — a terminal transport event sweeps any still-running
 * phase directly: CANCELLED → `cancelled`, RUN_ERROR → `error`, DONE →
 * `completed` (a normal turn end must never leave a phase spinning).
 */
export interface PhaseNode {
  phaseId: string;
  phase: PhaseName;
  detail: string | null;
  /** Raw server ISO-8601 timestamp, held verbatim (ADR-0123 AC-3(b)). */
  startedAt: string;
  state: 'running' | 'completed' | 'cancelled' | 'error';
  /** The parent's phaseId when this is a concurrent child (AC-8); null for a top-level phase. */
  parentId: string | null;
  /**
   * Client-observed `Date.now()` at the moment this phase left `running`.
   * PHASE_END carries no server end timestamp, so this freezes the
   * displayed duration on resolution — without it a completed phase's
   * elapsed time would keep growing from `startedAt` forever, contradicting
   * its own checkmark. `null` while still running.
   */
  endedAt: number | null;
  /**
   * `true` when this node was resolved to `completed` by the `phase_state`
   * snapshot safety net (its own PHASE_END was dropped), rather than by an
   * authoritative PHASE_END (ADR-0123 §6, FRE-986). Such a provisional
   * completion remains *upgradable* — a later RUN_ERROR / CANCELLED still
   * refines it to `error` / `cancelled`; a genuinely PHASE_END-completed node
   * (unmarked) is never touched by those sweeps.
   */
  snapshotResolved?: boolean;
}

/**
 * One phase's record in a collapsed per-turn summary (ADR-0123 T4, FRE-937).
 * Same identity/detail fields as PhaseNode, but terminal-only (`state` never
 * `running`) and with `durationMs` computed rather than raw timestamps.
 */
export interface PhaseSummaryEntry {
  phaseId: string;
  phase: PhaseName;
  detail: string | null;
  /** `(endedAt ?? now) - startedAt` — see PhaseNode.endedAt for the client-observed-end caveat. */
  durationMs: number;
  state: 'completed' | 'cancelled' | 'error';
  /** The parent's phaseId when this was a concurrent child (AC-8); null for a top-level phase. */
  parentId: string | null;
}

/**
 * One tool call in a collapsed per-turn summary (FRE-1551). `unfinished` is a call whose
 * end never arrived; `unknown` is a call read from a history stored before the outcome
 * was kept (the server never writes it).
 */
export interface ToolSummaryEntry {
  name: string;
  status: 'completed' | 'failed' | 'unfinished' | 'unknown';
  /** The contract's failure code of a failed call (FRE-1930). */
  errorCode?: string;
  /** The contract's failure message of a failed call (FRE-1930). */
  errorMessage?: string;
}

/**
 * The collapsed, persistent record of a completed/cancelled/failed turn's
 * phase surface (ADR-0123 §7, T4/FRE-937) — attached to the turn's ChatMessage
 * once it terminates. Derived entirely from already-persisted, sequenced
 * events; introduces no new server-side storage.
 */
export interface TurnSummary {
  phases: PhaseSummaryEntry[];
  /** One entry per tool call in the turn, in call order (FRE-1551). */
  tools: ToolSummaryEntry[];
  terminalState: 'completed' | 'cancelled' | 'error';
}

/**
 * A text the model wrote before a tool call, kept as part of the conversation (FRE-1953).
 * It is shown in its place among the tool steps, and it is not part of the answer.
 */
export interface TurnNote {
  text: string;
  /** How many tool calls the turn had started before this note. */
  toolsBefore: number;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: Date;
  /** The notes of this assistant turn, in order (FRE-1953). Absent for a turn without notes. */
  notes?: TurnNote[];
  /** Tool calls associated with this assistant turn. */
  toolCalls?: ToolCall[];
  /**
   * Collapsed per-turn summary (ADR-0123 T4, FRE-937), attached on DONE/
   * CANCELLED/RUN_ERROR when the turn had at least one phase or tool call.
   * Presence of this field is what StreamingChat treats as "this turn has
   * collapsed" (see `isTurnCollapsed` in lib/phase-summary.ts).
   */
  phaseSummary?: TurnSummary;
  /** Trace ID from the backend, populated on DONE event or when hydrating from history. */
  traceId?: string;
  /**
   * True once the DONE event has been received for this assistant turn.
   * Gates rendering of post-completion controls (e.g. TurnRating).
   * Never set mid-stream; always false/absent for user messages.
   */
  complete?: boolean;
  /**
   * Previously-submitted 0–3 rating for this turn, hydrated from history
   * (FRE-426). Undefined when the turn has not been rated. Seeds TurnRating
   * so a rated turn renders solid (vs the faint default) across reloads.
   */
  rating?: number;
  /**
   * Set for a message that the owner sent while a turn ran and that the running turn took
   * (FRE-1997, stage 2). `read`: the model call that held it has returned, and the bubble says
   * "Seshat read this". `sent`: it is in the conversation, but no call has returned for it yet,
   * or the turn ended first. The bubble then says "Sent during the answer".
   */
  midTurn?: 'read' | 'sent';
  /** The ids of the queued messages that this bubble holds, so a replayed event adds it once. */
  queuedIds?: string[];
}

// --------------------------------------------------------------------------
// Model catalog + selection (ADR-0121 — Path removed, model picker)
// --------------------------------------------------------------------------

/** A single catalog deployment, as offered to the model picker (§2 of the ADR). */
export interface DeploymentView {
  key: string;
  id: string;
  provider: string;
  placement: 'local' | 'cloud';
  kind: string;
  status: string;
  summary: string | null;
  context_length: number;
  /** Maximum output tokens, or `null` for the provider default (backend: `ModelDefinition.max_tokens: int | None`). */
  max_tokens: number | null;
  supports_vision: boolean;
  supports_pdf_document: boolean;
  input_cost_per_token: number | null;
  output_cost_per_token: number | null;
  /** Names of the catalog modes this deployment declares (ADR-0157 D5). Optional for older fixtures. */
  modes?: string[];
  /**
   * True while the server answers this local model through its hosted fallback (FRE-2048). The
   * server decides with the same function that switches the call. Optional for older fixtures.
   */
  in_fallback?: boolean;
  /** The provider of the fallback entry (for example `nextbit`), set with `in_fallback`. */
  fallback_provider?: string | null;
}

/** A single provider row, for the observe view's provider table. */
export interface ProviderView {
  key: string;
  placement: 'local' | 'cloud';
  available: boolean;
  summary: string | null;
  max_concurrency: number;
}

/** Per-role entry in the config-read payload. */
export interface SessionConfigRole {
  open: boolean;
  /** Resolved deployment key — the session's live selection, or the catalog
   *  default when there is no session (sessionless read) or no stored
   *  selection (FRE-938). Optional only for defensive typing. */
  resolved?: string;
  /** How `resolved` was determined — `"server-hydrated"` or `"default"`. */
  provenance?: string;
  /** Present only for `open` roles. */
  candidates?: DeploymentView[];
}

/** The three Seshat effort levels (ADR-0157 D1). */
export type SeshatEffort = 'fast' | 'standard' | 'deep';

/**
 * The catalog mode each effort level requests, or `null` for the deployment's
 * `default_mode` (ADR-0157 D1, D5). A level shows its mode only when the selected
 * deployment lists it in `DeploymentView.modes`.
 */
export type EffortLevelModes = Record<SeshatEffort, string | null>;

/** Response shape shared by `GET /{id}/config` and the sessionless `GET /config`. */
export interface SessionConfig {
  session_id?: string;
  roles: Record<string, SessionConfigRole>;
  providers: ProviderView[];
  /** The stored effort level — session-scoped read only (ADR-0157 D2). */
  seshat_effort?: SeshatEffort;
  /** `server-hydrated` or `default` — session-scoped read only. */
  effort_provenance?: string;
  /** The mode each level requests (ADR-0157 D5). */
  effort_levels?: EffortLevelModes;
}

/** Pending HITL interrupt requiring user decision. */
export interface PendingInterrupt {
  context: string;
  options: string[];
  sessionId: string;
}

// --------------------------------------------------------------------------
// Constraint governance (ADR-0076)
// --------------------------------------------------------------------------

/** CONSTRAINT_PAUSE payload — harness constraint about to fire. */
export interface ConstraintPauseData {
  constraint: string;
  context: string;
  /** Valid action_id values, mapped to labels via CONSTRAINT_ACTION_LABELS. */
  options: string[];
  default_option: string;
  /** ISO-8601 UTC timestamp after which the default fires. */
  expires_at: string;
}

/** CONSTRAINT_RESOLVED payload — a pause was resolved. */
export interface ConstraintResolvedData {
  constraint: string;
  action_id: string;
  resolution: 'user_choice' | 'timeout_default' | 'connection_lost' | 'user_cancel';
}

/** Pending constraint pause requiring a DecisionCard. */
export interface PendingConstraint extends ConstraintPauseData {
  request_id: string;
}

/** A constraint pause that has been resolved — rendered as a collapsed pill. */
export interface ResolvedConstraint {
  request_id: string;
  constraint: string;
  action_id: string;
  resolution: ConstraintResolvedData['resolution'];
}

/**
 * Live metrics for the two-lane status bar (STATE_DELTA key=turn_status).
 *
 * Session lane (ADR-0092 §D9): persists across turns — cumulative cost,
 * context occupancy, and the three per-mechanism compaction signals.
 * Engagement lane: per-harness-run tool count (FRE-553).
 */
export interface TurnStatus {
  // Engagement lane — per-harness-run, resets on next user input
  context_tokens: number;
  /**
   * Server-resolved context-window ceiling; `null` until it resolves (FRE-961 /
   * ADR-0123 §5). Same absent-vs-zero contract as `tool_iteration_max` below: the
   * server sends `null` (not a fabricated 0) before the turn's real ceiling lands, so
   * the client renders "—" rather than a misleading 0% bar. Typed nullable so a 0-seed
   * cannot be reintroduced without changing the type.
   */
  context_max: number | null;
  /**
   * Live tool iteration and its server-resolved ceiling.
   *
   * `null` means **not yet received** and is deliberately distinct from `0`
   * (FRE-928 AC-4 / FRE-935): the client must never invent a ceiling. A seeded
   * constant of 6 once rendered an amber "4 of 6" near-limit warning during a turn
   * whose real ceiling was 25 — a warning computed from a placeholder spends the
   * user's trust on a fiction. The server sends both fields on every turn_status,
   * so the client has no need to guess. Typed as nullable so a seed cannot be
   * reintroduced without changing the type.
   */
  tool_iteration: number | null;
  tool_iteration_max: number | null;
  turn_cost_usd: number;
  // Session lane — persists across turns (ADR-0092 §D9)
  session_cost_usd: number;
  session_context_tokens: number;
  compaction_count: number;
  cache_reset_count: number;
  quality_alert_count: number;
  /** Transient this-turn A alert; null when no gateway budget compaction fired. */
  quality_alert: { severity: string; phases_fired: string[] } | null;
}

/**
 * RUN_ERROR payload — classified turn failure (FRE-398).
 *
 * Backend source: ClassifiedErrorEvent (transport/events.py).
 * Rendered by ClassifiedErrorCard; action ids wired in FRE-399.
 */
export interface ClassifiedErrorData {
  category:
    | 'model_server'
    | 'timeout'
    | 'connection'
    | 'rate_limit'
    | 'budget_denied'
    | 'tool_failure'
    | 'generic';
  reason: string;
  next_step: string;
  /** Stable action ids: "retry", "switch_to_cloud", "stop". */
  actions: string[];
  /** True when partial tool-result synthesis was salvaged into the reply. */
  partial: boolean;
}

// --------------------------------------------------------------------------
// FRE-1702, FRE-1722 — settings menu (GET /api/v1/settings)
// --------------------------------------------------------------------------

/** The source that wins for a parameter's next-turn value. */
export type SettingSource = 'code default' | '.env' | 'config file' | 'database row' | 'session' | 'override';

/** A JSON-compatible parameter value. A secret or infrastructure value is "set" or "not set". */
export type SettingValue =
  | string
  | number
  | boolean
  | null
  | SettingValue[]
  | { [key: string]: SettingValue };

/** The edit control of a row. `kind` names the write that the control calls. */
export interface SettingEdit {
  kind:
    | 'role_binding'
    | 'saved_choice'
    | 'effort_default_level'
    | 'effort_preset'
    | 'budget_cap'
    | 'setting'
    | 'session_primary'
    | 'session_effort'
    | 'location_consent';
  /** The values that a select offers. Empty for a preset and a cap. */
  options: string[];
  /** The stored or bound value. Null when nothing is stored, and for a preset. */
  current: string | null;
  /** For a preset, the values that each named field allows. */
  preset_choices?: Record<string, string[]> | null;
  /** For a `setting` kind, which control to show. */
  input?: 'boolean' | 'number' | 'text' | 'select' | 'json' | null;
  /** Whether an empty control saves a null. */
  nullable?: boolean;
}

/** One parameter in the settings menu. */
export interface SettingRow {
  name: string;
  value: SettingValue;
  source: SettingSource;
  /** The value this row overrides, when it overrides one. */
  overrides: { value: SettingValue; source: SettingSource } | null;
  /** True for a saved choice or an override that exists: the Clear button reads it. */
  clearable: boolean;
  note: string | null;
  /** The value that applies with no edit, and where it lives. */
  file_default: { value: SettingValue; source: SettingSource } | null;
  /** The edit control, for a row that this user can edit. */
  edit: SettingEdit | null;
  /** When an edit applies. `read_only` means that no edit reaches this row. */
  applies?: 'next_turn' | 'next_restart' | 'read_only' | null;
  /** Why the row is read-only. */
  read_only_reason?: string | null;
}

/** A menu group. `error` is the fixed code "unavailable" when the group failed to load. */
export interface SettingsGroup {
  id: string;
  title: string;
  rows: SettingRow[];
  error: 'unavailable' | null;
}

/** The whole menu: nine groups, then the System group. */
export interface SettingsMenu {
  groups: SettingsGroup[];
  system: SettingsGroup;
}
