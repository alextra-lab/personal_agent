/**
 * What the page asks of the service worker for the copy of conversations (FRE-2025).
 *
 * The service worker never touches the API and keeps no text. It keeps the page of a conversation
 * (`/c/<id>`: the shell, with the id and nothing of the text), so that a conversation that the person
 * opened by a tap in the list can be opened again with no connection. The page asks it to keep the
 * page when it saves a copy, and to drop the pages when the copy is deleted.
 */

function post(message: { type: string; urls?: string[] }): void {
  const sw = typeof navigator === 'undefined' ? undefined : navigator.serviceWorker;
  if (!sw) return;
  try {
    if (sw.controller) {
      sw.controller.postMessage(message);
    } else {
      // The first load of the app is not under the control of the worker yet. The message waits for it.
      void sw.ready.then((registration) => registration.active?.postMessage(message)).catch(() => undefined);
    }
  } catch {
    // No service worker: the copy still works for a page that was loaded.
  }
}

/** Ask the service worker to keep the page of a conversation for an offline start. */
export function warmConversationPage(sessionId: string): void {
  post({ type: 'seshat-warm', urls: [`/c/${encodeURIComponent(sessionId)}`] });
}

/** Ask the service worker to drop the pages of all conversations. */
export function forgetConversationPages(): void {
  post({ type: 'seshat-forget' });
}
