/**
 * FactsView — the Facts page (FRE-2011).
 *
 * `/facts?session=<id>` shows the facts of one conversation. `/facts` shows the open items of all
 * conversations of the user. Open items are cards with "Seshat wrote" and "What the sources say".
 * A decided item is one line with Undo. Items that are unclear or without a source, and confirmed ones,
 * are two short lists, folded.
 *
 * With the server switch off (404) the page says that the facts check is off. One line at the top says that
 * this is a help, not a verdict. Everything from the server is rendered as text.
 */

'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';

import { getSession, listSessions } from '@/lib/agui-client';
import { formatSavedAt } from '@/lib/copy-session';
import {
  FactsApiError,
  STATUS_TEXT,
  checkedAt,
  decideItem,
  getOpenFacts,
  getSessionFacts,
  iconState,
  lastCheck,
  needsReview,
  runStopText,
  setLookup,
  startConversationCheck,
} from '@/lib/facts';
import type { FactCheck, FactDecision, FactItem, Lookup, RunProgress, SessionFacts, Unchecked } from '@/lib/facts';
import { FactCard } from './FactCard';

/** An item with the conversation it belongs to (known in the list of all conversations). */
interface Row {
  item: FactItem;
  sessionId: string | null;
  sessionTitle: string | null;
}

type Load =
  | { phase: 'loading' }
  | { phase: 'off' }
  | { phase: 'failed' }
  | {
      phase: 'loaded';
      rows: Row[];
      paused: string | null;
      lookup: Lookup | null;
      neverChecked: boolean;
      /** FRE-2017: the answers without a finished check, and the run in progress. Null in the list of all. */
      unchecked: Unchecked | null;
      run: RunProgress | null;
      /** The status of the last check of the conversation and its time. Null in the list of all. */
      last: { text: string; at: number | null } | null;
      /** FRE-2031: "3 of 9 facts" while the rounds go, or after a stop in the middle. Null when no round waits. */
      progress: { text: string; running: boolean } | null;
    };

/** How often the page asks again while a run of "Check this conversation" goes, in milliseconds. */
const RUN_POLL_MS = 3_000;

function lastStatus(checks: readonly FactCheck[]): { text: string; at: number | null } {
  const state = iconState(checks);
  const last = lastCheck(checks);
  const text = state.kind === 'open' ? 'Facts checked' : STATUS_TEXT[state.kind];
  return { text, at: last === undefined ? null : checkedAt(last) };
}

function progressOf(checks: readonly FactCheck[]): { text: string; running: boolean } | null {
  const waiting = checks.filter((c) => c.pending > 0 && (c.state === 'running' || c.state === 'failed'));
  if (waiting.length === 0) return null;
  const done = waiting.reduce((n, c) => n + c.items.length, 0);
  const total = waiting.reduce((n, c) => n + c.items.length + c.pending, 0);
  const running = waiting.some((c) => c.state === 'running');
  return { text: `${done} of ${total} facts checked${running ? '' : '. The check stopped before the end'}.`, running };
}

function loadedFrom(facts: SessionFacts, sessionId: string): Load {
  return {
    phase: 'loaded',
    rows: facts.checks.flatMap((c) => c.items.map((item) => ({ item, sessionId, sessionTitle: null }))),
    paused: facts.paused,
    lookup: facts.lookup,
    // A check with no item (nothing to check) is not a check that the person sees.
    neverChecked: facts.checks.every((c) => c.items.length === 0),
    unchecked: facts.unchecked,
    run: facts.run,
    last: lastStatus(facts.checks),
    progress: progressOf(facts.checks),
  };
}

export const HELP_LINE = 'This is a help. Please review important facts yourself.';

function toReview(rows: readonly Row[]): number {
  return rows.filter((r) => needsReview(r.item)).length;
}

export function FactsView() {
  const params = useSearchParams();
  const sessionId = params.get('session');
  const [load, setLoad] = useState<Load>({ phase: 'loading' });
  const [title, setTitle] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoad({ phase: 'loading' });
    const fail = (err: unknown) => {
      if (cancelled) return;
      setLoad(err instanceof FactsApiError && err.status === 404 ? { phase: 'off' } : { phase: 'failed' });
    };
    if (sessionId) {
      getSessionFacts(sessionId)
        .then((facts) => {
          if (cancelled) return;
          if (!facts.enabled) {
            setLoad({ phase: 'off' });
            return;
          }
          setLoad(loadedFrom(facts, sessionId));
        })
        .catch(fail);
      getSession(sessionId)
        .then((s) => {
          if (!cancelled && s !== null) setTitle(s.session_label ?? s.title ?? null);
        })
        .catch(() => {
          // The title is a nicety.
        });
    } else {
      setTitle(null);
      // The open route has no titles. One list of recent conversations gives them.
      Promise.all([getOpenFacts(), listSessions(50).catch(() => [])])
        .then(([open, sessions]) => {
          if (cancelled) return;
          if (!open.enabled) {
            setLoad({ phase: 'off' });
            return;
          }
          const titles = new Map(sessions.map((x) => [x.session_id, x.session_label ?? x.title ?? null]));
          const rows = open.sessions.flatMap((sess) =>
            sess.checks.flatMap((c) =>
              c.items.map((item) => ({
                item,
                sessionId: sess.session_id,
                sessionTitle: titles.get(sess.session_id) ?? null,
              })),
            ),
          );
          setLoad({ phase: 'loaded', rows, paused: null, lookup: null, neverChecked: false, unchecked: null, run: null, last: null, progress: null });
        })
        .catch(fail);
    }
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  // While a run goes, ask again every few seconds: the progress and the new results appear without a reload.
  const running = load.phase === 'loaded' && (load.run?.active === true || load.progress?.running === true);
  const refresh = useCallback(() => {
    if (!sessionId) return Promise.resolve();
    return getSessionFacts(sessionId)
      .then((facts) => setLoad(facts.enabled ? loadedFrom(facts, sessionId) : { phase: 'off' }))
      .catch(() => {
        // The next poll tries again; what the person sees stays.
      });
  }, [sessionId]);
  useEffect(() => {
    if (!running) return;
    const timer = setTimeout(() => void refresh(), RUN_POLL_MS);
    return () => clearTimeout(timer);
  }, [running, load, refresh]);

  const handleDecide = useCallback(async (item: FactItem, decision: FactDecision, correction?: string) => {
    const updated = await decideItem(item.id, decision, correction);
    setLoad((prev) =>
      prev.phase === 'loaded'
        ? { ...prev, rows: prev.rows.map((r) => (r.item.id === updated.id ? { ...r, item: updated } : r)) }
        : prev,
    );
  }, []);

  const backHref = sessionId ? `/c/${encodeURIComponent(sessionId)}` : '/';

  return (
    <div className="flex min-h-full flex-col bg-bg text-ink">
      <header
        className="flex flex-shrink-0 items-center gap-2 border-b border-line bg-bg/80 px-2 backdrop-blur-sm"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.5rem)', paddingBottom: '0.5rem' }}
      >
        <Link
          href={backHref}
          aria-label={sessionId ? 'Back to the conversation' : 'Back to the conversations'}
          className="flex h-11 w-11 flex-shrink-0 items-center justify-center text-ink"
        >
          <svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M12.5 4l-6 6 6 6" />
          </svg>
        </Link>
        <div className="flex min-w-0 flex-1 flex-col items-center">
          <h1 className="text-[15px] font-semibold leading-5">Facts</h1>
          <span className="max-w-full truncate text-[13px] text-ink-muted">
            {sessionId ? (title ?? 'This conversation') : 'All conversations'}
          </span>
        </div>
        <div className="w-11 flex-shrink-0" aria-hidden="true" />
      </header>

      <div className="flex-1 space-y-3 px-3.5 pb-7 pt-3.5">
        <p data-testid="facts-help" className="text-[15px] leading-[21px] text-ink-muted">
          {HELP_LINE}
        </p>
        {load.phase === 'loading' && <p className="text-sm text-ink-muted">Loading…</p>}
        {load.phase === 'failed' && (
          <p role="alert" className="text-sm text-ink">
            Could not load the facts. Reload the page to try again.
          </p>
        )}
        {load.phase === 'off' && <p className="text-sm text-ink-muted">The facts check is off.</p>}
        {load.phase === 'loaded' && (
          <>
            {load.last !== null && (
              <p data-testid="facts-last" className="text-xs text-ink-muted">
                {load.last.text}
                {load.last.at !== null && `. Last check ${formatSavedAt(load.last.at)}.`}
              </p>
            )}
            {load.progress !== null && (
              <p data-testid="facts-progress" className="text-sm text-ink-muted">
                {load.progress.text}
              </p>
            )}
            {load.neverChecked && load.lookup === 'on_demand' && <AutoCheckOffer />}
            {sessionId && (
              <ConversationCheck
                sessionId={sessionId}
                lookup={load.lookup}
                unchecked={load.unchecked}
                run={load.run}
                paused={load.paused}
                onChanged={refresh}
              />
            )}
            <Loaded rows={load.rows} paused={load.paused} onDecide={handleDecide} all={!sessionId} />
          </>
        )}
      </div>
    </div>
  );
}

function dollars(usd: number): string {
  return `$${usd.toFixed(2)}`;
}

/**
 * FRE-2017: the one button of the page. Before the start it says how many answers have no check and the most
 * that checking them can cost (both from the server). During the run it says how many are checked. When the
 * limit of the day stopped the run it says so, and the button waits for the next day.
 */
function ConversationCheck({
  sessionId,
  lookup,
  unchecked,
  run,
  paused,
  onChanged,
}: {
  sessionId: string;
  lookup: Lookup | null;
  unchecked: Unchecked | null;
  run: RunProgress | null;
  paused: string | null;
  onChanged: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (unchecked === null) return null;
  if (lookup === 'off') {
    return unchecked.count === 0 ? null : (
      <p data-testid="facts-run" className="text-[15px] leading-[21px] text-ink-muted">
        The facts check is off. Turn it on in the settings to check this conversation.
      </p>
    );
  }
  const going = run?.active === true;
  if (!going && unchecked.count === 0 && error === null) return null;
  const n = unchecked.count;
  const answers = (k: number) => `${k} ${k === 1 ? 'answer' : 'answers'}`;
  const limit = paused !== null && !going;
  // The banner above says it when the limit of the day is the reason.
  const stop = going || limit ? null : runStopText(run?.stopped ?? null);

  const start = () => {
    setBusy(true);
    setError(null);
    startConversationCheck(sessionId)
      .then(() => onChanged())
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : 'Could not start. Try again.');
        void onChanged();
      })
      .finally(() => setBusy(false));
  };

  return (
    <div data-testid="facts-run" className="space-y-2 rounded-[14px] border border-line bg-surface p-3.5">
      {going && run !== null ? (
        <p role="status" className="text-[15px] leading-[21px] text-ink">
          {run.done} of {answers(run.total)} checked. You can leave this page.
        </p>
      ) : (stop !== null || limit) && n > 0 ? (
        <p className="text-[15px] leading-[21px] text-ink">
          {stop !== null && `${stop} `}
          {answers(n)} {n === 1 ? 'is' : 'are'} still unchecked.
          {limit ? ' Tap again tomorrow.' : ' Tap again to go on.'}
        </p>
      ) : (
        n > 0 && (
          <p className="text-[15px] leading-[21px] text-ink">
            {answers(n)} {n === 1 ? 'has' : 'have'} no check. It costs at most {dollars(unchecked.maxUsd)}.
          </p>
        )
      )}
      {!going && (
        <button
          type="button"
          disabled={busy || limit || n === 0}
          onClick={start}
          className="min-h-[44px] w-full rounded-[10px] bg-accent px-3 text-[15px] font-semibold text-bg hover:bg-accent-hover disabled:opacity-50"
        >
          Check this conversation
        </button>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-bad">
          {error}
        </p>
      )}
    </div>
  );
}

/** One line and a button when the setting is "only when I ask" and nothing was ever checked here. */
function AutoCheckOffer() {
  const [state, setState] = useState<'offer' | 'busy' | 'done'>('offer');
  const [error, setError] = useState<string | null>(null);
  if (state === 'done') {
    return (
      <p data-testid="facts-auto-done" className="text-[15px] text-ink">
        Seshat now checks new answers by itself.
      </p>
    );
  }
  return (
    <div data-testid="facts-auto-offer" className="space-y-2 rounded-[14px] border border-line bg-surface p-3.5">
      <p className="text-[15px] leading-[21px] text-ink">
        Nothing was checked here. Seshat checks answers only when you ask.
      </p>
      <button
        type="button"
        disabled={state === 'busy'}
        onClick={() => {
          setState('busy');
          setError(null);
          setLookup('on')
            .then(() => setState('done'))
            .catch((err: unknown) => {
              setState('offer');
              setError(err instanceof Error ? err.message : 'Could not save. Try again.');
            });
        }}
        className="min-h-[44px] w-full rounded-[10px] bg-accent px-3 text-[15px] font-semibold text-bg hover:bg-accent-hover disabled:opacity-50"
      >
        Check answers automatically
      </button>
      {error !== null && (
        <p role="alert" className="text-sm text-bad">
          {error}
        </p>
      )}
    </div>
  );
}

function Loaded({
  rows,
  paused,
  onDecide,
  all,
}: {
  rows: Row[];
  paused: string | null;
  onDecide: (item: FactItem, decision: FactDecision, correction?: string) => Promise<void>;
  all: boolean;
}) {
  const cards = rows.filter((r) => r.item.verdict === 'wrong' || r.item.verdict === 'values_differ');
  const unsure = rows.filter((r) => r.item.verdict === 'unclear' || r.item.verdict === 'no_source');
  const confirmed = rows.filter((r) => r.item.verdict === 'confirmed');
  const open = toReview(cards);

  return (
    <>
      {paused !== null && (
        <p data-testid="facts-paused" className="rounded-[10px] border border-line bg-warn-bg px-3 py-2 text-sm text-warn">
          {paused}
        </p>
      )}
      {rows.length === 0 ? (
        <p className="text-[15px] text-ink">Nothing to review.</p>
      ) : (
        <p data-testid="facts-summary" className={`text-[15px] leading-[21px] ${open === 0 ? 'font-semibold text-ok' : 'text-ink-muted'}`}>
          {open === 0
            ? 'Nothing left to review.'
            : `${open} to review.`}
          {confirmed.length > 0 &&
            ` ${confirmed.length} other ${confirmed.length === 1 ? 'fact is' : 'facts are'} confirmed.`}
        </p>
      )}
      {cards.map((r) => (
        <FactCard
          key={r.item.id}
          item={r.item}
          onDecide={onDecide}
          where={
            all && r.sessionId !== null ? (
              <Link href={`/c/${encodeURIComponent(r.sessionId)}`} className="block text-[13px] text-accent underline underline-offset-2">
                {r.sessionTitle ?? 'Open the conversation'}
              </Link>
            ) : null
          }
        />
      ))}
      {unsure.length > 0 && (
        <details data-testid="facts-unsure" className="rounded-[14px] border border-line bg-surface">
          <summary className="min-h-[44px] cursor-pointer list-none px-3.5 py-3 text-[15px] font-semibold text-ink">
            Not clear, or no source ({unsure.length})
          </summary>
          <ul className="space-y-2 border-t border-line px-3.5 py-3 text-sm">
            {unsure.map((r) => (
              <li key={r.item.id} className="break-words">
                <span className="text-ink">{r.item.statement}</span>{' '}
                <span className="text-ink-muted">
                  {r.item.verdict === 'no_source' ? '(no source found)' : '(sources are not clear)'}
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
      {confirmed.length > 0 && (
        <details data-testid="facts-confirmed" className="rounded-[14px] border border-line bg-surface">
          <summary className="min-h-[44px] cursor-pointer list-none px-3.5 py-3 text-[15px] font-semibold text-ink">
            Confirmed ({confirmed.length})
          </summary>
          <ul className="space-y-2 border-t border-line px-3.5 py-3 text-sm">
            {confirmed.map((r) => (
              <li key={r.item.id} className="break-words text-ink">
                {r.item.statement}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}
