'use client';

/**
 * The messages that wait for the running turn, as the server last said (FRE-1997, stage 1).
 *
 * The server is the source of truth. This hook keeps a copy to show, and replaces it with each
 * answer of a queue route, each `queued_messages` / `queue_turn_started` event, and the list that
 * it fetches when the session opens and when the socket connects again.
 *
 * One rule decides a race between two sources: an event that arrives while a fetch is in flight
 * wins, and the fetch result is dropped, because the event is newer than the request.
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
  type QueuedItem,
} from '@/lib/queued-messages';

export interface UseQueuedMessagesReturn {
  /** False until the server says the feature is on. The composer shows no queue Send before. */
  enabled: boolean;
  /** The waiting and draft messages, oldest first. */
  items: QueuedItem[];
  /** The last refusal, in words for the owner. Empty when there is none. */
  notice: string;
  /** Replace the list with the one of an event of the server. */
  setFromEvent: (items: QueuedItem[]) => void;
  /** Fetch the list again (the socket connected again). */
  refresh: () => void;
  /**
   * Queue a message behind the running turn. Resolves `'queued'`, or `'no_turn_running'` when the
   * turn ended before the message arrived: the caller then sends it as an ordinary message. A lost
   * connection retries once with the same key, so the server never stores a message twice.
   */
  enqueue: (text: string, attachments: UploadedAttachment[]) => Promise<'queued' | 'no_turn_running' | 'failed'>;
  edit: (id: string, text: string) => Promise<boolean>;
  remove: (id: string) => Promise<void>;
  /** Send the drafts. Resolves true when the server started a turn with them. */
  sendDrafts: () => Promise<boolean>;
}

const REFUSAL_TEXT: Record<string, string> = {
  queue_full: 'Too many messages are waiting. Delete one, then try again.',
  delivered: 'That message already started. It cannot change now.',
};

function noticeFor(err: unknown): string {
  if (err instanceof QueueApiError) {
    return REFUSAL_TEXT[err.code] ?? 'Seshat could not keep that message. Try again.';
  }
  return 'The connection failed. Try again.';
}

export function useQueuedMessages(sessionId: string | undefined): UseQueuedMessagesReturn {
  const [enabled, setEnabled] = useState(false);
  const [items, setItems] = useState<QueuedItem[]>([]);
  const [notice, setNotice] = useState('');
  // Counts the changes that came from the server (events, answers). A fetch compares it.
  const versionRef = useRef(0);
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
    fetchQueue(sid)
      .then((answer) => {
        if (sessionRef.current !== sid) return;
        setEnabled(answer.enabled);
        if (versionRef.current !== startedAt) return; // an event is newer than this request
        versionRef.current += 1;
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
    refresh();
  }, [sessionId, refresh]);

  const setFromEvent = useCallback(
    (next: QueuedItem[]) => {
      apply(next);
      setEnabled(true); // the server sends these events only when the feature is on
    },
    [apply],
  );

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
          // No answer (the connection dropped): ask again with the same key.
          if (attempt === 1) setNotice(noticeFor(err));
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
    async (id: string, text: string) => (await change((sid) => editQueued(sid, id, text))) !== null,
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

  return { enabled, items, notice, setFromEvent, refresh, enqueue, edit, remove, sendDrafts };
}
