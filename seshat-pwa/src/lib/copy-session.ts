/**
 * Who owns the copy, and what the page may show of it (FRE-2025).
 *
 * The copy belongs to one user. Before the page shows anything of it, the page learns who is signed
 * in: `GET /api/v1/me` answers with a stable id (a UUID, no email, no name). The id of the last
 * answer stays in the store.
 *
 * - The same id: the copy is shown.
 * - Another id: everything is deleted first, and the page shows nothing of the old copy.
 * - No answer because there is no connection: the owner of the copy stands. A sign-in is a visit to the
 *   login of the edge, which needs the connection, so no other user can have come in.
 * - An answer with an error (a 5xx, a 429, a missing route): somebody is signed in, and the page does not
 *   know who. The copy stays on the device and stays hidden for this load.
 * - No answer within 3 seconds: the owner of the copy stands for now, but the request is not dropped. When
 *   its answer comes later with another id, everything is deleted and the page opens again (see
 *   `onOwnerChange`).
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
  | { kind: 'unverified'; userId: string | null }
  /** The server answered with an error: somebody is signed in, and nobody knows who. The copy is hidden. */
  | { kind: 'unknown' };

/** How long the page waits for the id before it trusts the stored owner. */
export const OWNER_TIMEOUT_MS = 3000;

let cached: Owner | null = null;
let inflight: Promise<Owner> | null = null;
const changeListeners = new Set<(userId: string) => void>();

/**
 * Call `listener` when a late answer of `/me` names another user than the stored owner. The copy is
 * already deleted then. The page must drop what it shows and open again.
 *
 * @returns The function that removes the listener.
 */
export function onOwnerChange(listener: (userId: string) => void): () => void {
  changeListeners.add(listener);
  return () => {
    changeListeners.delete(listener);
  };
}

/** Delete every copy on this device: the records, the list, the owner, and the pages of the service worker. */
export async function deleteAllCopies(): Promise<void> {
  cached = null;
  forgetConversationPages();
  await getCopyStore().clear();
}

/** Put the answer of `/me` against the stored owner. Another user: everything goes first. */
async function adopt(store: ReturnType<typeof getCopyStore>, id: string): Promise<void> {
  const stored = await store.getOwner();
  if (stored !== null && stored !== id) {
    // Another user: the old copy goes before anything is shown.
    await deleteAllCopies();
  }
  if (stored !== id) await store.setOwner(id);
}

async function ask(): Promise<Owner> {
  const store = getCopyStore();
  const pending = fetchMe();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<'timeout'>((resolve) => {
    timer = setTimeout(() => resolve('timeout'), OWNER_TIMEOUT_MS);
  });
  let id: string;
  try {
    const first = await Promise.race([pending, timeout]);
    if (first === 'timeout') {
      // No answer yet: the stored owner stands for now. The request stays alive. An answer with
      // another id deletes everything and tells the page.
      void pending
        .then(async (late) => {
          const stored = await store.getOwner();
          await adopt(store, late);
          if (stored !== null && stored !== late) {
            cached = null;
            for (const listener of [...changeListeners]) listener(late);
          } else {
            cached = { kind: 'known', userId: late };
          }
        })
        .catch(() => undefined);
      return { kind: 'unverified', userId: await store.getOwner() };
    }
    id = first;
  } catch (err) {
    const kind = err instanceof LoadError ? err.kind : 'offline';
    if (kind === 'login') return { kind: 'login' };
    // The server says that this identity has no copy (403): no copy.
    if (kind === 'denied') return { kind: 'off' };
    // Only a missing connection lets the stored owner stand. An error answer (5xx, 429, a missing
    // route) means somebody is signed in and we do not know who: the copy stays hidden.
    if (kind === 'offline') return { kind: 'unverified', userId: await store.getOwner() };
    return { kind: 'unknown' };
  } finally {
    clearTimeout(timer);
  }
  await adopt(store, id);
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
