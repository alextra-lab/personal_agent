/**
 * The copy of conversations on this device (FRE-2025).
 *
 * The app keeps the text of the last 50 conversations that the person opened, so that a conversation
 * can be read with no connection. The copy lives in IndexedDB, in one record for each conversation, and
 * is text only: no picture, no built page, no fact check, no upload. The copy belongs to one user. The
 * record carries the id of that user, and a record of another user is never returned.
 *
 * This module is the one place that knows the stored format. A record has a format number. A record
 * that does not fit (an older app version, a damaged value) is dropped when it is read, so it never
 * breaks the page.
 *
 * Every call is safe: when IndexedDB is missing or fails (iOS in private browsing, a full disk), the
 * store answers as an empty one and no error reaches the page. The module imports nothing of the
 * network code, so Settings can use it alone. The copy is not encrypted by the app. On iOS the
 * protection of the device covers it (`docs/reference/OFFLINE_CONVERSATIONS.md`).
 */

import type { ServerMessage, SessionSummary } from './agui-client';
import type { ChatMessage } from './types';

/** The number of the stored format. A change that older code cannot read raises it. */
export const COPY_FORMAT = 1;

/** The number of conversations that the device keeps. The oldest opening leaves first. */
export const COPY_LIMIT = 50;

/**
 * A message as the server sent it. Of `metadata`, only the ids of the queued messages stay: they decide
 * how a message that the running turn read is drawn. It fits {@link ServerMessage}.
 */
export interface StoredMessage {
  role: string;
  content: string;
  timestamp?: string;
  trace_id?: string;
  rating?: number;
  turn_summary?: unknown;
  notes?: unknown;
  mid_turn?: boolean;
  read?: boolean;
  metadata?: { queued_message_ids: string[] };
}

/** One conversation on the device. */
export interface ConversationRecord {
  format: number;
  sessionId: string;
  /** The id of the user that the copy belongs to. */
  owner: string;
  /** When the person last opened it, in milliseconds. The oldest opening leaves first. */
  openedAt: number;
  /** When the messages were last read from the server, in milliseconds. */
  savedAt: number;
  title: string | null;
  visibility: string | null;
  turnCount: number | null;
  /** The outline as the server sent it. The page parses it. */
  outline: unknown;
  messages: StoredMessage[];
  /** The size of the record in characters, for Settings. */
  bytes: number;
}

/** What the list of conversations keeps of each entry. No state: "waits" and "new answer" need the server. */
export type StoredSession = Pick<
  SessionSummary,
  'session_id' | 'last_active_at' | 'title' | 'session_label' | 'turn_count' | 'visibility' | 'channel' | 'session_digest'
>;

/** The list of conversations as last seen. */
export interface StoredList {
  format: number;
  owner: string;
  savedAt: number;
  sessions: StoredSession[];
}

export interface CopyStats {
  count: number;
  bytes: number;
}

/** The store. Every method resolves, and none rejects. */
export interface CopyStore {
  /** False when the browser keeps no copy (no IndexedDB, or it failed). */
  isAvailable(): Promise<boolean>;
  getOwner(): Promise<string | null>;
  setOwner(owner: string): Promise<void>;
  /** The record, or `null` when there is none, it does not fit, or it belongs to another user. */
  get(sessionId: string, owner: string): Promise<ConversationRecord | null>;
  /** Write a record, then remove the oldest openings beyond {@link COPY_LIMIT}. */
  put(record: ConversationRecord): Promise<void>;
  remove(sessionId: string): Promise<void>;
  /** The ids of the conversations that have a copy. */
  ids(): Promise<string[]>;
  getList(owner: string): Promise<StoredList | null>;
  putList(list: StoredList): Promise<void>;
  /** Delete everything: the records, the list, the owner. */
  clear(): Promise<void>;
  stats(): Promise<CopyStats>;
}

// --------------------------------------------------------------------------
// The format
// --------------------------------------------------------------------------

/** Keep the fields that the page reads, and nothing else. */
export function toStoredMessage(m: ServerMessage): StoredMessage {
  const out: StoredMessage = { role: m.role, content: m.content };
  const queued = m.metadata?.queued_message_ids;
  if (Array.isArray(queued)) {
    out.metadata = { queued_message_ids: queued.filter((i): i is string => typeof i === 'string') };
  }
  if (m.timestamp !== undefined) out.timestamp = m.timestamp;
  if (m.trace_id !== undefined) out.trace_id = m.trace_id;
  if (m.rating !== undefined) out.rating = m.rating;
  if (m.turn_summary !== undefined) out.turn_summary = m.turn_summary;
  if (m.notes !== undefined) out.notes = m.notes;
  if (m.mid_turn !== undefined) out.mid_turn = m.mid_turn;
  if (m.read !== undefined) out.read = m.read;
  return out;
}

/**
 * Keep what the page shows of a message: role, text, time and trace id. This is the copy of last resort,
 * when the server cannot be read after a turn.
 */
export function fromChatMessage(m: ChatMessage): StoredMessage {
  const out: StoredMessage = { role: m.role, content: m.content, timestamp: m.timestamp.toISOString() };
  if (m.traceId) out.trace_id = m.traceId;
  return out;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isStoredMessage(value: unknown): value is StoredMessage {
  return isObject(value) && typeof value.role === 'string' && typeof value.content === 'string';
}

/**
 * Read a stored value. Anything that does not fit gives `null`: another format number, a missing
 * field, a message of the wrong shape.
 */
export function parseRecord(value: unknown): ConversationRecord | null {
  if (!isObject(value) || value.format !== COPY_FORMAT) return null;
  const { sessionId, owner, openedAt, savedAt, messages } = value;
  if (typeof sessionId !== 'string' || typeof owner !== 'string') return null;
  if (typeof openedAt !== 'number' || typeof savedAt !== 'number') return null;
  if (!Array.isArray(messages) || !messages.every(isStoredMessage)) return null;
  return {
    format: COPY_FORMAT,
    sessionId,
    owner,
    openedAt,
    savedAt,
    title: typeof value.title === 'string' ? value.title : null,
    visibility: typeof value.visibility === 'string' ? value.visibility : null,
    turnCount: typeof value.turnCount === 'number' ? value.turnCount : null,
    outline: value.outline ?? null,
    messages,
    bytes: typeof value.bytes === 'number' ? value.bytes : 0,
  };
}

function parseList(value: unknown): StoredList | null {
  if (!isObject(value) || value.format !== COPY_FORMAT) return null;
  if (typeof value.owner !== 'string' || typeof value.savedAt !== 'number') return null;
  if (!Array.isArray(value.sessions)) return null;
  const sessions = value.sessions.filter(
    (s): s is StoredSession =>
      isObject(s) && typeof s.session_id === 'string' && typeof s.last_active_at === 'string',
  );
  return { format: COPY_FORMAT, owner: value.owner, savedAt: value.savedAt, sessions };
}

/** Pick what the list keeps of a session summary. */
export function toStoredSession(s: SessionSummary): StoredSession {
  return {
    session_id: s.session_id,
    last_active_at: s.last_active_at,
    title: s.title,
    session_label: s.session_label,
    turn_count: s.turn_count,
    visibility: s.visibility,
    channel: s.channel,
    session_digest: s.session_digest,
  };
}

/**
 * Build the record of a conversation.
 *
 * @param base - The fields of the record, with no format and no size.
 */
export function makeRecord(base: Omit<ConversationRecord, 'format' | 'bytes'>): ConversationRecord {
  const record: ConversationRecord = { ...base, format: COPY_FORMAT, bytes: 0 };
  record.bytes = JSON.stringify(record).length;
  return record;
}

// --------------------------------------------------------------------------
// The store in memory (tests, and the fallback that keeps nothing)
// --------------------------------------------------------------------------

/**
 * A store that lives in memory. Vitest uses it, because jsdom has no IndexedDB. With `available`
 * false it behaves like a browser that keeps nothing.
 */
export function createMemoryStore(available = true): CopyStore {
  const records = new Map<string, unknown>();
  let list: unknown = null;
  let owner: string | null = null;

  const prune = () => {
    const parsed = [...records.values()].map(parseRecord).filter((r): r is ConversationRecord => r !== null);
    parsed.sort((a, b) => a.openedAt - b.openedAt);
    for (const old of parsed.slice(0, Math.max(0, parsed.length - COPY_LIMIT))) records.delete(old.sessionId);
  };

  return {
    isAvailable: async () => available,
    getOwner: async () => (available ? owner : null),
    setOwner: async (id) => {
      if (available) owner = id;
    },
    get: async (sessionId, forOwner) => {
      const record = parseRecord(records.get(sessionId));
      return record !== null && record.owner === forOwner ? structuredClone(record) : null;
    },
    put: async (record) => {
      if (!available) return;
      records.set(record.sessionId, structuredClone(record));
      prune();
    },
    remove: async (sessionId) => {
      records.delete(sessionId);
    },
    ids: async () => [...records.keys()],
    getList: async (forOwner) => {
      const parsed = parseList(list);
      return parsed !== null && parsed.owner === forOwner ? structuredClone(parsed) : null;
    },
    putList: async (value) => {
      if (available) list = structuredClone(value);
    },
    clear: async () => {
      records.clear();
      list = null;
      owner = null;
    },
    stats: async () => {
      const parsed = [...records.values()].map(parseRecord).filter((r): r is ConversationRecord => r !== null);
      return { count: parsed.length, bytes: parsed.reduce((n, r) => n + r.bytes, 0) };
    },
  };
}

// --------------------------------------------------------------------------
// The store in IndexedDB
// --------------------------------------------------------------------------

const DB_NAME = 'seshat-copy';
const DB_VERSION = 1;
const RECORDS = 'conversations';
const META = 'meta';
/** A browser that never answers the open (some private modes) counts as one that keeps nothing. */
const OPEN_TIMEOUT_MS = 3000;

function request<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error ?? new Error('indexeddb request failed'));
  });
}

function transactionDone(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error('indexeddb transaction failed'));
    tx.onabort = () => reject(tx.error ?? new Error('indexeddb transaction aborted'));
  });
}

function openDatabase(factory: IDBFactory): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('indexeddb open timed out')), OPEN_TIMEOUT_MS);
    let req: IDBOpenDBRequest;
    try {
      req = factory.open(DB_NAME, DB_VERSION);
    } catch (err) {
      clearTimeout(timer);
      reject(err);
      return;
    }
    req.onupgradeneeded = () => {
      const db = req.result;
      const records = db.createObjectStore(RECORDS, { keyPath: 'sessionId' });
      records.createIndex('openedAt', 'openedAt');
      db.createObjectStore(META);
    };
    req.onsuccess = () => {
      clearTimeout(timer);
      resolve(req.result);
    };
    req.onerror = () => {
      clearTimeout(timer);
      reject(req.error ?? new Error('indexeddb open failed'));
    };
    req.onblocked = () => {
      clearTimeout(timer);
      reject(new Error('indexeddb open blocked'));
    };
  });
}

/** The store over IndexedDB. A failure of any call gives the answer of an empty store. */
export function createIndexedDbStore(factory: IDBFactory): CopyStore {
  let opened: Promise<IDBDatabase | null> | null = null;
  const db = (): Promise<IDBDatabase | null> => {
    opened ??= openDatabase(factory).catch(() => null);
    return opened;
  };

  /** Run one call on the database, or give `fallback` when there is none or the call fails. */
  async function withDb<T>(
    fallback: T,
    names: string[],
    mode: IDBTransactionMode,
    body: (tx: IDBTransaction) => Promise<T>,
  ): Promise<T> {
    try {
      const database = await db();
      if (database === null) return fallback;
      const tx = database.transaction(names, mode);
      const result = await body(tx);
      if (mode === 'readwrite') await transactionDone(tx);
      return result;
    } catch {
      return fallback;
    }
  }

  return {
    isAvailable: async () => (await db()) !== null,
    getOwner: () =>
      withDb<string | null>(null, [META], 'readonly', async (tx) => {
        const value = await request(tx.objectStore(META).get('owner'));
        return typeof value === 'string' ? value : null;
      }),
    setOwner: (owner) =>
      withDb<void>(undefined, [META], 'readwrite', async (tx) => {
        tx.objectStore(META).put(owner, 'owner');
      }),
    get: (sessionId, owner) =>
      withDb<ConversationRecord | null>(null, [RECORDS], 'readonly', async (tx) => {
        const record = parseRecord(await request(tx.objectStore(RECORDS).get(sessionId)));
        return record !== null && record.owner === owner ? record : null;
      }),
    put: (record) =>
      withDb<void>(undefined, [RECORDS], 'readwrite', async (tx) => {
        const store = tx.objectStore(RECORDS);
        store.put(record);
        // The index lists the keys from the oldest opening. The oldest beyond the limit leave.
        const keys = (await request(store.index('openedAt').getAllKeys())) as IDBValidKey[];
        for (const key of keys.slice(0, Math.max(0, keys.length - COPY_LIMIT))) store.delete(key);
      }),
    remove: (sessionId) =>
      withDb<void>(undefined, [RECORDS], 'readwrite', async (tx) => {
        tx.objectStore(RECORDS).delete(sessionId);
      }),
    ids: () =>
      withDb<string[]>([], [RECORDS], 'readonly', async (tx) => {
        const keys = await request(tx.objectStore(RECORDS).getAllKeys());
        return keys.filter((k): k is string => typeof k === 'string');
      }),
    getList: (owner) =>
      withDb<StoredList | null>(null, [META], 'readonly', async (tx) => {
        const list = parseList(await request(tx.objectStore(META).get('list')));
        return list !== null && list.owner === owner ? list : null;
      }),
    putList: (list) =>
      withDb<void>(undefined, [META], 'readwrite', async (tx) => {
        tx.objectStore(META).put(list, 'list');
      }),
    clear: () =>
      withDb<void>(undefined, [RECORDS, META], 'readwrite', async (tx) => {
        tx.objectStore(RECORDS).clear();
        tx.objectStore(META).clear();
      }),
    stats: () =>
      withDb<CopyStats>({ count: 0, bytes: 0 }, [RECORDS], 'readonly', async (tx) => {
        const values = await request(tx.objectStore(RECORDS).getAll());
        const records = values.map(parseRecord).filter((r): r is ConversationRecord => r !== null);
        return { count: records.length, bytes: records.reduce((n, r) => n + r.bytes, 0) };
      }),
  };
}

// --------------------------------------------------------------------------
// The store of this page
// --------------------------------------------------------------------------

let current: CopyStore | null = null;

/** The store of this page: IndexedDB when the browser has it, an empty one otherwise. */
export function getCopyStore(): CopyStore {
  if (current === null) {
    const factory = typeof indexedDB === 'undefined' ? undefined : indexedDB;
    current = factory ? createIndexedDbStore(factory) : createMemoryStore(false);
  }
  return current;
}

/** Replace the store of this page. Tests only. `null` gives back the default. */
export function setCopyStoreForTests(store: CopyStore | null): void {
  current = store;
}
