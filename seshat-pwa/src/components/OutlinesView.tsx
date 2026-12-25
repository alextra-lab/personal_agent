/**
 * OutlinesView — the list of the living outlines, and a form to start one (FRE-2004, stage 2).
 *
 * Lists `GET /api/outlines`: the caller's own outlines and the group outlines of others. A row opens one
 * outline at `/outlines/{id}`. With the server switch off, the list says so and offers no form.
 * Same look as the Shared links and Artifacts pages. Touch targets are 44 px or more.
 */

'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';

import { OutlineApiError, createOutline, listOutlines } from '@/lib/outlines';
import type { OutlineSummary } from '@/lib/outlines';

type ListState =
  | { phase: 'loading' }
  | { phase: 'failed'; message: string }
  | { phase: 'off' }
  | { phase: 'loaded'; outlines: OutlineSummary[] };

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** The counts line of a row, for example `12 entries · 2 open questions · 1 contradiction`. */
export function countsLine(item: OutlineSummary): string {
  const parts = [plural(item.entries, 'entry', 'entries')];
  if (item.open_questions > 0) parts.push(plural(item.open_questions, 'open question', 'open questions'));
  if (item.open_contradictions > 0) {
    parts.push(plural(item.open_contradictions, 'contradiction', 'contradictions'));
  }
  return parts.join(' · ');
}

/** The Outlines view for the /outlines route. */
export function OutlinesView() {
  const [state, setState] = useState<ListState>({ phase: 'loading' });
  const [title, setTitle] = useState('');
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  const load = () =>
    listOutlines()
      .then((body) =>
        setState(body.enabled ? { phase: 'loaded', outlines: body.outlines } : { phase: 'off' }),
      )
      .catch((err: unknown) =>
        setState({ phase: 'failed', message: err instanceof Error ? err.message : 'Could not load outlines.' }),
      );

  useEffect(() => {
    void load();
  }, []);

  const handleCreate = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!title.trim() || creating) return;
    setCreating(true);
    setCreateError(null);
    try {
      await createOutline(title.trim());
      setTitle('');
      await load();
    } catch (err) {
      setCreateError(
        err instanceof OutlineApiError && err.status === 409
          ? 'An outline with this title exists, or you have the most outlines that are allowed.'
          : 'Could not make the outline.',
      );
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="min-h-full bg-bg text-ink flex flex-col">
      <header
        className="flex items-center gap-3 px-4 border-b border-line bg-bg/80 backdrop-blur-sm flex-shrink-0"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.75rem)', paddingBottom: '0.75rem' }}
      >
        <Link
          href="/"
          className="flex items-center gap-1 min-h-[44px] text-sm text-ink-muted hover:text-ink transition-colors"
        >
          ← Conversations
        </Link>
        <span className="text-line" aria-hidden="true">|</span>
        <h1 className="text-sm font-semibold text-ink">Outlines</h1>
      </header>

      <main className="flex-1 overflow-y-auto overflow-x-hidden">
        {state.phase === 'loading' && <p className="px-4 py-6 text-sm text-ink-muted">Loading…</p>}
        {state.phase === 'failed' && (
          <p role="alert" className="px-4 py-6 text-sm text-red-700 dark:text-red-400">
            {state.message}
          </p>
        )}
        {state.phase === 'off' && (
          <p className="px-4 py-24 text-center text-sm text-ink-muted">Outlines are not switched on.</p>
        )}

        {state.phase === 'loaded' && (
          <>
            <form onSubmit={handleCreate} className="flex items-center gap-2 px-4 py-3 border-b border-line">
              <label htmlFor="new-outline-title" className="sr-only">
                Title of a new outline
              </label>
              <input
                id="new-outline-title"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                maxLength={200}
                placeholder="New outline, for example My life"
                className="flex-1 min-w-0 min-h-[44px] rounded-lg border border-line bg-surface px-3 text-base text-ink placeholder:text-ink-muted"
              />
              <button
                type="submit"
                disabled={!title.trim() || creating}
                className="flex-shrink-0 min-h-[44px] px-4 rounded-lg text-sm font-semibold bg-accent text-white disabled:opacity-50"
              >
                Add
              </button>
            </form>
            {createError && (
              <p role="alert" className="px-4 pt-2 text-xs text-red-700 dark:text-red-400">
                {createError}
              </p>
            )}

            {state.outlines.length === 0 ? (
              <p className="px-4 py-24 text-center text-sm text-ink-muted">
                No outline yet. Add one, or ask Seshat to start one.
              </p>
            ) : (
              <ul className="divide-y divide-line/60">
                {state.outlines.map((item) => (
                  <li key={item.id}>
                    <Link
                      href={`/outlines/${item.id}`}
                      className="flex items-center gap-3 px-4 py-3 min-h-[56px] hover:bg-line/40 transition-colors"
                    >
                      <div className="flex-1 min-w-0 flex flex-col gap-0.5">
                        <span className="text-sm font-medium text-ink truncate">{item.title}</span>
                        <span className="text-xs text-ink-muted">{countsLine(item)}</span>
                      </div>
                      {!item.mine && (
                        <span className="flex-shrink-0 text-[11px] px-1.5 py-0.5 rounded bg-line text-ink-muted">
                          Shared with you
                        </span>
                      )}
                      <span className="text-ink-muted" aria-hidden="true">
                        ›
                      </span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </main>
    </div>
  );
}
