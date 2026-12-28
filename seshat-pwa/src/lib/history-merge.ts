/**
 * From the messages of the server to the messages of the page (FRE-2025).
 *
 * {@link toChatMessage} is the one place that maps a stored message to a page message, for the copy
 * and for the answer of the server alike. {@link mergeHistory} puts a fresh answer of the server
 * under the messages that the page shows, with no doubled message and no change to the message that
 * stays.
 *
 * The ids of the messages in the page are random, so the comparison cannot use them. A message is the
 * same message when its role, its trace id (when both have one) and its content are the same.
 */

import type { ServerMessage } from './agui-client';
import { midTurnFields } from './queued-messages';
import { parseTurnNotes } from './turn-notes';
import { parseTurnSummary } from './phase-summary';
import type { ChatMessage } from './types';
import { generateUUID } from './uuid';

/** Map a message of the server (or of the copy) to a message of the page. */
export function toChatMessage(m: ServerMessage): ChatMessage {
  return {
    id: generateUUID(),
    role: m.role === 'user' || m.role === 'assistant' ? m.role : 'assistant',
    content: m.content,
    timestamp: m.timestamp ? new Date(m.timestamp) : new Date(),
    traceId: m.trace_id,
    // FRE-407: hydrated history is already complete, so the rating control renders on every past
    // assistant turn, not just the live one (the DONE handler only stamps the most recent message).
    complete: true,
    // FRE-426: the previously submitted rating, so a rated turn renders solid across reloads.
    rating: m.rating,
    // FRE-1543: the server stores the call history, so a reload renders the same folded panel.
    phaseSummary: parseTurnSummary(m.turn_summary),
    // FRE-1953: the notes of the turn, in their place among the tool steps.
    notes: parseTurnNotes(m.notes),
    // FRE-1997 (stage 2): a message that the running turn read keeps its mark after a reload.
    ...midTurnFields(m),
  };
}

/** The result of {@link mergeHistory}. */
export interface MergeResult {
  /**
   * What the page shows after the merge. It is `current` itself (the same array) when nothing
   * changes, so that the caller can skip the update.
   */
  messages: ChatMessage[];
  /** True when `messages` differs from `current`. */
  changed: boolean;
  /** How many messages of the server the page did not hold. */
  added: number;
  /** False when the page holds a message that the server does not have. Nothing was merged then. */
  merged: boolean;
}

function sameContent(a: ChatMessage, b: ChatMessage): boolean {
  return (
    a.role === b.role &&
    a.content === b.content &&
    (a.traceId === undefined || b.traceId === undefined || a.traceId === b.traceId)
  );
}

function sameFields(a: ChatMessage, b: ChatMessage): boolean {
  return (
    a.traceId === b.traceId &&
    a.rating === b.rating &&
    a.midTurn === b.midTurn &&
    a.timestamp.getTime() === b.timestamp.getTime() &&
    JSON.stringify(a.phaseSummary) === JSON.stringify(b.phaseSummary) &&
    JSON.stringify(a.notes) === JSON.stringify(b.notes)
  );
}

/**
 * Put the server's messages under the page's messages.
 *
 * Each message that the page holds keeps its id and, when nothing in it changed, its object, so that
 * the page redraws nothing and keeps its place. A message of the server that the page lacks is
 * added. The page's messages are matched in order, so two equal messages (a user that sent "ok"
 * twice) match in turn.
 *
 * When the page holds a message that no message of the server matches (a message that the server has
 * not stored yet), the merge does nothing: the page is the newer side. With `serverWins` the page
 * shows only a copy, the server is the newer side, and such a message leaves.
 *
 * @param current - The messages of the page.
 * @param server - The messages of the server, in order.
 * @param serverWins - True when the page shows a copy and no message of its own.
 */
export function mergeHistory(
  current: readonly ChatMessage[],
  server: readonly ServerMessage[],
  serverWins = false,
): MergeResult {
  const fresh = server.map(toChatMessage);
  const used = new Set<number>();
  let from = 0;
  let added = 0;
  const merged: ChatMessage[] = [];
  let changed = false;

  for (const message of fresh) {
    let at = -1;
    for (let i = from; i < current.length; i++) {
      if (!used.has(i) && sameContent(current[i], message)) {
        at = i;
        break;
      }
    }
    if (at < 0) {
      merged.push(message);
      added++;
      changed = true;
      continue;
    }
    used.add(at);
    from = at + 1;
    const held = current[at];
    if (sameFields(held, message)) {
      merged.push(held);
    } else {
      merged.push({ ...message, id: held.id });
      changed = true;
    }
  }

  if (used.size < current.length) {
    if (!serverWins) return { messages: current as ChatMessage[], changed: false, added: 0, merged: false };
    changed = true;
  }
  if (!changed && merged.length === current.length && merged.every((m, i) => m === current[i])) {
    return { messages: current as ChatMessage[], changed: false, added: 0, merged: true };
  }
  return { messages: merged, changed: true, added, merged: true };
}
