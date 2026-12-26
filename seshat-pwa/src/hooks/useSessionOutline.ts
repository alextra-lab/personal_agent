'use client';

/**
 * The outline of the open conversation (FRE-2015): the list that the server last said.
 *
 * It reads the list when the conversation opens and when the socket connects again, and it takes
 * the whole list of each `outline` event. An event is always the newest state at the time it was
 * made, and events arrive in order, so the last one wins. A fetch that was started before an event
 * arrived is dropped, because the event is newer.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { fetchOutline, parseOutline, type OutlineItem } from '@/lib/outline';

/** The whole list from one `outline` STATE_DELTA. */
export interface ServerOutline {
  /** The session the event belongs to: an event for another session must not apply. */
  sessionId: string;
  items: OutlineItem[] | null;
}

export function parseOutlineEvent(sessionId: string, value: unknown): ServerOutline | null {
  if (value === null || typeof value !== 'object' || !('items' in value)) return null;
  return { sessionId, items: parseOutline((value as { items: unknown }).items) };
}

export interface UseSessionOutlineReturn {
  /** The items, or `null` when the conversation has no outline. */
  items: OutlineItem[] | null;
  /** Read the list again (the socket connected again). */
  refresh: () => void;
}

export function useSessionOutline(
  sessionId: string | undefined,
  serverOutline: ServerOutline | null,
): UseSessionOutlineReturn {
  const [state, setState] = useState<{ sessionId: string | undefined; items: OutlineItem[] | null }>({
    sessionId,
    items: null,
  });
  const generationRef = useRef(0);
  // The event that was already there when the conversation opened. It is older than the fetch, so it
  // never applies (the stream keeps the last event of an earlier conversation).
  const seenEventRef = useRef<ServerOutline | null>(null);
  const serverOutlineRef = useRef(serverOutline);
  serverOutlineRef.current = serverOutline;

  const refresh = useCallback(() => {
    if (!sessionId) return;
    const generation = generationRef.current;
    fetchOutline(sessionId)
      .then((items) => {
        // A newer event or another conversation came in while the fetch ran.
        if (generation === generationRef.current) setState({ sessionId, items });
      })
      .catch(() => {
        // The tab is an aid: a failed read leaves the list as it was.
      });
  }, [sessionId]);

  useEffect(() => {
    generationRef.current += 1;
    seenEventRef.current = serverOutlineRef.current;
    setState({ sessionId, items: null });
    refresh();
  }, [sessionId, refresh]);

  useEffect(() => {
    if (!serverOutline || serverOutline === seenEventRef.current) return;
    seenEventRef.current = serverOutline;
    if (serverOutline.sessionId !== sessionId) return;
    generationRef.current += 1;
    setState({ sessionId, items: serverOutline.items });
  }, [serverOutline, sessionId]);

  return { items: state.sessionId === sessionId ? state.items : null, refresh };
}
