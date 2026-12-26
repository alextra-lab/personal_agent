/**
 * One fact of the facts check as a card (FRE-2011, FRE-2010): what Seshat wrote, what the sources say, the
 * sources as links, and the choices. It serves the Facts view and the result of "Check this".
 *
 * Every text that comes from the server is rendered as text. A link opens only when its address is http or
 * https; any other address shows its title as plain text.
 */

'use client';

import { useState } from 'react';

import { MAX_CORRECTION, needsReview, safeHref } from '@/lib/facts';
import type { FactDecision, FactItem, FactSource } from '@/lib/facts';
import { OkGlyph } from './FactIcons';

export type DecideFn = (item: FactItem, decision: FactDecision, correction?: string) => Promise<void>;

const BTN = 'min-h-[44px] flex-1 rounded-[10px] px-3 py-1.5 text-[15px] font-semibold disabled:opacity-50';

function Sources({ sources }: { sources: FactSource[] }) {
  if (sources.length === 0) return null;
  return (
    <ul className="space-y-1 text-sm text-ink-muted">
      {sources.map((s, i) => {
        const href = safeHref(s.url);
        const label = s.title !== '' ? s.title : s.site !== '' ? s.site : s.url;
        return (
          <li key={`${i}-${s.url}`} className="break-words">
            {href !== null ? (
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex min-h-[44px] items-center text-accent underline underline-offset-2 hover:text-accent-hover sm:min-h-0"
              >
                {label}
              </a>
            ) : (
              <span>{label}</span>
            )}
            {s.site !== '' && s.title !== '' && <span> · {s.site}</span>}
          </li>
        );
      })}
    </ul>
  );
}

/** The second box: what the sources say. Its label and tone follow the verdict. */
function foundBox(item: FactItem): { label: string; tone: string; text: string } {
  const text = item.found ?? '';
  switch (item.verdict) {
    case 'wrong':
      return { label: 'Sources say', tone: 'bg-ok-bg text-ok', text };
    case 'values_differ':
      return { label: 'Sources give different values', tone: 'bg-warn-bg text-warn', text };
    case 'confirmed':
      return { label: 'Sources agree', tone: 'bg-ok-bg text-ok', text: text !== '' ? text : item.quote };
    case 'unclear':
      return { label: 'Sources are not clear', tone: 'bg-warn-bg text-warn', text };
    case 'no_source':
      return { label: 'No source found', tone: 'bg-line/50 text-ink-muted', text: '' };
  }
}

/** The one line of a decided item. */
function decidedText(item: FactItem): string {
  if (item.decision === 'corrected') return `Corrected: ${item.correction ?? item.found ?? item.quote}`;
  if (item.decision === 'kept') return `Kept: ${item.quote}`;
  return `Fine: ${item.quote}`;
}

export function FactCard({
  item,
  onDecide,
  where,
}: {
  item: FactItem;
  onDecide: DecideFn;
  /** The conversation that the item belongs to, for the list of all conversations. */
  where?: React.ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // "Correct it" opens a small field, filled with what the sources say. One tap on Save sends it.
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');

  const run = (decision: FactDecision, correction?: string) => {
    setBusy(true);
    setError(null);
    onDecide(item, decision, correction)
      .then(() => setEditing(false))
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Could not save. Try again.'))
      .finally(() => setBusy(false));
  };

  // Decided: one line with the result and Undo.
  if (item.decision !== 'open') {
    return (
      <section data-testid="fact-card" data-state="decided" className="rounded-[14px] border border-line bg-surface p-3.5">
        <div className="flex items-center gap-2.5 text-ok">
          <OkGlyph size={22} />
          <p className="min-w-0 flex-1 break-words text-[15px] leading-[21px] text-ink">{decidedText(item)}</p>
          <button
            type="button"
            disabled={busy}
            onClick={() => run('open')}
            className="min-h-[44px] min-w-[60px] text-[15px] font-semibold text-accent hover:text-accent-hover disabled:opacity-50"
          >
            Undo
          </button>
        </div>
        {error !== null && (
          <p role="alert" className="mt-1 text-sm text-bad">
            {error}
          </p>
        )}
      </section>
    );
  }

  const box = foundBox(item);
  const decidable = needsReview(item);

  return (
    <section data-testid="fact-card" data-state="open" data-verdict={item.verdict} className="space-y-2.5 rounded-[14px] border border-line bg-surface p-3.5">
      {where}
      <h2 className="break-words text-base font-semibold leading-snug text-ink">{item.statement}</h2>
      <div className="grid grid-cols-2 gap-2.5">
        <div className="min-w-0 rounded-[10px] bg-bad-bg px-3 py-2">
          <div className="text-[13px] text-ink-muted">Seshat wrote</div>
          <div className="break-words text-lg font-semibold leading-[25px] text-bad">{item.quote}</div>
        </div>
        <div className={`min-w-0 rounded-[10px] px-3 py-2 ${box.tone}`}>
          <div className="text-[13px] text-ink-muted">{box.label}</div>
          <div className="break-words text-lg font-semibold leading-[25px]">{box.text}</div>
        </div>
      </div>
      <Sources sources={item.sources} />
      {decidable && item.verdict === 'wrong' && !editing && (
        <div className="flex gap-2.5">
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setDraft(item.found ?? '');
              setEditing(true);
            }}
            className={`${BTN} bg-accent text-bg hover:bg-accent-hover`}
          >
            Correct it
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => run('kept')}
            className={`${BTN} border border-line bg-surface text-ink hover:bg-bg`}
          >
            Keep as it is
          </button>
        </div>
      )}
      {decidable && item.verdict === 'wrong' && editing && (
        <div className="space-y-2">
          <label className="block text-[13px] text-ink-muted" htmlFor={`correction-${item.id}`}>
            The correction. It replaces the value in the answer and goes into the memory.
          </label>
          <textarea
            id={`correction-${item.id}`}
            value={draft}
            maxLength={MAX_CORRECTION}
            rows={2}
            onChange={(e) => setDraft(e.target.value)}
            className="w-full rounded-[10px] border border-line bg-bg px-3 py-2 text-base text-ink focus:outline-none focus:ring-1 focus:ring-accent"
          />
          <div className="flex gap-2.5">
            <button
              type="button"
              disabled={busy || draft.trim() === ''}
              onClick={() => run('corrected', draft.trim())}
              className={`${BTN} bg-accent text-bg hover:bg-accent-hover`}
            >
              Save
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setEditing(false)}
              className={`${BTN} border border-line bg-surface text-ink hover:bg-bg`}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      {decidable && item.verdict === 'values_differ' && (
        <div className="flex gap-2.5">
          <button
            type="button"
            disabled={busy}
            onClick={() => run('unimportant')}
            className={`${BTN} border border-line bg-surface text-ink hover:bg-bg`}
          >
            Fine
          </button>
        </div>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-bad">
          {error}
        </p>
      )}
    </section>
  );
}
