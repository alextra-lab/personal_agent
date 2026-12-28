/**
 * Who owns the copy, and what the page may show of it (FRE-2025).
 *
 * The copy belongs to one user. Before the page shows anything of it, the page learns who is signed
 * in: `GET /api/v1/me` answers with a stable id (a UUID, no email, no name). The id of the last
 * answer stays in the store.
 *
 * - The same id: the copy is shown.
 * - Another id: everything is deleted first, and the page shows nothing of the old copy.
 * - No answer (no connection): the owner of the copy stands. A sign-in is a visit to the login of the
 *   edge, which needs the connection, so no other user can have come in.
 * - A sign-in that ran out (a redirect, a page, a 401): the copy stays on the device and stays hidden.
 *   The page asks for the sign-in.
 *
 * The app has no sign-out button, so "a sign-out is seen" means that the next sign-in is another user.
 */

import { fetchMe, LoadError } from './agui-client';
import { getCopyStore } from './conversation-copy';
import { forgetConversationPages } from './sw-bridge';

export type Owner =
  /** The copy is off on this device. */
  | { kind: 'off' }
  /** The sign-in ran out. The copy is hidden. */
  | { kind: 'login' }
  /** The server told the id. */
  | { kind: 'known'; userId: string }
  /** No answer. `userId` is the owner of the copy as stored, or `null` when there is none. */
  | { kind: 'unverified'; userId: string | null };

/** How long the page waits for the id before it trusts the stored owner. */
export const OWNER_TIMEOUT_MS = 3000;

let cached: Owner | null = null;
let inflight: Promise<Owner> | null = null;

/** Delete every copy on this device: the records, the list, the owner, and the pages of the service worker. */
export async function deleteAllCopies(): Promise<void> {
  cached = null;
  forgetConversationPages();
  await getCopyStore().clear();
}

async function ask(): Promise<Owner> {
  const store = getCopyStore();
  let id: string;
  try {
    id = await Promise.race([
      fetchMe(),
      new Promise<never>((_, reject) => setTimeout(() => reject(new LoadError('offline', 'fetchMe')), OWNER_TIMEOUT_MS)),
    ]);
  } catch (err) {
    const kind = err instanceof LoadError ? err.kind : 'offline';
    if (kind === 'login') return { kind: 'login' };
    // The server says that this identity has no copy (403), or the route is missing: no copy.
    if (kind === 'denied') return { kind: 'off' };
    return { kind: 'unverified', userId: await store.getOwner() };
  }
  const stored = await store.getOwner();
  if (stored !== null && stored !== id) {
    // Another user: the old copy goes before anything is shown.
    await deleteAllCopies();
  }
  if (stored !== id) await store.setOwner(id);
  return { kind: 'known', userId: id };
}

/**
 * Learn who owns the copy. One answer holds for the life of the page, until `fresh` asks again.
 *
 * @param fresh - Ask the server again (the page came back to the front, or the connection came back).
 */
export function resolveOwner(fresh = false): Promise<Owner> {
  if (!fresh && cached !== null) return Promise.resolve(cached);
  inflight ??= ask()
    .then((owner) => {
      cached = owner.kind === 'known' ? owner : null;
      return owner;
    })
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

/** Forget the answer. Tests only. */
export function resetOwnerForTests(): void {
  cached = null;
  inflight = null;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/**
 * When a copy was saved, for the quiet line: "today at 14:05", "yesterday at 09:30", "3 Dec at 18:00".
 *
 * @param savedAt - The time of the copy in milliseconds.
 * @param now - The current time in milliseconds (default: now).
 */
export function formatSavedAt(savedAt: number, now: number = Date.now()): string {
  const saved = new Date(savedAt);
  const today = new Date(now);
  const at = `${String(saved.getHours()).padStart(2, '0')}:${String(saved.getMinutes()).padStart(2, '0')}`;
  const dayStart = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const days = Math.round((dayStart(today) - dayStart(saved)) / 86_400_000);
  if (days === 0) return `today at ${at}`;
  if (days === 1) return `yesterday at ${at}`;
  return `${saved.getDate()} ${MONTHS[saved.getMonth()]} at ${at}`;
}
