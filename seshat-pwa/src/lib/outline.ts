/**
 * The outline of a conversation (FRE-2015).
 *
 * A numbered list of topics that the person builds with Seshat, by words. The app shows it. The
 * server holds it with the conversation: `GET /api/sessions/{id}/outline`, and an `outline`
 * STATE_DELTA that carries the whole list after each change.
 *
 * A covered item can carry `turn` (FRE-2024): the `trace_id` of the turn where its subject began.
 * A tap on the item goes to the question of that turn.
 */

import { authHeaders, SESHAT_API } from './agui-client';

export interface OutlineSubItem {
  text: string;
  done: boolean;
  /** The trace id of the turn where the subject began. Only a covered item has one. */
  turn?: string;
}

export interface OutlineItem extends OutlineSubItem {
  sub: OutlineSubItem[];
}

/** A trace id is a plain id (hex or UUID). Anything else is not a link: it never reaches a lookup. */
const TURN_ID = /^[A-Za-z0-9-]{1,64}$/;

function parseSub(value: unknown): OutlineSubItem | null {
  if (value === null || typeof value !== 'object') return null;
  const { text, done, turn } = value as Record<string, unknown>;
  if (typeof text !== 'string') return null;
  const item: OutlineSubItem = { text, done: done === true };
  if (typeof turn === 'string' && TURN_ID.test(turn)) item.turn = turn;
  return item;
}

/**
 * Where a tap on an item goes: the turn where its subject began, or `null` when the item is plain.
 *
 * Only a covered item with a link leads anywhere. A covered top item with no link of its own leads
 * to its first covered sub item that has one. An open item does nothing.
 */
export function jumpTurn(item: OutlineItem | OutlineSubItem): string | null {
  if (!item.done) return null;
  if (item.turn) return item.turn;
  const subs = 'sub' in item ? item.sub : [];
  return subs.find((s) => s.done && s.turn)?.turn ?? null;
}

interface TurnMessage {
  id: string;
  role: 'user' | 'assistant';
  traceId?: string;
}

/**
 * The id of the message of the person that opened a turn, from the messages that the page holds.
 *
 * The lookup uses the messages, never the page: a value that is not the trace id of a message of this
 * conversation finds nothing, so the app never jumps by it. A message that was read from the stored
 * history carries its trace id. A message that was sent in this page does not, so the question is the
 * first message of the person after the answer before. A message that was sent during an answer can
 * stand between the question and its answer, so "the message before the answer" would be wrong.
 *
 * @returns The message id, or `null` when this part of the conversation is not on the page.
 */
export function questionOfTurn(messages: readonly TurnMessage[], turn: string): string | null {
  if (!TURN_ID.test(turn)) return null;
  const own = messages.find((m) => m.role === 'user' && m.traceId === turn);
  if (own) return own.id;
  const answer = messages.findIndex((m) => m.role === 'assistant' && m.traceId === turn);
  if (answer < 0) return null;
  let from = answer;
  while (from > 0 && messages[from - 1].role !== 'assistant') from--;
  return messages.slice(from, answer).find((m) => m.role === 'user')?.id ?? null;
}

/**
 * Read the list that the server sends. Anything that does not fit is dropped, so a bad value shows
 * nothing and never breaks the page.
 *
 * @returns The items, or `null` when the conversation has no outline (a `null` or a non-list).
 */
export function parseOutline(value: unknown): OutlineItem[] | null {
  if (!Array.isArray(value) || value.length === 0) return null;
  const items: OutlineItem[] = [];
  for (const raw of value) {
    const top = parseSub(raw);
    if (top === null) continue;
    const subs = (raw as { sub?: unknown }).sub;
    const sub = Array.isArray(subs)
      ? subs.map(parseSub).filter((s): s is OutlineSubItem => s !== null)
      : [];
    items.push({ ...top, sub });
  }
  return items.length > 0 ? items : null;
}

/** Read the outline of a conversation. A conversation with none, or one that is not stored yet, gives `null`. */
export async function fetchOutline(sessionId: string): Promise<OutlineItem[] | null> {
  const resp = await fetch(
    `${SESHAT_API}/api/sessions/${encodeURIComponent(sessionId)}/outline`,
    { headers: authHeaders() },
  );
  if (resp.status === 404) return null;
  if (!resp.ok) throw new Error(`outline ${resp.status}`);
  return parseOutline(((await resp.json()) as { items?: unknown }).items);
}
