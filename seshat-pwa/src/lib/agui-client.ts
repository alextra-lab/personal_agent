/**
 * Low-level AG-UI client utilities.
 *
 * Provides helpers for interacting with the Seshat backend:
 * - Sending chat messages via POST /chat/stream
 * - Connecting to the AG-UI WebSocket at GET /ws/{session_id}
 * - Bidirectional decision round-trips (approvals, interrupts) over WS
 * - Session history and artifact queries
 *
 * All HTTPS requests include an Authorization header when
 * NEXT_PUBLIC_GATEWAY_TOKEN is set (production).  WebSocket connections
 * use a short-lived single-use ticket minted via POST /api/ws-ticket.
 *
 * See: docs/architecture_decisions/ADR-0075-websocket-transport.md
 */

import type {
  AGUIEvent,
  ClientMessage,
  SeshatEffort,
  SessionConfig,
  SettingsMenu,
  SettingValue,
} from './types';
import { collectTurnPlace } from './turn-place';
import { generateUUID } from './uuid';
import type { ConversationVisibility } from './visibility';

/**
 * Base URL for the Seshat backend.
 *
 * Initialized to localhost for dev. In production, RuntimeConfigProvider
 * calls initAguiConfig() via useLayoutEffect before any child useEffect
 * fires, setting this to the value of SESHAT_URL from the runtime env (FRE-339).
 */
export let SESHAT_API = 'http://localhost:9000';

/**
 * Bearer token for gateway authentication.
 * Empty in dev — gateway auth is disabled locally. Set at runtime by
 * initAguiConfig() from GATEWAY_TOKEN env via the Server Component (FRE-339).
 */
let GATEWAY_TOKEN = '';

/**
 * Initialize the agui-client with runtime config values.
 *
 * Called by RuntimeConfigProvider (useLayoutEffect) before any child
 * useEffect runs, so all subsequent API calls use the correct URL and token.
 *
 * @param seshatUrl - Base URL for the Seshat backend.
 * @param gatewayToken - Bearer token for gateway auth (empty in dev).
 */
export function initAguiConfig(seshatUrl: string, gatewayToken: string): void {
  SESHAT_API = seshatUrl;
  GATEWAY_TOKEN = gatewayToken;
}

/** Returns auth headers when a token is configured; empty object otherwise. */
export function authHeaders(): Record<string, string> {
  return GATEWAY_TOKEN ? { Authorization: `Bearer ${GATEWAY_TOKEN}` } : {};
}

/** Derive WebSocket URL from the HTTP base URL. */
function wsBaseUrl(): string {
  const url = new URL(SESHAT_API);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.origin;
}

// --------------------------------------------------------------------------
// Chat message dispatch
// --------------------------------------------------------------------------

// --------------------------------------------------------------------------
// User uploads (FRE-369 / ADR-0069)
// --------------------------------------------------------------------------

/** Metadata for an attachment that has completed the presign→upload→complete flow. */
export interface CompletedUpload {
  artifact_id: string;
  content_type: string;
  title: string;
}

/**
 * An attachment attached to an outgoing chat turn.
 *
 * ADR-0121 T5 (FRE-920): vision is a pinned Layer-3 role now — there is no
 * per-attachment local/cloud override to carry.
 */
export type UploadedAttachment = CompletedUpload;

/** Per-file upload state tracked by ChatInput. */
export interface UploadState {
  /** Client-side UUID for list key (distinct from artifact_id, which is set post-presign). */
  id: string;
  file: File;
  status: 'uploading' | 'complete' | 'error';
  artifact_id?: string;
  error?: string;
}

interface _PresignResponse {
  artifact_id: string;
  upload_url: string;
  expires_in: number;
}

/**
 * Mint a presigned R2 PUT URL for ``file``.
 *
 * @returns The presign response with artifact_id and upload_url.
 * @throws Error when the backend rejects the request (415, 413, 502, …).
 */
export async function presignUpload(file: File): Promise<_PresignResponse> {
  const resp = await fetch(`${SESHAT_API}/api/uploads/presign`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({
      filename: file.name,
      content_type: file.type,
      size_hint: file.size,
    }),
  });
  if (!resp.ok) {
    throw new Error(`Presign failed: ${resp.status} ${resp.statusText}`);
  }
  return resp.json() as Promise<_PresignResponse>;
}

/**
 * Upload ``file`` bytes directly to R2 via the presigned PUT URL.
 *
 * @throws Error on non-2xx R2 response.
 */
export async function uploadToR2(uploadUrl: string, file: File): Promise<void> {
  const resp = await fetch(uploadUrl, {
    method: 'PUT',
    headers: { 'Content-Type': file.type },
    body: file,
  });
  if (!resp.ok) {
    throw new Error(`R2 upload failed: ${resp.status}`);
  }
}

/**
 * Call /complete to verify the R2 object and clear upload_pending.
 *
 * @returns The completed attachment metadata.
 * @throws Error when backend returns 404 / 502 / 413.
 */
export async function completeUpload(artifactId: string): Promise<CompletedUpload> {
  const resp = await fetch(`${SESHAT_API}/api/uploads/${artifactId}/complete`, {
    method: 'POST',
    credentials: 'include',
  });
  if (!resp.ok) {
    throw new Error(`Complete failed: ${resp.status} ${resp.statusText}`);
  }
  const body = (await resp.json()) as { artifact_id: string; content_type: string; title: string };
  return { artifact_id: body.artifact_id, content_type: body.content_type, title: body.title };
}

// No cancelUpload: cancellation is client-side only (remove chip).
// Pending rows are cleaned up server-side by the expiry background task.

export interface SendMessageOptions {
  message: string;
  sessionId: string;
  /**
   * The client's selected `primary` model (ADR-0121 §4). Used by the server
   * only to establish a brand-new session's selection; ignored for an
   * existing session, whose stored value is authoritative (ADR-0079
   * invariants, carried forward). Sending it ensures a new session honours
   * the user's picker choice instead of silently adopting the default.
   */
  primarySelection?: string;
  /**
   * The effort level the selector shows (ADR-0157 D2). The server stores it for a
   * brand-new session and ignores it for an existing one, whose stored level wins.
   */
  seshatEffort?: SeshatEffort;
  /**
   * The value of a brand-new conversation (FRE-674). The server stores it with the first message.
   * For an existing conversation the stored value wins, and a different one is a 409.
   */
  visibility?: ConversationVisibility;
  /** Client-generated idempotency key (UUID v4) — deduplicated server-side (FRE-392). */
  clientMsgId?: string;
  /** Completed uploads to attach to this turn (FRE-369). */
  attachments?: UploadedAttachment[];
  /**
   * Asked once, after the place of the send is known and just before the POST leaves (FRE-2034).
   * `false` means that the owner pressed Stop while the send waited: no request goes out. Once the
   * POST has left it is never aborted, because the server may already run the turn.
   */
  shouldSend?: () => boolean;
}

/**
 * The server refused a send because a turn already runs on the session (FRE-1997, `409
 * turn_running`). The caller queues the message behind the running turn.
 */
export class TurnRunningError extends Error {
  constructor() {
    super('A turn already runs on this session');
    this.name = 'TurnRunningError';
  }
}

/**
 * The conversation already has a value, and the request carried another one (FRE-674; `409
 * conversation_visibility_fixed`). The server stored nothing. The value of a conversation is fixed
 * after its first message.
 */
export class VisibilityFixedError extends Error {
  constructor() {
    super('The value of this conversation is fixed');
    this.name = 'VisibilityFixedError';
  }
}

/**
 * Structured Cost-Gate denial (ADR-0065 / FRE-306).
 *
 * Thrown by sendChatMessage when the backend returns 503 with the
 * documented `error: "budget_denied"` body.
 */
export class BudgetDeniedError extends Error {
  readonly role: string;
  readonly timeWindow: string;
  readonly cap: string;
  readonly spend: string;
  readonly resetTime: string;
  readonly denialReason: string;

  constructor(payload: {
    role: string;
    time_window: string;
    cap: string;
    spend: string;
    reset_time: string;
    denial_reason: string;
  }) {
    super(`Budget denied for ${payload.role} (${payload.time_window})`);
    this.name = 'BudgetDeniedError';
    this.role = payload.role;
    this.timeWindow = payload.time_window;
    this.cap = payload.cap;
    this.spend = payload.spend;
    this.resetTime = payload.reset_time;
    this.denialReason = payload.denial_reason;
  }
}

/**
 * The place of one send (FRE-1883): the time zone always, the position only with consent on and
 * from a fix younger than ten minutes. A message queued behind a running turn (FRE-1997) carries
 * the same fields, by the same rule.
 */
export async function collectSendPlace(): ReturnType<typeof collectTurnPlace> {
  return collectTurnPlace(async () => {
    const pref = await getLocationPreference();
    return pref.feature_enabled && pref.location_consent_enabled;
  });
}

/**
 * Send a chat message to the Seshat backend.
 *
 * Uses form-encoded body to match the existing FastAPI /chat/stream endpoint.
 * The backend pushes events to the WS stream identified by sessionId.
 *
 * @returns `true` when the server accepted the message, `false` when `shouldSend` held it back and
 *   no request went out.
 * @throws BudgetDeniedError when the backend returns 503 with a
 *   `error: "budget_denied"` payload.
 * @throws Error for any other non-2xx response.
 */
export async function sendChatMessage(opts: SendMessageOptions): Promise<boolean> {
  // ADR-0121 §4: the selection is server-owned. We still send the client's
  // picker choice so a NEW session is established with it; the server ignores
  // it for an existing session (stored value wins). The picker's canonical
  // mutator is setSessionSelection (PATCH .../selection).
  const {
    message,
    sessionId,
    primarySelection,
    seshatEffort,
    clientMsgId,
    attachments,
    visibility,
    shouldSend,
  } = opts;

  const params: Record<string, string> = { message, session_id: sessionId };
  if (primarySelection) {
    params['primary_selection'] = primarySelection;
  }
  if (seshatEffort) {
    params['seshat_effort'] = seshatEffort;
  }
  if (visibility) {
    // FRE-674: the value of a NEW conversation. The server refuses a different one for an old one.
    params['visibility'] = visibility;
  }
  if (clientMsgId) {
    params['client_msg_id'] = clientMsgId;
  }
  if (attachments && attachments.length > 0) {
    params['attachments'] = JSON.stringify(attachments);
  }
  // FRE-1883: where this turn takes place. The time zone always goes. The position goes only
  // with consent on, from a fix younger than ten minutes, so the turn does not wait for the GPS.
  const place = await collectSendPlace();
  params['client_timezone'] = place.clientTimezone;
  if (place.clientPosition) {
    params['client_position'] = place.clientPosition;
  }

  // FRE-2034: the owner pressed Stop while the place was collected. No request goes out.
  if (shouldSend !== undefined && !shouldSend()) return false;

  const resp = await fetch(`${SESHAT_API}/chat/stream`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
      ...authHeaders(),
    },
    body: new URLSearchParams(params),
  });

  if (!resp.ok) {
    if (resp.status === 409) {
      try {
        const body = await resp.json();
        if (body && body.detail === 'turn_running') throw new TurnRunningError();
        if (body && body.detail === 'conversation_visibility_fixed') throw new VisibilityFixedError();
      } catch (e) {
        if (e instanceof TurnRunningError || e instanceof VisibilityFixedError) throw e;
      }
    }
    if (resp.status === 503) {
      try {
        const body = await resp.json();
        if (body && body.error === 'budget_denied') {
          throw new BudgetDeniedError(body);
        }
      } catch (e) {
        if (e instanceof BudgetDeniedError) throw e;
      }
    }
    throw new Error(`Seshat /chat/stream returned ${resp.status}: ${resp.statusText}`);
  }
  return true;
}

// --------------------------------------------------------------------------
// WebSocket ticket
// --------------------------------------------------------------------------

/**
 * Mint a short-lived single-use WebSocket ticket over HTTPS.
 *
 * In local dev (no GATEWAY_TOKEN) the server doesn't require a ticket,
 * so we return an empty string.
 */
async function getWSTicket(sessionId: string): Promise<string> {
  if (!GATEWAY_TOKEN) return '';

  const resp = await fetch(`${SESHAT_API}/api/ws-ticket`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
    },
    body: JSON.stringify({ session_id: sessionId }),
  });

  if (!resp.ok) {
    throw new Error(`ws-ticket failed: ${resp.status} ${resp.statusText}`);
  }
  const body = await resp.json();
  return body.ticket as string;
}

// --------------------------------------------------------------------------
// WebSocket connection (ADR-0075)
// --------------------------------------------------------------------------

export type AGUIEventHandler = (event: AGUIEvent) => void;
export type ErrorHandler = (error: Event) => void;

/** Code 4001 = "Superseded by new connection" — do not reconnect. */
const WS_CLOSE_SUPERSEDED = 4001;

/**
 * How long a non-contiguous pending buffer may sit before we act on it (FRE-1040).
 *
 * Acting means *recovering* — one forced reconnect, which replays from the
 * unchanged watermark — never flushing. Flushing on a timer would advance the
 * watermark past an event reconnect could still deliver, which is precisely the
 * regression FRE-590 removed.
 */
const STALL_RECOVERY_MS = 3000;

export interface StreamConnection {
  close: () => void;
  /** Returns true when the message went out on an open socket, false when it did not. */
  send: (msg: ClientMessage) => boolean;
}

/** Optional lifecycle callbacks for connectWebSocket (FRE-236). */
export interface ConnectWebSocketOpts {
  /** Called when the WebSocket opens (initial connect or reconnect). */
  onWsConnected?: () => void;
  /**
   * FRE-2034: called just before each CONNECT frame leaves. The server answers the CONNECT with
   * what it knows at that time, so the page notes what it knows at this point.
   */
  onConnectSend?: () => void;
  /** Called when the WebSocket closes unexpectedly (not intentional, not superseded). */
  onWsDisconnected?: () => void;
  /**
   * FRE-1543: this page holds nothing in memory for the session (load, reload,
   * session switch). The first CONNECT ignores the stored watermark and asks the
   * server to attach: it sends the status snapshot and replays the turn in
   * flight from its start, then `REPLAY_COMPLETE` with the new watermark.
   * Attach repeats on reconnect until a `REPLAY_COMPLETE` arrives; later
   * reconnects are normal.
   */
  attach?: boolean;
}

/** A random id for this page load. It tells the pages of one owner apart in the server log. */
const PAGE_ID = generateUUID();

/** `standalone` for a home-screen app, else `browser`. */
function displayMode(): 'standalone' | 'browser' {
  if (typeof window === 'undefined') return 'browser';
  const standalone =
    window.matchMedia?.('(display-mode: standalone)').matches === true ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true;
  return standalone ? 'standalone' : 'browser';
}

/**
 * Connect to the AG-UI WebSocket for a session.
 *
 * Handles:
 * - Ticket-based auth (mints a fresh ticket for each connection attempt)
 * - CONNECT handshake with last_seq for reconnect replay
 * - Application-level PING heartbeat every 25s
 * - Exponential backoff reconnect with jitter (1s..30s)
 * - localStorage persistence of last_seq
 * - Page visibility integration (persist last_seq on pagehide)
 *
 * @param sessionId - Target session to stream.
 * @param onEvent   - Called for each AG-UI event received.
 * @param onError   - Called on connection errors.
 * @returns StreamConnection with close() and send() methods.
 */
export function connectWebSocket(
  sessionId: string,
  onEvent: AGUIEventHandler,
  onError?: ErrorHandler,
  opts?: ConnectWebSocketOpts,
): StreamConnection {
  let ws: WebSocket | null = null;
  let pingInterval: ReturnType<typeof setInterval> | null = null;
  let closed = false;
  let backoffMs = 1000;
  let reconnectTimeout: ReturnType<typeof setTimeout> | null = null;
  let connecting = false;
  let connectGeneration = 0;
  // FRE-1543: true until the server confirms the attach replay with REPLAY_COMPLETE.
  let attachPending = opts?.attach === true;

  // Keep same key for backward compat — semantics change from max-seen to
  // last-dispatched (ackSeq). Safe: conservative reconnect watermark on first
  // reconnect after upgrade (server replays from the stored value).
  const seqKey = `seshat_last_seq_${sessionId}`;

  // FRE-236: track when we went hidden with the WS open so we can include
  // hidden_duration_ms in the next CONNECT payload for telemetry.
  let hiddenAt: number | null = null;

  function getAckSeq(): number {
    if (typeof localStorage === 'undefined') return 0;
    const stored = localStorage.getItem(seqKey);
    return stored ? parseInt(stored, 10) || 0 : 0;
  }

  function setAckSeq(seq: number): void {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(seqKey, String(seq));
  }

  // Out-of-order buffer: keyed by seq, cleared on every reconnect.
  // Prevents the FRE-518 failure mode where seq=2 arriving before seq=1 caused
  // seq=1 to be permanently dropped (and replayed from wrong watermark).
  const pendingBuf = new Map<number, AGUIEvent>();

  // ── Stalled-buffer recovery (FRE-1040) ───────────────────────────────────
  // A hole in the seq series stalls the contiguous drain. Left alone that is
  // permanent: the response is received but never rendered, and only a full
  // session reload recovers it. Resolution is ordered so the watermark is never
  // advanced over an event that is still recoverable:
  //   1. stall  → force ONE reconnect; replay runs from the unchanged ackSeq.
  //   2. REPLAY_COMPLETE with the hole still open → the server has proven it
  //      cannot fill it → flush.
  //   3. a second stall on the same hole → flush anyway. Covers a gateway that
  //      predates REPLAY_COMPLETE, and makes a reconnect loop impossible.
  let stallTimer: ReturnType<typeof setTimeout> | null = null;
  /** The hole (ackSeq+1) we have already spent a reconnect on. */
  let recoveryAttemptedForSeq: number | null = null;

  function clearStallTimer(): void {
    if (stallTimer !== null) {
      clearTimeout(stallTimer);
      stallTimer = null;
    }
  }

  /** Arm or disarm the stall timer to match the current buffer state. */
  function syncStallTimer(): void {
    if (pendingBuf.size === 0) {
      clearStallTimer();
      return;
    }
    if (stallTimer !== null) return;
    stallTimer = setTimeout(onStall, STALL_RECOVERY_MS);
  }

  /** Dispatch every buffered event in seq order, advancing ackSeq past the hole. */
  function flushPending(): void {
    clearStallTimer();
    if (pendingBuf.size === 0) return;
    for (const seq of [...pendingBuf.keys()].sort((a, b) => a - b)) {
      const evt = pendingBuf.get(seq)!;
      pendingBuf.delete(seq);
      onEvent(evt);
      setAckSeq(seq);
    }
  }

  function onStall(): void {
    stallTimer = null;
    if (closed || pendingBuf.size === 0) return; // drained while we waited

    const ackSeq = getAckSeq();
    if (ackSeq === 0) {
      // Not a hole — the absence of a watermark. An existing session's numbering
      // continues from wherever it left off, so seq 1 never arrives and the
      // contiguous drain can never start. Reconnecting here is purely
      // destructive: the server gates replay on last_seq > 0, so a CONNECT
      // carrying 0 replays nothing and sends no REPLAY_COMPLETE, while the
      // reconnect has already cleared the buffer holding the response. Flushing
      // is safe because with no watermark "everything above 0" is everything we
      // hold. (The DONE fallback below does the same, only later.)
      flushPending();
      return;
    }

    const hole = ackSeq + 1;
    if (recoveryAttemptedForSeq === hole) {
      flushPending();
      return;
    }
    // A connect already in flight, or a socket that is not open, means recovery
    // is under way — re-arm rather than interfere. Bumping connectGeneration
    // under an in-flight connect() would strand the `connecting` flag.
    if (connecting || ws?.readyState !== WebSocket.OPEN) {
      syncStallTimer();
      return;
    }
    recoveryAttemptedForSeq = hole;
    forceReconnect();
  }

  /** Drop the current socket and reconnect immediately, leaving ackSeq alone. */
  function forceReconnect(): void {
    clearStallTimer();
    cleanup();
    const stale = ws;
    ws = null;
    if (stale) {
      stale.onclose = null;
      stale.onmessage = null;
      stale.onerror = null;
      stale.close();
    }
    backoffMs = 1000;
    void connect();
  }

  function persistSeqOnHide(): void {
    // last_seq is already persisted on each event; this is a safety net
    // for iOS PWA suspension where the event loop may not run.
    // FRE-236: also record when we went hidden with an open WS for telemetry.
    if (ws?.readyState === WebSocket.OPEN) {
      hiddenAt = Date.now();
    }
  }

  async function connect(): Promise<void> {
    if (closed) return;
    if (
      connecting ||
      ws?.readyState === WebSocket.CONNECTING ||
      ws?.readyState === WebSocket.OPEN
    ) {
      return;
    }

    connecting = true;
    const generation = ++connectGeneration;
    pendingBuf.clear();
    clearStallTimer();

    try {
      const ticket = await getWSTicket(sessionId);
      if (closed || generation !== connectGeneration) return;

      const base = wsBaseUrl();
      const ticketParam = ticket ? `?ticket=${encodeURIComponent(ticket)}` : '';
      const url = `${base}/ws/${encodeURIComponent(sessionId)}${ticketParam}`;

      ws = new WebSocket(url);

      ws.onopen = () => {
        if (closed || generation !== connectGeneration) {
          ws?.close();
          return;
        }
        backoffMs = 1000;
        // FRE-1543: an attach ignores the dead page's watermark — it would drop the
        // in-flight events this page never rendered. Replayed events wait in the
        // out-of-order buffer until REPLAY_COMPLETE flushes them.
        if (attachPending) setAckSeq(0);
        const lastSeq = getAckSeq();
        // FRE-236: include hidden_duration_ms when reconnecting after a visibility hide.
        const connectPayload: Record<string, unknown> = {
          type: 'CONNECT',
          last_seq: lastSeq,
          // FRE-1914: names the page in the server log. Random per page load, no personal data.
          page_id: PAGE_ID,
          display_mode: displayMode(),
        };
        if (attachPending) connectPayload['attach'] = true;
        if (hiddenAt !== null) {
          connectPayload['hidden_duration_ms'] = Date.now() - hiddenAt;
          hiddenAt = null;
        }
        opts?.onConnectSend?.();
        ws?.send(JSON.stringify(connectPayload));

        // Start PING heartbeat
        if (pingInterval) clearInterval(pingInterval);
        pingInterval = setInterval(() => {
          if (ws?.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'PING' }));
          }
        }, 25000);

        // FRE-236: notify the hook that the WS is (re)connected.
        opts?.onWsConnected?.();
      };

      ws.onmessage = (ev: MessageEvent) => {
        // A closed or superseded connection delivers nothing more (FRE-1543 review:
        // an A→B→A switch must not let a frame from A's first socket through).
        if (closed || generation !== connectGeneration) return;
        try {
          const parsed = JSON.parse(ev.data as string) as AGUIEvent;
          if (parsed.seq != null) {
            const seq = parsed.seq;
            const ackSeq = getAckSeq();
            if (seq <= ackSeq || pendingBuf.has(seq)) return; // duplicate
            pendingBuf.set(seq, parsed);
            // Drain contiguous run starting from ackSeq+1
            let next = ackSeq + 1;
            while (pendingBuf.has(next)) {
              onEvent(pendingBuf.get(next)!);
              pendingBuf.delete(next);
              setAckSeq(next);
              next = getAckSeq() + 1;
            }
            // Whatever is left is behind a hole — start (or stand down) the
            // recovery clock to match (FRE-1040).
            syncStallTimer();
            return;
          }
          // seq == null: DONE, PONG, REPLAY_GAP, REPLAY_COMPLETE
          if (parsed.type === 'REPLAY_COMPLETE') {
            // The server has delivered everything it holds above our watermark.
            // Anything still buffered sits behind a hole it cannot fill, so the
            // watermark can now be advanced without losing a recoverable event.
            flushPending();
            // FRE-1543: an attach ends here. `last_seq` is the highest seq the server
            // sent (or the session's seq when nothing was in flight — the hydrated
            // history covers the rest), so live events continue contiguously from it.
            const serverSeq = (parsed as { last_seq?: unknown }).last_seq;
            if (attachPending && typeof serverSeq === 'number' && serverSeq > getAckSeq()) {
              setAckSeq(serverSeq);
            }
            attachPending = false;
            // The hook reads `turn_in_flight` from it (FRE-1543).
            onEvent(parsed);
            return;
          }
          if (parsed.type === 'DONE' && getAckSeq() === 0 && pendingBuf.size > 0) {
            // Cold-start fallback only (ackSeq===0): a client with no stored
            // watermark cannot expect seq to start at 1 — an existing session's
            // numbering continues from wherever it left off. For ackSeq>0 the
            // buffer is left alone so reconnect replay can fill a genuine gap;
            // the stall timer (FRE-1040) bounds how long that is waited for.
            flushPending();
          }
          onEvent(parsed);
        } catch {
          // Malformed message — skip
        }
      };

      ws.onclose = (ev: CloseEvent) => {
        cleanup();
        if (generation !== connectGeneration) return;
        if (closed || ev.code === WS_CLOSE_SUPERSEDED) return;
        // FRE-236: notify the hook of an unexpected disconnect.
        opts?.onWsDisconnected?.();
        scheduleReconnect();
      };

      ws.onerror = () => {
        if (onError) onError(new Event('error'));
      };

    } catch {
      // Ticket fetch or connection setup failed
      if (!closed) scheduleReconnect();
    } finally {
      if (generation === connectGeneration) {
        connecting = false;
      }
    }
  }

  function scheduleReconnect(): void {
    if (closed) return;
    if (reconnectTimeout) return;
    const jitter = Math.random() * 500;
    reconnectTimeout = setTimeout(() => {
      reconnectTimeout = null;
      void connect();
    }, backoffMs + jitter);
    backoffMs = Math.min(backoffMs * 2, 30000);
  }

  function cleanup(): void {
    if (pingInterval) {
      clearInterval(pingInterval);
      pingInterval = null;
    }
  }

  // Page visibility integration
  const handleVisibilityChange = () => {
    if (document.visibilityState === 'hidden') {
      persistSeqOnHide();
    } else if (document.visibilityState === 'visible' && !closed) {
      // Reconnect on return from background
      if (!ws || ws.readyState === WebSocket.CLOSED) {
        void connect();
      }
    }
  };

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange);

    window.addEventListener('pagehide', persistSeqOnHide);
  }

  // Start initial connection
  void connect();

  return {
    close: () => {
      closed = true;
      connecting = false;
      connectGeneration += 1;
      cleanup();
      clearStallTimer();
      if (reconnectTimeout) clearTimeout(reconnectTimeout);
      reconnectTimeout = null;
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityChange);
        window.removeEventListener('pagehide', persistSeqOnHide);
      }
      if (ws) {
        ws.onclose = null;
        ws.close();
        ws = null;
      }
    },
    send: (msg: ClientMessage): boolean => {
      if (ws?.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify(msg));
        return true;
      }
      return false;
    },
  };
}

// --------------------------------------------------------------------------
// Failed loads (FRE-2025)
// --------------------------------------------------------------------------

/**
 * Why a read of the server failed. Only `offline` means that no answer came. The others are
 * answers, and none of them is "offline":
 *
 * - `login`: the sign-in ran out. The edge answers with a redirect, a page, or a 401. A page in place
 *   of data is never data.
 * - `denied`: the server says that this user may not read it (403 with a JSON body).
 * - `rateLimited`: 429.
 * - `server`: any other error status.
 */
export type LoadErrorKind = 'offline' | 'login' | 'denied' | 'rateLimited' | 'server';

/** A read of the server failed. `message` keeps the form `<call> failed: <status>`. */
export class LoadError extends Error {
  readonly kind: LoadErrorKind;
  readonly status: number | undefined;

  constructor(kind: LoadErrorKind, label: string, status?: number) {
    super(`${label} failed: ${status ?? kind}`);
    this.name = 'LoadError';
    this.kind = kind;
    this.status = status;
  }
}

/**
 * Decide what a response is. A 404 is not an error here: the caller decides what it means.
 *
 * `navigator.onLine` is not used anywhere: a failed request decides.
 */
function classifyResponse(resp: Response): LoadErrorKind | 'ok' | 'notFound' {
  // `redirect: 'manual'` makes a cross-origin redirect an opaque response with status 0.
  if (resp.type === 'opaqueredirect' || (resp.status >= 300 && resp.status < 400)) return 'login';
  const type = resp.headers?.get?.('content-type') ?? '';
  // A page in place of data (the login of the edge, with 200 or 403) is not data.
  if (type !== '' && /text\/html/i.test(type)) return 'login';
  if (resp.status === 401) return 'login';
  if (resp.status === 404) return 'notFound';
  if (resp.status === 403) return 'denied';
  if (resp.status === 429) return 'rateLimited';
  if (!resp.ok) return 'server';
  if (type !== '' && !/json/i.test(type)) return 'login';
  return 'ok';
}

/**
 * GET a JSON path of the gateway for a read that can fail in the way of {@link LoadErrorKind}.
 *
 * A request that does not return throws `offline`. A redirect is not followed, so that a login of the
 * edge (a different origin, with no CORS headers) is told from a lost connection.
 *
 * @returns The response, which is `ok` or a 404 (the caller decides).
 * @throws LoadError for every other outcome.
 */
async function loadJson(path: string, label: string): Promise<Response> {
  let resp: Response;
  try {
    resp = await fetch(`${SESHAT_API}${path}`, { headers: authHeaders(), redirect: 'manual' });
  } catch {
    throw new LoadError('offline', label);
  }
  const kind = classifyResponse(resp);
  if (kind === 'ok' || kind === 'notFound') return resp;
  throw new LoadError(kind, label, resp.status || undefined);
}

/**
 * The stable id of the signed-in user (`GET /api/v1/me`). The id is a UUID. The server sends no email
 * and no name.
 *
 * @throws LoadError when the read fails.
 */
export async function fetchMe(): Promise<string> {
  const resp = await loadJson('/api/v1/me', 'fetchMe');
  if (resp.status === 404) throw new LoadError('server', 'fetchMe', 404);
  const body = (await resp.json()) as { user_id?: unknown };
  if (typeof body.user_id !== 'string' || body.user_id === '') throw new LoadError('server', 'fetchMe');
  return body.user_id;
}

// --------------------------------------------------------------------------
// Session history
// --------------------------------------------------------------------------

/** Summary of a persisted session from GET /api/v1/sessions(/:id). */
export interface SessionSummary {
  session_id: string;
  created_at: string;
  last_active_at: string;
  mode: string;
  channel: string | null;
  /** Server-authoritative `primary` model selection (ADR-0121 §4). */
  primary_selection: string;
  /** How `primary_selection` was resolved — `stored` / `adopted` / `default`. */
  selection_provenance: string;
  message_count: number;
  /** Server-stored Seshat effort level (ADR-0157 D2). */
  seshat_effort?: SeshatEffort;
  /** How `seshat_effort` was resolved — `server-hydrated` or `default`. */
  effort_provenance?: string;
  /** The value of the conversation (FRE-674). Missing from an older server: Private. */
  visibility?: ConversationVisibility;
  /** Number of user turns (user-role messages only) in this session (FRE-521). */
  turn_count?: number;
  title: string | null;
  /** Model-generated label, replacing the first-60-chars title hack when present (ADR-0124 Phase 1). */
  session_label?: string | null;
  /** Rendered digest prose ("Established: …\n\nDecisions: …"), or null with no digest yet. */
  session_digest?: string | null;
  /**
   * What the server holds about the conversation now (FRE-1998 part C): a card waits for the owner,
   * a turn runs, or nothing. Missing from an older server.
   */
  activity?: 'waits' | 'works' | 'idle';
  /** The time of the last answer, or null with no answer. */
  last_answer_at?: string | null;
  /** Current context size + window for status-bar hydration (FRE-426). */
  context_tokens?: number;
  context_max?: number;
  /** Accumulated session cost in USD for status-bar hydration (FRE-426). */
  cost_usd?: number;
}

/** A single persisted message from GET /api/v1/sessions/{id}/messages. */
export interface ServerMessage {
  role: string;
  content: string;
  timestamp?: string;
  trace_id?: string;
  metadata?: Record<string, unknown>;
  /** Previously-submitted 0–3 rating, joined from user-turn-ratings (FRE-426). */
  rating?: number;
  /**
   * The turn's folded call history, stored by the server on the assistant
   * message (FRE-1543). Raw network shape — parse with `parseTurnSummary`.
   */
  turn_summary?: unknown;
  /**
   * The notes of the turn: texts before tool calls, with their place among the tool steps
   * (FRE-1953). Raw network shape — parse with `parseTurnNotes`.
   */
  notes?: unknown;
  /** True for a message that the running turn took at a safe point (FRE-1997, stage 2). */
  mid_turn?: boolean;
  /** For a `mid_turn` message: whether the model call that held it returned. Absent means yes. */
  read?: boolean;
}

/**
 * List recent sessions from the backend, or search them (FRE-1746).
 *
 * @param limit - Maximum number of sessions to return (default 20).
 * @param query - Text to find in the user's own messages. A missing or blank
 *   query sends no `q`, so the call lists the recent sessions.
 * @returns Array of session summaries, most-recent first.
 * @throws LoadError when the read fails: `offline` when no answer came, and the kind that names any other
 *   failure (a login that ran out is `login`, never `offline`).
 */
export async function listSessions(limit = 20, query?: string): Promise<SessionSummary[]> {
  const term = query?.trim();
  const search = term ? `&q=${encodeURIComponent(term)}` : '';
  const resp = await loadJson(`/api/v1/sessions?limit=${limit}${search}`, 'listSessions');
  if (resp.status === 404) throw new LoadError('server', 'listSessions', 404);
  return resp.json() as Promise<SessionSummary[]>;
}

/**
 * Fetch the message history for a session.
 *
 * Returns an empty array when the session does not exist (404) so callers
 * can treat it as a fresh session without special-casing.
 *
 * @param sessionId - The session to fetch messages for.
 * @param limit     - Maximum number of messages to return (default 200).
 * @returns Array of server messages in chronological order.
 * @throws LoadError when the read fails: `offline` when no answer came, and the kind that names any other
 *   failure (a login that ran out is `login`, never `offline`).
 */
export async function getSessionMessages(
  sessionId: string,
  limit = 200,
): Promise<ServerMessage[]> {
  const resp = await loadJson(
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/messages?limit=${limit}`,
    'getSessionMessages',
  );
  if (resp.status === 404) return [];
  return resp.json() as Promise<ServerMessage[]>;
}

/**
 * Fetch a single session, including its server-authoritative
 * `primary_selection` (ADR-0121 §4). Used on mount to hydrate the model
 * picker from the server instead of client-only localStorage.
 *
 * @param sessionId - The session to fetch.
 * @returns The session detail, or null when it does not exist yet (404).
 * @throws LoadError when the read fails: `offline` when no answer came, and the kind that names any other
 *   failure (a login that ran out is `login`, never `offline`).
 */
export async function getSession(sessionId: string): Promise<SessionSummary | null> {
  const resp = await loadJson(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, 'getSession');
  if (resp.status === 404) return null;
  return resp.json() as Promise<SessionSummary>;
}

/**
 * Fetch the model-picker + observe-view read payload for a session
 * (ADR-0121 §3 — `GET /api/v1/sessions/{id}/config`).
 *
 * 404s until the session's first DB row exists (created on first message) —
 * use {@link getConfig} for a brand-new conversation instead.
 *
 * @param sessionId - The session to fetch config for.
 * @returns The config payload, or null when the session doesn't exist yet (404).
 * @throws Error when the backend returns a non-2xx, non-404 status.
 */
export async function getSessionConfig(sessionId: string): Promise<SessionConfig | null> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/sessions/${encodeURIComponent(sessionId)}/config`,
    { headers: authHeaders() },
  );
  if (resp.status === 404) return null;
  if (!resp.ok) throw new Error(`getSessionConfig failed: ${resp.status}`);
  return resp.json() as Promise<SessionConfig>;
}

/**
 * Fetch the sessionless model-picker + observe-view read payload
 * (ADR-0121 T5, FRE-920 — `GET /api/v1/config`).
 *
 * Same `roles`/`providers` shape as {@link getSessionConfig} minus the
 * per-session `resolved`/`provenance` fields — used for a brand-new
 * conversation before its first message creates a DB row.
 *
 * @returns The sessionless config payload.
 * @throws Error when the backend returns a non-2xx status.
 */
export async function getConfig(): Promise<SessionConfig> {
  const resp = await fetch(`${SESHAT_API}/api/v1/config`, { headers: authHeaders() });
  if (!resp.ok) throw new Error(`getConfig failed: ${resp.status}`);
  return resp.json() as Promise<SessionConfig>;
}

/**
 * Fetch the read-only settings menu (FRE-1702): every parameter that changes a turn,
 * with its live value and the source that wins.
 *
 * @param sessionId - The open conversation, for the "This conversation" group. Omit it
 *   to show the defaults.
 * @returns The nine groups and the System group.
 * @throws Error when the backend returns a non-2xx status.
 */
export async function getSettingsMenu(sessionId?: string): Promise<SettingsMenu> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : '';
  const resp = await fetch(`${SESHAT_API}/api/v1/settings${query}`, { headers: authHeaders() });
  if (!resp.ok) throw new Error(`getSettingsMenu failed: ${resp.status}`);
  return resp.json() as Promise<SettingsMenu>;
}

/**
 * Read the reason from a refused settings write. FastAPI puts it in `detail`.
 *
 * @param resp - The non-2xx response.
 * @param name - The function name, for the fallback message.
 * @returns The Error to throw.
 */
async function settingsWriteError(resp: Response, name: string): Promise<Error> {
  const body = (await resp.json().catch(() => null)) as { detail?: unknown } | null;
  return new Error(typeof body?.detail === 'string' ? body.detail : `${name} failed: ${resp.status}`);
}

/**
 * Save one constraint choice from the settings menu (FRE-1722).
 *
 * @param constraintName - The constraint.
 * @param preferredAction - The action id, or `always_pause`.
 * @returns The stored constraint name and action.
 * @throws Error with the API's reason when the backend refuses the write.
 */
export async function setConstraintPreference(
  constraintName: string,
  preferredAction: string,
): Promise<{ constraint_name: string; preferred_action: string }> {
  const resp = await fetch(`${SESHAT_API}/api/v1/preferences/constraint`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ constraint_name: constraintName, preferred_action: preferredAction }),
  });
  if (!resp.ok) throw await settingsWriteError(resp, 'setConstraintPreference');
  return resp.json() as Promise<{ constraint_name: string; preferred_action: string }>;
}

/**
 * Store one settings override (FRE-1722). It wins over the config file with no rebuild.
 *
 * @param parameter - The menu row name, for example `role.compressor`.
 * @param value - The new value.
 * @returns The stored parameter and value.
 * @throws Error with the API's reason when the backend refuses the write.
 */
export async function setSettingOverride(
  parameter: string,
  value: SettingValue,
): Promise<{ parameter: string; value: SettingValue }> {
  const resp = await fetch(`${SESHAT_API}/api/v1/settings/overrides`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ parameter, value }),
  });
  if (!resp.ok) throw await settingsWriteError(resp, 'setSettingOverride');
  return resp.json() as Promise<{ parameter: string; value: SettingValue }>;
}

/**
 * Clear one settings override (FRE-1722). The config file value applies again.
 *
 * @param parameter - The menu row name.
 * @returns The parameter and whether a row existed and was deleted.
 * @throws Error with the API's reason when the backend refuses the write.
 */
export async function clearSettingOverride(
  parameter: string,
): Promise<{ parameter: string; cleared: boolean }> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/settings/overrides?parameter=${encodeURIComponent(parameter)}`,
    { method: 'DELETE', headers: authHeaders() },
  );
  if (!resp.ok) throw await settingsWriteError(resp, 'clearSettingOverride');
  return resp.json() as Promise<{ parameter: string; cleared: boolean }>;
}

/**
 * Clear one saved constraint choice (FRE-1702).
 *
 * @param constraintName - The constraint whose saved choice is cleared.
 * @returns The constraint name and whether a row existed and was deleted.
 * @throws Error when the backend returns a non-2xx status.
 */
export async function clearConstraintPreference(
  constraintName: string,
): Promise<{ constraint_name: string; cleared: boolean }> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/preferences/constraint?constraint_name=${encodeURIComponent(constraintName)}`,
    { method: 'DELETE', headers: authHeaders() },
  );
  if (!resp.ok) throw new Error(`clearConstraintPreference failed: ${resp.status}`);
  return resp.json() as Promise<{ constraint_name: string; cleared: boolean }>;
}

/**
 * Set a session's server-authoritative `primary` model selection (ADR-0121 §4).
 *
 * This is the canonical write for the model picker: it persists the value
 * on the session and triggers a `session_selection` STATE_DELTA to the
 * active client.
 *
 * @param sessionId    - The session to update.
 * @param role         - The role to set (only `"primary"` is user-selectable today).
 * @param deploymentKey - The new deployment key.
 * @throws Error when the backend returns a non-2xx status.
 */
export async function setSessionSelection(
  sessionId: string,
  role: string,
  deploymentKey: string,
): Promise<void> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/sessions/${encodeURIComponent(sessionId)}/selection`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ role, deployment_key: deploymentKey }),
    },
  );
  if (!resp.ok) throw new Error(`setSessionSelection failed: ${resp.status}`);
}

/**
 * Set a session's Seshat effort level (ADR-0157 D2 — `PATCH .../effort`).
 *
 * The server holds the level. A turn already running keeps the level it launched with.
 *
 * @param sessionId - The session to update.
 * @param level     - The new level.
 * @throws Error when the backend returns a non-2xx status. The message ends with the status,
 *   so a caller can tell 404 (no session row yet) from a real failure.
 */
export async function setSessionEffort(sessionId: string, level: SeshatEffort): Promise<void> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/sessions/${encodeURIComponent(sessionId)}/effort`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ seshat_effort: level }),
    },
  );
  if (!resp.ok) throw new Error(`setSessionEffort failed: ${resp.status}`);
}

// --------------------------------------------------------------------------
// FRE-230 — Location preference helpers
// --------------------------------------------------------------------------

/** Operator + per-user location gates returned by the preferences endpoint. */
export interface LocationPreference {
  /** Deployment-wide operator gate (AGENT_LOCATION_ENABLED). */
  feature_enabled: boolean;
  /** Per-user consent gate stored on the :Person node. */
  location_consent_enabled: boolean;
}

/** Optional client-provided coordinates + browser timezone for a consent update. */
export interface LocationCoordinates {
  latitude: number;
  longitude: number;
  timezone: string;
}

/**
 * Read the authenticated user's location gates (FRE-230).
 *
 * `feature_enabled` reflects the operator gate; when false the PWA hides the
 * consent toggle entirely. `location_consent_enabled` is the user's own opt-in.
 *
 * @throws Error when the backend returns a non-2xx status.
 */
export async function getLocationPreference(): Promise<LocationPreference> {
  const resp = await fetch(`${SESHAT_API}/api/v1/preferences/location`, {
    headers: authHeaders(),
  });
  if (!resp.ok) throw new Error(`getLocationPreference failed: ${resp.status}`);
  return resp.json() as Promise<LocationPreference>;
}

/**
 * Update the user's location consent and optionally store device coordinates
 * (FRE-230). Coordinates are only persisted server-side when consent is true.
 *
 * @param consentEnabled - New consent value, or undefined to leave unchanged.
 * @param coords - Device coordinates + IANA timezone, or undefined to skip.
 * @throws Error when the backend returns a non-2xx status (e.g. 403 when the
 *   operator gate is disabled).
 */
export async function updateLocationPreference(
  consentEnabled?: boolean,
  coords?: LocationCoordinates,
): Promise<LocationPreference> {
  const body: {
    consent_enabled?: boolean;
    latitude?: number;
    longitude?: number;
    timezone?: string;
  } = {};
  if (consentEnabled !== undefined) body.consent_enabled = consentEnabled;
  if (coords) {
    body.latitude = coords.latitude;
    body.longitude = coords.longitude;
    body.timezone = coords.timezone;
  }
  const resp = await fetch(`${SESHAT_API}/api/v1/preferences/location`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`updateLocationPreference failed: ${resp.status}`);
  return resp.json() as Promise<LocationPreference>;
}

// --------------------------------------------------------------------------
// FRE-368 — Artifact helpers
// --------------------------------------------------------------------------

/** Public-facing metadata for a single artifact (no r2_key, no embedding). */
export interface ArtifactSummary {
  artifact_id: string;
  public_url: string | null;
  slug: string | null;
  title: string | null;
  summary: string | null;
  content_type: string;
  size_bytes: number;
  tags: string[];
  created_at: string;
  /**
   * True only when the caller is a link creator, owns the item, and the item is shareable
   * (ADR-0153 L9). The PWA shows Share only when it is true; a missing value counts as false.
   */
  can_share_link?: boolean;
  /**
   * The catalog keys of the models that built the page, in order: the builder first, then a model
   * that changed and published it later (FRE-1999). Empty for an old page; a missing value counts
   * as empty.
   */
  built_by?: string[];
}

export interface ListArtifactsOptions {
  type?: 'artifact' | 'note' | 'upload' | 'capture';
  prefix?: string;
  k?: number;
  since?: string;
}

/**
 * List the authenticated user's artifacts, newest first.
 *
 * CF Access JWT is injected by the CF edge for browser requests —
 * no manual header setting required.
 *
 * @throws Error when the backend returns a non-2xx status.
 */
export async function listArtifacts(
  opts: ListArtifactsOptions = {},
): Promise<ArtifactSummary[]> {
  const params = new URLSearchParams();
  if (opts.type) params.set('type', opts.type);
  if (opts.prefix) params.set('prefix', opts.prefix);
  if (opts.k !== undefined) params.set('k', String(opts.k));
  if (opts.since) params.set('since', opts.since);

  const qs = params.toString();
  const resp = await fetch(
    `${SESHAT_API}/api/v1/artifacts${qs ? `?${qs}` : ''}`,
    { headers: authHeaders() },
  );
  if (!resp.ok) throw new Error(`listArtifacts failed: ${resp.status}`);
  const body = await resp.json() as { items: ArtifactSummary[] };
  return body.items;
}

/**
 * Fetch metadata for a single artifact by ID.
 *
 * Returns null when the artifact is not found (404) or belongs to another user.
 *
 * @throws Error for non-2xx, non-404 responses.
 */
export async function getArtifactMetadata(
  artifactId: string,
): Promise<ArtifactSummary | null> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/artifacts/${encodeURIComponent(artifactId)}`,
    { headers: authHeaders() },
  );
  if (resp.status === 404) return null;
  if (!resp.ok) throw new Error(`getArtifactMetadata failed: ${resp.status}`);
  return resp.json() as Promise<ArtifactSummary>;
}

/**
 * Fire-and-forget card-click telemetry for ADR-0070 D8 measurement.
 *
 * Never throws — telemetry must never break the user interaction.
 */
export function postCardClick(
  artifactId: string,
  surface: 'inline' | 'drawer' | 'standalone',
  sessionId?: string,
): void {
  const url = `${SESHAT_API}/api/v1/telemetry/card_click`;
  const body = JSON.stringify({
    artifact_id: artifactId,
    kind: 'card_click',
    surface,
    ...(sessionId ? { session_id: sessionId } : {}),
  });

  try {
    if (typeof navigator !== 'undefined' && 'sendBeacon' in navigator) {
      const blob = new Blob([body], { type: 'application/json' });
      navigator.sendBeacon(url, blob);
      return;
    }
  } catch {
    // sendBeacon not available or failed — fall through to fetch
  }

  void fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body,
    keepalive: true,
  }).catch(() => {
    // Best-effort — swallow all errors
  });
}

// --------------------------------------------------------------------------
// FRE-549 — Artifact export (wires the FRE-530 /export endpoint)
// --------------------------------------------------------------------------

/** Export modes accepted by the backend (ADR-0089 A5, FRE-530). */
export type ArtifactExportMode = 'inline' | 'substitute';

/**
 * Raised by {@link fetchArtifactExport} on a non-2xx response, with the text to show.
 *
 * Carries the exact HTTP status so the UI can branch — notably `502` (inline
 * asset fetch / SRI failure, e.g. before the CF service token is authorized)
 * versus any other failure.
 */
export class ArtifactExportError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ArtifactExportError';
    this.status = status;
  }
}

/**
 * Fetch a standalone export of an HTML artifact (FRE-530 endpoint).
 *
 * Follows the existing PWA fetch pattern — `authHeaders()` only, with the CF
 * Access JWT injected by the edge — so no `credentials` flag is set. Returns
 * the response body as a Blob for download; the caller supplies the filename.
 *
 * @param artifactId - The artifact to export.
 * @param mode - `inline` (offline-portable) or `substitute` (CDN + SRI).
 * @returns The exported HTML as a Blob.
 * @throws ArtifactExportError with the HTTP status and the API's text on any non-2xx response.
 */
export async function fetchArtifactExport(
  artifactId: string,
  mode: ArtifactExportMode,
): Promise<Blob> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/artifacts/${encodeURIComponent(artifactId)}/export?mode=${mode}`,
    { headers: authHeaders() },
  );
  if (!resp.ok) {
    throw new ArtifactExportError(
      resp.status,
      (await apiErrorText(resp)) || `Export failed (${resp.status}).`,
    );
  }
  return resp.blob();
}

/**
 * Fetch a download-only artifact (a zip) from the gateway (FRE-1872, ADR-0089 Addendum B4).
 *
 * The gateway serves it with `Content-Disposition: attachment`. The fetch carries `authHeaders()`
 * only, as the export does. The caller saves the Blob under its own filename.
 *
 * @param artifactId - The artifact to download.
 * @returns The bytes as a Blob.
 * @throws ArtifactExportError with the HTTP status and the API's text on any non-2xx response.
 */
export async function fetchArtifactDownload(artifactId: string): Promise<Blob> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/artifacts/${encodeURIComponent(artifactId)}/download`,
    { headers: authHeaders() },
  );
  if (!resp.ok) {
    throw new ArtifactExportError(
      resp.status,
      (await apiErrorText(resp)) || `Download failed (${resp.status}).`,
    );
  }
  return resp.blob();
}

// --------------------------------------------------------------------------
// FRE-1784 — Share links for anyone (ADR-0153 Amendment 1 L9)
// --------------------------------------------------------------------------

/** The expiry choices that the create endpoint accepts (ADR-0153 L4). */
export type ShareLinkExpiryDays = 1 | 7 | 30;

/**
 * The create response. `url` holds the link's token: the PWA shows it once and never stores it.
 */
export interface ShareLinkCreated {
  link_id: string;
  url: string;
  expires_at: string;
}

/** One active link in the caller's list. It has no URL and no token. */
export interface ShareLinkSummary {
  link_id: string;
  artifact_id: string;
  artifact_title: string | null;
  created_at: string;
  expires_at: string;
  view_count: number;
  last_viewed_at: string | null;
}

/** Raised by the share-link helpers on a non-2xx response, with the API's error text. */
export class ShareLinkError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ShareLinkError';
    this.status = status;
  }
}

/** Return the `msg` of one validation error entry, or an empty string. */
function validationMessage(entry: unknown): string {
  const msg = (entry as { msg?: unknown } | null)?.msg;
  return typeof msg === 'string' ? msg : '';
}

/**
 * Read the API's error text from a failed response.
 *
 * The text is `detail` when it is a string, or the joined `msg` fields of a validation error
 * list. It is an empty string when the body has no such text, for example an HTML page.
 */
async function apiErrorText(resp: Response): Promise<string> {
  const body = (await resp.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = body?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(validationMessage).filter(Boolean).join('; ');
  return '';
}

/** Build a {@link ShareLinkError} with the API's text, or else a text that names the status. */
async function shareLinkError(resp: Response): Promise<ShareLinkError> {
  const text = await apiErrorText(resp);
  return new ShareLinkError(resp.status, text || `share link request failed: ${resp.status}`);
}

/**
 * Create a link to one item that anyone who gets it can open (ADR-0153 L9).
 *
 * @param artifactId - The item to share.
 * @param expiresInDays - 1, 7 or 30.
 * @returns The link id, the URL (shown once) and the expiry.
 * @throws ShareLinkError with the API's text on any non-2xx response.
 */
export async function createShareLink(
  artifactId: string,
  expiresInDays: ShareLinkExpiryDays,
): Promise<ShareLinkCreated> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/artifacts/${encodeURIComponent(artifactId)}/share-links`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ expires_in_days: expiresInDays }),
      cache: 'no-store',
    },
  );
  if (!resp.ok) throw await shareLinkError(resp);
  return resp.json() as Promise<ShareLinkCreated>;
}

/**
 * List the caller's active links, newest first.
 *
 * @throws ShareLinkError on any non-2xx response (403 when the caller is not a link creator).
 */
export async function listShareLinks(): Promise<ShareLinkSummary[]> {
  const resp = await fetch(`${SESHAT_API}/api/v1/share-links`, {
    headers: authHeaders(),
    cache: 'no-store',
  });
  if (!resp.ok) throw await shareLinkError(resp);
  const body = (await resp.json()) as { items: ShareLinkSummary[] };
  return body.items;
}

/**
 * Revoke one of the caller's links. The gateway answers 204, also for a second revoke.
 *
 * @throws ShareLinkError on any non-2xx response (404 for an unknown id).
 */
export async function revokeShareLink(linkId: string): Promise<void> {
  const resp = await fetch(`${SESHAT_API}/api/v1/share-links/${encodeURIComponent(linkId)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!resp.ok) throw await shareLinkError(resp);
}

// ---------------------------------------------------------------------------
// Coding jobs: the list of projects and the delete of a job's repo (FRE-1976)
// ---------------------------------------------------------------------------

/** One job of the owner that has a repo (`GET /api/v1/dev-jobs`). */
export interface DevJobRepoItem {
  job_id: string;
  kind: string;
  mode: string;
  state: string;
  repo: string;
  /** The link to the repo. Null once the repo is deleted. */
  repo_url: string | null;
  created_at: string;
  ended_at: string | null;
  repo_deleted_at: string | null;
  spend_usd: string | null;
  /** The server's answer to "may the owner delete this now": the job ended, the repo is there. */
  can_delete: boolean;
}

/** The answer of a delete that marked the job rows. */
export interface DevJobRepoDeleted {
  /** `already_gone`: GitHub had no such repo, and the rows were marked. */
  result: 'deleted' | 'already_gone';
  repo: string;
  repo_deleted_at: string;
  message: string;
}

/** Raised by the dev-job helpers on a non-2xx response, with the server's reason text. */
export class DevJobRepoError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'DevJobRepoError';
    this.status = status;
  }
}

async function devJobRepoError(resp: Response): Promise<DevJobRepoError> {
  const text = await apiErrorText(resp);
  return new DevJobRepoError(resp.status, text || `request failed: ${resp.status}`);
}

/**
 * List the owner's jobs that have a repo, newest first.
 *
 * @throws DevJobRepoError on any non-2xx response.
 */
export async function listDevJobs(): Promise<DevJobRepoItem[]> {
  const resp = await fetch(`${SESHAT_API}/api/v1/dev-jobs`, {
    headers: authHeaders(),
    cache: 'no-store',
  });
  if (!resp.ok) throw await devJobRepoError(resp);
  const body = (await resp.json()) as { items: DevJobRepoItem[] };
  return body.items;
}

/**
 * Delete the repo of one job. The request names the job and nothing else: the server reads the
 * repo from the job row, and checks the owner.
 *
 * @param jobId - The job that the owner tapped.
 * @throws DevJobRepoError with the server's reason on any non-2xx response. Nothing changed then.
 */
export async function deleteDevJobRepo(jobId: string): Promise<DevJobRepoDeleted> {
  const resp = await fetch(`${SESHAT_API}/api/v1/dev-jobs/${encodeURIComponent(jobId)}/repo`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!resp.ok) throw await devJobRepoError(resp);
  return resp.json() as Promise<DevJobRepoDeleted>;
}

/**
 * Fetch the program that a finished job built (FRE-1975, ADR-0159 D8.3, status update of 2026-12-24).
 *
 * The gateway serves it as an attachment to the owner of the job only. The request carries
 * `authHeaders()` and nothing else, and the URL is no link that works without them.
 *
 * @param jobId - The job.
 * @param system - The system of the program, for example `linux-x86_64`.
 * @returns The bytes as a Blob.
 * @throws DevJobRepoError with the server's reason text on any non-2xx response.
 */
export async function fetchDevJobProgram(jobId: string, system: string): Promise<Blob> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/dev-jobs/${encodeURIComponent(jobId)}/programs/${encodeURIComponent(system)}`,
    { headers: authHeaders(), cache: 'no-store' },
  );
  if (!resp.ok) throw await devJobRepoError(resp);
  return resp.blob();
}
