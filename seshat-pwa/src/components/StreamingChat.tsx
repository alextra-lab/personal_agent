'use client';

import { useEffect, useLayoutEffect, useMemo, useRef, useState, useCallback } from 'react';
import { useRouter } from 'next/navigation';

import Link from 'next/link';

import { getSession, setSessionSelection, type UploadedAttachment } from '@/lib/agui-client';
import { generateUUID } from '@/lib/uuid';
import { formatSavedAt } from '@/lib/copy-session';
import { parseVisibility } from '@/lib/visibility';
import { useConversationLoad } from '@/hooks/useConversationLoad';
import { LAST_SESSION_KEY } from '@/lib/session';
import { useAgentStream } from '@/hooks/useAgentStream';
import { useQueuedMessages } from '@/hooks/useQueuedMessages';
import { useSeshatEffort } from '@/hooks/useSeshatEffort';
import { FactsContext, useSessionFacts } from '@/hooks/useSessionFacts';
import { useConversationVisibility } from '@/hooks/useConversationVisibility';
import { useSessionOutline } from '@/hooks/useSessionOutline';
import { questionOfTurn } from '@/lib/outline';
import {
  VisibilityControl,
  VisibilityMark,
  VisibilityRefusalLine,
} from '@/components/ConversationVisibility';
import { useSessionConfig } from '@/hooks/useSessionConfig';
import { loadTurnStatus } from '@/lib/turn-status-store';

import { formatAnswersAsMessage } from '@/lib/ask-owner';
import { resolutionLabel } from '@/lib/constraint-options';
import { isTurnCollapsed } from '@/lib/phase-summary';

import { ApprovalModal } from './ApprovalModal';
import { QuestionCard } from './QuestionCard';
import { BudgetDeniedCard } from './BudgetDeniedCard';
import { ChatInput, type RestoredDraft } from './ChatInput';
import { ChatMessage } from './ChatMessage';
import { CheckThis } from './CheckThis';
import { ClassifiedErrorCard } from './ClassifiedErrorCard';
import { DecisionCard } from './DecisionCard';
import { DevJobCard } from './DevJobCard';
import { FactsHeaderIcon } from './FactsHeaderIcon';
import { LocationConsent } from './LocationConsent';
import { ObserveLink } from './ObserveLink';
import { OutlineTab } from './OutlineTab';
import { PullSign, RefreshNotice, type RefreshNoticeData } from './PullSign';
import { atLeastVisible, usePullToRefresh } from '@/hooks/usePullToRefresh';
import { PhaseIndicator } from './PhaseIndicator';
import { QueuedMessages } from './QueuedMessages';
import { itemsNotInConversation } from '@/lib/queued-messages';
import { ThinkingLine } from './ThinkingLine';
import { SessionList } from './SessionList';
import { ToolIndicator } from './ToolIndicator';
import { TurnStatusBar } from './TurnStatusBar';

/** The quiet line of FRE-2025. It says why the page shows the copy, and since when. */
function copyLineText(line: { kind: 'offline' | 'unavailable' | 'login'; savedAt: number }): string {
  const since = `Saved ${formatSavedAt(line.savedAt)}.`;
  if (line.kind === 'offline') return `Offline. ${since}`;
  if (line.kind === 'login') return `Signed out. ${since}`;
  return `The server does not answer. ${since}`;
}

/** What the page says when a conversation could not be read and no copy exists. */
function loadFailedText(failure: string | null): string {
  switch (failure) {
    case 'offline':
      return 'This conversation could not be loaded. You are offline, and no saved copy exists on this device.';
    case 'login':
      return 'Your sign-in ran out. Sign in again to read this conversation.';
    case 'denied':
      return 'You may not read this conversation.';
    case 'rateLimited':
      return 'Too many requests. Wait a moment and try again.';
    default:
      return 'This conversation could not be loaded. The server did not answer well.';
  }
}

interface StreamingChatProps {
  /** Session ID sourced from the /c/[sessionId] URL param. */
  sessionId?: string;
}

/**
 * Primary chat interface composing all sub-components.
 *
 * Session identity is driven by the URL param — this component never
 * mints or stores session IDs itself. Navigating to a new /c/{id} URL does
 * NOT remount this component (same route pattern, so React reuses the
 * instance and only the `sessionId` prop changes) — history and turn status
 * are re-hydrated by the effects below, and `useAgentStream(sessionId)`
 * closes any WebSocket left open for the session navigated away from
 * (FRE-1414).
 *
 * Layout:
 * - Header: Seshat title + New button (safe-area aware)
 * - Body:   Scrollable message list (with loading skeleton while hydrating)
 * - Footer: Tool indicators + chat input with inline model selector (safe-area aware)
 */
export function StreamingChat({ sessionId }: StreamingChatProps) {
  const router = useRouter();

  // ADR-0121 §4: no client-side default — a brand-new conversation's picker
  // choice lives here only until the first message persists it server-side.
  const [pendingSelection, setPendingSelection] = useState<string | null>(null);

  const [isDrawerOpen, setIsDrawerOpen] = useState(false);
  const [lastUserMessage, setLastUserMessage] = useState<string>('');
  const [lastAttachments, setLastAttachments] = useState<UploadedAttachment[]>([]);
  const [sessionTurnCount, setSessionTurnCount] = useState<number | null>(null);
  // Header line 1 (FRE-1264) — no "project" concept exists in this app's data
  // model, so the header's two lines are session title over turn count
  // rather than the ticket's literal "session name over project name".
  const [sessionTitle, setSessionTitle] = useState<string | null>(null);

  const {
    roles: configRoles,
    effortLevels,
    hydrated: configHydrated,
    refetch: refetchConfig,
  } = useSessionConfig(sessionId);
  const modelCandidates = configRoles.primary?.candidates ?? [];
  const selectedModelKey = pendingSelection ?? configRoles.primary?.resolved ?? null;

  useEffect(() => {
    if (!isDrawerOpen) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setIsDrawerOpen(false);
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [isDrawerOpen]);

  const handleModelChange = useCallback(
    (key: string) => {
      setPendingSelection(key);
      if (!sessionId) return; // No DB row yet — sent with the first message instead.
      void setSessionSelection(sessionId, 'primary', key)
        .then(() => {
          setPendingSelection(null);
          refetchConfig();
        })
        .catch((err: unknown) => {
          // 404 = session not in DB yet (new session, no messages sent). The
          // choice is held in pendingSelection and sent with the first message.
          if (err instanceof Error && err.message.includes('404')) return;
          console.error('Failed to set model selection', err);
          setPendingSelection(null);
        });
    },
    [sessionId, refetchConfig],
  );

  // FRE-1997: messages sent while a turn runs. The server keeps them; this is its list.
  const queue = useQueuedMessages(sessionId);
  // FRE-2011: the checks of this conversation. `facts` is null while the switch is off.
  const { api: facts, applyEvent: applyFactCheck } = useSessionFacts(sessionId);

  const {
    messages,
    isStreaming,
    isReconnecting,
    activeTools,
    phases,
    thinking,
    turnStatus,
    serverSelection,
    serverEffort,
    serverVisibility,
    serverOutline,
    visibilityRefusal,
    devJob,
    pendingConstraint,
    resolvedConstraints,
    cancelled,
    pendingInterrupt,
    pendingApproval,
    phoneAnsweredApprovals,
    pendingQuestion,
    answeredQuestions,
    budgetDenied,
    classifiedError,
    dismissClassifiedError,
    sendMessage,
    resolveInterrupt,
    handleApprovalDecision,
    sendQuestionAnswers,
    sendConstraintDecision,
    sendUserCancel,
    sendDevJobBudgetDecision,
    sendDevJobStop,
    seedMessages,
    mergeMessages,
    seedTurnStatus,
    attach,
  } = useAgentStream(sessionId, {
    onQueueEvent: queue.onQueueEvent,
    onRefresh: queue.refresh,
    // The server began a turn with the waiting messages. The message goes to the top only when the
    // owner is at the end. Otherwise nothing moves (FRE-1995).
    onTurnStarted: () => {
      queue.onQueueEvent();
      if (isAtEnd()) sentPendingRef.current = true;
    },
    onTurnRunning: (text, attachments) => handleQueue(text, attachments),
    onFactCheck: applyFactCheck,
  });

  // FRE-2025: the history. The copy of this device shows at once (when it is on), then the server
  // answers and replaces it with no doubled message and no jump. A failed read is never an empty
  // history: the page keeps the copy and says so, or says that nothing could be read.
  const pageMessagesRef = useRef(messages);
  pageMessagesRef.current = messages;
  const getPageMessages = useCallback(() => pageMessagesRef.current, []);
  const load = useConversationLoad({
    sessionId,
    seedMessages,
    mergeMessages,
    attach,
    isStreaming,
    pageMessages: getPageMessages,
  });
  const isLoadingHistory = load.phase === 'loading';
  const loadFailed = load.phase === 'failed';
  const { noteSession, noteSent, noteTurnEnded } = load;

  // A turn starts: keep the question in the copy at once. A turn ends (DONE, or the person stops it):
  // read the server once more and keep the answer. One write for each event, none for each token. A
  // turn of another conversation (the person switched) is not this page's business.
  const wasStreamingRef = useRef(false);
  const streamedSessionRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    const was = wasStreamingRef.current;
    wasStreamingRef.current = isStreaming;
    if (isStreaming && !was) {
      streamedSessionRef.current = sessionId;
      noteSent();
    } else if (!isStreaming && was && streamedSessionRef.current === sessionId) {
      void noteTurnEnded();
    }
  }, [isStreaming, sessionId, noteSent, noteTurnEnded]);

  // ADR-0157 D2: the Seshat effort level. The server holds it; this hook shows it, writes a
  // change, and takes the server's notices (including the replay on reconnect).
  const effort = useSeshatEffort(sessionId, serverEffort);
  // FRE-674: Private or Group. The server holds the value; a new conversation lets the owner choose.
  const visibility = useConversationVisibility(sessionId, serverVisibility, visibilityRefusal);
  // FRE-2015: the outline of the conversation, when it has one. The tab at the right edge shows it.
  const outline = useSessionOutline(sessionId, serverOutline, load.copy?.outline ?? null);
  // FRE-2025: the copy keeps the outline that the page shows.
  const { noteOutline } = load;
  useEffect(() => {
    noteOutline(outline.items);
  }, [outline.items, noteOutline]);
  // FRE-2025: what the copy says shows until the server has answered, or when it cannot be read.
  const shownVisibility = visibility.value ?? (load.copy ? parseVisibility(load.copy.visibility) : null);
  const shownTurnCount = sessionTurnCount ?? load.copy?.turnCount ?? null;
  const showVisibilityControl = visibility.isNew && messages.length === 0 && !isLoadingHistory;
  const selectedModel = modelCandidates.find((c) => c.key === selectedModelKey);

  // Reconcile the picker when the server broadcasts a selection change to the
  // active socket (ADR-0121 §4 — e.g. a change made elsewhere, or the live
  // confirmation of a selection this tab just sent with a new session's first
  // message).
  useEffect(() => {
    if (serverSelection && serverSelection.role === 'primary') {
      setPendingSelection(null);
      refetchConfig();
    }
  }, [serverSelection, refetchConfig]);

  // FRE-1401 + FRE-1538: replace the status bar the instant the session changes, before
  // the browser paints — a layout effect (not a passive one) so a session switch never
  // carries the previous session's ctx/cost/tools reading, even for one rendered frame.
  // The replacement is the target session's OWN last readings (per-session storage), or
  // the cold "—" when it has none. A remount or reload therefore shows the last values.
  useLayoutEffect(() => {
    if (!sessionId) return;
    seedTurnStatus(loadTurnStatus(sessionId));
  }, [sessionId, seedTurnStatus]);

  // Read the session's title and cost. Model-selection hydration is handled separately by
  // useSessionConfig (ADR-0121 §4). It runs when the conversation opens and at each refresh.
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const loadInfo = useCallback(
    async (sid: string) => {
      try {
        // FRE-426: also hydrate turn/cost status.
        const s = await getSession(sid);
        if (sessionIdRef.current !== sid || s === null) return;
        if (s.turn_count !== undefined) setSessionTurnCount(s.turn_count);
        setSessionTitle(s.session_label ?? s.title ?? null);
        noteSession({
          title: s.session_label ?? s.title ?? null,
          visibility: s.visibility ?? null,
          turnCount: s.turn_count ?? null,
        });
        // FRE-1538: only cost comes from here. The tools and ctx readings were seeded
        // from per-session storage before paint. The ctx lane used to stay a cold "—"
        // until a live turn_status (FRE-1401: never rehydrate it from a durable
        // source). The owner decisions of 2026-10-03 replace that rule: the ctx lane
        // keeps its last live reading ("I need to know how much headroom I have") and
        // resets only when a new reading replaces it or the session is new. This still
        // never invents a value (FRE-928 AC-4 / FRE-935): with nothing stored, the
        // lanes stay unknown. Merge onto whatever is current (an updater, not a plain
        // value) — a live turn_status can land before this REST call returns, and this
        // must not stomp it.
        seedTurnStatus((prev) => ({
          ...(prev ?? loadTurnStatus(sid)),
          turn_cost_usd: s.cost_usd ?? 0,
          session_cost_usd: s.cost_usd ?? 0,
        }));
      } catch {
        // Keep the cached pill on a transient fetch error.
      }
    },
    [seedTurnStatus, noteSession],
  );
  useEffect(() => {
    if (sessionId) void loadInfo(sessionId);
  }, [sessionId, loadInfo]);

  // FRE-1953: true while the turn in flight has notes. Its tool steps then show between the
  // notes, in the message, and not in the footer.
  const liveNotesMessage = useMemo(() => {
    const last = messages[messages.length - 1];
    return (
      last?.role === 'assistant' &&
      !last.complete &&
      last.phaseSummary == null &&
      (last.notes?.length ?? 0) > 0
    );
  }, [messages]);

  // FRE-1995: the list does not move while an answer streams, so that the owner can read from
  // the first line. Three causes move it, and each has its own rule:
  //  - 'pinned': the owner sent a message. It moves to the top once, and the answer grows below.
  //  - a card or an error arrives: it scrolls into view (the effect below).
  //  - 'follow': the owner is at the end. The view follows the text, until the owner scrolls up.
  // 'free' is the state after the owner scrolled away from the end: nothing moves the list.
  // Every move is instant. A smooth scroll in flight would read as a scroll of the owner.
  const listRef = useRef<HTMLElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const spacerRef = useRef<HTMLDivElement>(null);
  const scrollModeRef = useRef<'pinned' | 'follow' | 'free'>('follow');
  // The mode before the first card that waits for the owner (null when no card waits).
  const modeBeforeCardRef = useRef<'pinned' | 'follow' | 'free' | null>(null);
  const sentPendingRef = useRef(false);
  const anchorIdRef = useRef<string | null>(null);
  const lastInputAtRef = useRef(0);
  const touchingRef = useRef(false);
  // Until this time, a scroll event is the jump of the outline (FRE-2024), not the owner's hand.
  const jumpUntilRef = useRef(0);
  const [endOutOfView, setEndOutOfView] = useState(false);

  const stampOwnerInput = useCallback(() => {
    lastInputAtRef.current = Date.now();
  }, []);

  // True when the end of the content is in the visible list.
  const isAtEnd = useCallback((): boolean => {
    const list = listRef.current;
    const end = bottomRef.current;
    if (!list || !end) return true;
    return end.getBoundingClientRect().top - list.getBoundingClientRect().bottom <= 24;
  }, []);

  const scrollToEnd = useCallback((behavior: ScrollBehavior) => {
    const list = listRef.current;
    const end = bottomRef.current;
    if (!list || !end) return;
    const delta = end.getBoundingClientRect().bottom - list.getBoundingClientRect().bottom;
    if (delta <= 0) return;
    // scrollTo is missing in jsdom.
    if (typeof list.scrollTo === 'function') list.scrollTo({ top: list.scrollTop + delta, behavior });
    else list.scrollTop += delta;
  }, []);

  const anchorElement = useCallback((): Element | null => {
    const id = anchorIdRef.current;
    return id === null ? null : (listRef.current?.querySelector(`[data-message-id="${id}"]`) ?? null);
  }, []);

  // The space below the content that lets the sent message reach the top, also when the answer is
  // still short. It shrinks as the answer grows, and is zero once the answer fills the list.
  const fitSpacer = useCallback(() => {
    const list = listRef.current;
    const spacer = spacerRef.current;
    if (!list || !spacer) return;
    const anchor = anchorElement();
    const needed =
      anchor === null
        ? 0
        : list.clientHeight - (spacer.getBoundingClientRect().top - anchor.getBoundingClientRect().top);
    spacer.style.height = `${Math.max(0, Math.ceil(needed))}px`;
  }, [anchorElement]);

  const pinAnchorToTop = useCallback(() => {
    const list = listRef.current;
    const anchor = anchorElement();
    if (!list || !anchor) return;
    list.scrollTop += anchor.getBoundingClientRect().top - list.getBoundingClientRect().top;
  }, [anchorElement]);

  // The session changed: the new one shows its end.
  useLayoutEffect(() => {
    scrollModeRef.current = 'follow';
    modeBeforeCardRef.current = null;
    anchorIdRef.current = null;
    sentPendingRef.current = false;
  }, [sessionId]);

  // After each render: keep the space below, apply the mode, and show the button when needed.
  // It has no dependency list on purpose: any render can change the height of the content. The
  // state it sets bails out when the value is the same, so there is no chain of updates.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {
    if (sentPendingRef.current) {
      sentPendingRef.current = false;
      modeBeforeCardRef.current = null;
      anchorIdRef.current = messages.findLast((m) => m.role === 'user')?.id ?? null;
      scrollModeRef.current = 'pinned';
      fitSpacer();
      pinAnchorToTop();
    } else {
      fitSpacer();
      if (scrollModeRef.current === 'follow') scrollToEnd('auto');
    }
    setEndOutOfView(!isAtEnd());
  });

  // The height of the list changes when the on-screen keyboard shows or closes.
  useEffect(() => {
    const list = listRef.current;
    if (!list || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      fitSpacer();
      if (scrollModeRef.current === 'pinned') pinAnchorToTop();
      else if (scrollModeRef.current === 'follow') scrollToEnd('auto');
      setEndOutOfView(!isAtEnd());
    });
    observer.observe(list);
    return () => observer.disconnect();
  }, [fitSpacer, pinAnchorToTop, scrollToEnd, isAtEnd]);

  // Keys that scroll the list when no input has the focus.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // A key that the owner types in the composer does not scroll the list.
      const target = e.target;
      if (target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) {
        return;
      }
      if (['PageUp', 'PageDown', 'Home', 'End', 'ArrowUp', 'ArrowDown', ' '].includes(e.key)) stampOwnerInput();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [stampOwnerInput]);

  // Only a scroll that follows an input of the owner changes the mode. A scroll that the browser
  // makes alone (the list gets shorter, the keyboard closes) does not.
  const handleListScroll = () => {
    const atEnd = isAtEnd();
    // The jump of the outline sits in the list, so the touch that made it counts as owner input. Its
    // own scroll event must not turn "follow" on again when the end is in view: the answer would
    // then pull the page away from the question at the next token.
    if (Date.now() < jumpUntilRef.current) {
      setEndOutOfView(!atEnd);
      return;
    }
    const ownerInput = touchingRef.current || Date.now() - lastInputAtRef.current < 2000;
    if (ownerInput) {
      scrollModeRef.current = atEnd ? 'follow' : 'free';
    } else if (scrollModeRef.current === 'follow') {
      // Our own code only moves the list towards the end. A jump of more than one screen away
      // from the end that no input of the owner explains is the owner too: a tap on the status
      // bar of the iPhone scrolls the list to the top without a touch on the list.
      const list = listRef.current;
      const end = bottomRef.current;
      if (list && end && end.getBoundingClientRect().top - list.getBoundingClientRect().bottom > list.clientHeight) {
        scrollModeRef.current = 'free';
      }
    }
    setEndOutOfView(!atEnd);
  };

  // FRE-2024: a tap on a covered item of the outline. The question of that turn goes to the top of
  // the list, with a short soft highlight. The jump leaves 'follow' and 'pinned', also while an
  // answer is written: the mode is 'free', so nothing moves the list back. The way back to the end is
  // the same as after a scroll by hand. The turn is looked up in the messages that the page holds,
  // never in the DOM, so a value that is not the trace id of a message here finds nothing.
  const jumpToTurn = useCallback(
    (turn: string): boolean => {
      const id = questionOfTurn(messages, turn);
      const list = listRef.current;
      if (id === null || !list) return false;
      const el = list.querySelector<HTMLElement>(`[data-message-id="${id}"]`);
      if (!el) return false;
      scrollModeRef.current = 'free';
      sentPendingRef.current = false;
      anchorIdRef.current = id; // the spacer lets a question near the end reach the top
      jumpUntilRef.current = Date.now() + 300;
      fitSpacer();
      pinAnchorToTop();
      el.setAttribute('tabindex', '-1');
      el.focus({ preventScroll: true });
      el.classList.remove('outline-flash');
      void el.offsetWidth; // restart the animation when the same question is the target twice
      el.classList.add('outline-flash');
      window.setTimeout(() => el.classList.remove('outline-flash'), 1800);
      setEndOutOfView(!isAtEnd());
      return true;
    },
    [messages, fitSpacer, pinAnchorToTop, isAtEnd],
  );

  // FRE-2025: refresh the open conversation: the messages, the title and the outline from the server.
  // It is the same function after an opening, a pull down at the top, a return to the front after more
  // than a minute, and the "Refresh" entry of the drawer. The page keeps its place, and a running
  // answer is never touched (the refresh does nothing while a turn runs).
  const [notice, setNotice] = useState<RefreshNoticeData | null>(null);
  const noticeTimerRef = useRef<number | undefined>(undefined);
  const showNotice = useCallback((next: RefreshNoticeData) => {
    setNotice(next);
    window.clearTimeout(noticeTimerRef.current);
    noticeTimerRef.current = window.setTimeout(() => setNotice(null), 3000);
  }, []);
  useEffect(() => () => window.clearTimeout(noticeTimerRef.current), []);
  const { refresh: refreshMessages } = load;
  const { refresh: refreshOutline } = outline;
  const doRefresh = useCallback(
    async (quiet = false, pulled = false) => {
      const outcome = await (pulled ? atLeastVisible(refreshMessages()) : refreshMessages());
      if (outcome.kind === 'ok') {
        if (sessionIdRef.current) void loadInfo(sessionIdRef.current);
        refreshOutline();
        if (outcome.added > 0) {
          showNotice({
            text: outcome.added === 1 ? '1 new message' : `${outcome.added} new messages`,
            onTap: () => {
              scrollModeRef.current = 'follow';
              scrollToEnd('auto');
              setNotice(null);
            },
          });
        } else if (!quiet) {
          // The time shows that a second pull did something too.
          const now = new Date();
          const time = [now.getHours(), now.getMinutes()].map((n) => String(n).padStart(2, '0')).join(':');
          showNotice({ text: `Up to date, ${time}` });
        }
      } else if (outcome.kind === 'failed' && !quiet) {
        showNotice({ text: outcome.error === 'login' ? 'Signed out. Sign in again.' : 'Offline.' });
      }
      return outcome;
    },
    [refreshMessages, refreshOutline, loadInfo, showNotice, scrollToEnd],
  );
  const doRefreshRef = useRef(doRefresh);
  doRefreshRef.current = doRefresh;
  const loadPhaseRef = useRef(load.phase);
  loadPhaseRef.current = load.phase;

  // A return to the front after more than a minute refreshes, so that a pull is seldom needed.
  useEffect(() => {
    let hiddenAt = 0;
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        hiddenAt = Date.now();
      } else if (hiddenAt !== 0 && Date.now() - hiddenAt > 60_000) {
        hiddenAt = 0;
        if (loadPhaseRef.current === 'ready') void doRefreshRef.current(true);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, []);

  const pullSignRef = useRef<HTMLDivElement>(null);
  usePullToRefresh({
    containerRef: listRef,
    indicatorRef: pullSignRef,
    onRefresh: () => doRefreshRef.current(false, true),
    disabled: isDrawerOpen || loadPhaseRef.current !== 'ready',
  });

  const handleScrollToEnd = () => {
    scrollModeRef.current = 'follow';
    scrollToEnd('auto');
  };

  // A card that waits for the owner (a constraint, a question, an interrupt) scrolls into view when
  // it arrives, and stays in view while it waits. FRE-1974: the card stands in the message list and
  // arrives last. Without this, it stays below the visible area while the footer says "Waiting for
  // your choice". block: 'nearest' — the default 'start' computes a nonzero scroll delta for every
  // scrollable ancestor in the chain, including the document itself. 'nearest' computes zero
  // movement for an ancestor where the target is already in view, so the document itself never
  // moves (FRE-1266 AC-1).
  const waitingCardKey = [
    pendingConstraint?.request_id,
    pendingQuestion === null || pendingQuestion.late ? undefined : pendingQuestion.request_id,
    pendingInterrupt?.context,
  ].join('|');
  useEffect(() => {
    if (waitingCardKey !== '||') {
      // The mode before the first card is kept. The next card of a long turn must not overwrite it.
      modeBeforeCardRef.current ??= scrollModeRef.current;
      scrollModeRef.current = 'follow';
      bottomRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
    } else if (modeBeforeCardRef.current !== null) {
      // No card waits any more: the owner goes back to what they did before. After 'follow' the view
      // follows again. After 'pinned' or 'free' it stays where it is, with no jump (the rest of the
      // answer would pull the view down again and the owner loses the place at each card).
      // If the owner scrolled by hand while the card waited, the mode is theirs and stays.
      if (modeBeforeCardRef.current !== 'follow' && scrollModeRef.current === 'follow') {
        scrollModeRef.current = 'free';
      }
      modeBeforeCardRef.current = null;
    }
  }, [waitingCardKey]);

  // An error, and a dev job that arrives, needs the owner, or has ended, scroll into view once.
  // They do not change the mode. A dev job that only changes its step or state while it runs does not.
  const noticeKey = [
    classifiedError?.reason,
    devJob === null
      ? undefined
      : `${devJob.job_id}:${devJob.ended || devJob.state === 'awaiting_budget' ? devJob.state : 'live'}`,
  ].join('|');
  useEffect(() => {
    if (noticeKey === '|') return;
    bottomRef.current?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
  }, [noticeKey]);

  // FRE-1874: the composer waits for a live question card; the card reports its own expiry.
  const [expiredQuestionId, setExpiredQuestionId] = useState<string | null>(null);

  // The composer's own gate, for the question card's late Send (FRE-1874): a message that the
  // composer could not send now, the card cannot send either.
  const lateSendBlocked =
    isStreaming ||
    pendingInterrupt !== null ||
    pendingApproval !== null ||
    !effort.ready ||
    !visibility.ready;

  const handleSend = (text: string, attachments: UploadedAttachment[]) => {
    if (!sessionId) return;
    localStorage.setItem(LAST_SESSION_KEY, sessionId);
    setLastUserMessage(text);
    setLastAttachments(attachments);
    // ADR-0121 §4: send the picker's choice so a NEW session adopts it; the
    // server ignores it for an existing session (stored selection wins). The effort level
    // follows the same rule (ADR-0157 D2).
    sentPendingRef.current = true; // FRE-1995: the next render pins this message to the top.
    sendMessage(
      text,
      sessionId,
      pendingSelection ?? undefined,
      attachments,
      effort.sendLevel,
      visibility.sendValue,
    );
  };

  // FRE-1997: a message sent while a turn runs waits on the server. It does not pin to the top: the
  // page stays where it is. When the turn ended meanwhile, it goes out as an ordinary send.
  const [restored, setRestored] = useState<RestoredDraft | null>(null);
  // FRE-674: the server refused the send (the value of the conversation is fixed). The text goes back.
  useEffect(() => {
    if (visibilityRefusal === null) return;
    setRestored((p) => ({
      id: (p?.id ?? 0) + 1,
      text: visibilityRefusal.text,
      attachments: visibilityRefusal.attachments,
    }));
  }, [visibilityRefusal]);
  const handleQueue = (text: string, attachments: UploadedAttachment[]) => {
    if (!sessionId) return;
    void queue.enqueue(text, attachments).then((outcome) => {
      if (outcome === 'no_turn_running') handleSend(text, attachments);
      // The call failed: the composer was cleared at the send, so the text goes back into it.
      else if (outcome === 'failed') setRestored((p) => ({ id: (p?.id ?? 0) + 1, text, attachments }));
    });
  };

  const handleInterruptChoice = (choice: string) => {
    if (!sessionId) return;
    resolveInterrupt(choice);
  };

  const handleNewConversation = () => {
    const newId = generateUUID();
    localStorage.setItem(LAST_SESSION_KEY, newId);
    router.push(`/c/${newId}`);
    // URL change triggers a remount which resets all hook state naturally.
  };

  return (
    <FactsContext.Provider value={facts}>
    <div className="relative flex flex-col h-full bg-bg text-ink">
      {/* Tool-approval modal — rendered above everything else (z-50) */}
      {pendingApproval !== null && (
        <ApprovalModal
          key={pendingApproval.request_id}
          data={pendingApproval}
          onApprove={(model) => handleApprovalDecision('approve', model)}
          onApproveSession={(model) => handleApprovalDecision('approve_session', model)}
          onDeny={() => handleApprovalDecision('deny')}
        />
      )}

      {/* Session list drawer */}
      {isDrawerOpen && (
        <>
          {/* Backdrop — tap to close */}
          <div
            className="absolute inset-0 z-20 bg-black/50"
            onClick={() => setIsDrawerOpen(false)}
          />
          {/* Panel */}
          <div className="absolute inset-y-0 left-0 z-30 w-full md:w-80 bg-bg border-r border-line flex flex-col">
            {/* Drawer header */}
            <div
              className="flex items-center justify-between px-4 border-b border-line flex-shrink-0"
              style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.75rem)', paddingBottom: '0.75rem' }}
            >
              <h2 className="text-sm font-semibold text-ink">Conversations</h2>
              <button
                onClick={() => setIsDrawerOpen(false)}
                aria-label="Close session list"
                className="p-1 rounded text-ink-muted hover:text-ink transition-colors"
              >
                ✕
              </button>
            </div>
            {/* FRE-2025: refresh the open conversation, for a keyboard or a mouse (the pull is for touch) */}
            <button
              type="button"
              onClick={() => {
                setIsDrawerOpen(false);
                void doRefresh();
              }}
              className="flex w-full items-center gap-2 px-4 py-2.5 text-left text-sm text-ink-muted hover:text-ink hover:bg-surface border-b border-line/50 transition-colors"
            >
              <span aria-hidden="true">↻</span>
              Refresh this conversation
            </button>
            {/* Artifacts nav link — FRE-368 */}
            <Link
              href="/artifacts"
              onClick={() => setIsDrawerOpen(false)}
              className="flex items-center gap-2 px-4 py-2.5 text-sm text-ink-muted hover:text-ink hover:bg-surface border-b border-line/50 transition-colors"
            >
              <span aria-hidden="true">📎</span>
              Artifacts
            </Link>
            {/* Projects nav link — FRE-1976: old coding jobs, with delete of their repos */}
            <Link
              href="/projects"
              onClick={() => setIsDrawerOpen(false)}
              className="flex items-center gap-2 px-4 py-2.5 text-sm text-ink-muted hover:text-ink hover:bg-surface border-b border-line/50 transition-colors"
            >
              <span aria-hidden="true">🗂️</span>
              Projects
            </Link>

            {/* Observe nav link — ADR-0121 §5 (FRE-920): resolved bindings + provider table */}
            <Link
              href={sessionId ? `/observe?session=${sessionId}` : '/observe'}
              onClick={() => setIsDrawerOpen(false)}
              className="flex items-center gap-2 px-4 py-2.5 text-sm text-ink-muted hover:text-ink hover:bg-surface border-b border-line/50 transition-colors"
            >
              <span aria-hidden="true">🔍</span>
              Observe
            </Link>

            {/* Observe (Grafana) external link — FRE-1754; hidden when OBSERVE_URL is unset */}
            <ObserveLink onClick={() => setIsDrawerOpen(false)} />

            {/* Settings nav link — FRE-1702: read-only menu of every parameter that changes a turn */}
            <Link
              href={sessionId ? `/settings?session=${sessionId}` : '/settings'}
              onClick={() => setIsDrawerOpen(false)}
              className="flex items-center gap-2 px-4 py-2.5 text-sm text-ink-muted hover:text-ink hover:bg-surface border-b border-line/50 transition-colors"
            >
              <span aria-hidden="true">⚙️</span>
              Settings
            </Link>

            {/* Location consent toggle — FRE-230 (hidden when operator gate off) */}
            <LocationConsent />

            {/* Session list — remounts on each open (fresh fetch) */}
            <SessionList
              currentSessionId={sessionId}
              onSelect={() => setIsDrawerOpen(false)}
            />
          </div>
        </>
      )}

      {/* Header — safe-area top padding. Centred two-line title (FRE-1264):
          session title over turn count. This app's data model has no
          "project" concept (see the sessionTitle state declaration above),
          so turn count — real per-session metadata already fetched here —
          stands in for the ticket's literal "project name" line rather than
          a fabricated field or static branding text. */}
      <header
        className="flex items-center justify-between px-4 border-b border-line bg-bg/80 backdrop-blur-sm flex-shrink-0"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.75rem)', paddingBottom: '0.75rem' }}
      >
        <button
          onClick={() => setIsDrawerOpen(true)}
          aria-label="Open session list"
          className="flex-shrink-0 w-8 h-8 rounded-full flex items-center justify-center text-ink-muted hover:text-ink hover:bg-surface transition-colors"
        >
          {/* Hamburger icon — three horizontal lines */}
          <svg width="16" height="16" viewBox="0 0 18 18" fill="currentColor">
            <rect x="0" y="3" width="18" height="2" rx="1" />
            <rect x="0" y="8" width="18" height="2" rx="1" />
            <rect x="0" y="13" width="18" height="2" rx="1" />
          </svg>
        </button>

        <div
          data-testid="header-title"
          className="flex flex-col items-center min-w-0 px-2"
        >
          <h1 className="text-sm font-semibold text-ink truncate max-w-[55vw]">
            {sessionTitle ?? load.copy?.title ?? (loadFailed ? 'Conversation' : 'New conversation')}
          </h1>
          <span className="inline-flex items-center gap-1 text-xs text-ink-muted">
            {/* FRE-674: the fixed mark, once the first message left (or the conversation exists). */}
            {shownVisibility !== null && !showVisibilityControl && (
              <VisibilityMark value={shownVisibility} />
            )}
            {shownTurnCount !== null && shownTurnCount > 0
              ? `${shownTurnCount} ${shownTurnCount === 1 ? 'turn' : 'turns'}`
              : 'Seshat'}
          </span>
        </div>

        <div className="flex flex-shrink-0 items-center">
          {/* FRE-2011: the facts icon. Its 44 px target reaches into the header padding. */}
          <FactsHeaderIcon />
        {messages.length > 0 ? (
          <button
            onClick={handleNewConversation}
            aria-label="New conversation"
            className="flex-shrink-0 w-8 h-8 rounded-full flex items-center justify-center text-ink-muted hover:text-ink hover:bg-surface transition-colors"
          >
            {/* Plus icon */}
            <svg width="16" height="16" viewBox="0 0 20 20" fill="currentColor">
              <path d="M10 4a.75.75 0 01.75.75v4.5h4.5a.75.75 0 010 1.5h-4.5v4.5a.75.75 0 01-1.5 0v-4.5h-4.5a.75.75 0 010-1.5h4.5v-4.5A.75.75 0 0110 4z" />
            </svg>
          </button>
        ) : (
          // Symmetric spacer so the title stays centred when there's no New button.
          <div className="w-8 h-8 flex-shrink-0" aria-hidden="true" />
        )}
        </div>
      </header>

      <PullSign ref={pullSignRef} />

      {visibility.refusal !== null && <VisibilityRefusalLine stored={visibility.refusal.stored} />}

      {/* FRE-2025: the page shows the copy of this device because the server could not be read. One
          quiet line, outside the list, so that it never moves the text. */}
      {load.line !== null && (
        <p
          role="status"
          data-testid="copy-line"
          className="flex-shrink-0 px-4 py-1.5 text-center text-xs text-ink-muted bg-surface border-b border-line"
        >
          {copyLineText(load.line)}
          {load.line.kind === 'login' && (
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="ml-2 underline underline-offset-2 text-ink"
            >
              Sign in
            </button>
          )}
        </p>
      )}

      {/* FRE-2025: the line after a refresh, for three seconds. */}
      <RefreshNotice notice={notice} />

      {/* Message list */}
      {/* relative: without it, this scroll container is `position: static` while
          its direct parent (this component's root div) is `position: relative` —
          so any `position: absolute` descendant (e.g. the sr-only labels in
          ChatMessage) is contained by that ancestor instead of by this clipped
          scroller, and its static-position offset (based on the message's
          unclipped flow position, which can be thousands of px into a long
          conversation) escapes the clip and pushes the *document* itself into
          overflow even though nothing is visibly out of place (FRE-1266 AC-1). */}
      {/* overflow-x-hidden (FRE-1651): `overflow-y-auto` alone makes the computed
          overflow-x `auto` too, so one wide child scrolled the whole list sideways.
          Wide tables and display math scroll inside their own boxes instead. */}
      <main
        ref={listRef}
        onScroll={handleListScroll}
        onWheel={stampOwnerInput}
        // Only a press on the scrollbar (it has the list itself as target) can scroll the list. A tap
        // on a button in the list, such as the answer to a card, is not scrolling.
        onPointerDown={(e) => {
          if (e.target === e.currentTarget) stampOwnerInput();
        }}
        onTouchStart={() => {
          touchingRef.current = true;
          stampOwnerInput();
        }}
        onTouchEnd={() => {
          touchingRef.current = false;
          stampOwnerInput();
        }}
        onTouchCancel={() => {
          touchingRef.current = false;
          stampOwnerInput();
        }}
        // overflow-anchor: none — Chrome moves the scroll position to keep a card in place when text
        // grows above it. The answered card stands after the answer, so the view would follow the
        // text by itself. The code above decides when the list moves.
        className="relative flex-1 min-h-0 [overflow-anchor:none] [overscroll-behavior-y:contain] overflow-y-auto overflow-x-hidden scrollbar-thin scrollbar-thumb-slate-700 scrollbar-track-transparent"
      >
        {/* FRE-2015: the outline tab. First in the list, so that it sticks below the header and a scroll that starts on it scrolls the list. */}
        <OutlineTab items={outline.items} hidden={isDrawerOpen} onJump={jumpToTurn} />
        {/* FRE-236: reconnecting banner — shown when WS was lost mid-turn */}
        {isReconnecting && (
          <div className="sticky top-0 z-10 px-4 py-2 bg-amber-900/80 backdrop-blur-sm text-amber-200 text-xs text-center border-b border-amber-800/50">
            Reconnecting…
          </div>
        )}
        {isLoadingHistory ? (
          <div className="flex flex-col items-center justify-center h-full text-ink-muted gap-2">
            <p className="text-sm">Loading conversation…</p>
          </div>
        ) : loadFailed ? (
          // FRE-2025: a failed read is not a new conversation. It says what failed and offers a retry.
          <div
            role="alert"
            data-testid="load-failed"
            className="flex flex-col items-center justify-center h-full text-ink-muted gap-3 px-6 text-center"
          >
            <p className="text-sm text-ink">{loadFailedText(load.failure)}</p>
            {load.failure === 'login' ? (
              <button
                type="button"
                onClick={() => window.location.reload()}
                className="px-4 py-1.5 rounded-lg text-sm font-medium border border-line text-ink hover:bg-surface transition-colors"
              >
                Sign in
              </button>
            ) : (
              load.failure !== 'denied' && (
                <button
                  type="button"
                  onClick={load.retry}
                  className="px-4 py-1.5 rounded-lg text-sm font-medium border border-line text-ink hover:bg-surface transition-colors"
                >
                  Try again
                </button>
              )
            )}
          </div>
        ) : messages.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-full text-ink-muted gap-2">
            <p className="text-sm">Ask Seshat anything...</p>
            {/* FRE-674: the choice exists only before the first message of a new conversation. */}
            {showVisibilityControl && (
              <VisibilityControl
                value={visibility.value ?? 'private'}
                onChange={visibility.choose}
              />
            )}
          </div>
        ) : (
          <>
            {messages.map((msg, i) => (
              <ChatMessage
                key={msg.id}
                message={msg}
                sessionId={sessionId}
                // FRE-1953: the live turn shows its tool steps between its notes.
                liveTools={liveNotesMessage && i === messages.length - 1 ? activeTools : undefined}
              />
            ))}
            {isStreaming && (
              // No avatar/role label (FRE-1264 AC-5) — matches ChatMessage's
              // now-chromeless assistant layout.
              <div className="px-4 py-4 flex gap-1">
                <span className="w-1.5 h-1.5 rounded-full bg-ink-muted animate-bounce [animation-delay:0ms]" />
                <span className="w-1.5 h-1.5 rounded-full bg-ink-muted animate-bounce [animation-delay:150ms]" />
                <span className="w-1.5 h-1.5 rounded-full bg-ink-muted animate-bounce [animation-delay:300ms]" />
              </div>
            )}
            {budgetDenied !== null && (
              <div className="px-4 py-3">
                <BudgetDeniedCard error={budgetDenied} />
              </div>
            )}

            {devJob !== null && (
              <div className="px-4 py-3">
                <DevJobCard
                  card={devJob}
                  onBudgetDecision={sendDevJobBudgetDecision}
                  onStop={sendDevJobStop}
                  reconnecting={isReconnecting}
                />
              </div>
            )}

            {classifiedError !== null && (
              <div className="px-4 py-3">
                <ClassifiedErrorCard
                  error={classifiedError}
                  onRetry={
                    lastUserMessage
                      ? () => {
                          dismissClassifiedError();
                          handleSend(lastUserMessage, lastAttachments);
                        }
                      : undefined
                  }
                  onDismiss={dismissClassifiedError}
                />
              </div>
            )}

            {/* Resolved constraint pills (ADR-0076) */}
            {resolvedConstraints.map((r) => (
              <div key={r.request_id} className="px-4 py-1">
                <span className="inline-block rounded-full bg-surface border border-line px-3 py-1 text-xs text-ink-muted">
                  ▶ {resolutionLabel(r.constraint, r.action_id, r.resolution)}
                </span>
              </div>
            ))}

            {/* Active constraint decision card (ADR-0076) */}
            {pendingConstraint && (
              <div className="px-4 py-3">
                {/* FRE-928: key by request_id. With a queue, answering card A advances
                    pendingConstraint straight to card B without passing through null, so
                    React would otherwise reuse the same DecisionCard instance — and its
                    internal one-shot `decidedRef` latch would leave B's buttons dead. */}
                <DecisionCard
                  key={pendingConstraint.request_id}
                  pending={pendingConstraint}
                  onDecide={(actionId, remember) =>
                    sendConstraintDecision(pendingConstraint.request_id, actionId, remember)
                  }
                  builderCandidates={configRoles.artifact_builder?.candidates}
                />
              </div>
            )}

            {/* Cards answered from the phone (FRE-1998 part C) */}
            {phoneAnsweredApprovals.map((a) => (
              <div key={a.request_id} className="px-4 py-1">
                <span className="inline-block rounded-full bg-surface border border-line px-3 py-1 text-xs text-ink-muted">
                  {a.decision === 'deny' ? 'Denied from the phone' : 'Allowed from the phone'}
                </span>
              </div>
            ))}

            {/* Stopped-by-user pill (ADR-0076) */}
            {cancelled && (
              <div className="px-4 py-1">
                <span className="inline-block rounded-full bg-surface border border-line px-3 py-1 text-xs text-ink-muted">
                  ■ Stopped by user
                </span>
              </div>
            )}
          </>
        )}

        {/* Question cards of ask_owner (FRE-1874): answered ones read-only, then the live one. */}
        {answeredQuestions.map((a) => (
          <QuestionCard key={a.request_id} questions={a.questions} answers={a.answers} />
        ))}
        {pendingQuestion !== null && (
          <QuestionCard
            key={pendingQuestion.request_id}
            questions={pendingQuestion.questions}
            expiresAt={pendingQuestion.expires_at}
            late={pendingQuestion.late}
            sendFailed={pendingQuestion.send_failed}
            lateBlocked={lateSendBlocked}
            onExpire={() => setExpiredQuestionId(pendingQuestion.request_id)}
            onSubmit={(answers, late) => {
              // A late message is a new turn: it waits for the same gate as the composer, or it
              // would start a second turn on a session whose turn still runs.
              if (late && lateSendBlocked) return;
              const taken = sendQuestionAnswers(answers, late);
              // The turn ended: a new turn carries the answers.
              if (late && taken) handleSend(formatAnswersAsMessage(answers), []);
            }}
          />
        )}

        {/* HITL interrupt card — light-default + dark: override (same pattern
            as BudgetDeniedCard.tsx) so the translucent amber wash doesn't
            wash out to near-white under a light page background. */}
        {pendingInterrupt && (
          <div className="mx-4 my-4 p-4 rounded-xl border border-amber-300 bg-amber-50 dark:border-amber-700/50 dark:bg-amber-900/20">
            <p className="text-sm font-medium text-amber-900 dark:text-amber-300 mb-1">Approval needed</p>
            <p className="text-sm text-ink mb-3">{pendingInterrupt.context}</p>
            <div className="flex gap-2 flex-wrap">
              {pendingInterrupt.options.map((option) => (
                <button
                  key={option}
                  onClick={() => handleInterruptChoice(option)}
                  className="px-4 py-1.5 rounded-lg text-sm font-medium border transition-colors border-amber-500 text-amber-900 hover:bg-amber-100 dark:border-amber-600 dark:text-amber-300 dark:hover:bg-amber-800/40"
                >
                  {option}
                </button>
              ))}
            </div>
          </div>
        )}

        <QueuedMessages
          items={itemsNotInConversation(queue.items, messages)}
          notice={queue.notice}
          onEdit={queue.edit}
          midturnEnabled={queue.midturnEnabled}
          onSetMode={queue.setMode}
          onDelete={queue.remove}
          onSendDrafts={queue.sendDrafts}
        />
        <div ref={bottomRef} />
        {/* FRE-1995: space below the content, so that a sent message can reach the top. */}
        <div ref={spacerRef} aria-hidden="true" />
        {/* FRE-1995: the way back to the end. It sticks to the bottom edge of the list, with no
            height of its own, so it never covers the composer and takes no room. It shows only
            while the end is out of the view. */}
        {endOutOfView && (
          <div className="sticky bottom-3 z-10 h-0 flex justify-center">
            <button
              type="button"
              onClick={handleScrollToEnd}
              aria-label="Scroll to the end"
              className="-translate-y-full w-10 h-10 rounded-full flex items-center justify-center bg-surface text-ink border border-line shadow-md hover:bg-bg transition-colors"
            >
              <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M10 4v12M4.5 11 10 16.5 15.5 11" />
              </svg>
            </button>
          </div>
        )}
      </main>

      {/* Footer — safe-area bottom padding handled inside ChatInput */}
      {/* FRE-1996: the footer never takes more than 60 percent of the screen. The live surfaces
          above the composer scroll inside their own box when they are taller; the composer stays
          in view, and its pop-ups are not clipped. */}
      <footer className="flex max-h-[60%] flex-shrink-0 flex-col">
        <div className="min-h-0 overflow-y-auto overflow-x-hidden">
        {/* Persistent turn-status bar, co-located with the input controls.
            Stays visible after streaming ends (shows the last turn's metrics);
            self-hides only until the first turn produces a turn_status. */}
        <TurnStatusBar status={turnStatus} />
        {/* ADR-0123 §7 (FRE-937): once the current turn has collapsed into its
            transcript summary, the live footer surfaces stop rendering — not
            gated on isStreaming, since INTERRUPT also clears it mid-turn while
            a human-wait phase must keep showing. */}
        {!isTurnCollapsed(messages) && (
          <>
            <ThinkingLine text={isStreaming ? thinking : ''} />
            <PhaseIndicator phases={phases} />
            {/* FRE-1953: a live turn with notes shows its tool steps between the notes. */}
            {!liveNotesMessage && <ToolIndicator tools={activeTools} />}
          </>
        )}
        </div>
        {/* FRE-2010: "Check this" shows while text of an answer is selected. */}
        <CheckThis />
        <ChatInput
          onSend={handleSend}
          // Block Send only while a decision is pending; streaming shows Stop,
          // and the textarea stays writable so the user can compose ahead (FRE-421).
          // The effort level also gates Send until the session GET answers, so a send never
          // carries Standard for a session that holds another level (ADR-0157 D2).
          disabled={
            pendingInterrupt !== null ||
            pendingApproval !== null ||
            (pendingQuestion !== null &&
              !pendingQuestion.late &&
              expiredQuestionId !== pendingQuestion.request_id) ||
            !effort.ready ||
            !visibility.ready ||
            // FRE-2025: no send while the page shows a copy or an error. The text that the owner
            // typed stays in the composer: it is never cleared by this.
            load.line !== null ||
            loadFailed
          }
          placeholder={load.line !== null || loadFailed ? 'Sending is off until the server answers.' : undefined}
          isStreaming={isStreaming}
          onStop={sendUserCancel}
          onQueue={queue.enabled ? handleQueue : undefined}
          restore={restored}
          candidates={modelCandidates}
          selectedModelKey={selectedModelKey}
          modelHydrated={configHydrated || pendingSelection !== null}
          onModelChange={handleModelChange}
          effort={{
            level: effort.level,
            levelModes: effortLevels,
            declaredModes: selectedModel?.modes,
            error: effort.error,
            onSelect: effort.change,
          }}
        />
      </footer>
    </div>
    </FactsContext.Provider>
  );
}
