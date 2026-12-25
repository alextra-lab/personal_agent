/**
 * OutlineView — one living outline, for the /outlines/{id} route (FRE-2004, stage 2).
 *
 * Two parts, in tabs. "Outline" shows the sections, which open and close, and the entries with their date and
 * marks ("To check", "Retired"). A tap on an entry opens it: details, Edit, History and Retire. "Open" shows the
 * open contradictions, with both statements side by side and a button for the one that is right, and the open
 * questions, each with a field for the answer. "Add entry" and "Export" are always on the screen.
 *
 * The page keeps the outline in memory only. It writes nothing to localStorage, sessionStorage, IndexedDB or
 * the Cache API, and the service worker does not touch `/api/`.
 *
 * A group outline of another person is read-only: no Add, Edit, Retire, Undo or answer.
 */

'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';

import {
  entriesBySection,
  exportFileName,
  fetchMarkdownExport,
  firstRefusal,
  getOutline,
  answerPossibleOp,
  openContradictions,
  possiblePairs,
  openQuestions,
  saveTextFile,
  sendOps,
  settleOps,
  whenLabel,
} from '@/lib/outlines';
import type { OutlineEntry, WholeOutline } from '@/lib/outlines';
import { OutlineEntryEditor } from './OutlineEntryEditor';
import type { EditorTarget } from './OutlineEntryEditor';
import { OutlineHistory } from './OutlineHistory';

type Tab = 'outline' | 'open';
type LoadState = { phase: 'loading' } | { phase: 'failed'; message: string } | { phase: 'loaded'; whole: WholeOutline };

const BUTTON =
  'min-h-[44px] rounded-lg border border-line px-4 text-sm font-semibold text-ink hover:bg-line/40 disabled:opacity-50';

function Chip({ children, tone = 'plain' }: { children: React.ReactNode; tone?: 'plain' | 'warn' }) {
  return (
    <span
      className={[
        'flex-shrink-0 rounded px-1.5 py-0.5 text-[11px] font-medium',
        tone === 'warn' ? 'bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200' : 'bg-line text-ink-muted',
      ].join(' ')}
    >
      {children}
    </span>
  );
}

/** The one entry row: a button that opens the details. */
function EntryRow({
  entry,
  open,
  canChange,
  onToggle,
  onEdit,
  onHistory,
  onRetire,
}: {
  entry: OutlineEntry;
  open: boolean;
  canChange: boolean;
  onToggle: () => void;
  onEdit: () => void;
  onHistory: () => void;
  onRetire: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const when = whenLabel(entry);
  return (
    <li className={entry.state === 'retired' ? 'opacity-70' : ''}>
      <button
        type="button"
        aria-expanded={open}
        onClick={onToggle}
        className="flex w-full min-h-[56px] items-start gap-2 px-4 py-2.5 text-left hover:bg-line/40"
      >
        <div className="min-w-0 flex-1">
          <div className="text-sm font-medium text-ink break-words">{entry.title}</div>
          <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
            {when && <span className="text-xs text-ink-muted break-words">{when}</span>}
            {entry.certainty === 'to_check' && <Chip tone="warn">To check</Chip>}
            {entry.state === 'retired' && <Chip>Retired</Chip>}
          </div>
        </div>
        <span className="mt-1 text-ink-muted" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open && (
        <div className="px-4 pb-3 text-sm" data-testid={`entry-${entry.n}`}>
          {entry.text && <p className="whitespace-pre-wrap break-words text-ink">{entry.text}</p>}
          {(entry.people.length > 0 || entry.places.length > 0) && (
            <p className="mt-1 text-xs text-ink-muted break-words">
              {[...entry.people, ...entry.places].join(' · ')}
            </p>
          )}
          <p className="mt-1 text-[11px] text-ink-muted">
            #{entry.n} · version {entry.version}
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            {canChange && entry.state === 'active' && (
              <button type="button" onClick={onEdit} className={BUTTON}>
                Edit
              </button>
            )}
            <button type="button" onClick={onHistory} className={BUTTON}>
              History
            </button>
            {canChange && entry.state === 'active' && !confirming && (
              <button type="button" onClick={() => setConfirming(true)} className={BUTTON}>
                Retire
              </button>
            )}
          </div>
          {confirming && (
            <div role="alertdialog" aria-label="Retire this entry?" className="mt-2 rounded-lg border border-line bg-surface p-3">
              <p className="text-sm text-ink">Retire this entry? It stays readable, and you can undo it.</p>
              <div className="mt-2 flex gap-2">
                <button
                  type="button"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      await onRetire();
                    } finally {
                      setBusy(false);
                      setConfirming(false);
                    }
                  }}
                  className="min-h-[44px] flex-1 rounded-lg bg-accent px-4 text-sm font-semibold text-white disabled:opacity-50"
                >
                  Retire
                </button>
                <button type="button" onClick={() => setConfirming(false)} className={`${BUTTON} flex-1`}>
                  Keep it
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </li>
  );
}

/** One side of a contradiction. */
function Side({
  entry,
  label,
  canChange,
  onKeep,
  onEdit,
}: {
  entry: OutlineEntry | undefined;
  label: string;
  canChange: boolean;
  onKeep: () => void;
  onEdit: () => void;
}) {
  if (!entry) return <div className="rounded-lg border border-line p-2 text-xs text-ink-muted">{label}: not found</div>;
  const when = whenLabel(entry);
  return (
    <div data-testid={`side-${entry.n}`} className="flex min-w-0 flex-col rounded-lg border border-line bg-surface p-2">
      <div className="text-[11px] font-semibold uppercase tracking-wide text-ink-muted">
        {label} · #{entry.n}
      </div>
      <div className="mt-1 text-sm font-medium text-ink break-words">{entry.title}</div>
      {when && <div className="text-xs text-ink-muted break-words">{when}</div>}
      {entry.text && <div className="mt-1 text-xs text-ink whitespace-pre-wrap break-words">{entry.text}</div>}
      {entry.state !== 'active' && <div className="mt-1 text-xs text-ink-muted">Retired</div>}
      {canChange && entry.state === 'active' && (
        <div className="mt-auto flex flex-col gap-2 pt-2">
          <button
            type="button"
            onClick={onKeep}
            className="min-h-[44px] rounded-lg bg-accent px-2 text-sm font-semibold text-white"
          >
            This one is right
          </button>
          <button type="button" onClick={onEdit} className={BUTTON}>
            Edit
          </button>
        </div>
      )}
    </div>
  );
}

/** The outline page. */
export function OutlineView({ outlineId }: { outlineId: string }) {
  const [state, setState] = useState<LoadState>({ phase: 'loading' });
  const [tab, setTab] = useState<Tab>('outline');
  const [openSections, setOpenSections] = useState<ReadonlySet<string> | null>(null);
  const [openEntries, setOpenEntries] = useState<ReadonlySet<number>>(new Set());
  const [showRetired, setShowRetired] = useState(false);
  const [editor, setEditor] = useState<EditorTarget | null>(null);
  const [history, setHistory] = useState<OutlineEntry | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [settleNote, setSettleNote] = useState<Readonly<Record<number, string>>>({});
  const [answers, setAnswers] = useState<Readonly<Record<number, string>>>({});

  const reload = useCallback(async () => {
    try {
      const whole = await getOutline(outlineId);
      setState({ phase: 'loaded', whole });
    } catch (err) {
      setState((prev) =>
        prev.phase === 'loaded'
          ? prev
          : { phase: 'failed', message: err instanceof Error ? err.message : 'Could not load the outline.' },
      );
    }
  }, [outlineId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const whole = state.phase === 'loaded' ? state.whole : null;
  const canChange = whole?.outline.mine ?? false;
  const groups = useMemo(() => (whole ? entriesBySection(whole, showRetired) : []), [whole, showRetired]);
  const contradictions = useMemo(() => (whole ? openContradictions(whole) : []), [whole]);
  const questions = useMemo(() => (whole ? openQuestions(whole) : []), [whole]);
  const possible = useMemo(() => (whole ? possiblePairs(whole) : []), [whole]);
  const byNumber = useMemo(() => new Map((whole?.entries ?? []).map((e) => [e.n, e])), [whole]);

  // `null` means the default: only the first section is open.
  const isSectionOpen = (section: string, index: number): boolean =>
    openSections === null ? index === 0 : openSections.has(section);

  const toggleSection = (section: string) => {
    const next = new Set(openSections ?? groups.slice(0, 1).map((g) => g.section));
    if (next.has(section)) next.delete(section);
    else next.add(section);
    setOpenSections(next);
  };

  const setAllSections = (open: boolean) => setOpenSections(open ? new Set(groups.map((g) => g.section)) : new Set());

  const toggleEntry = (n: number) =>
    setOpenEntries((prev) => {
      const next = new Set(prev);
      if (next.has(n)) next.delete(n);
      else next.add(n);
      return next;
    });

  /** Send operations, show a refusal as a notice, and reload. */
  const apply = async (ops: Parameters<typeof sendOps>[1], refusedText: string): Promise<boolean> => {
    setNotice(null);
    try {
      const response = await sendOps(outlineId, ops);
      const refusal = firstRefusal(response);
      if (refusal) {
        setNotice(refusal.code === 'stale_version' ? refusedText : refusal.message);
        await reload();
        return false;
      }
      await reload();
      return true;
    } catch (err) {
      setNotice(err instanceof Error ? err.message : 'Could not save.');
      return false;
    }
  };

  const exportMarkdown = async () => {
    if (!whole || exporting) return;
    setExporting(true);
    setNotice(null);
    try {
      saveTextFile(await fetchMarkdownExport(outlineId), exportFileName(whole.outline.title));
    } catch {
      setNotice('The export failed.');
    } finally {
      setExporting(false);
    }
  };

  const settle = (contradiction: OutlineEntry, keep: OutlineEntry, wrong: OutlineEntry | undefined) => {
    const ops = settleOps(contradiction, keep, wrong ?? { n: 0, version: 0 }, settleNote[contradiction.n] ?? '');
    const send = wrong && wrong.state === 'active' ? ops : ops.slice(0, 1);
    return apply(send, 'One of the entries changed meanwhile. Read the new words, then choose again.');
  };

  const openCount = contradictions.length + possible.length + questions.length;

  return (
    <div className="flex min-h-full flex-col bg-bg text-ink">
      <header
        className="flex flex-shrink-0 items-center gap-3 border-b border-line bg-bg/80 px-4 backdrop-blur-sm"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.5rem)', paddingBottom: '0.5rem' }}
      >
        <Link
          href="/outlines"
          className="flex min-h-[44px] flex-shrink-0 items-center text-sm text-ink-muted hover:text-ink"
        >
          ← Outlines
        </Link>
        <h1 className="min-w-0 flex-1 truncate text-sm font-semibold text-ink">{whole?.outline.title ?? 'Outline'}</h1>
        <button
          type="button"
          onClick={exportMarkdown}
          disabled={!whole || exporting}
          className="min-h-[44px] flex-shrink-0 rounded-lg px-2 text-sm text-ink-muted hover:text-ink disabled:opacity-50"
        >
          {exporting ? 'Exporting…' : 'Export'}
        </button>
      </header>

      {state.phase === 'loading' && <p className="px-4 py-6 text-sm text-ink-muted">Loading…</p>}
      {state.phase === 'failed' && (
        <p role="alert" className="px-4 py-6 text-sm text-red-700 dark:text-red-400">
          {state.message}
        </p>
      )}

      {whole && (
        <>
          {!canChange && (
            <p className="border-b border-line bg-surface px-4 py-2 text-xs text-ink-muted">
              Shared with you. You can read it. Only its owner changes it.
            </p>
          )}
          {notice && (
            <p role="alert" className="border-b border-line bg-surface px-4 py-2 text-xs text-ink">
              {notice}
            </p>
          )}

          <div role="tablist" aria-label="Parts of the outline" className="flex border-b border-line">
            {(
              [
                ['outline', 'Outline'],
                ['open', openCount > 0 ? `Open (${openCount})` : 'Open'],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={tab === key}
                onClick={() => setTab(key)}
                className={[
                  'min-h-[48px] flex-1 text-sm font-semibold',
                  tab === key ? 'border-b-2 border-accent text-ink' : 'text-ink-muted',
                ].join(' ')}
              >
                {label}
              </button>
            ))}
          </div>

          <main className="flex-1 overflow-x-hidden">
            {tab === 'outline' && (
              <>
                <div className="flex items-center justify-between gap-2 px-4 py-1">
                  <label className="flex min-h-[44px] items-center gap-2 text-xs text-ink-muted">
                    <input
                      type="checkbox"
                      checked={showRetired}
                      onChange={(e) => setShowRetired(e.target.checked)}
                      className="h-5 w-5"
                    />
                    Show retired
                  </label>
                  {groups.length > 1 && (
                    <div className="flex gap-1">
                      <button type="button" onClick={() => setAllSections(true)} className="min-h-[44px] px-2 text-xs text-ink-muted">
                        Open all
                      </button>
                      <button type="button" onClick={() => setAllSections(false)} className="min-h-[44px] px-2 text-xs text-ink-muted">
                        Close all
                      </button>
                    </div>
                  )}
                </div>
                {groups.length === 0 && (
                  <p className="px-4 py-16 text-center text-sm text-ink-muted">
                    {canChange ? 'No entries yet. Add the first one.' : 'No entries yet.'}
                  </p>
                )}
                {groups.map((group, index) => {
                  const open = isSectionOpen(group.section, index);
                  return (
                    <section key={group.section} aria-label={group.section} className="border-t border-line/60">
                      <button
                        type="button"
                        aria-expanded={open}
                        onClick={() => toggleSection(group.section)}
                        className="flex min-h-[48px] w-full items-center gap-2 bg-surface px-4 text-left"
                      >
                        <span className="min-w-0 flex-1 truncate text-sm font-semibold text-ink">{group.section}</span>
                        <span className="text-xs text-ink-muted">{group.entries.length}</span>
                        <span className="text-ink-muted" aria-hidden="true">
                          {open ? '▾' : '▸'}
                        </span>
                      </button>
                      {open && (
                        <ul className="divide-y divide-line/60">
                          {group.entries.map((entry) => (
                            <EntryRow
                              key={entry.id}
                              entry={entry}
                              open={openEntries.has(entry.n)}
                              canChange={canChange}
                              onToggle={() => toggleEntry(entry.n)}
                              onEdit={() => setEditor({ mode: 'edit', entry })}
                              onHistory={() => setHistory(entry)}
                              onRetire={async () => {
                                await apply(
                                  [{ op: 'retire', n: entry.n, v: entry.version }],
                                  'This entry changed meanwhile. The page shows the new words. Retire it again if you still want to.',
                                );
                              }}
                            />
                          ))}
                        </ul>
                      )}
                    </section>
                  );
                })}
              </>
            )}

            {tab === 'open' && (
              <div className="flex flex-col gap-6 px-4 py-4">
                {openCount === 0 && (
                  <p className="py-12 text-center text-sm text-ink-muted">
                    Nothing is open. No question and no contradiction waits for an answer.
                  </p>
                )}

                {contradictions.length > 0 && (
                  <section aria-label="Contradictions" className="flex flex-col gap-4">
                    <h2 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Contradictions</h2>
                    {contradictions.map((c) => {
                      const [a, b] = c.links;
                      const sideA = byNumber.get(a);
                      const sideB = byNumber.get(b);
                      return (
                        <div key={c.id} data-testid={`contradiction-${c.n}`} className="flex flex-col gap-2">
                          <p className="text-sm text-ink break-words">{c.text || c.title}</p>
                          <div className="grid grid-cols-2 gap-2">
                            <Side
                              entry={sideA}
                              label="A"
                              canChange={canChange}
                              onKeep={() => sideA && void settle(c, sideA, sideB)}
                              onEdit={() => sideA && setEditor({ mode: 'edit', entry: sideA })}
                            />
                            <Side
                              entry={sideB}
                              label="B"
                              canChange={canChange}
                              onKeep={() => sideB && void settle(c, sideB, sideA)}
                              onEdit={() => sideB && setEditor({ mode: 'edit', entry: sideB })}
                            />
                          </div>
                          {canChange && (
                            <>
                              <label htmlFor={`note-${c.n}`} className="text-xs text-ink-muted">
                                What is right? One line, optional.
                              </label>
                              <input
                                id={`note-${c.n}`}
                                value={settleNote[c.n] ?? ''}
                                onChange={(e) => setSettleNote((prev) => ({ ...prev, [c.n]: e.target.value }))}
                                onFocus={(e) => {
                                  const el = e.currentTarget;
                                  setTimeout(() => el.scrollIntoView?.({ block: 'center', behavior: 'smooth' }), 300);
                                }}
                                maxLength={300}
                                className="min-h-[44px] w-full rounded-lg border border-line bg-surface px-3 text-base text-ink"
                              />
                            </>
                          )}
                        </div>
                      );
                    })}
                  </section>
                )}

                {possible.length > 0 && (
                  <section aria-label="Possible contradictions" className="flex flex-col gap-4">
                    <h2 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">
                      Possible contradictions
                    </h2>
                    {possible.map((pair) => {
                      const sideA = byNumber.get(pair.a);
                      const sideB = byNumber.get(pair.b);
                      return (
                        <div key={`${pair.a}-${pair.b}`} data-testid={`possible-${pair.a}-${pair.b}`} className="flex flex-col gap-2">
                          <p className="text-sm text-ink">These two may not both be true.</p>
                          <div className="grid grid-cols-2 gap-2">
                            <Side entry={sideA} label="A" canChange={false} onKeep={() => undefined} onEdit={() => undefined} />
                            <Side entry={sideB} label="B" canChange={false} onKeep={() => undefined} onEdit={() => undefined} />
                          </div>
                          {canChange && (
                            <div className="grid grid-cols-2 gap-2">
                              <button
                                type="button"
                                onClick={() =>
                                  void apply([answerPossibleOp(pair, true)], 'An entry changed meanwhile. Read it, then choose again.')
                                }
                                className="min-h-[44px] rounded-lg bg-accent px-2 text-sm font-semibold text-white"
                              >
                                Both can be true
                              </button>
                              <button
                                type="button"
                                onClick={() =>
                                  void apply([answerPossibleOp(pair, false)], 'An entry changed meanwhile. Read it, then choose again.')
                                }
                                className={BUTTON}
                              >
                                They disagree
                              </button>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </section>
                )}

                {questions.length > 0 && (
                  <section aria-label="Open questions" className="flex flex-col gap-4">
                    <h2 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Open questions</h2>
                    {questions.map((q) => (
                      <div key={q.id} data-testid={`question-${q.n}`} className="flex flex-col gap-2 rounded-lg border border-line bg-surface p-3">
                        <p className="text-sm font-medium text-ink break-words">{q.text || q.title}</p>
                        {canChange && (
                          <>
                            <label htmlFor={`answer-${q.n}`} className="sr-only">
                              Your answer
                            </label>
                            <textarea
                              id={`answer-${q.n}`}
                              value={answers[q.n] ?? ''}
                              onChange={(e) => setAnswers((prev) => ({ ...prev, [q.n]: e.target.value }))}
                              onFocus={(e) => {
                                const el = e.currentTarget;
                                setTimeout(() => el.scrollIntoView?.({ block: 'center', behavior: 'smooth' }), 300);
                              }}
                              rows={2}
                              placeholder="Your answer"
                              className="w-full resize-none rounded-lg border border-line bg-bg px-3 py-2 text-base text-ink placeholder:text-ink-muted"
                            />
                            <button
                              type="button"
                              disabled={!(answers[q.n] ?? '').trim()}
                              onClick={async () => {
                                const done = await apply(
                                  [{ op: 'resolve', n: q.n, v: q.version, note: (answers[q.n] ?? '').trim() }],
                                  'This question changed meanwhile. Read it again, then answer.',
                                );
                                if (done) setAnswers((prev) => ({ ...prev, [q.n]: '' }));
                              }}
                              className="min-h-[44px] rounded-lg bg-accent px-4 text-sm font-semibold text-white disabled:opacity-50"
                            >
                              Answer
                            </button>
                          </>
                        )}
                      </div>
                    ))}
                  </section>
                )}
              </div>
            )}
          </main>

          {canChange && tab === 'outline' && (
            <div
              className="sticky bottom-0 border-t border-line bg-bg/90 px-4 pt-2 backdrop-blur-sm"
              style={{ paddingBottom: 'calc(env(safe-area-inset-bottom, 0px) + 0.5rem)' }}
            >
              <button
                type="button"
                onClick={() => setEditor({ mode: 'add', section: groups[0]?.section })}
                className="min-h-[48px] w-full rounded-lg bg-accent text-sm font-semibold text-white"
              >
                Add entry
              </button>
            </div>
          )}
        </>
      )}

      {editor && whole && (
        <OutlineEntryEditor
          outlineId={outlineId}
          target={editor}
          sections={whole.sections}
          onClose={() => setEditor(null)}
          onSaved={() => {
            setEditor(null);
            void reload();
          }}
        />
      )}
      {history && whole && (
        <OutlineHistory
          outlineId={outlineId}
          entry={history}
          canUndo={canChange}
          onClose={() => setHistory(null)}
          onChanged={() => void reload()}
        />
      )}
    </div>
  );
}
