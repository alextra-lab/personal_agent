'use client';

import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useRouter } from 'next/navigation';

import { listSessions } from '@/lib/agui-client';
import type { SessionSummary } from '@/lib/agui-client';
import { VisibilityIcon } from './ConversationVisibility';
import { getSessionSeenAt, markSessionSeen, sessionStateOf } from '@/lib/session-seen';
import type { SessionState } from '@/lib/session-seen';
import { OutlinesNavLink } from './OutlinesNavLink';
import { FactsNavLink } from './FactsNavLink';
import { WarnGlyph } from './FactIcons';
import { getOpenFacts } from '@/lib/facts';
import type { OpenFacts } from '@/lib/facts';

interface SessionListProps {
  currentSessionId?: string;
  /** Called after the user selects a session (so the parent can close the drawer). */
  onSelect: () => void;
}

function formatRelativeTime(isoString: string): string {
  const diff = Date.now() - new Date(isoString).getTime();
  const minutes = Math.floor(diff / 60_000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

/** Sessions listed when the search box is empty. */
const RECENT_LIMIT = 20;
/** Sessions listed for a search (FRE-1746). */
const SEARCH_LIMIT = 50;
/** Pause in typing, in milliseconds, before a search request goes out. */
const SEARCH_DEBOUNCE_MS = 300;
/** How often the open list asks again (FRE-1998 part C). */
const POLL_MS = 20_000;
/** The shortest time between two requests of the list, whatever starts them. */
const MIN_GAP_MS = 15_000;

/** The label and colour of each state a conversation can show. */
const STATE_LABELS: Record<SessionState, { text: string; className: string }> = {
  waits: { text: 'Waits for you', className: 'text-amber-500' },
  works: { text: 'Works', className: 'text-sky-400' },
  new_answer: { text: 'New answer', className: 'text-accent' },
};

export function SessionList({ currentSessionId, onSelect }: SessionListProps) {
  const router = useRouter();
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const term = query.trim();
  const lastFetchAt = useRef(0);
  // FRE-2011: open facts of all conversations. Null while unknown or when the server switch is off.
  const [openFacts, setOpenFacts] = useState<OpenFacts | null>(null);
  useEffect(() => {
    let cancelled = false;
    getOpenFacts()
      .then((open) => {
        if (!cancelled) setOpenFacts(open.enabled ? open : null);
      })
      .catch(() => {
        // No entry and no marks when the answer fails.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Runs on open (parent re-mounts when drawer opens) and again when the search text changes.
  // An empty box lists the recent sessions at once. Search text waits for a pause in typing.
  // The cleanup drops every update of a request that a newer one replaced.
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);

    const load = () => {
      lastFetchAt.current = Date.now();
      return (term ? listSessions(SEARCH_LIMIT, term) : listSessions(RECENT_LIMIT))
        .then((data) => {
          if (!cancelled) setSessions(data);
        })
        .catch(() => {
          if (!cancelled) setError('Could not load sessions.');
        })
        .finally(() => {
          if (!cancelled) setLoading(false);
        });
    };

    const timer = term ? setTimeout(load, SEARCH_DEBOUNCE_MS) : undefined;
    if (!term) void load();

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [term]);

  // FRE-1998 part C: the list asks again every 20 s, only while it is on screen (it unmounts when
  // the drawer closes) and the page is visible, and never twice within 15 s. A refresh is silent:
  // it neither shows "Loading…" nor an error, and a failed one keeps the list as it was.
  useEffect(() => {
    let cancelled = false;
    const refresh = () => {
      if (document.visibilityState !== 'visible') return;
      if (Date.now() - lastFetchAt.current < MIN_GAP_MS) return;
      lastFetchAt.current = Date.now();
      (term ? listSessions(SEARCH_LIMIT, term) : listSessions(RECENT_LIMIT))
        .then((data) => {
          if (!cancelled) setSessions(data);
        })
        .catch(() => {
          // Keep the list that the owner sees.
        });
    };
    const timer = setInterval(refresh, POLL_MS);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      cancelled = true;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [term]);

  // The open conversation is on screen, so it counts as seen at each load.
  useEffect(() => {
    if (currentSessionId) markSessionSeen(currentSessionId);
  }, [currentSessionId, sessions]);

  const handleSelect = (sessionId: string) => {
    markSessionSeen(sessionId);
    router.push(`/c/${sessionId}`);
    onSelect();
  };

  let results: ReactNode;
  if (loading) {
    results = (
      <div className="flex items-center justify-center h-32 text-ink-muted text-sm">
        Loading…
      </div>
    );
  } else if (error) {
    results = (
      <div className="flex items-center justify-center h-32 text-red-400 text-sm">
        {error}
      </div>
    );
  } else if (sessions.length === 0) {
    results = (
      <div className="flex items-center justify-center h-32 text-ink-muted text-sm">
        {term ? `No conversations match “${term}”.` : 'No prior conversations.'}
      </div>
    );
  } else {
    results = (
      <ul className="overflow-y-auto flex-1">
        {sessions.map((s) => {
          const isActive = s.session_id === currentSessionId;
          // The open conversation is read by definition: only a card or a turn is news for it.
          const state = sessionStateOf(
            isActive ? { activity: s.activity } : s,
            getSessionSeenAt(s.session_id),
          );
          return (
            <li key={s.session_id}>
              <button
                onClick={() => handleSelect(s.session_id)}
                className={[
                  'relative block w-full text-left px-4 py-3 border-b border-line hover:bg-surface transition-colors',
                  isActive ? 'bg-surface' : '',
                  openFacts?.counts[s.session_id] ? 'pr-16' : '',
                ].join(' ')}
              >
                {/* FRE-2011: a red mark with the number of open facts. No green here: the list stays calm. */}
                {openFacts?.counts[s.session_id] ? (
                  <span
                    data-testid="session-facts-mark"
                    aria-label={`${openFacts.counts[s.session_id]} facts to review`}
                    className="absolute right-4 top-3 inline-flex items-center gap-1 text-sm font-bold text-bad"
                  >
                    <WarnGlyph size={16} />
                    {openFacts.counts[s.session_id]}
                  </span>
                ) : null}
                <p className={['text-sm font-medium truncate', isActive ? 'text-ink' : 'text-ink-muted'].join(' ')}>
                  {s.session_label ?? s.title ?? '(empty session)'}
                  {/* FRE-674: the group sign shows for Group only; Private is the default. */}
                  {s.visibility === 'group' && (
                    <span
                      role="img"
                      aria-label="Group conversation"
                      title="Group conversation"
                      data-testid="session-group-sign"
                      className="ml-1.5 inline-flex align-middle text-ink-muted"
                    >
                      <VisibilityIcon value="group" size={12} />
                    </span>
                  )}
                  {s.channel === 'EVAL' && (
                    <span className="ml-1.5 text-[10px] font-mono text-sky-400/70 border border-sky-400/30 rounded px-1">
                      EVAL
                    </span>
                  )}
                </p>
                <p className="text-xs text-ink-muted mt-0.5">
                  {formatRelativeTime(s.last_active_at)} · {s.turn_count ?? 0} {(s.turn_count ?? 0) === 1 ? 'turn' : 'turns'}
                  {state && (
                    <span
                      data-testid="session-state"
                      className={['ml-2 font-medium', STATE_LABELS[state].className].join(' ')}
                    >
                      {STATE_LABELS[state].text}
                    </span>
                  )}
                </p>
                {s.session_digest && (
                  <p className="text-xs text-ink-muted mt-1 line-clamp-3">
                    {s.session_digest}
                  </p>
                )}
              </button>
            </li>
          );
        })}
        </ul>
    );
  }

  // The search box sits outside every state branch, so it stays mounted (and focused) while
  // results load.
  return (
    <div className="flex flex-col flex-1 min-h-0">
      {/* FRE-2004: the Outlines link sits here, not in the drawer of StreamingChat, which FRE-674 changes. */}
      <OutlinesNavLink onNavigate={onSelect} />
      <FactsNavLink open={openFacts} onNavigate={onSelect} />
      <div className="px-4 py-2 border-b border-line">
        <input
          type="search"
          aria-label="Search conversations"
          placeholder="Search conversations"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          className="w-full rounded-md border border-line bg-surface px-3 py-1.5 text-base text-ink placeholder:text-ink-muted focus:outline-none focus:ring-1 focus:ring-line"
        />
      </div>
      {results}
    </div>
  );
}
