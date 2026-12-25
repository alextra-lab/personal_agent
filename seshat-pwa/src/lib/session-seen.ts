/**
 * The last visit to each conversation, kept on this device (FRE-1998 part C).
 *
 * The conversation list shows "New answer" when the answer of a conversation came after the last
 * visit. Only this device knows its last visit, so it lives in `localStorage`. A device that has
 * no record of a conversation uses its baseline, the time it first used the list: an old answer
 * is no news, and a new answer after the baseline is. A storage that fails (private mode) means
 * every conversation counts as seen at the baseline of the page.
 */

const STORAGE_KEY = 'seshat.sessionSeen.v1';

/** What the server sends about one conversation. Both fields may be missing (an older server). */
export interface SessionActivityFields {
  activity?: 'waits' | 'works' | 'idle';
  last_answer_at?: string | null;
}

export type SessionState = 'waits' | 'works' | 'new_answer';

interface SeenStore {
  baseline: string;
  seen: Record<string, string>;
}

function read(now: number): SeenStore {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<SeenStore>;
      if (typeof parsed.baseline === 'string' && parsed.seen && typeof parsed.seen === 'object') {
        return { baseline: parsed.baseline, seen: parsed.seen };
      }
    }
  } catch {
    // A bad value or no storage: start again from this moment.
  }
  return { baseline: new Date(now).toISOString(), seen: {} };
}

function write(store: SeenStore): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(store));
  } catch {
    // No storage: the page keeps no record, and shows no "New answer" it cannot back.
  }
}

/**
 * Record a visit to a conversation. The first call on a device also sets the baseline.
 *
 * @param sessionId - The conversation.
 * @param now - The time of the visit in milliseconds (default: now).
 */
export function markSessionSeen(sessionId: string, now: number = Date.now()): void {
  const store = read(now);
  store.seen[sessionId] = new Date(now).toISOString();
  write(store);
}

/**
 * The time of the last visit to a conversation, or the baseline of this device.
 *
 * @param sessionId - The conversation.
 * @param now - The current time in milliseconds (default: now).
 * @returns An ISO time.
 */
export function getSessionSeenAt(sessionId: string, now: number = Date.now()): string {
  const store = read(now);
  if (!window.localStorage.getItem(STORAGE_KEY)) write(store);
  return store.seen[sessionId] ?? store.baseline;
}

/**
 * Decide the state to show for a conversation.
 *
 * A card that waits wins over a turn that runs, and a turn that runs wins over a new answer.
 *
 * @param fields - What the server sent for the conversation.
 * @param seenAt - The last visit (or baseline), as an ISO time.
 * @returns The state, or `null` for a quiet conversation (or a server that sends no state).
 */
export function sessionStateOf(fields: SessionActivityFields, seenAt: string): SessionState | null {
  if (fields.activity === 'waits') return 'waits';
  if (fields.activity === 'works') return 'works';
  if (fields.last_answer_at) {
    const answered = Date.parse(fields.last_answer_at);
    if (!Number.isNaN(answered) && answered > Date.parse(seenAt)) return 'new_answer';
  }
  return null;
}
