/**
 * The outline of a conversation (FRE-2015).
 *
 * A numbered list of topics that the person builds with Seshat, by words. The app only shows it,
 * read only. The server holds it with the conversation: `GET /api/sessions/{id}/outline`, and an
 * `outline` STATE_DELTA that carries the whole list after each change.
 */

import { authHeaders, SESHAT_API } from './agui-client';

export interface OutlineSubItem {
  text: string;
  done: boolean;
}

export interface OutlineItem extends OutlineSubItem {
  sub: OutlineSubItem[];
}

function parseSub(value: unknown): OutlineSubItem | null {
  if (value === null || typeof value !== 'object') return null;
  const { text, done } = value as Record<string, unknown>;
  if (typeof text !== 'string') return null;
  return { text, done: done === true };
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
