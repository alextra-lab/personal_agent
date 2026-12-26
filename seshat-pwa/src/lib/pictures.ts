/**
 * Pictures in the chat (FRE-2006).
 *
 * The server fetches each picture, writes it new as WebP and keeps it for the owner of the
 * conversation. The app loads it from the gateway only (`GET /api/v1/pictures/{id}`, with the same
 * auth header as every other call), makes an object URL from the bytes and never sets a foreign
 * address as the source of an image. Titles and sites come from the web: they are shown as plain
 * text, and a link is used only when it is an `http` or `https` address.
 */

import { SESHAT_API, authHeaders } from './agui-client';

/** The name of the tool that makes the pictures of an answer. */
export const SHOW_PICTURES_TOOL = 'show_pictures';

/** One picture place of an answer, as the server lists it. */
export interface PicturePlace {
  id: string;
  position: number;
  subject: string;
  title: string;
  site: string;
  /** The page that holds the picture. Use `safeHttpUrl` before it becomes a link. */
  link: string;
  /**
   * `failed`: no bytes; the place shows the title and the link only. `expired`: the retention ended and
   * nothing of the search result is left, so the answer shows one short note.
   */
  status: 'ok' | 'failed' | 'expired';
  width: number | null;
  height: number | null;
}

/** Return the address when it is an `http` or `https` address, else `null`. */
export function safeHttpUrl(value: string): string | null {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
  } catch {
    return null;
  }
}

function parsePlace(raw: unknown): PicturePlace | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.id !== 'string' || r.id === '' || typeof r.position !== 'number') return null;
  const text = (v: unknown): string => (typeof v === 'string' ? v : '');
  const size = (v: unknown): number | null => (typeof v === 'number' && v > 0 ? v : null);
  return {
    id: r.id,
    position: r.position,
    subject: text(r.subject),
    title: text(r.title),
    site: text(r.site),
    link: text(r.link),
    status: r.status === 'ok' ? 'ok' : r.status === 'expired' ? 'expired' : 'failed',
    width: size(r.width),
    height: size(r.height),
  };
}

/**
 * List the picture places of one answer of the caller's own conversation, in order.
 *
 * @throws Error when the server answers with a status other than 2xx.
 */
export async function listPictures(sessionId: string, traceId: string): Promise<PicturePlace[]> {
  const resp = await fetch(
    `${SESHAT_API}/api/v1/sessions/${encodeURIComponent(sessionId)}/pictures?trace_id=${encodeURIComponent(traceId)}`,
    { headers: authHeaders() },
  );
  if (!resp.ok) throw new Error(`listPictures failed: ${resp.status}`);
  const body: unknown = await resp.json();
  if (!Array.isArray(body)) return [];
  return body.map(parsePlace).filter((p): p is PicturePlace => p !== null);
}

/**
 * Fetch the bytes of one picture and return them as an object URL for an `<img>`.
 * The caller revokes the URL with `URL.revokeObjectURL` when it is done.
 *
 * @throws Error when the server answers with a status other than 2xx, or the bytes are not an image.
 */
export async function fetchPictureUrl(pictureId: string): Promise<string> {
  const resp = await fetch(`${SESHAT_API}/api/v1/pictures/${encodeURIComponent(pictureId)}`, {
    headers: authHeaders(),
  });
  if (!resp.ok) throw new Error(`fetchPictureUrl failed: ${resp.status}`);
  const blob = await resp.blob();
  if (!blob.type.startsWith('image/')) throw new Error('fetchPictureUrl: not an image');
  return URL.createObjectURL(blob);
}
