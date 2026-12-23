/**
 * FRE-1914 — the decisions that the owner gave on tool approval cards.
 *
 * An attach replays the request of the running turn, and the server has no "resolved" event.
 * A page that reloaded holds no state, so the decision is kept in `localStorage` (it survives
 * when iOS ends a home-screen PWA in the background; `sessionStorage` may not). A replayed
 * request with a stored decision shows no card: the decision goes out again. The server ignores
 * a decision for a resolved waiter (`ws.resolve_unknown_waiter`).
 *
 * The server also leaves an answered request out of the replay (`_is_answered_request` in
 * `ws_endpoint.py`). This store stays as the second guard: a page of the same storage sends the
 * decision again when the server is older, or when the first send was lost on a half-open socket.
 *
 * One key for the whole origin: a `request_id` is a UUID, so it does not collide across
 * sessions. Another tab of the same session can only send the owner's own decision for the same
 * request again, and the server ignores a second decision.
 *
 * The store stays small: an entry older than one hour is dropped on each read and write, and
 * the newest 50 entries stay. When storage throws (private mode, quota) the module does nothing
 * and logs nothing: the hook keeps the decision in its own map for the page.
 */

/** The decisions of a tool approval card (ADR-0156 D8.3). */
export type ApprovalDecision = 'approve' | 'approve_session' | 'deny';

/** One stored decision. `model` is set only for an approval on a card that offers a choice. */
export interface StoredApprovalDecision {
  decision: ApprovalDecision;
  model?: string;
  /** Epoch milliseconds when the owner decided. */
  storedAt: number;
}

export const APPROVAL_DECISIONS_KEY = 'seshat-approval-decisions';
export const APPROVAL_DECISION_MAX_AGE_MS = 60 * 60 * 1000;
export const APPROVAL_DECISION_MAX_ENTRIES = 50;

type Entries = Record<string, StoredApprovalDecision>;

function isDecision(value: unknown): value is StoredApprovalDecision {
  if (typeof value !== 'object' || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    (v.decision === 'approve' || v.decision === 'approve_session' || v.decision === 'deny') &&
    typeof v.storedAt === 'number' &&
    (v.model === undefined || typeof v.model === 'string')
  );
}

/** Drop the old entries, then keep the newest ones. */
function prune(entries: Entries, now: number): Entries {
  const fresh = Object.entries(entries).filter(
    ([, e]) => now - e.storedAt < APPROVAL_DECISION_MAX_AGE_MS,
  );
  fresh.sort((a, b) => b[1].storedAt - a[1].storedAt);
  return Object.fromEntries(fresh.slice(0, APPROVAL_DECISION_MAX_ENTRIES));
}

/** Read the entries. Damaged data reads as empty. Throws when storage is not usable. */
function readStored(): Entries {
  const raw = localStorage.getItem(APPROVAL_DECISIONS_KEY);
  if (raw === null) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {};
  }
  if (typeof parsed !== 'object' || parsed === null) return {};
  const out: Entries = {};
  for (const [id, value] of Object.entries(parsed)) {
    if (isDecision(value)) out[id] = value;
  }
  return out;
}

/**
 * Store a decision.
 *
 * Args:
 *   requestId: The `request_id` of the approval card.
 *   decision: What the owner chose.
 *   model: The model that the owner chose, for an approval on a card that offers a choice.
 *   now: Epoch milliseconds. Defaults to the clock.
 */
export function storeApprovalDecision(
  requestId: string,
  decision: ApprovalDecision,
  model?: string,
  now: number = Date.now(),
): void {
  const entry: StoredApprovalDecision =
    model !== undefined && decision !== 'deny'
      ? { decision, model, storedAt: now }
      : { decision, storedAt: now };
  try {
    const entries = prune({ ...readStored(), [requestId]: entry }, now);
    localStorage.setItem(APPROVAL_DECISIONS_KEY, JSON.stringify(entries));
  } catch {
    // Private mode or quota: the hook still holds the decision for this page.
  }
}

/**
 * Read the decision of a request, or `undefined` when none is stored or storage fails.
 *
 * Args:
 *   requestId: The `request_id` of the replayed approval card.
 *   now: Epoch milliseconds. Defaults to the clock.
 *
 * Returns:
 *   The stored decision, or `undefined`.
 */
export function loadApprovalDecision(
  requestId: string,
  now: number = Date.now(),
): StoredApprovalDecision | undefined {
  try {
    const entries = prune(readStored(), now);
    return entries[requestId];
  } catch {
    return undefined;
  }
}
