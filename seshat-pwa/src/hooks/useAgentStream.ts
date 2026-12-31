'use client';

import { useState, useCallback, useRef, useEffect } from 'react';

import {
  BudgetDeniedError,
  connectWebSocket,
  getSessionMessages,
  sendChatMessage,
  TurnRunningError,
  VisibilityFixedError,
  type ServerMessage,
  type StreamConnection,
  type UploadedAttachment,
} from '@/lib/agui-client';
import { mergeHistory } from '@/lib/history-merge';
import { submitTurnRating } from '@/lib/submitTurnRating';
import { generateUUID } from '@/lib/uuid';
import type {
  AGUIEvent,
  AnsweredQuestion,
  ChatMessage,
  ClassifiedErrorData,
  ClientMessage,
  DevJobCardData,
  ConstraintPauseData,
  ConstraintResolvedData,
  PendingConstraint,
  PendingInterrupt,
  PendingQuestion,
  PhaseEndData,
  PhaseNode,
  PhaseSnapshotEntry,
  PhaseStartData,
  QuestionAnswer,
  ResolvedConstraint,
  SeshatEffort,
  PhoneAnsweredApproval,
  ToolApprovalRequestData,
  ToolCallEndData,
  ToolCallStartData,
  ToolCall,
  TurnStatus,
  TurnSummary,
} from '@/lib/types';
import {
  loadApprovalDecision,
  storeApprovalDecision,
  type ApprovalDecision,
} from '@/lib/approval-decision-store';
import { ASK_OWNER_TOOL, parseAskOwnerQuestions } from '@/lib/ask-owner';
import { mergeDevJob, parseDevJobCard } from '@/lib/dev-job';
import { EFFORT_LEVELS } from '@/lib/effort';
import type { ConversationVisibility } from '@/lib/visibility';
import { parseModelChoice } from '@/lib/model-choice';
import {
  midTurnFields,
  parseQueueListEvent,
  parseQueueRead,
  parseQueueTurnStarted,
} from '@/lib/queued-messages';
import { parseOutlineEvent, type ServerOutline } from '@/hooks/useSessionOutline';
import { reconcilePhaseSnapshot } from '@/lib/phase-state';
import { buildTurnSummary, parseTurnSummary } from '@/lib/phase-summary';
import { parseLiveNote, parseTurnNotes } from '@/lib/turn-notes';
import { clearStoredTools, mergeTurnStatus, persistTurnStatus } from '@/lib/turn-status-store';

/** Server-authoritative model-selection change, from a `session_selection` STATE_DELTA. */
export interface ServerSelection {
  role: string;
  deploymentKey: string;
}

/** Server-authoritative effort-level change, from a `session_effort` STATE_DELTA (ADR-0157 D2). */
export interface ServerEffort {
  /** The session the event belongs to — a notice for another session must not apply. */
  sessionId: string;
  level: SeshatEffort;
}

/** Server-authoritative value of a conversation, from a `session_visibility` STATE_DELTA (FRE-674). */
export interface ServerVisibility {
  /** The session the event belongs to — a notice for another session must not apply. */
  sessionId: string;
  visibility: ConversationVisibility;
}

/** A send that the server refused with 409 `conversation_visibility_fixed` (FRE-674). */
export interface VisibilityRefusal {
  sessionId: string;
  /** The refused message, so the composer can take it back. */
  text: string;
  attachments: UploadedAttachment[];
}

// --------------------------------------------------------------------------
// Constants
// --------------------------------------------------------------------------

/** localStorage key for persisting the in-progress assistant draft on visibility hide. */
const DRAFT_KEY = (sid: string) => `seshat_bg_draft_${sid}`;

/**
 * Longest tail of the model's reasoning that the thinking line keeps (FRE-675). The line
 * shows one row, and only its end is visible, so older text is dropped.
 */
const THINKING_TAIL_CHARS = 400;

/** Resting "ok" rating persisted on turn completion (FRE-757; == imputation default). */
const RATING_OK_DEFAULT = 2;

/**
 * The APPROVAL_DECISION message of a tool approval card. A deny names no model (FRE-1824).
 * The first send and a re-send after a replay (FRE-1914) build the same message.
 */
function approvalDecisionMessage(
  requestId: string,
  decision: ApprovalDecision,
  model?: string,
): ClientMessage {
  return {
    type: 'APPROVAL_DECISION',
    request_id: requestId,
    decision,
    ...(model !== undefined && decision !== 'deny' ? { model } : {}),
  };
}

// --------------------------------------------------------------------------
// Queue of messages that wait for the running turn (FRE-1997)
// --------------------------------------------------------------------------

/**
 * What the stream tells the owner of the queue list (FRE-1997, stage 1). The list lives in its
 * own hook; the stream only reports what the server said.
 */
export interface QueueSink {
  /**
   * A `queued_messages` event arrived. It may be a replay after a reconnect, so it carries no list
   * into the screen. The queue fetches the true list from the server.
   */
  onQueueEvent: () => void;
  /**
   * A `queue_turn_started` event: the server started a turn with the waiting messages. Called
   * before the user message of the turn is rendered. The queue fetches the true list.
   */
  onTurnStarted: () => void;
  /** The socket connected (again): the list on the screen may be old. */
  onRefresh: () => void;
  /** A send was refused because a turn runs (409): queue the message instead. */
  onTurnRunning: (text: string, attachments: UploadedAttachment[]) => void;
  /** A `fact_check` event (FRE-2011): the whole check of one answer. The facts hook keeps the newest. */
  onFactCheck?: (value: unknown) => void;
}

/** What {@link UseAgentStreamReturn.mergeMessages} did. */
export type MergeOutcome = { kind: 'busy' } | { kind: 'merged'; changed: boolean; added: number };

// --------------------------------------------------------------------------
// Hook return type
// --------------------------------------------------------------------------

export interface UseAgentStreamReturn {
  messages: ChatMessage[];
  isStreaming: boolean;
  activeTools: ToolCall[];
  /**
   * Live turn-progress phases (ADR-0123 T3, FRE-936) — the current turn's
   * inference/human-wait phases with their concurrent children. Resets to
   * `[]` on each new sendMessage; survives a mid-turn WS reconnect
   * untouched (same as activeTools — elapsed is recomputed from the held
   * server timestamp, never from reconnect time).
   */
  phases: PhaseNode[];
  /**
   * The model's reasoning of the current turn as one line (FRE-675): the newest
   * {@link THINKING_TAIL_CHARS} characters, newlines folded to spaces. Live only. It is
   * never part of a message. Empty at the first answer text, at a tool call, and when the
   * turn ends or a new one starts.
   */
  thinking: string;
  /** Live per-turn metrics (ADR-0076); null until first turn_status STATE_DELTA. */
  turnStatus: TurnStatus | null;
  /**
   * Server-authoritative model-selection change from a `session_selection`
   * STATE_DELTA (ADR-0121 §4); null until one arrives. The UI reconciles the
   * picker to this when it changes elsewhere (another tab, a WS reconnect).
   */
  serverSelection: ServerSelection | null;
  /**
   * Server-authoritative effort-level change from a `session_effort` STATE_DELTA
   * (ADR-0157 D2); null until one arrives. It also arrives as the replay on reconnect.
   */
  serverEffort: ServerEffort | null;
  /** Server-authoritative value of the conversation from a `session_visibility` STATE_DELTA (FRE-674). */
  serverVisibility: ServerVisibility | null;
  /** The whole outline of the conversation from the newest `outline` STATE_DELTA (FRE-2015); null until one arrives. */
  serverOutline: ServerOutline | null;
  /** The last send that the server refused because the value of the conversation is fixed (FRE-674). */
  visibilityRefusal: VisibilityRefusal | null;
  /**
   * Card of the session's newest development-agent job, from `dev_job` STATE_DELTAs
   * (ADR-0159 D10.6); null until one arrives. The attach replay carries it too.
   */
  devJob: DevJobCardData | null;
  /** Active constraint pause awaiting a decision (ADR-0076); null when none. */
  pendingConstraint: PendingConstraint | null;
  /** Constraints resolved this turn, rendered as collapsed pills. */
  resolvedConstraints: ResolvedConstraint[];
  /** True after a CANCELLED event — renders the "Stopped by user" pill. */
  cancelled: boolean;
  pendingInterrupt: PendingInterrupt | null;
  /** Pending tool-approval request; non-null while agent is waiting for a decision. */
  pendingApproval: ToolApprovalRequestData | null;
  /**
   * Cards that the owner answered from the phone while this page showed them (FRE-1998 part C).
   * Each one renders as a note: "Allowed from the phone" or "Denied from the phone".
   */
  phoneAnsweredApprovals: PhoneAnsweredApproval[];
  /**
   * Structured Cost-Gate denial from the most recent send (FRE-306). Non-null
   * means the backend returned a 503 with `error="budget_denied"`; the chat
   * UI renders <BudgetDeniedCard> instead of an empty assistant turn.
   * Cleared on the next sendMessage().
   */
  budgetDenied: BudgetDeniedError | null;
  /**
   * Classified turn failure from RUN_ERROR transport event (FRE-398). Non-null
   * when the backend emitted a ClassifiedErrorEvent; renders ClassifiedErrorCard.
   * Cleared on the next sendMessage() or when the user dismisses it.
   */
  classifiedError: ClassifiedErrorData | null;
  /** Dismiss the ClassifiedErrorCard (user action or next send). */
  dismissClassifiedError: () => void;
  sendMessage: (
    text: string,
    sessionId: string,
    primarySelection?: string,
    attachments?: UploadedAttachment[],
    seshatEffort?: SeshatEffort,
    visibility?: ConversationVisibility,
  ) => Promise<void>;
  resolveInterrupt: (choice: string) => void;
  /** Question card of the `ask_owner` tool that waits for the owner (FRE-1874); null when none. */
  pendingQuestion: PendingQuestion | null;
  /** Question cards that the owner answered this turn, shown read-only. */
  answeredQuestions: AnsweredQuestion[];
  /**
   * Answer the pending question card, all questions at once. `late` is true when the question
   * timed out: nothing waits for the answers on the server, so none are sent, and the caller
   * sends them as a chat message. Returns false, and keeps the card open with a notice, when the
   * answers did not leave on an open socket.
   */
  sendQuestionAnswers: (answers: QuestionAnswer[], late?: boolean) => boolean;
  /**
   * Post an approve/deny decision for the current pendingApproval. When the socket is closed
   * the card stays open with `send_failed` (FRE-1914).
   */
  handleApprovalDecision: (
    decision: ApprovalDecision,
    model?: string,
  ) => void;
  /** Send a constraint decision (ADR-0076) and optimistically clear the card. */
  sendConstraintDecision: (requestId: string, actionId: string, remember: boolean) => void;
  /** Send a USER_CANCEL (Stop button) to halt the current turn. */
  sendUserCancel: () => void;
  /**
   * Answer a dev-agent job's budget question (ADR-0159 A1.6). The message has no amount: the
   * server holds the amount of the step.
   */
  sendDevJobBudgetDecision: (jobId: string, step: number, decision: 'extend' | 'stop') => void;
  /** Ask the server to stop a running job (ADR-0159 Amendment 2, FRE-1948). It names the job only. */
  sendDevJobStop: (jobId: string) => void;
  disconnect: () => void;
  clearMessages: () => void;
  /** Replace the message list with a server-hydrated history. */
  seedMessages: (msgs: ChatMessage[]) => void;
  /**
   * FRE-2025: put a fresh answer of the server under the messages that the page shows. It keeps the id
   * of each message that matches, adds the new ones, and touches neither the open socket nor the text
   * of a running answer. It does nothing while a turn runs, and when the page holds a message that the
   * server lacks (`busy`).
   *
   * @param serverWins - The page shows only a copy, so the server's list replaces it as it is.
   */
  mergeMessages: (server: ServerMessage[], serverWins?: boolean) => MergeOutcome;
  seedTurnStatus: (status: TurnStatus | ((prev: TurnStatus | null) => TurnStatus)) => void;
  /**
   * FRE-1543: open the displayed session's socket on a page that holds nothing
   * in memory (load, reload, session switch). Call it after the history has been
   * hydrated. The server answers with the status snapshot and a replay of the
   * turn in flight. A no-op while a send's socket for that session is open.
   */
  attach: (sessionId: string) => void;
  /**
   * True while the WebSocket was lost mid-turn and we are waiting to reconnect.
   * The UI shows a "Reconnecting…" banner while this is set (FRE-236).
   */
  isReconnecting: boolean;
}

// --------------------------------------------------------------------------
// Hook
// --------------------------------------------------------------------------

/**
 * FRE-2034: the facts of one turn that the page shows, for Stop and for the recovery.
 *
 * A send makes one with its id. A turn that the server started (an attach, the queue) has an empty
 * id and no POST. `accepted`: the server knows the turn (the POST was accepted, or the server
 * started it). `pending`/`left`: the send waits for its POST / the POST has left (from then on a
 * Stop cannot hold it back). `stopped`: a Stop came before the POST left. `unsentStop`: a Stop whose
 * frame found the socket closed.
 */
interface TurnState {
  id: string;
  sessionId: string;
  stopped: boolean;
  left: boolean;
  pending: boolean;
  accepted: boolean;
  unsentStop: boolean;
}

/** A turn that the server runs and that this page did not send. */
function serverTurn(sessionId: string, accepted: boolean): TurnState {
  return { id: '', sessionId, stopped: false, left: true, pending: false, accepted, unsentStop: false };
}

/**
 * React hook that manages the full AG-UI streaming lifecycle over WebSocket.
 *
 * Handles:
 * - Sending user messages to the Seshat backend.
 * - Connecting to the AG-UI WebSocket (ADR-0075).
 * - Assembling streaming text deltas into assistant messages.
 * - Tracking tool call lifecycle (TOOL_CALL_START → TOOL_CALL_END).
 * - Surfacing context budget from STATE_DELTA events.
 * - Capturing HITL INTERRUPT events and providing a resolve callback.
 * - Tool approval round-trips via WebSocket (replaces POST /approval).
 * - Reconnect replay via seq numbers and localStorage persistence.
 * - REPLAY_GAP fallback to full session history API.
 *
 * @param activeSessionId - The session currently displayed by the caller
 * (e.g. the `/c/[sessionId]` route param). When this changes to a value
 * other than the session the open WebSocket belongs to, FRE-1414: the stale
 * connection is closed and its live-turn UI state is cleared, so a session
 * switch made without sending a new message can never leave a straggling
 * event from the abandoned session updating the newly displayed one.
 */
export function useAgentStream(
  activeSessionId?: string,
  queueSink?: QueueSink,
): UseAgentStreamReturn {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isStreaming, setIsStreaming] = useState(false);
  const [activeTools, setActiveTools] = useState<ToolCall[]>([]);
  const [phases, setPhases] = useState<PhaseNode[]>([]);
  const [thinking, setThinking] = useState('');
  const [turnStatus, setTurnStatus] = useState<TurnStatus | null>(null);
  const [serverSelection, setServerSelection] = useState<ServerSelection | null>(null);
  const [serverEffort, setServerEffort] = useState<ServerEffort | null>(null);
  const [serverVisibility, setServerVisibility] = useState<ServerVisibility | null>(null);
  const [serverOutline, setServerOutline] = useState<ServerOutline | null>(null);
  const [visibilityRefusal, setVisibilityRefusal] = useState<VisibilityRefusal | null>(null);
  const [devJob, setDevJob] = useState<DevJobCardData | null>(null);
  // FRE-928: a QUEUE, not a single slot. Nothing stops two turns running
  // concurrently on one session (/chat/stream is fire-and-forget), and a second
  // pause used to overwrite the first — leaving the first card unanswerable while
  // its server-side waiter now rides a full timeout. The oldest card is rendered;
  // answering it advances to the next. The exposed `pendingConstraint` stays a
  // single value so no consumer changes.
  const [pendingConstraints, setPendingConstraints] = useState<PendingConstraint[]>([]);
  const pendingConstraint = pendingConstraints[0] ?? null;

  const dropPendingConstraint = useCallback((requestId: string) => {
    setPendingConstraints((prev) => prev.filter((c) => c.request_id !== requestId));
  }, []);
  const [resolvedConstraints, setResolvedConstraints] = useState<ResolvedConstraint[]>([]);
  const [cancelled, setCancelled] = useState<boolean>(false);
  const [pendingInterrupt, setPendingInterrupt] = useState<PendingInterrupt | null>(null);
  const [pendingApproval, setPendingApproval] = useState<ToolApprovalRequestData | null>(null);
  // FRE-1998 part C: the card id that the page shows, readable inside the event handler.
  const pendingApprovalIdRef = useRef<string | null>(null);
  pendingApprovalIdRef.current = pendingApproval?.request_id ?? null;
  const [phoneAnsweredApprovals, setPhoneAnsweredApprovals] = useState<PhoneAnsweredApproval[]>([]);
  // FRE-1874: an `ask_owner` approval request is a question card, not the approval modal. It has
  // its own state: the modal auto-denies at expiry and clears itself on a decision, and the card
  // must stay on the screen, read-only, after the owner answers.
  const [pendingQuestion, setPendingQuestion] = useState<PendingQuestion | null>(null);
  const [answeredQuestions, setAnsweredQuestions] = useState<AnsweredQuestion[]>([]);
  const answeredQuestionIdsRef = useRef<Set<string>>(new Set());
  // FRE-1914: the decisions that the owner gave on a tool approval card in this page, by request
  // id. An attach replays the request of the running turn, and the server has no "resolved"
  // event. A replayed request with a decision here does not show the card: the decision goes out
  // again. The server logs `ws.resolve_unknown_waiter` when the waiter is resolved already, and
  // a decision that a half-open socket lost reaches the waiter. The same decisions are in
  // localStorage (`approval-decision-store`), so a page that reloaded finds them. This map is
  // the fallback when storage throws.
  const answeredApprovalsRef = useRef<Map<string, { decision: ApprovalDecision; model?: string }>>(
    new Map(),
  );
  const [budgetDenied, setBudgetDenied] = useState<BudgetDeniedError | null>(null);
  const [classifiedError, setClassifiedError] = useState<ClassifiedErrorData | null>(null);
  // FRE-236: true while WS was lost mid-turn and we are waiting to reconnect.
  const [isReconnecting, setIsReconnecting] = useState(false);

  // Refs that survive re-renders without causing them.
  const streamRef = useRef<StreamConnection | null>(null);
  const currentContentRef = useRef<string>('');
  const currentSessionRef = useRef<string>('');
  const maxHandledSeqRef = useRef<number>(0);
  // FRE-407: the turn's trace_id arrives on the turn_status STATE_DELTA; we stash
  // it here so the DONE handler can stamp it onto the completed assistant message
  // (the rating control joins on trace_id).
  const currentTurnTraceIdRef = useRef<string>('');
  // FRE-1538: the source of truth for the DISPLAYED status. Every writer goes through
  // commitTurnStatus, so the ref and the `turnStatus` state never diverge and a late
  // updater (REST hydration) always folds onto the latest live reading.
  const lastTurnStatusRef = useRef<TurnStatus | null>(null);
  // FRE-236: mirrors isStreaming state for use in non-React closures (event handlers).
  // Must be updated alongside every setIsStreaming call.
  const isStreamingRef = useRef(false);
  // FRE-757: trace_ids whose default "ok" was already persisted on completion,
  // so a repeated DONE never double-posts the resting default.
  const defaultRatedTracesRef = useRef<Set<string>>(new Set());
  // ADR-0123 T4 (FRE-937): synchronous mirrors of `phases`/`activeTools` so the
  // terminal-event handlers (CANCELLED/RUN_ERROR/DONE) can build the collapsed
  // turn summary from a definite value in the same tick they resolve it,
  // rather than racing setState's async application. The ref is the source of
  // truth; updatePhases/updateTools keep `phases`/`activeTools` state in step.
  const phasesRef = useRef<PhaseNode[]>([]);
  const activeToolsRef = useRef<ToolCall[]>([]);
  // FRE-1414: mirrors the `activeSessionId` prop synchronously on every
  // render (not just after effects flush), so handleEvent can reject a
  // stale event the instant the displayed session changes — closing the
  // window between commit and the passive cleanup effect below actually
  // detaching the old connection.
  const activeSessionIdRef = useRef<string | undefined>(activeSessionId);
  activeSessionIdRef.current = activeSessionId;
  // FRE-1543: the committed transcript, readable from the event handler (REPLAY_COMPLETE
  // checks whether the hydrated history ends without a reply).
  const messagesRef = useRef<ChatMessage[]>(messages);
  messagesRef.current = messages;
  // FRE-1997: the owner of the queue list, readable from the event handler.
  const queueSinkRef = useRef<QueueSink | undefined>(queueSink);
  queueSinkRef.current = queueSink;
  // FRE-1997: the trace id of the turn that the server started with waiting messages, while it
  // runs. A DONE of an older turn can still be in the session queue of the server when this turn
  // starts, and it reaches the socket in front of the new events. It names another trace id.
  const queuedTraceRef = useRef('');
  // FRE-2034: the facts of the send that the page shows, for Stop and for the recovery. They
  // belong to one send: a later send, or a switch of the session, must not change what an earlier
  // send does (its `shouldSend` holds its own object). The ref names the send that the page shows.
  const currentSendRef = useRef<TurnState | null>(null);
  // Whether the turn was known to the server when the last CONNECT left, and when the last Stop
  // left. The server computes `turn_running` at that time. Two connections carry the POST and the
  // CONNECT, so an answer of "no turn" can arrive after the answer of the POST. It counts only
  // when the turn was already accepted at the time the question left.
  const connectAcceptedRef = useRef(false);
  const stopAcceptedRef = useRef(false);

  // FRE-675: synchronous mirror of `thinking`, so a delta appends to the latest text
  // and a clear costs no state update when nothing shows.
  const thinkingRef = useRef('');
  const clearThinking = useCallback(() => {
    if (thinkingRef.current === '') return;
    thinkingRef.current = '';
    setThinking('');
  }, []);

  const commitTurnStatus = useCallback((next: TurnStatus | null) => {
    lastTurnStatusRef.current = next;
    setTurnStatus(next);
  }, []);

  const updatePhases = useCallback((fn: (prev: PhaseNode[]) => PhaseNode[]): PhaseNode[] => {
    const next = fn(phasesRef.current);
    phasesRef.current = next;
    setPhases(next);
    return next;
  }, []);

  const updateTools = useCallback((fn: (prev: ToolCall[]) => ToolCall[]): ToolCall[] => {
    const next = fn(activeToolsRef.current);
    activeToolsRef.current = next;
    setActiveTools(next);
    return next;
  }, []);

  /**
   * Attach a collapsed turn summary (ADR-0123 §7) to the last assistant
   * message, or append a placeholder assistant message carrying it if the
   * turn produced no TEXT_DELTA (e.g. cancelled before any output). Skips
   * entirely when the turn had zero phases and zero tools — a trivial Q&A
   * turn must not grow a summary control or a placeholder row.
   */
  const attachTurnSummary = useCallback(
    (resolvedPhases: PhaseNode[], tools: ToolCall[], terminalState: TurnSummary['terminalState']) => {
      if (resolvedPhases.length === 0 && tools.length === 0) return;
      const summary = buildTurnSummary(resolvedPhases, tools, terminalState);
      setMessages((prev) => {
        const last = prev[prev.length - 1];
        if (last?.role === 'assistant') {
          return [...prev.slice(0, -1), { ...last, phaseSummary: summary }];
        }
        return [
          ...prev,
          {
            id: generateUUID(),
            role: 'assistant' as const,
            content: '',
            timestamp: new Date(),
            phaseSummary: summary,
          },
        ];
      });
    },
    [],
  );

  /**
   * Replace the transcript with the server's history for the connected session.
   * Used on REPLAY_GAP, and after an attach that finds the history missing a
   * reply (FRE-1543).
   */
  const rehydrate = useCallback(() => {
    const sessionId = currentSessionRef.current;
    if (!sessionId) return;
    void getSessionMessages(sessionId).then((serverMsgs) => {
      // FRE-1414: the fetch is async — if the displayed session moved
      // on while it was in flight, applying it now would overwrite
      // the newly displayed session's messages with this stale one's.
      if (currentSessionRef.current !== sessionId) return;
      const hydrated: ChatMessage[] = serverMsgs.map((m) => ({
        id: generateUUID(),
        role: m.role as 'user' | 'assistant',
        content: m.content,
        timestamp: m.timestamp ? new Date(m.timestamp) : new Date(),
        traceId: m.trace_id,
        // FRE-407: hydrated history is complete → rating control renders.
        complete: true,
        // FRE-757: preserve any stored rating across a replay-gap rehydrate
        // (mirrors normal history hydration) so the control shows the real
        // rating instead of reverting to the resting default.
        rating: m.rating,
        // FRE-1543: the stored call history renders the folded panel.
        phaseSummary: parseTurnSummary(m.turn_summary),
        // FRE-1953: the notes of the turn, in their place among the tool steps.
        notes: parseTurnNotes(m.notes),
        ...midTurnFields(m),
      }));
      setMessages(hydrated);
    }).catch(() => {
      // Keep the transcript on a transient fetch error.
    });
  }, []);

  // FRE-236: persist the in-progress draft to localStorage on visibility hide so
  // a kill+relaunch can detect that a turn was in-flight and the relaunch hydration
  // should treat the last message as authoritative (not phantom-draft).
  useEffect(() => {
    const persistDraft = () => {
      const sid = currentSessionRef.current;
      const content = currentContentRef.current;
      if (isStreamingRef.current && sid && content) {
        try {
          localStorage.setItem(DRAFT_KEY(sid), JSON.stringify({ content, at: new Date().toISOString() }));
        } catch {
          // Quota exceeded — skip draft persistence.
        }
      }
    };
    const onVisChange = () => {
      if (document.visibilityState === 'hidden') persistDraft();
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisChange);
      window.addEventListener('pagehide', persistDraft);
    }
    return () => {
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisChange);
        window.removeEventListener('pagehide', persistDraft);
      }
    };
  }, []); // reads only stable refs — no deps needed

  /**
   * FRE-2034: the server says that it runs no turn on the session. A page that shows a running
   * turn that the server knows (the POST was accepted) missed the end of that turn: two pages of
   * one browser share the watermark, so the other one may have read the DONE. The page leaves the
   * streaming state and reads the history. Before the acceptance of the POST, "no turn" is the
   * normal state of a send on its way, so nothing happens.
   */
  const endTurnTheServerDoesNotRun = useCallback(() => {
    if (!isStreamingRef.current || currentSendRef.current?.accepted !== true) return;
    clearThinking();
    currentContentRef.current = '';
    currentTurnTraceIdRef.current = '';
    queuedTraceRef.current = '';
    currentSendRef.current.accepted = false;
    isStreamingRef.current = false; // FRE-236: keep ref in sync
    setIsStreaming(false);
    setIsReconnecting(false);
    setPendingQuestion((p) => (p === null ? p : { ...p, late: true }));
    updateTools(() => []);
    updatePhases((prev) =>
      prev.map((p) => (p.state === 'running' ? { ...p, state: 'completed', endedAt: Date.now() } : p)),
    );
    rehydrate();
  }, [clearThinking, rehydrate, updateTools, updatePhases]);

  // --------------------------------------------------------------------------
  // Event dispatch
  // --------------------------------------------------------------------------

  const handleEvent = useCallback((event: AGUIEvent, ownerSessionId: string) => {
    // FRE-1414: ownerSessionId is the session the delivering connection was
    // opened for (captured at connectWebSocket() call time in sendMessage),
    // not event.session_id — several control/terminal event types (PONG,
    // DONE, REPLAY_GAP, REPLAY_COMPLETE) omit session_id on the wire, so the
    // envelope field cannot be trusted as a gate. A mismatch here means the
    // displayed session moved on since this connection was opened.
    if (ownerSessionId !== currentSessionRef.current) return;
    // FRE-1414: also reject against the *displayed* session synchronously —
    // activeSessionIdRef is updated during render, ahead of the passive
    // cleanup effect that closes the stale connection. Without this, an
    // event delivered in the brief window between a session switch's commit
    // and that effect running would still pass the check above (which only
    // updates once the effect fires) and leak into the new session's UI.
    if (activeSessionIdRef.current !== undefined && ownerSessionId !== activeSessionIdRef.current) return;
    // Known, deliberately-deferred edge case: these checks compare session
    // ids, not connection instances. A→B→A followed by a new send on A
    // reuses the same session id, so a stale in-flight frame from the FIRST
    // A connection that survives past its own .close() (a narrow browser
    // WS-delivery timing question, not something this codebase controls)
    // could still pass both checks above once a second A connection is
    // current. A monotonic per-connection generation token would close this
    // fully; not added here as the trigger requires that specific
    // revisit-and-resend sequence plus a leftover frame surviving close().
    if (event.seq != null) {
      if (event.seq <= maxHandledSeqRef.current) return;
      maxHandledSeqRef.current = event.seq;
    }

    switch (event.type) {
      case 'THINKING_DELTA': {
        // FRE-675: live-only (seq null), so it never moves the replay watermark above.
        // It stays out of currentContentRef and out of the messages.
        const { text } = event.data as { text: string };
        if (typeof text !== 'string') break;
        const next = (thinkingRef.current + text).replace(/\s+/g, ' ').trimStart();
        thinkingRef.current = next.length > THINKING_TAIL_CHARS ? next.slice(-THINKING_TAIL_CHARS) : next;
        setThinking(thinkingRef.current);
        break;
      }

      case 'TEXT_DELTA': {
        const { text } = event.data as { text: string };
        clearThinking();
        currentContentRef.current += text;
        const snapshot = currentContentRef.current;

        setMessages((prev) => {
          const last = prev[prev.length - 1];
          if (last?.role === 'assistant') {
            return [
              ...prev.slice(0, -1),
              { ...last, content: snapshot },
            ];
          }
          return [
            ...prev,
            {
              id: generateUUID(),
              role: 'assistant' as const,
              content: snapshot,
              timestamp: new Date(),
              toolCalls: [],
            },
          ];
        });
        break;
      }

      case 'TEXT_NOTE': {
        // FRE-1953: the server says that a text before a tool call is a note. The text that
        // streamed as the answer changes role in the same update: it leaves the answer and
        // joins the notes of the same message, so there is no step where it is gone. The empty
        // snapshot that follows takes the (now empty) answer back, and keeps this message.
        const note = parseLiveNote(event.data, activeToolsRef.current.length);
        if (note === null) break;
        clearThinking();
        currentContentRef.current = '';
        setMessages((prev) => {
          const last = prev[prev.length - 1];
          if (last?.role === 'assistant' && !last.complete && !last.phaseSummary) {
            return [...prev.slice(0, -1), { ...last, content: '', notes: [...(last.notes ?? []), note] }];
          }
          return [
            ...prev,
            {
              id: generateUUID(),
              role: 'assistant' as const,
              content: '',
              timestamp: new Date(),
              toolCalls: [],
              notes: [note],
            },
          ];
        });
        break;
      }

      case 'TEXT_SNAPSHOT': {
        // FRE-675: a correction. The server sends the whole current answer text, and it
        // replaces what the client shows. It is persisted like TEXT_DELTA (seq set), so a
        // reconnect replay rebuilds the same text. An empty snapshot takes the answer back
        // (a streamed preface before a tool call is not the answer).
        const { text } = event.data as { text: string };
        if (typeof text !== 'string') break;
        if (text !== '') clearThinking();
        currentContentRef.current = text;

        setMessages((prev) => {
          const last = prev[prev.length - 1];
          const streamingBubble = last?.role === 'assistant' && !last.complete && !last.phaseSummary;
          if (text === '') {
            // The streaming bubble holds no answer now: drop it, the next delta makes a new one.
            // A bubble that holds notes stays (FRE-1953): the notes are part of the turn.
            return streamingBubble && !last.notes?.length ? prev.slice(0, -1) : prev;
          }
          if (last?.role === 'assistant') {
            return [...prev.slice(0, -1), { ...last, content: text }];
          }
          return [
            ...prev,
            {
              id: generateUUID(),
              role: 'assistant' as const,
              content: text,
              timestamp: new Date(),
              toolCalls: [],
            },
          ];
        });
        break;
      }

      case 'TOOL_CALL_START': {
        const { tool_name, tool_call_id } = event.data as unknown as ToolCallStartData;
        clearThinking();
        updateTools((prev) => [
          ...prev,
          { name: tool_name, status: 'running', ...(tool_call_id ? { callId: tool_call_id } : {}) },
        ]);
        break;
      }

      case 'TOOL_CALL_END': {
        const { tool_name, result, tool_call_id, error } =
          event.data as unknown as ToolCallEndData;
        // FRE-1551: parallel calls of one tool can end in a different order than they
        // started, so an end with a call id closes the row with that id. An end without
        // one (FRE-1547) closes the first row of that name still running.
        updateTools((prev) => {
          const i = prev.findIndex(
            (t) =>
              t.status === 'running' &&
              (tool_call_id ? t.callId === tool_call_id : t.name === tool_name),
          );
          if (i === -1) return prev;
          return prev.map((t, j) =>
            j === i
              ? {
                  ...t,
                  status: 'completed',
                  result,
                  // FRE-1930: a failed call keeps the contract's code and message.
                  ...(error ? { errorCode: error.code, errorMessage: error.message } : {}),
                }
              : t,
          );
        });
        break;
      }

      case 'PHASE_START': {
        const data = event.data as unknown as PhaseStartData;
        updatePhases((prev) => [
          ...prev,
          {
            phaseId: data.phase_id,
            phase: data.phase,
            detail: data.detail,
            startedAt: data.started_at,
            state: 'running',
            parentId: data.parent_id,
            endedAt: null,
          },
        ]);
        break;
      }

      case 'PHASE_END': {
        // ok:false means the wrapped work raised — resolve straight to
        // 'error' rather than waiting on a later RUN_ERROR sweep, which may
        // never touch this phase (phase_span's `finally` always emits
        // PHASE_END before an outer error handler runs).
        const { phase_id, ok, ended_at } = event.data as unknown as PhaseEndData;
        // FRE-1543: a phase replayed after a reload ended long before it arrives, so
        // the server's end stamp is the end — not the moment this page saw it.
        const serverEnd = typeof ended_at === 'string' ? Date.parse(ended_at) : NaN;
        const endedAt = Number.isFinite(serverEnd) ? serverEnd : Date.now();
        updatePhases((prev) =>
          prev.map((p) =>
            p.phaseId === phase_id && p.state === 'running'
              ? { ...p, state: ok === false ? 'error' : 'completed', endedAt }
              : p,
          ),
        );
        break;
      }

      case 'STATE_DELTA': {
        const { key, value } = event.data as { key: string; value: unknown };
        if (key === 'turn_status' && value !== null && typeof value === 'object') {
          // FRE-1538: fold onto the displayed status (a reading with no resolved ceiling
          // must not blank ctx), then persist exactly what is displayed, under the
          // session this connection was opened for — never the current one (FRE-1414).
          const merged = mergeTurnStatus(lastTurnStatusRef.current, value as TurnStatus);
          commitTurnStatus(merged);
          persistTurnStatus(ownerSessionId, merged);
          // FRE-407: capture the turn's trace_id for the DONE handler to stamp.
          const tid = (value as { trace_id?: unknown }).trace_id;
          if (typeof tid === 'string' && tid.length > 0) {
            currentTurnTraceIdRef.current = tid;
          }
        }
        // ADR-0121 §4: server-authoritative selection change → reconcile picker.
        if (key === 'session_selection' && value !== null && typeof value === 'object') {
          const { role, deployment_key } = value as { role?: unknown; deployment_key?: unknown };
          if (typeof role === 'string' && typeof deployment_key === 'string') {
            setServerSelection({ role, deploymentKey: deployment_key });
          }
        }
        // ADR-0157 D2: server-authoritative effort level → reconcile the selector. Shape-guarded.
        if (key === 'session_effort' && value !== null && typeof value === 'object') {
          const level = (value as { seshat_effort?: unknown }).seshat_effort;
          if (EFFORT_LEVELS.includes(level as SeshatEffort)) {
            setServerEffort({ sessionId: ownerSessionId, level: level as SeshatEffort });
          }
        }
        // FRE-674: the stored value of the conversation (sent when the first message creates it).
        if (key === 'session_visibility' && value !== null && typeof value === 'object') {
          const v = (value as { visibility?: unknown }).visibility;
          if (v === 'private' || v === 'group') {
            setServerVisibility({ sessionId: ownerSessionId, visibility: v });
          }
        }
        // FRE-2015: the whole outline of the conversation after a change.
        if (key === 'outline') {
          const outline = parseOutlineEvent(ownerSessionId, value);
          if (outline !== null) setServerOutline(outline);
        }
        // ADR-0159 D10.6: the development-agent job card. Each payload is the full card;
        // shape-guarded, and an ended card is not replaced by an older one of the same job.
        if (key === 'dev_job') {
          const card = parseDevJobCard(value);
          if (card !== null) setDevJob((prev) => mergeDevJob(prev, card));
        }
        // FRE-1997: the list of messages that wait for the turn, as the server holds it.
        if (key === 'queued_messages') {
          const list = parseQueueListEvent(value);
          if (list !== null) queueSinkRef.current?.onQueueEvent();
        }
        // FRE-1997 (stage 2): the running turn read messages that the owner sent. The model call that
        // held them has returned, so they move from the list into the conversation, in the place
        // where the stored history has them: after the message that started the turn. A replay
        // after a reconnect, and a history that already holds them, add nothing.
        if (key === 'queued_message_read') {
          const read = parseQueueRead(value);
          if (read !== null) {
            setMessages((prev) => {
              const held = (m: ChatMessage) => m.queuedIds?.some((id) => read.ids.includes(id));
              if (prev.some(held)) {
                // A history read during the call holds the message already, as "sent". The
                // event that says the call returned only changes its label. A replay changes
                // nothing.
                if (!read.read || !prev.some((m) => held(m) && m.midTurn === 'sent')) return prev;
                return prev.map((m) => (held(m) ? { ...m, midTurn: 'read' as const } : m));
              }
              const at = prev.map((m) => m.role).lastIndexOf('user');
              const bubble: ChatMessage = {
                id: generateUUID(),
                role: 'user',
                content: read.text,
                timestamp: new Date(),
                traceId: read.traceId || undefined,
                complete: true,
                midTurn: read.read ? ('read' as const) : ('sent' as const),
                queuedIds: read.ids,
              };
              return [...prev.slice(0, at + 1), bubble, ...prev.slice(at + 1)];
            });
            queueSinkRef.current?.onQueueEvent();
          }
        }
        // FRE-2011: a facts check started or finished. The value is the whole check of one answer.
        if (key === 'fact_check') queueSinkRef.current?.onFactCheck?.(value);
        // FRE-1997: the server started a turn with the waiting messages. No send of this tab is in
        // front of it, so the user message and the state of the turn are set here, as sendMessage
        // does for a send. The event comes before any text of the turn.
        if (key === 'queue_turn_started') {
          const turn = parseQueueTurnStarted(value);
          if (turn !== null) {
            currentContentRef.current = '';
            currentTurnTraceIdRef.current = '';
            queuedTraceRef.current = turn.traceId;
            currentSendRef.current = serverTurn(ownerSessionId, true); // FRE-2034: the server started it
            setMessages((prev) => {
              const last = prev[prev.length - 1];
              // A history that was read while the turn ran already holds the message.
              if (last?.role === 'user' && last.content === turn.text) return prev;
              return [
                ...prev,
                { id: generateUUID(), role: 'user' as const, content: turn.text, timestamp: new Date() },
              ];
            });
            isStreamingRef.current = true; // FRE-236: keep ref in sync
            setIsStreaming(true);
            setPendingInterrupt(null);
            setPendingApproval(null);
            setPendingQuestion(null);
            setAnsweredQuestions([]);
            setBudgetDenied(null);
            setClassifiedError(null);
            updateTools(() => []);
            updatePhases(() => []);
            clearThinking();
            setResolvedConstraints([]);
            setCancelled(false);
            queueSinkRef.current?.onTurnStarted();
          }
        }
        // ADR-0123 §6 / FRE-986: full-state phase snapshot → converge the active phase
        // set from this single message (self-correcting; newest wins). Shape-guarded —
        // a malformed payload is ignored, never thrown on.
        if (key === 'phase_state' && value !== null && typeof value === 'object') {
          const active = (value as { active?: unknown }).active;
          if (Array.isArray(active)) {
            updatePhases((prev) => reconcilePhaseSnapshot(prev, active as PhaseSnapshotEntry[]));
          }
        }
        break;
      }

      case 'CONSTRAINT_PAUSE': {
        const data = event.data as unknown as ConstraintPauseData;
        const pauseRequestId = String(event.request_id ?? '');
        setPendingConstraints((prev) => {
          // Idempotent: a reconnect replays persisted events, so the same pause can
          // arrive twice. Re-queuing it would show a duplicate card (FRE-928).
          if (prev.some((c) => c.request_id === pauseRequestId)) return prev;
          return [
            ...prev,
            {
              request_id: pauseRequestId,
              constraint: data.constraint,
              context: data.context,
              options: data.options,
              default_option: data.default_option,
              expires_at: data.expires_at,
            },
          ];
        });
        break;
      }

      case 'CONSTRAINT_RESOLVED': {
        const data = event.data as unknown as ConstraintResolvedData;
        const requestId = String(event.request_id ?? '');
        // Collapse the matching card (anywhere in the queue) into a resolved pill.
        dropPendingConstraint(requestId);
        setResolvedConstraints((prev) => {
          if (prev.some((r) => r.request_id === requestId)) return prev;
          return [
            ...prev,
            {
              request_id: requestId,
              constraint: data.constraint,
              action_id: data.action_id,
              resolution: data.resolution,
            },
          ];
        });
        break;
      }

      case 'CANCELLED': {
        if (currentSendRef.current !== null) currentSendRef.current.accepted = false; // FRE-2034
        clearThinking();
        setCancelled(true);
        setPendingConstraints([]);
        setPendingQuestion(null);
        isStreamingRef.current = false; // FRE-236: keep ref in sync
        setIsStreaming(false);
        // AC-9(a) backstop: resolve any phase still 'running' (its own
        // PHASE_END never arrived — e.g. a dropped best-effort emission).
        // Also upgrade a node the phase_state snapshot provisionally completed
        // (FRE-986 `snapshotResolved`) — a dropped PHASE_END(ok:false) must not
        // leave a cancelled turn showing a green check. A genuinely
        // PHASE_END-completed node (unmarked) is left alone.
        const resolvedPhases = updatePhases((prev) =>
          prev.map((p) =>
            p.state === 'running' || p.snapshotResolved
              ? { ...p, state: 'cancelled', snapshotResolved: false, endedAt: p.endedAt ?? Date.now() }
              : p,
          ),
        );
        // ADR-0123 §7 / AC-9(a): collapse into the transcript, recording the
        // cancellation and the phases that had run.
        attachTurnSummary(resolvedPhases, activeToolsRef.current, 'cancelled');
        break;
      }

      case 'RUN_ERROR': {
        clearThinking();
        const data = event.data as unknown as ClassifiedErrorData;
        setClassifiedError({
          category: data.category,
          reason: data.reason,
          next_step: data.next_step,
          actions: Array.isArray(data.actions) ? data.actions : [],
          partial: Boolean(data.partial),
        });
        isStreamingRef.current = false; // FRE-236: keep ref in sync
        setIsStreaming(false);
        // FRE-1874: the turn is over, so nothing waits for the answers of an open question card.
        setPendingQuestion((p) => (p === null ? p : { ...p, late: true }));
        // Captured before clearing so the collapsed summary still sees the
        // turn's tools (ADR-0123 §7).
        const toolsForSummary = activeToolsRef.current;
        updateTools(() => []);
        // AC-9(b) backstop — see the PHASE_END ok:false handling above for
        // the primary mechanism; this catches a phase that never got its own
        // PHASE_END at all, plus one the phase_state snapshot provisionally
        // completed after a dropped PHASE_END(ok:false) (FRE-986). A genuinely
        // PHASE_END-completed node (unmarked) is not mislabelled as error.
        const resolvedPhases = updatePhases((prev) =>
          prev.map((p) =>
            p.state === 'running' || p.snapshotResolved
              ? { ...p, state: 'error', snapshotResolved: false, endedAt: p.endedAt ?? Date.now() }
              : p,
          ),
        );
        // ADR-0123 §7 / AC-9(b): collapse into the transcript, recording the failure.
        attachTurnSummary(resolvedPhases, toolsForSummary, 'error');
        break;
      }

      case 'INTERRUPT': {
        const { context, options } = event.data as {
          context: string;
          options: string[];
        };
        setPendingInterrupt({
          context,
          options,
          sessionId: event.session_id,
        });
        isStreamingRef.current = false; // FRE-236: keep ref in sync
        setIsStreaming(false);
        break;
      }

      case 'tool_approval_request': {
        // tool_approval_request fields are top-level in the envelope (not under data).
        const e = event as unknown as Record<string, unknown>;
        const questions =
          String(e.tool ?? '') === ASK_OWNER_TOOL ? parseAskOwnerQuestions(e.args) : null;
        if (questions !== null) {
          const requestId = String(e.request_id ?? '');
          // A replay after a reconnect can hand over a card that the owner answered already.
          if (!answeredQuestionIdsRef.current.has(requestId)) {
            setPendingQuestion({
              request_id: requestId,
              expires_at: String(e.expires_at ?? ''),
              questions,
              late: false,
              send_failed: false,
            });
          }
          break;
        }
        const approvalData: ToolApprovalRequestData = {
          request_id: String(e.request_id ?? ''),
          trace_id: String(e.trace_id ?? ''),
          tool: String(e.tool ?? ''),
          args: (e.args ?? {}) as Record<string, unknown>,
          risk_level: (String(e.risk_level ?? 'medium')) as 'low' | 'medium' | 'high',
          reason: String(e.reason ?? ''),
          expires_at: String(e.expires_at ?? ''),
          worker: e.worker == null ? null : String(e.worker),
          session_option: e.session_option === true,
        };
        const modelChoice = parseModelChoice(e.model_choice);
        if (modelChoice !== undefined) approvalData.model_choice = modelChoice;
        // FRE-1914: a replayed request that the owner answered. Send the decision again.
        const stored =
          answeredApprovalsRef.current.get(approvalData.request_id) ??
          loadApprovalDecision(approvalData.request_id);
        if (stored !== undefined) {
          const resent = streamRef.current?.send(
            approvalDecisionMessage(approvalData.request_id, stored.decision, stored.model),
          );
          if (resent === true) break;
          // The re-send did not leave: show the card, so that the owner can act.
          approvalData.send_failed = true;
        }
        setPendingApproval(approvalData);
        break;
      }

      case 'tool_approval_resolved': {
        // FRE-1998 part C: the card was answered, here, on another screen or from the phone. The
        // fields are top-level, like the request. The page drops the card of that request id, and
        // says where the answer came from when it was the phone. A card that this page does not
        // show (it answered the card itself, or never had it) changes nothing.
        const e = event as unknown as Record<string, unknown>;
        const requestId = String(e.request_id ?? '');
        const decision = e.decision;
        if (requestId === '') break;
        if (
          pendingApprovalIdRef.current === requestId &&
          e.answered_from === 'phone' &&
          (decision === 'approve' || decision === 'approve_session' || decision === 'deny')
        ) {
          setPhoneAnsweredApprovals((prev) =>
            prev.some((a) => a.request_id === requestId)
              ? prev
              : [...prev, { request_id: requestId, decision }],
          );
        }
        setPendingApproval((p) => (p !== null && p.request_id === requestId ? null : p));
        answeredQuestionIdsRef.current.add(requestId);
        setPendingQuestion((q) => (q !== null && q.request_id === requestId ? null : q));
        break;
      }

      case 'REPLAY_GAP': {
        // Server indicates our last_seq is older than retained events.
        // Fall back to fetching full conversation history via REST API.
        rehydrate();
        break;
      }

      case 'REPLAY_COMPLETE': {
        // FRE-1543: the end of an attach replay — only an attach carries
        // `turn_in_flight`; an ordinary reconnect's REPLAY_COMPLETE (e.g. just after a
        // send, before the server stored the user message) must not touch anything.
        // FRE-2034: a reconnect with a watermark carries `turn_running` (a new name: an old app
        // reads `turn_in_flight` as the end of an attach).
        // It counts only when the turn was known to the server when this CONNECT left: the answer
        // can be older than the POST, which went on another connection.
        if ((event as { turn_running?: unknown }).turn_running === false) {
          if (connectAcceptedRef.current) endTurnTheServerDoesNotRun();
          break;
        }
        const inFlight = (event as { turn_in_flight?: unknown }).turn_in_flight;
        if (typeof inFlight !== 'boolean') break;
        if (inFlight) {
          // A turn still running keeps the live footer and the Stop button up until
          // its own DONE.
          // A send that waits for its POST learns that the turn runs; else the turn is the server's.
          const shown = currentSendRef.current;
          if (shown !== null && shown.sessionId === ownerSessionId && shown.pending) {
            shown.accepted = true;
          } else {
            currentSendRef.current = serverTurn(ownerSessionId, true);
          }
          isStreamingRef.current = true; // FRE-236: keep ref in sync
          setIsStreaming(true);
        } else if (messagesRef.current[messagesRef.current.length - 1]?.role === 'user') {
          // The history was read while a turn ran, and the turn ended before this
          // socket attached: its reply is in neither. Fetch the history once more.
          rehydrate();
        }
        break;
      }

      case 'TURN_STATE': {
        // FRE-2034: the server answers a Stop that found no turn. An old server never sends it.
        // It counts only when the turn was known to the server when the Stop left.
        if ((event as { turn_running?: unknown }).turn_running === false && stopAcceptedRef.current) {
          endTurnTheServerDoesNotRun();
        }
        break;
      }

      case 'PONG':
        // No-op — confirms server liveness.
        break;

      case 'DONE': {
        // FRE-1997: a DONE that names another turn than the queued turn that runs is a stale one.
        // It must not end the live turn on the screen.
        if (
          queuedTraceRef.current !== '' &&
          typeof event.trace_id === 'string' &&
          event.trace_id !== '' &&
          event.trace_id !== queuedTraceRef.current
        ) {
          break;
        }
        queuedTraceRef.current = '';
        if (currentSendRef.current !== null) currentSendRef.current.accepted = false; // FRE-2034
        clearThinking();
        isStreamingRef.current = false; // FRE-236: keep ref in sync
        setIsStreaming(false);
        setIsReconnecting(false); // FRE-236: clear reconnect banner on turn completion
        // FRE-1874: the turn is over, so nothing waits for the answers of an open question card.
        setPendingQuestion((p) => (p === null ? p : { ...p, late: true }));
        // FRE-236: clear any draft persisted during a background-hide event.
        if (currentSessionRef.current) {
          localStorage.removeItem(DRAFT_KEY(currentSessionRef.current));
        }
        // Captured before clearing so the collapsed summary still sees the
        // turn's tools (ADR-0123 §7).
        const toolsForSummary = activeToolsRef.current;
        updateTools(() => []);
        // Safety net: a normal turn end must never leave a phase spinning.
        const resolvedPhases = updatePhases((prev) =>
          prev.map((p) =>
            p.state === 'running' ? { ...p, state: 'completed', endedAt: Date.now() } : p,
          ),
        );
        const turnSummary =
          resolvedPhases.length > 0 || toolsForSummary.length > 0
            ? buildTurnSummary(resolvedPhases, toolsForSummary, 'completed')
            : null;
        // FRE-407: the turn is complete — mark the assistant message complete
        // (unconditionally) and stamp its trace_id so TurnRating can render.
        // trace_id arrives on the turn_status STATE_DELTA (stashed in the ref);
        // fall back to event.trace_id if a future DONE payload carries it.
        const doneTraceId = event.trace_id || currentTurnTraceIdRef.current || '';
        setMessages((prev) => {
          const last = prev[prev.length - 1];
          if (last?.role === 'assistant') {
            return [
              ...prev.slice(0, -1),
              {
                ...last,
                traceId: doneTraceId || last.traceId,
                complete: true,
                // FRE-1543: a summary already on the message wins — the CANCELLED /
                // RUN_ERROR one (its true terminal state), or the stored one when a
                // replay re-delivers a DONE.
                ...(turnSummary && !last.phaseSummary ? { phaseSummary: turnSummary } : {}),
              },
            ];
          }
          // ADR-0123 §7: a turn that produced no TEXT_DELTA (e.g. an
          // artifact-only response) still needs somewhere to hold its summary.
          if (turnSummary) {
            return [
              ...prev,
              {
                id: generateUUID(),
                role: 'assistant' as const,
                content: '',
                timestamp: new Date(),
                complete: true,
                traceId: doneTraceId || undefined,
                phaseSummary: turnSummary,
              },
            ];
          }
          return prev;
        });

        // FRE-757: persist the resting "ok" default on send. Fire ONLY here, on
        // a live turn's completion — never from the rating control's mount — so
        // historical / replayed turns never auto-post. The write is
        // create-if-absent server-side, so it can never clobber a rating the
        // user gives after DONE; the per-trace guard avoids a duplicate on a
        // repeated DONE.
        const persistSession = currentSessionRef.current;
        if (
          doneTraceId &&
          persistSession &&
          !defaultRatedTracesRef.current.has(doneTraceId)
        ) {
          defaultRatedTracesRef.current.add(doneTraceId);
          void submitTurnRating(doneTraceId, persistSession, RATING_OK_DEFAULT, true);
        }

        currentTurnTraceIdRef.current = '';
        // FRE-1538: nothing to persist here — the bar's readings are stored on every
        // turn_status, so a DONE that never reaches a suspended page loses nothing.
        break;
      }
    }
  }, [dropPendingConstraint, updatePhases, updateTools, attachTurnSummary, commitTurnStatus, rehydrate, clearThinking, endTurnTheServerDoesNotRun]);

  // --------------------------------------------------------------------------
  // Public API
  // --------------------------------------------------------------------------

  // FRE-2034: a Stop that found the socket closed goes out when the socket returns.
  const noteConnectSend = useCallback((sessionId: string): void => {
    const shown = currentSendRef.current;
    connectAcceptedRef.current = shown?.sessionId === sessionId && shown.accepted;
  }, []);

  const flushUnsentStop = useCallback((): void => {
    const turn = currentSendRef.current;
    // The Stop belongs to the turn of the session that the page shows. A switch of the session
    // leaves it behind: it must not stop the turn of another conversation.
    if (turn === null || !turn.unsentStop || turn.sessionId !== currentSessionRef.current) return;
    stopAcceptedRef.current = turn.accepted; // before the frame leaves, as in `sendUserCancel`
    const left = streamRef.current?.send({
      type: 'USER_CANCEL',
      ...(turn.id !== '' ? { client_msg_id: turn.id } : {}),
    });
    if (left === true) turn.unsentStop = false;
  }, []);

  const sendMessage = useCallback(
    async (
      text: string,
      sessionId: string,
      primarySelection?: string,
      attachments?: UploadedAttachment[],
      seshatEffort?: SeshatEffort,
      visibility?: ConversationVisibility,
    ) => {
      // Close any existing stream.
      streamRef.current?.close();
      streamRef.current = null;

      if (currentSessionRef.current !== sessionId) {
        maxHandledSeqRef.current = 0;
      }
      currentContentRef.current = '';
      currentSessionRef.current = sessionId;
      queuedTraceRef.current = '';

      // FRE-236: clear any stale draft and reconnect state from a previous turn.
      localStorage.removeItem(DRAFT_KEY(sessionId));
      setIsReconnecting(false);

      // FRE-2034: the id of this turn exists from the send, not from the POST. A Stop in the gap
      // between the two carries it, and the server drops a request with that id.
      const clientMsgId = generateUUID();
      const send: TurnState = {
        id: clientMsgId,
        sessionId,
        stopped: false,
        left: false,
        pending: true,
        accepted: false,
        unsentStop: false,
      };
      currentSendRef.current = send;

      // Optimistically add the user message.
      const userMessage: ChatMessage = {
        id: generateUUID(),
        role: 'user',
        content: text,
        timestamp: new Date(),
      };
      setMessages((prev) => [...prev, userMessage]);
      isStreamingRef.current = true; // FRE-236: keep ref in sync
      setIsStreaming(true);
      setPendingInterrupt(null);
      setPendingApproval(null);
      setPendingQuestion(null);
      setAnsweredQuestions([]);
      setBudgetDenied(null);
      setClassifiedError(null);
      setVisibilityRefusal(null);
      updateTools(() => []);
      updatePhases(() => []);
      clearThinking();
      // FRE-928: pending constraints are deliberately NOT cleared here. A card maps to
      // a live server-side waiter that now survives a disconnect and rides its own
      // timeout, and nothing blocks the user from sending while one is open. Clearing
      // would hide an answerable card whose waiter then silently times out into a
      // default — the exact failure this ticket exists to fix. Each card clears on its
      // own CONSTRAINT_RESOLVED (or on CANCELLED, which does resolve every waiter).
      setResolvedConstraints([]);
      setCancelled(false);
      // FRE-1538 (owner decisions, 2026-10-03): the send resets the tools lane only. The
      // ctx lane (headroom) and cost stay until a new reading replaces them. The
      // status bar stays visible, and the new turn's turn_status overwrites the rest
      // (ADR-0076).
      const shown = lastTurnStatusRef.current;
      if (shown !== null) {
        commitTurnStatus({ ...shown, tool_iteration: null, tool_iteration_max: null });
      }
      clearStoredTools(sessionId);

      // 1. Connect WebSocket BEFORE sending the message so we don't miss
      //    events from the background task.
      streamRef.current = connectWebSocket(
        sessionId,
        // FRE-1414: bind this connection's events to the session it was
        // opened for, so a later switch-away cannot have a straggling event
        // read against whatever session is current at delivery time.
        (event) => handleEvent(event, sessionId),
        () => {
          // WS error — connection may have dropped.
          // Reconnect logic is handled inside connectWebSocket.
        },
        {
          // FRE-236: set isReconnecting when WS drops unexpectedly mid-turn.
          onWsDisconnected: () => {
            if (isStreamingRef.current) {
              setIsReconnecting(true);
            }
          },
          // FRE-236: clear isReconnecting when WS (re)connects.
          // The CONNECT leaves now. See `connectAcceptedRef`.
          onConnectSend: () => noteConnectSend(sessionId),
          onWsConnected: () => {
            setIsReconnecting(false);
            queueSinkRef.current?.onRefresh();
            flushUnsentStop();
          },
        },
      );

      // 2. Send the message (triggers backend processing).
      // The per-send idempotency key (`clientMsgId`, made above) lets the server deduplicate
      // a second POST that might arrive if the WS reconnects mid-request (FRE-392).
      try {
        const sent = await sendChatMessage({
          message: text,
          sessionId,
          primarySelection,
          seshatEffort,
          visibility,
          clientMsgId,
          attachments,
          // FRE-2034: asked just before the POST leaves. A Stop that came during the place step
          // holds the request back. After this call returns true the POST goes, and Stop cannot
          // take it back: the server ends the turn.
          shouldSend: () => {
            if (send.stopped) return false;
            send.left = true;
            return true;
          },
        });
        send.pending = false;
        // `false`: Stop held the request back. The page left the streaming state at the Stop.
        if (sent !== false) send.accepted = true;
      } catch (err) {
        send.pending = false;
        // FRE-1414: the POST can reject well after a later sendMessage() for
        // a different session has become current — closing "the" streamRef
        // and mutating isStreaming/messages here unconditionally would tear
        // down and corrupt that newer, unrelated turn.
        if (currentSessionRef.current !== sessionId) return;
        if (err instanceof TurnRunningError) {
          // FRE-1997: a turn runs on the server and this tab did not know (the next turn of the
          // queue began). The server stored nothing. The message leaves the transcript, goes to
          // the queue, and the stream stays as it is: the running turn ends with its own DONE.
          setMessages((prev) => prev.filter((m) => m.id !== userMessage.id));
          // FRE-2034: a turn runs on the server, and it is not this send.
          currentSendRef.current = serverTurn(sessionId, true);
          queueSinkRef.current?.onTurnRunning(text, attachments ?? []);
          return;
        }
        isStreamingRef.current = false; // FRE-236: keep ref in sync
        setIsStreaming(false);
        streamRef.current?.close();
        streamRef.current = null;
        if (err instanceof VisibilityFixedError) {
          // FRE-674: the server stored nothing. The message leaves the transcript and goes back to
          // the composer; the caller shows the stored value.
          setMessages((prev) => prev.filter((m) => m.id !== userMessage.id));
          setVisibilityRefusal({ sessionId, text, attachments: attachments ?? [] });
          return;
        }
        if (err instanceof BudgetDeniedError) {
          setBudgetDenied(err);
          return;
        }
        setMessages((prev) => [
          ...prev,
          {
            id: generateUUID(),
            role: 'assistant',
            content: `Error contacting Seshat: ${err instanceof Error ? err.message : String(err)}`,
            timestamp: new Date(),
          },
        ]);
        return;
      }
    },
    [handleEvent, updatePhases, updateTools, commitTurnStatus, clearThinking, flushUnsentStop, noteConnectSend],
  );

  // FRE-1414: close/detach a stream left open for a session the caller has
  // navigated away from, and clear every piece of state handleEvent set for
  // that abandoned turn. Without this, switching which session is displayed
  // (without sending a new message on the new one) left the old session's
  // WebSocket open, and — even once the connection is closed — left its
  // turn-scoped UI (spinner, tools, phases, approval/interrupt/constraint
  // cards, transcript, and terminal-turn pills/cards) showing under the
  // newly displayed session, since only the *next* sendMessage() ever reset
  // them, and the ticket's own scenario is a switch with no next send.
  // `turnStatus` is the one exception — StreamingChat's own useLayoutEffect
  // already resets it synchronously (before paint) on every sessionId
  // change, so duplicating that here would be redundant.
  // No-op when activeSessionId is unset (callers that don't pass one) or
  // already matches the open connection's session.
  useEffect(() => {
    if (activeSessionId === undefined) return;
    if (streamRef.current === null) return;
    if (currentSessionRef.current === activeSessionId) return;

    streamRef.current.close();
    streamRef.current = null;
    currentSessionRef.current = '';
    currentSendRef.current = null; // FRE-2034: the facts of a send stay with that send
    currentTurnTraceIdRef.current = '';
    isStreamingRef.current = false;
    setIsStreaming(false);
    setIsReconnecting(false);
    updateTools(() => []);
    updatePhases(() => []);
    clearThinking();
    setPendingApproval(null);
    setPendingQuestion(null);
    setAnsweredQuestions([]);
    setPendingInterrupt(null);
    setPendingConstraints([]);
    setMessages([]);
    setCancelled(false);
    setResolvedConstraints([]);
    setBudgetDenied(null);
    setClassifiedError(null);
    setDevJob(null);
  }, [activeSessionId, updateTools, updatePhases, clearThinking]);

  // FRE-2034: the page unmounts (a visit to the Facts view and back), and its connection goes with
  // it. A connection that nobody owns kept its `visibilitychange` listener, shared the watermark
  // in localStorage with the next page, and took the answer and the DONE at the next return to the
  // front. Strict Mode runs this cleanup once at mount: the ref is null then, and `attach` opens
  // the connection again when its own effect runs.
  useEffect(
    () => () => {
      streamRef.current?.close();
      streamRef.current = null;
    },
    [],
  );

  const attach = useCallback(
    (sessionId: string) => {
      // A send for this session already owns a socket; it carries everything.
      if (streamRef.current !== null && currentSessionRef.current === sessionId) return;
      streamRef.current?.close();
      currentSessionRef.current = sessionId;
      currentContentRef.current = '';
      streamRef.current = connectWebSocket(
        sessionId,
        // FRE-1414: bind this connection's events to the session it was opened for.
        (event) => handleEvent(event, sessionId),
        () => {},
        {
          attach: true,
          onWsDisconnected: () => {
            if (isStreamingRef.current) setIsReconnecting(true);
          },
          // The CONNECT leaves now. See `connectAcceptedRef`.
          onConnectSend: () => noteConnectSend(sessionId),
          onWsConnected: () => {
            setIsReconnecting(false);
            queueSinkRef.current?.onRefresh();
            flushUnsentStop();
          },
        },
      );
    },
    [handleEvent, flushUnsentStop, noteConnectSend],
  );

  const resolveInterrupt = useCallback((choice: string) => {
    // Send INTERRUPT_RESPONSE over WebSocket.
    if (streamRef.current && pendingInterrupt) {
      streamRef.current.send({
        type: 'INTERRUPT_RESPONSE',
        request_id: '', // Interrupts don't use request_id yet
        choice,
      });
    }
    setPendingInterrupt(null);
    isStreamingRef.current = true; // FRE-236: keep ref in sync
    setIsStreaming(true);
  }, [pendingInterrupt]);

  /**
   * Send the decision for the current pendingApproval via WebSocket.
   *
   * ``approve`` allows the call once; ``approve_session`` also allows the same
   * call for the rest of the session (ADR-0156 D8.3). Clears pendingApproval
   * only after the decision left on an open socket. When it did not leave, the card stays open
   * with `send_failed` (FRE-1914). The backend denies when the request expires.
   *
   * ``model`` is the model that the owner chose on a card that offers a choice (ADR-0159
   * Amendment 1, Q2). It goes in an approval only. A card with no choice sends none.
   */
  const handleApprovalDecision = useCallback(
    (decision: ApprovalDecision, model?: string): void => {
      if (pendingApproval === null) return;

      const { request_id } = pendingApproval;

      // Send decision over WebSocket instead of POST.
      const sent = streamRef.current?.send(approvalDecisionMessage(request_id, decision, model));
      if (sent !== true) {
        // FRE-1914: the socket is closed, so the decision did not leave. The card stays open and
        // says so. The server keeps its waiter across a socket drop, so a click after the
        // reconnect still reaches it.
        setPendingApproval((p) => (p === null ? p : { ...p, send_failed: true }));
        return;
      }
      answeredApprovalsRef.current.set(
        request_id,
        model !== undefined && decision !== 'deny' ? { decision, model } : { decision },
      );
      storeApprovalDecision(request_id, decision, model);
      setPendingApproval(null);
    },
    [pendingApproval],
  );

  /**
   * Answer the pending question card of `ask_owner` (FRE-1874). One APPROVAL_DECISION holds all
   * the answers: the tool waits on the approval round trip. The card moves to the answered list,
   * which shows it read-only.
   */
  const sendQuestionAnswers = useCallback(
    (answers: QuestionAnswer[], late: boolean = false): boolean => {
      if (pendingQuestion === null) return false;
      const { request_id, questions } = pendingQuestion;
      if (!late) {
        const sent = streamRef.current?.send({
          type: 'APPROVAL_DECISION',
          request_id,
          decision: 'approve',
          answers,
        });
        if (sent !== true) {
          // The socket is closed: the answers did not leave. The card stays open, with the
          // owner's choices, and says so. The server keeps its waiter across a socket drop, so
          // a send after the reconnect still reaches it.
          setPendingQuestion((p) => (p === null ? p : { ...p, send_failed: true }));
          return false;
        }
      }
      answeredQuestionIdsRef.current.add(request_id);
      setPendingQuestion(null);
      setAnsweredQuestions((prev) => [...prev, { request_id, questions, answers }]);
      return true;
    },
    [pendingQuestion],
  );

  /**
   * Send a constraint decision (ADR-0076) over WebSocket and optimistically
   * collapse the DecisionCard. The matching CONSTRAINT_RESOLVED event from the
   * backend records the final pill; this just removes the interactive card.
   */
  const sendConstraintDecision = useCallback(
    (requestId: string, actionId: string, remember: boolean): void => {
      dropPendingConstraint(requestId);
      streamRef.current?.send({
        type: 'CONSTRAINT_DECISION',
        request_id: requestId,
        decision: actionId,
        remember,
      });
    },
    [dropPendingConstraint],
  );

  /**
   * Send a USER_CANCEL (Stop button) to halt the current turn (ADR-0076).
   *
   * FRE-2034: the Stop carries the id of the turn, so the server drops a request that arrives
   * after it. While the POST has not left (the place step), the page ends the turn at once: it
   * shows the stop, leaves the streaming state and keeps the message, and no POST goes out. Once
   * the POST has left, the server ends the turn and answers with CANCELLED. A Stop that finds the
   * socket closed goes out when the socket returns.
   */
  const sendUserCancel = useCallback((): void => {
    const sessionId = currentSessionRef.current;
    const shown = currentSendRef.current;
    // The turn of another session is not the turn of this page: it carries no id of ours.
    const turn = shown !== null && shown.sessionId === sessionId ? shown : null;
    // Set before the frame leaves: the answer is read against what was true when it left.
    stopAcceptedRef.current = turn?.accepted ?? false;
    const left = streamRef.current?.send({
      type: 'USER_CANCEL',
      ...(turn !== null && turn.id !== '' ? { client_msg_id: turn.id } : {}),
    });
    if (left !== true) {
      const unsent = turn ?? serverTurn(sessionId, false);
      unsent.unsentStop = true;
      currentSendRef.current = unsent;
    }
    if (turn !== null && turn.pending && !turn.left && isStreamingRef.current) {
      turn.stopped = true;
      handleEvent({ type: 'CANCELLED', seq: null, data: {}, session_id: sessionId }, sessionId);
    }
  }, [handleEvent]);

  const sendDevJobBudgetDecision = useCallback(
    (jobId: string, step: number, decision: 'extend' | 'stop'): void => {
      streamRef.current?.send({
        type: 'DEV_JOB_BUDGET_DECISION',
        job_id: jobId,
        step,
        decision,
      });
    },
    [],
  );

  const sendDevJobStop = useCallback((jobId: string): void => {
    streamRef.current?.send({ type: 'DEV_JOB_STOP', job_id: jobId });
  }, []);

  const dismissClassifiedError = useCallback((): void => {
    setClassifiedError(null);
  }, []);

  const disconnect = useCallback(() => {
    streamRef.current?.close();
    streamRef.current = null;
    isStreamingRef.current = false; // FRE-236: keep ref in sync
    setIsStreaming(false);
    setIsReconnecting(false);
  }, []);

  const clearMessages = useCallback(() => {
    setMessages([]);
    currentContentRef.current = '';
    maxHandledSeqRef.current = 0;
  }, []);

  const seedMessages = useCallback((msgs: ChatMessage[]) => {
    setMessages(msgs);
    currentContentRef.current = '';
    maxHandledSeqRef.current = 0;
  }, []);

  const mergeMessages = useCallback((server: ServerMessage[], serverWins = false): MergeOutcome => {
    if (isStreamingRef.current) return { kind: 'busy' };
    const result = mergeHistory(messagesRef.current, server, serverWins);
    if (!result.merged) return { kind: 'busy' };
    if (result.changed) {
      messagesRef.current = result.messages;
      setMessages(result.messages);
    }
    return { kind: 'merged', changed: result.changed, added: result.added };
  }, []);

  // FRE-426: seed the status bar from server state on mount/switch so the
  // context + cost meters are populated before the first live turn_status.
  // FRE-1401: also accepts an updater so a late REST hydration can merge onto
  // whatever is current (e.g. a live turn_status that already resolved a real
  // ceiling) instead of unconditionally overwriting it.
  // FRE-1538: an updater is evaluated here against the ref (the latest committed status),
  // not handed to React — so no ref mutation hides inside a state updater.
  const seedTurnStatus = useCallback(
    (status: TurnStatus | ((prev: TurnStatus | null) => TurnStatus)) => {
      commitTurnStatus(typeof status === 'function' ? status(lastTurnStatusRef.current) : status);
    },
    [commitTurnStatus],
  );

  return {
    messages,
    isStreaming,
    isReconnecting,
    activeTools,
    phases,
    thinking,
    turnStatus,
    serverSelection,
    serverEffort,
    serverVisibility,
    serverOutline,
    visibilityRefusal,
    devJob,
    pendingConstraint,
    resolvedConstraints,
    cancelled,
    pendingInterrupt,
    pendingApproval,
    phoneAnsweredApprovals,
    pendingQuestion,
    answeredQuestions,
    budgetDenied,
    classifiedError,
    dismissClassifiedError,
    sendMessage,
    resolveInterrupt,
    handleApprovalDecision,
    sendQuestionAnswers,
    sendConstraintDecision,
    sendUserCancel,
    sendDevJobBudgetDecision,
    sendDevJobStop,
    disconnect,
    clearMessages,
    seedMessages,
    mergeMessages,
    seedTurnStatus,
    attach,
  };
}
