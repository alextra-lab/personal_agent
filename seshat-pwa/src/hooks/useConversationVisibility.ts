'use client';

import { useEffect, useState, useCallback } from 'react';

import { getSession } from '@/lib/agui-client';
import { DEFAULT_VISIBILITY, parseVisibility, type ConversationVisibility } from '@/lib/visibility';

import type { ServerVisibility, VisibilityRefusal } from './useAgentStream';

/** What the app knows about the row of the conversation. */
type RowState = 'unknown' | 'new' | 'existing';

export interface UseConversationVisibilityResult {
  /**
   * True once the session GET has answered (or failed). A send before that could carry a value
   * for a conversation that already holds another one, so the composer holds Send until then.
   */
  ready: boolean;
  /** True for a conversation with no row yet: the choice is open. */
  isNew: boolean;
  /**
   * The value to show: the stored one, else the choice of a new conversation. Null while the app
   * does not know (the GET is pending or failed), so a mark never shows a guess.
   */
  value: ConversationVisibility | null;
  /** The value that the first chat request carries. Undefined for an existing conversation. */
  sendValue: ConversationVisibility | undefined;
  /** Choose a value. Only a new conversation takes it. */
  choose: (next: ConversationVisibility) => void;
  /**
   * Set after the server refused a send because the conversation already holds another value:
   * `stored` is the value it holds, or null when the app could not read it.
   */
  refusal: { stored: ConversationVisibility | null } | null;
}

/**
 * The value of one conversation: Private or Group (FRE-674).
 *
 * The server holds the value. A new conversation (the session GET found no row) lets the owner
 * choose before the first message, and the choice goes with the first `/chat/stream`, on every
 * send until the server confirms the value: a queued message that goes out as an ordinary send,
 * or a send again after a network error, carries it too. The stored value arrives from the
 * session GET (a reload, another device) or from the `session_visibility` STATE_DELTA, and it
 * is fixed from then on. An old conversation has Private.
 *
 * @param sessionId        - The displayed session, or undefined before the route resolves.
 * @param serverVisibility - The latest `session_visibility` STATE_DELTA from the stream, or null.
 * @param refused          - The last send that the server refused with 409, or null.
 */
export function useConversationVisibility(
  sessionId: string | undefined,
  serverVisibility: ServerVisibility | null,
  refused: VisibilityRefusal | null,
): UseConversationVisibilityResult {
  const [row, setRow] = useState<RowState>('unknown');
  const [stored, setStored] = useState<ConversationVisibility | null>(null);
  const [choice, setChoice] = useState<ConversationVisibility>(DEFAULT_VISIBILITY);
  const [ready, setReady] = useState(false);
  const [refusalStored, setRefusalStored] = useState<ConversationVisibility | null>(null);

  // The session changed: forget the previous one and read the new one.
  useEffect(() => {
    let cancelled = false;
    setRow('unknown');
    setStored(null);
    setChoice(DEFAULT_VISIBILITY);
    setRefusalStored(null);
    setReady(false);
    if (!sessionId) return;
    getSession(sessionId)
      .then((session) => {
        if (cancelled) return;
        if (session === null) {
          setRow('new');
          return;
        }
        setStored(parseVisibility(session.visibility));
        setRow('existing');
      })
      .catch(() => {
        // Unknown: no mark, no control, and the chat request carries no value. The server decides.
      })
      .finally(() => {
        if (!cancelled) setReady(true);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  // The server says which value the conversation holds (the first message created it).
  useEffect(() => {
    if (!serverVisibility || serverVisibility.sessionId !== sessionId) return;
    setStored(serverVisibility.visibility);
    setRow('existing');
    setReady(true);
  }, [serverVisibility, sessionId]);

  // The server refused a send: show the value it holds. Read it again, the event may be missing.
  useEffect(() => {
    if (!refused || refused.sessionId !== sessionId) return;
    let cancelled = false;
    setRefusalStored(null);
    getSession(refused.sessionId)
      .then((session) => {
        if (cancelled || session === null) return;
        const value = parseVisibility(session.visibility);
        setStored(value);
        setRow('existing');
        setRefusalStored(value);
      })
      .catch(() => {
        // The line still says that the value is fixed.
      });
    return () => {
      cancelled = true;
    };
  }, [refused, sessionId]);

  const choose = useCallback(
    (next: ConversationVisibility) => {
      if (row === 'new') setChoice(next);
    },
    [row],
  );

  const value = row === 'existing' ? stored : row === 'new' ? choice : null;
  return {
    ready,
    isNew: row === 'new',
    value,
    sendValue: row === 'new' ? choice : undefined,
    choose,
    refusal: refused !== null && refused.sessionId === sessionId ? { stored: refusalStored } : null,
  };
}
