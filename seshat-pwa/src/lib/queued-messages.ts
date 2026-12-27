/**
 * Messages that the owner sends while a turn runs (FRE-1997, stages 1 and 2).
 *
 * The server keeps them. A message in the mode "running turn" is read by the running turn at its
 * next safe point (after a tool round). A message in the mode "after this answer" waits, and the
 * server starts the next turn with all waiting messages when the running turn ends well. After Stop, after an error and after an open card they stay
 * as drafts, and the owner sends them with a button. This file holds the types, the parsers for
 * what the server sends, and the calls of the REST routes under
 * `/api/sessions/{id}/queued-messages`. The server is the source of truth: the lists here only
 * show what the server last said.
 */

import {
  authHeaders,
  collectSendPlace,
  SESHAT_API,
  type ServerMessage,
  type UploadedAttachment,
} from './agui-client';
import { generateUUID } from './uuid';

/** When a waiting message is read: by the running turn, or by the next turn. */
export type QueueMode = 'running_turn' | 'after_turn';

/**
 * A message of the queue. `waiting` starts by itself. `draft` waits for the owner's Send.
 * `delivered` is a message that the running turn took and that the model call has not returned
 * for yet: it cannot change any more, and it leaves the list when the call returns.
 */
export interface QueuedItem {
  id: string;
  clientMsgId: string;
  text: string;
  attachments: UploadedAttachment[];
  state: 'waiting' | 'draft' | 'delivered';
  mode: QueueMode;
  createdAt: string;
}

/** The `queued_message_read` event: the model call that held these messages has returned. */
export interface QueuedRead {
  traceId: string;
  ids: string[];
  text: string;
  /** False when the turn ended before any call returned for the messages. */
  read: boolean;
}

/**
 * The items of the list that the conversation does not show already. A message that the running
 * turn took is in the stored history, and a reload during the call reads it from there and from
 * the list. It shows once: in the conversation.
 */
export function itemsNotInConversation<T extends { queuedIds?: string[] }>(
  items: QueuedItem[],
  messages: readonly T[],
): QueuedItem[] {
  return items.filter((i) => !messages.some((m) => m.queuedIds?.includes(i.id)));
}

/** The user message of a turn that the server started with waiting messages. */
export interface QueuedTurnStart {
  traceId: string;
  text: string;
  /** The messages that are still open after the take. */
  items: QueuedItem[];
}

/** A refusal of a queue route, with the `detail` code of the server (for example `queue_full`). */
export class QueueApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string) {
    super(`queued-messages ${status}: ${code}`);
    this.name = 'QueueApiError';
    this.status = status;
    this.code = code;
  }
}

function parseAttachments(value: unknown): UploadedAttachment[] {
  if (!Array.isArray(value)) return [];
  const out: UploadedAttachment[] = [];
  for (const a of value) {
    if (a === null || typeof a !== 'object') continue;
    const { artifact_id, content_type, title } = a as Record<string, unknown>;
    if (typeof artifact_id !== 'string' || artifact_id === '') continue;
    out.push({
      artifact_id,
      content_type: typeof content_type === 'string' ? content_type : '',
      title: typeof title === 'string' ? title : '',
    });
  }
  return out;
}

/** Read one item of the server's list. Returns null for a shape that is not an open message. */
export function parseQueuedItem(value: unknown): QueuedItem | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.id !== 'string' || typeof v.text !== 'string') return null;
  if (v.state !== 'waiting' && v.state !== 'draft' && v.state !== 'delivered') return null;
  return {
    id: v.id,
    clientMsgId: typeof v.client_msg_id === 'string' ? v.client_msg_id : '',
    text: v.text,
    attachments: parseAttachments(v.attachments),
    state: v.state,
    mode: v.mode === 'running_turn' ? 'running_turn' : 'after_turn',
    createdAt: typeof v.created_at === 'string' ? v.created_at : '',
  };
}

/** Read the list of the server. A value that is not a list gives null, so a bad frame changes nothing. */
export function parseQueuedItems(value: unknown): QueuedItem[] | null {
  if (!Array.isArray(value)) return null;
  const items: QueuedItem[] = [];
  for (const raw of value) {
    const item = parseQueuedItem(raw);
    if (item !== null) items.push(item);
  }
  return items;
}

/** Read the `queued_messages` event: `{ items: [...] }`. */
export function parseQueueListEvent(value: unknown): QueuedItem[] | null {
  if (value === null || typeof value !== 'object') return null;
  return parseQueuedItems((value as { items?: unknown }).items);
}

/** Read the `queued_message_read` event. Null when the ids or the text are missing. */
export function parseQueueRead(value: unknown): QueuedRead | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.text !== 'string' || v.text === '' || !Array.isArray(v.message_ids)) return null;
  const ids = v.message_ids.filter((i): i is string => typeof i === 'string' && i !== '');
  if (ids.length === 0) return null;
  return {
    traceId: typeof v.trace_id === 'string' ? v.trace_id : '',
    ids,
    text: v.text,
    read: v.read !== false,
  };
}

/**
 * The fields of a stored message that the running turn read (FRE-1997, stage 2). A reload shows
 * the same bubble, with the same ids, that the live event showed. Other messages give nothing.
 */
export function midTurnFields(m: ServerMessage): {
  midTurn?: 'read' | 'sent';
  queuedIds?: string[];
} {
  if (m.role !== 'user' || m.mid_turn !== true) return {};
  const raw = m.metadata?.queued_message_ids;
  const ids = Array.isArray(raw) ? raw.filter((i): i is string => typeof i === 'string') : [];
  return { midTurn: m.read === false ? 'sent' : 'read', queuedIds: ids };
}

/** Read the `queue_turn_started` event. Null when the text is missing. */
export function parseQueueTurnStarted(value: unknown): QueuedTurnStart | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.text !== 'string' || v.text === '') return null;
  return {
    traceId: typeof v.trace_id === 'string' ? v.trace_id : '',
    text: v.text,
    items: parseQueuedItems(v.items) ?? [],
  };
}

/** A new key for one send. The server keeps one row for each key, so a retry never doubles a message. */
export function newClientMsgId(): string {
  return generateUUID();
}

function base(sessionId: string): string {
  return `${SESHAT_API}/api/sessions/${encodeURIComponent(sessionId)}/queued-messages`;
}

async function refusal(resp: Response): Promise<QueueApiError> {
  let code = resp.statusText || 'error';
  try {
    const body = (await resp.json()) as { detail?: unknown };
    if (typeof body.detail === 'string') code = body.detail;
  } catch {
    // The body is not JSON: keep the status text.
  }
  return new QueueApiError(resp.status, code);
}

async function call(
  url: string,
  method: string,
  body?: object,
): Promise<{ item: QueuedItem | null; items: QueuedItem[]; started: boolean }> {
  const resp = await fetch(url, {
    method,
    headers: { ...authHeaders(), ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) throw await refusal(resp);
  const data = (await resp.json()) as { item?: unknown; items?: unknown; started?: unknown };
  return {
    item: parseQueuedItem(data.item),
    items: parseQueuedItems(data.items) ?? [],
    started: data.started === true,
  };
}

/** The open list of the session, whether the feature is on, and whether a running turn can read a message. */
export async function fetchQueue(
  sessionId: string,
): Promise<{ enabled: boolean; midturnEnabled: boolean; items: QueuedItem[] }> {
  const resp = await fetch(base(sessionId), { headers: authHeaders() });
  if (!resp.ok) throw await refusal(resp);
  const data = (await resp.json()) as { enabled?: unknown; midturn_enabled?: unknown; items?: unknown };
  return {
    enabled: data.enabled === true,
    midturnEnabled: data.midturn_enabled === true,
    items: parseQueuedItems(data.items) ?? [],
  };
}

/**
 * Queue one message behind the running turn. Throws a {@link QueueApiError} with `no_turn_running`
 * when no turn runs any more, so the caller sends the message as an ordinary one.
 */
export async function enqueueMessage(
  sessionId: string,
  clientMsgId: string,
  text: string,
  attachments: UploadedAttachment[],
) {
  // The place of this send, by the rule of an ordinary send: the time zone always, the position
  // only with consent on and from a fresh fix. The server keeps it with the message and uses the
  // place of the newest one for the turn that takes them.
  const place = await collectSendPlace();
  return call(base(sessionId), 'POST', {
    client_msg_id: clientMsgId,
    text,
    attachments: attachments.map((a) => ({
      artifact_id: a.artifact_id,
      content_type: a.content_type,
      title: a.title,
    })),
    client_timezone: place.clientTimezone,
    ...(place.clientPosition ? { client_position: place.clientPosition } : {}),
  });
}

/**
 * Change the text of a message that has not started yet. With `mode`, the server also sets the
 * mode in the same step (the way back to the running turn after an edit).
 */
export function editQueued(sessionId: string, id: string, text: string, mode?: QueueMode) {
  return call(`${base(sessionId)}/${encodeURIComponent(id)}`, 'PATCH', {
    text,
    ...(mode ? { mode } : {}),
  });
}

/** Change when a message that has not started yet is read: by the running turn, or after this answer. */
export function setQueuedMode(sessionId: string, id: string, mode: QueueMode) {
  return call(`${base(sessionId)}/${encodeURIComponent(id)}`, 'PATCH', { mode });
}

/** Delete a message that has not started yet. */
export function deleteQueued(sessionId: string, id: string) {
  return call(`${base(sessionId)}/${encodeURIComponent(id)}`, 'DELETE');
}

/** Send the drafts: the server starts one turn with them, or queues them when a turn runs. */
export function sendQueuedDrafts(sessionId: string) {
  return call(`${base(sessionId)}/send`, 'POST');
}
