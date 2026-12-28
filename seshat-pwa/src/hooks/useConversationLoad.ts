'use client';

/**
 * Open a conversation, and read it again later (FRE-2025).
 *
 * One function does both. It shows the copy of the device at once (when the copy is on and the owner is
 * known), reads the server, and puts the answer under what the page shows with no doubled message.
 * A failed read is never an empty history:
 *
 * - with a copy, the page keeps the copy and shows one quiet line ("Offline. Saved today at 14:05.");
 * - without a copy, the page says so and offers a retry, on every device, also with the copy off.
 *
 * `navigator.onLine` decides nothing. A failed request decides, and a connection that comes back is an
 * event (`online`, a return to the front) followed by a request that works.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { getSessionMessages, LoadError, type LoadErrorKind, type ServerMessage } from '@/lib/agui-client';
import {
  fromChatMessage,
  getCopyStore,
  makeRecord,
  toStoredMessage,
  type ConversationRecord,
  type StoredMessage,
} from '@/lib/conversation-copy';
import { onOwnerChange, resolveOwner } from '@/lib/copy-session';
import { copyEnabled } from '@/lib/copy-policy';
import { mergeHistory, toChatMessage } from '@/lib/history-merge';
import { parseOutline, type OutlineItem } from '@/lib/outline';
import { warmConversationPage } from '@/lib/sw-bridge';
import type { ChatMessage } from '@/lib/types';
import type { MergeOutcome } from './useAgentStream';

/** What the page shows of the copy before the server has answered. */
export interface CopyView {
  title: string | null;
  visibility: string | null;
  outline: OutlineItem[] | null;
  turnCount: number | null;
}

/** The quiet line above the conversation: why the page shows the copy, and since when. */
export interface CopyLine {
  /** `offline`: no answer came. `unavailable`: the server answered with an error. `login`: the sign-in ran out. */
  kind: 'offline' | 'unavailable' | 'login';
  /** When the copy was saved, in milliseconds. */
  savedAt: number;
}

export type RefreshOutcome =
  | { kind: 'ok'; added: number }
  /** A turn runs, or the page holds a message that the server lacks. Nothing changed. */
  | { kind: 'busy' }
  | { kind: 'failed'; error: LoadErrorKind };

/** How often a page that shows the copy, or an error, tries again. */
export const RETRY_MS = 10_000;

export interface UseConversationLoadOptions {
  sessionId: string | undefined;
  seedMessages: (messages: ChatMessage[]) => void;
  mergeMessages: (server: ServerMessage[], serverWins?: boolean) => MergeOutcome;
  attach: (sessionId: string) => void;
  /** True while a turn runs. A read of the server never changes a running answer. */
  isStreaming: boolean;
  /** The messages that the page shows now. */
  pageMessages: () => ChatMessage[];
}

export interface UseConversationLoadReturn {
  /** `loading`: nothing to show yet. `ready`: messages, or the page of a new conversation. `failed`: see `failure`. */
  phase: 'loading' | 'ready' | 'failed';
  /** Why the load failed when `phase` is `failed`. */
  failure: LoadErrorKind | null;
  /** Set while the page shows a copy because the server could not be read. */
  line: CopyLine | null;
  /** What the copy says of the conversation. `null` with no copy. */
  copy: CopyView | null;
  /**
   * Read the conversation again and put the answer under the page. Never throws. With `storeOnly` the
   * answer goes into the copy and the page stays as it is.
   */
  refresh: (options?: { storeOnly?: boolean }) => Promise<RefreshOutcome>;
  /** The retry of the error page. */
  retry: () => void;
  /** Keep the title, the value and the turn count in the copy. */
  noteSession: (info: { title: string | null; visibility: string | null; turnCount: number | null }) => void;
  /** Keep the outline in the copy. */
  noteOutline: (items: OutlineItem[] | null) => void;
  /** A question was just sent: keep what the page shows, so that a drop during the answer loses nothing. */
  noteSent: () => void;
  /**
   * A turn ended (DONE, or the person stopped it): read the server once more through `refresh`. When that
   * does not work, keep what the page shows. The page does not change.
   */
  noteTurnEnded: () => Promise<void>;
}

interface Draft {
  openedAt: number;
  savedAt: number;
  messages: StoredMessage[];
  title: string | null;
  visibility: string | null;
  turnCount: number | null;
  outline: OutlineItem[] | null;
}

function failureKind(err: unknown): LoadErrorKind {
  return err instanceof LoadError ? err.kind : 'server';
}

function lineKind(kind: LoadErrorKind): CopyLine['kind'] {
  if (kind === 'offline') return 'offline';
  if (kind === 'login') return 'login';
  return 'unavailable';
}

export function useConversationLoad({
  sessionId,
  seedMessages,
  mergeMessages,
  attach,
  isStreaming,
  pageMessages,
}: UseConversationLoadOptions): UseConversationLoadReturn {
  const [phase, setPhase] = useState<'loading' | 'ready' | 'failed'>('loading');
  const [failure, setFailure] = useState<LoadErrorKind | null>(null);
  const [line, setLine] = useState<CopyLine | null>(null);
  const [copy, setCopy] = useState<CopyView | null>(null);

  const generationRef = useRef(0);
  const sessionRef = useRef(sessionId);
  sessionRef.current = sessionId;
  const streamingRef = useRef(isStreaming);
  streamingRef.current = isStreaming;
  // The page shows only what the copy said, so the server's answer replaces it as it is.
  const pageIsCopyRef = useRef(false);
  const attachedRef = useRef<string | null>(null);
  const ownerRef = useRef<string | null>(null);
  const draftRef = useRef<Draft | null>(null);
  // What the page learned of the conversation, whether or not the messages are read yet. The title and
  // the outline can arrive before the messages do.
  const infoRef = useRef<{ title: string | null; visibility: string | null; turnCount: number | null } | null>(null);
  const outlineRef = useRef<OutlineItem[] | null | undefined>(undefined);
  const savedAtRef = useRef<number | null>(null);
  // The page shows what the server said (not only a copy). A refresh that fails keeps it.
  const loadedRef = useRef(false);
  const refreshingRef = useRef(false);
  const apiRef = useRef({ seedMessages, mergeMessages, attach, pageMessages });
  apiRef.current = { seedMessages, mergeMessages, attach, pageMessages };

  const persist = useCallback(() => {
    const draft = draftRef.current;
    const owner = ownerRef.current;
    const sid = sessionRef.current;
    if (!draft || !owner || !sid || draft.messages.length === 0) return;
    void getCopyStore()
      .put(makeRecord({ sessionId: sid, owner, ...draft }))
      .then(() => warmConversationPage(sid));
  }, []);

  /** Learn the owner (and keep the copy of another user off the page), then read the record. */
  const readCopy = useCallback(async (sid: string): Promise<ConversationRecord | null | 'login'> => {
    const owner = await resolveOwner();
    if (owner.kind === 'login') return 'login';
    if (owner.kind === 'off') return null;
    if (owner.kind === 'unknown') {
      // Somebody is signed in and nobody knows who: the copy stays hidden, and nothing is written.
      ownerRef.current = null;
      return null;
    }
    ownerRef.current = owner.userId;
    if (owner.userId === null) return null;
    return getCopyStore().get(sid, owner.userId);
  }, []);

  const applyFresh = useCallback(
    (sid: string, fresh: ServerMessage[], now: number, initial: boolean, storeOnly = false): RefreshOutcome => {
      const api = apiRef.current;
      if (storeOnly) {
        // The page stays as it is. The server must hold every message that the page holds: if it does
        // not (it has not stored the last answer yet), the page is the newer side and nothing is stored.
        if (fresh.length === 0 || !mergeHistory(api.pageMessages(), fresh).merged) return { kind: 'busy' };
      } else if (fresh.length === 0) {
        // Nothing on the server. A page that showed a copy shows the page of a new conversation.
        if (pageIsCopyRef.current) api.seedMessages([]);
        pageIsCopyRef.current = false;
        loadedRef.current = true;
        return { kind: 'ok', added: 0 };
      }
      let added = fresh.length;
      if (storeOnly) {
        added = 0;
      } else if (initial && !pageIsCopyRef.current) {
        // The page holds the messages of another conversation, or none: the answer replaces them.
        api.seedMessages(fresh.map(toChatMessage));
      } else {
        // The server's list replaces a copy as it is. A page with messages of its own keeps them.
        const outcome = api.mergeMessages(fresh, pageIsCopyRef.current);
        if (outcome.kind === 'busy') {
          if (!initial) return { kind: 'busy' };
          api.seedMessages(fresh.map(toChatMessage));
        } else {
          added = outcome.added;
        }
      }
      pageIsCopyRef.current = false;
      const draft = draftRef.current;
      draftRef.current = {
        openedAt: draft?.openedAt ?? now,
        savedAt: now,
        messages: fresh.map(toStoredMessage),
        title: infoRef.current?.title ?? draft?.title ?? null,
        visibility: infoRef.current?.visibility ?? draft?.visibility ?? null,
        turnCount: infoRef.current?.turnCount ?? draft?.turnCount ?? null,
        outline: outlineRef.current === undefined ? (draft?.outline ?? null) : outlineRef.current,
      };
      savedAtRef.current = copyEnabled() ? now : null;
      loadedRef.current = true;
      persist();
      if (!storeOnly && attachedRef.current !== sid) {
        attachedRef.current = sid;
        api.attach(sid);
      }
      return { kind: 'ok', added };
    },
    [persist],
  );

  /** The first read of a conversation: the copy at once, then the server. */
  const open = useCallback(
    async (sid: string, generation: number) => {
      setPhase('loading');
      setFailure(null);
      setLine(null);
      setCopy(null);
      pageIsCopyRef.current = false;
      attachedRef.current = null;
      draftRef.current = null;
      infoRef.current = null;
      outlineRef.current = undefined;
      savedAtRef.current = null;
      loadedRef.current = false;
      ownerRef.current = null;

      let record: ConversationRecord | null = null;
      if (copyEnabled()) {
        const read = await readCopy(sid);
        if (generation !== generationRef.current) return;
        if (read === 'login') {
          // The sign-in ran out. The copy stays on the device and stays hidden.
          setFailure('login');
          setPhase('failed');
          return;
        }
        record = read;
        if (record !== null) {
          savedAtRef.current = record.savedAt;
          draftRef.current = {
            openedAt: Date.now(),
            savedAt: record.savedAt,
            messages: record.messages,
            title: record.title,
            visibility: record.visibility,
            turnCount: record.turnCount,
            outline: parseOutline(record.outline),
          };
          apiRef.current.seedMessages(record.messages.map(toChatMessage));
          pageIsCopyRef.current = true;
          setCopy({
            title: record.title,
            visibility: record.visibility,
            outline: parseOutline(record.outline),
            turnCount: record.turnCount,
          });
          setPhase('ready');
        }
      }

      try {
        const fresh = await getSessionMessages(sid);
        if (generation !== generationRef.current) return;
        if (fresh.length === 0 && record !== null) {
          // The server has nothing: the conversation is gone. The copy goes too.
          void getCopyStore().remove(sid);
          draftRef.current = null;
          setCopy(null);
        }
        applyFresh(sid, fresh, Date.now(), true);
        setLine(null);
        setFailure(null);
        setPhase('ready');
      } catch (err) {
        if (generation !== generationRef.current) return;
        const kind = failureKind(err);
        if (kind === 'denied') {
          // The server says that this user may not read it: it leaves the device.
          void getCopyStore().remove(sid);
          draftRef.current = null;
          if (pageIsCopyRef.current) apiRef.current.seedMessages([]);
          pageIsCopyRef.current = false;
          setCopy(null);
          setLine(null);
          setFailure(kind);
          setPhase('failed');
        } else if (record !== null) {
          setLine({ kind: lineKind(kind), savedAt: record.savedAt });
          setPhase('ready');
        } else {
          // No copy: say so. The messages of the conversation before this one do not stay.
          apiRef.current.seedMessages([]);
          setFailure(kind);
          setPhase('failed');
        }
      }
    },
    [applyFresh, readCopy],
  );

  useEffect(() => {
    if (!sessionId) return;
    const generation = ++generationRef.current;
    void open(sessionId, generation);
    const counter = generationRef;
    return () => {
      // A later open, or an unmount: the answer of this one is dropped.
      counter.current++;
    };
  }, [sessionId, open]);

  const refresh = useCallback(async (options?: { storeOnly?: boolean }): Promise<RefreshOutcome> => {
    const storeOnly = options?.storeOnly === true;
    const sid = sessionRef.current;
    if (!sid) return { kind: 'busy' };
    if (streamingRef.current || refreshingRef.current) return { kind: 'busy' };
    refreshingRef.current = true;
    const generation = generationRef.current;
    try {
      // The connection may have come back as another user: ask who is signed in again.
      if (copyEnabled()) {
        const owner = await resolveOwner(true);
        if (generation !== generationRef.current) return { kind: 'busy' };
        if (owner.kind === 'login') {
          setLine((prev) => prev ?? (savedAtRef.current === null ? null : { kind: 'login', savedAt: savedAtRef.current }));
          return { kind: 'failed', error: 'login' };
        }
        if (owner.kind === 'unknown') {
          ownerRef.current = null;
          if (pageIsCopyRef.current) {
            // The page shows a copy, and it may be the copy of another user: hide it.
            apiRef.current.seedMessages([]);
            void open(sid, ++generationRef.current);
            return { kind: 'busy' };
          }
        }
        if (owner.kind === 'known' || owner.kind === 'unverified') {
          const previous = ownerRef.current;
          ownerRef.current = owner.userId;
          if (previous !== null && owner.userId !== previous) {
            // Another user signed in while the page stayed open. Nothing of the old copy stays on
            // the page: it opens again as for the new user.
            apiRef.current.seedMessages([]);
            void open(sid, ++generationRef.current);
            return { kind: 'busy' };
          }
        }
      }
      let fresh: ServerMessage[];
      try {
        fresh = await getSessionMessages(sid);
      } catch (err) {
        if (generation !== generationRef.current) return { kind: 'busy' };
        const kind = failureKind(err);
        if (kind === 'denied') {
          void getCopyStore().remove(sid);
          draftRef.current = null;
          setCopy(null);
          setLine(null);
          setFailure(kind);
          setPhase('failed');
        } else if (savedAtRef.current !== null) {
          setLine({ kind: lineKind(kind), savedAt: savedAtRef.current });
        } else if (!loadedRef.current) {
          setFailure(kind);
          setPhase('failed');
        }
        // A page that shows the answer of the server keeps it: the caller says that the refresh failed.
        return { kind: 'failed', error: kind };
      }
      if (generation !== generationRef.current) return { kind: 'busy' };
      if (fresh.length === 0 && draftRef.current !== null && !storeOnly) {
        void getCopyStore().remove(sid);
        draftRef.current = null;
        setCopy(null);
      }
      const outcome = applyFresh(sid, fresh, Date.now(), false, storeOnly);
      if (outcome.kind === 'ok') {
        setLine(null);
        setFailure(null);
        setPhase('ready');
      }
      return outcome;
    } finally {
      refreshingRef.current = false;
    }
  }, [applyFresh, open]);

  const retry = useCallback(() => {
    const sid = sessionRef.current;
    if (!sid) return;
    const generation = ++generationRef.current;
    void open(sid, generation);
  }, [open]);

  // A late answer of `/me` names another user: the copy is deleted already. Nothing of it stays on the
  // page, which opens again as for the new user.
  useEffect(
    () =>
      onOwnerChange((userId) => {
        const sid = sessionRef.current;
        if (!sid || !copyEnabled()) return;
        ownerRef.current = userId;
        apiRef.current.seedMessages([]);
        void open(sid, ++generationRef.current);
      }),
    [open],
  );

  /** Keep what the page shows as the copy of this conversation. One write. */
  const snapshotPage = useCallback(() => {
    if (!copyEnabled() || !ownerRef.current || !sessionRef.current) return;
    const messages = apiRef.current.pageMessages().filter((m) => m.content !== '');
    if (messages.length === 0) return;
    const now = Date.now();
    const draft = draftRef.current;
    draftRef.current = {
      openedAt: draft?.openedAt ?? now,
      savedAt: now,
      messages: messages.map(fromChatMessage),
      title: infoRef.current?.title ?? draft?.title ?? null,
      visibility: infoRef.current?.visibility ?? draft?.visibility ?? null,
      turnCount: infoRef.current?.turnCount ?? draft?.turnCount ?? null,
      outline: outlineRef.current === undefined ? (draft?.outline ?? null) : outlineRef.current,
    };
    savedAtRef.current = now;
    persist();
  }, [persist]);

  const noteSent = useCallback(() => snapshotPage(), [snapshotPage]);

  const noteTurnEnded = useCallback(async () => {
    const outcome = await refresh({ storeOnly: true });
    // A read that worked has stored the answer of the server. Another one: store what the page shows.
    // A new turn that started meanwhile stores its own question at its start.
    if (outcome.kind === 'ok' || streamingRef.current) return;
    snapshotPage();
    const saved = savedAtRef.current;
    if (saved !== null) setLine((prev) => (prev === null ? prev : { ...prev, savedAt: saved }));
  }, [refresh, snapshotPage]);

  // The connection comes back, or the page comes to the front: try again. A page that shows an
  // error or a copy tries every few seconds too, because `online` is not reliable (iOS).
  const phaseIsFailed = useRef(false);
  phaseIsFailed.current = phase === 'failed';
  const needsRetry = line !== null || (phase === 'failed' && failure !== 'login' && failure !== 'denied');
  useEffect(() => {
    if (!needsRetry) return;
    const again = () => {
      if (phaseIsFailed.current) retry();
      else void refresh();
    };
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') again();
    }, RETRY_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible') again();
    };
    window.addEventListener('online', again);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      window.removeEventListener('online', again);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [needsRetry, refresh, retry]);
  const noteSession = useCallback(
    (info: { title: string | null; visibility: string | null; turnCount: number | null }) => {
      infoRef.current = info;
      const draft = draftRef.current;
      if (!draft) return;
      draftRef.current = { ...draft, ...info };
      persist();
    },
    [persist],
  );

  const noteOutline = useCallback(
    (items: OutlineItem[] | null) => {
      outlineRef.current = items;
      const draft = draftRef.current;
      if (!draft) return;
      draftRef.current = { ...draft, outline: items };
      persist();
    },
    [persist],
  );

  return { phase, failure, line, copy, refresh, retry, noteSession, noteOutline, noteSent, noteTurnEnded };
}
