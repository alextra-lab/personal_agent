'use client';

/**
 * The messages that wait for the running turn, as the server last said (FRE-1997, stages 1 and 2).
 *
 * The server is the source of truth. This hook keeps a copy to show. It replaces the copy with the
 * answer of a queue route, and with the list that it fetches when the session opens, when the
 * socket connects again, and when an event of the queue arrives.
 *
 * An event never carries the list into the copy. After a reconnect the server replays old events,
 * and an old list would overwrite the true one. An event only says "the list changed": it starts
 * a fetch. Of two fetches, only the newest applies, and an answer of a route (which is current when
 * it arrives) makes every fetch that started before it stale.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type { UploadedAttachment } from '@/lib/agui-client';
import {
  QueueApiError,
  deleteQueued,
  editQueued,
  enqueueMessage,
  fetchQueue,
  newClientMsgId,
  sendQueuedDrafts,
  setQueuedMode,
  type QueueMode,
  type QueuedItem,
} from '@/lib/queued-messages';

export interface UseQueuedMessagesReturn {
  /** False until the server says the feature is on. The composer shows no queue Send before. */
  enabled: boolean;
  /** True when a running turn can read a waiting message (stage 2). Else the mode choice is hidden. */
  midturnEnabled: boolean;
  /** The waiting and draft messages, and the ones that a turn took and no call has returned for. */
  items: QueuedItem[];
  /** The last refusal, in words for the owner. Empty when there is none. */
  notice: string;
  /** An event of the queue arrived (it may be a replay). Fetch the true list from the server. */
  onQueueEvent: () => void;
  /** Fetch the list again (the socket connected again). */
  refresh: () => void;
  /**
   * Queue a message behind the running turn. Resolves `'queued'`, or `'no_turn_running'` when the
   * turn ended before the message arrived: the caller then sends it as an ordinary message. A lost
   * connection retries once with the same key, so the server never stores a message twice.
   */
  enqueue: (text: string, attachments: UploadedAttachment[]) => Promise<'queued' | 'no_turn_running' | 'failed'>;
  edit: (id: string, text: string, mode?: QueueMode) => Promise<boolean>;
  /** Change when a waiting message is read. Resolves true when the server took the change. */
  setMode: (id: string, mode: QueueMode) => Promise<boolean>;
  remove: (id: string) => Promise<void>;
  /** Send the drafts. Resolves true when the server started a turn with them. */
  sendDrafts: () => Promise<boolean>;
}

/** The pause before the one automatic retry of a queue call that got no answer. */
const RETRY_PAUSE_MS = 1000;

const REFUSAL_TEXT: Record<string, string> = {
  queue_full: 'Too many messages are waiting. Delete one, then try again.',
  delivered: 'That message already started. It cannot change now.',
  attachments: 'A message with a file waits for the end of the answer.',
  mode_unavailable: 'Seshat cannot read a message during an answer now.',
};

function noticeFor(err: unknown): string {
  if (err instanceof QueueApiError) {
    return REFUSAL_TEXT[err.code] ?? 'Seshat could not keep that message. Try again.';
  }
  return 'The connection failed. Try again.';
}

export function useQueuedMessages(sessionId: string | undefined): UseQueuedMessagesReturn {
  const [enabled, setEnabled] = useState(false);
  const [midturnEnabled, setMidturnEnabled] = useState(false);
  const [items, setItems] = useState<QueuedItem[]>([]);
  const [notice, setNotice] = useState('');
  // Counts the answers of routes. A fetch that started before one is stale.
  const versionRef = useRef(0);
  // The newest fetch. An older one that ends later is dropped.
  const fetchIdRef = useRef(0);
  const sessionRef = useRef(sessionId);
  sessionRef.current = sessionId;

  const apply = useCallback((next: QueuedItem[]) => {
    versionRef.current += 1;
    setItems(next);
  }, []);

  const refresh = useCallback(() => {
    const sid = sessionRef.current;
    if (!sid) return;
    const startedAt = versionRef.current;
    const fetchId = ++fetchIdRef.current;
    fetchQueue(sid)
      .then((answer) => {
        if (sessionRef.current !== sid) return;
        setEnabled(answer.enabled);
        setMidturnEnabled(answer.midturnEnabled);
        // An answer of a route, or a newer fetch, is newer than this request.
        if (versionRef.current !== startedAt || fetchIdRef.current !== fetchId) return;
        setItems(answer.items);
      })
      .catch(() => {
        // Keep what is shown. The next event or fetch corrects it.
      });
  }, []);

  // A new session shows its own list. Nothing of the old one stays.
  useEffect(() => {
    versionRef.current += 1;
    setItems([]);
    setNotice('');
    setEnabled(false);
    setMidturnEnabled(false);
    refresh();
  }, [sessionId, refresh]);

  const onQueueEvent = useCallback(() => {
    setEnabled(true); // the server sends these events only when the feature is on
    refresh();
  }, [refresh]);

  const enqueue = useCallback(
    async (text: string, attachments: UploadedAttachment[]) => {
      const sid = sessionRef.current;
      if (!sid) return 'failed' as const;
      const key = newClientMsgId();
      setNotice('');
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          const answer = await enqueueMessage(sid, key, text, attachments);
          if (sessionRef.current === sid) apply(answer.items);
          return 'queued' as const;
        } catch (err) {
          if (err instanceof QueueApiError) {
            if (err.code === 'no_turn_running') return 'no_turn_running' as const;
            setNotice(noticeFor(err));
            return 'failed' as const;
          }
          // No answer (the connection dropped): ask again with the same key, after a short pause.
          if (attempt === 1) setNotice(noticeFor(err));
          else await new Promise((resolve) => setTimeout(resolve, RETRY_PAUSE_MS));
        }
      }
      return 'failed' as const;
    },
    [apply],
  );

  const change = useCallback(
    async (call: (sid: string) => Promise<{ items: QueuedItem[]; started: boolean }>) => {
      const sid = sessionRef.current;
      if (!sid) return null;
      setNotice('');
      try {
        const answer = await call(sid);
        if (sessionRef.current === sid) apply(answer.items);
        return answer;
      } catch (err) {
        setNotice(noticeFor(err));
        // A refusal means the list on the screen was old. Fetch the true one.
        refresh();
        return null;
      }
    },
    [apply, refresh],
  );

  const edit = useCallback(
    async (id: string, text: string, mode?: QueueMode) =>
      (await change((sid) => editQueued(sid, id, text, mode))) !== null,
    [change],
  );

  const setMode = useCallback(
    async (id: string, mode: QueueMode) => (await change((sid) => setQueuedMode(sid, id, mode))) !== null,
    [change],
  );

  const remove = useCallback(
    async (id: string) => {
      await change((sid) => deleteQueued(sid, id));
    },
    [change],
  );

  const sendDrafts = useCallback(
    async () => (await change((sid) => sendQueuedDrafts(sid)))?.started === true,
    [change],
  );

  return {
    enabled,
    midturnEnabled,
    items,
    notice,
    onQueueEvent,
    refresh,
    enqueue,
    edit,
    setMode,
    remove,
    sendDrafts,
  };
}
