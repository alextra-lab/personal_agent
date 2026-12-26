/**
 * FactsNavLink — the "Facts" entry of the conversation drawer (FRE-2011).
 *
 * It shows the number of open items of all conversations, in red, and opens the list of all of them. The
 * session list asks `GET /api/facts/open` once when the drawer opens and passes the answer here. With the
 * server switch off (no answer), the entry does not show.
 */

'use client';

import Link from 'next/link';

import type { OpenFacts } from '@/lib/facts';
import { WarnGlyph } from './FactIcons';

export function FactsNavLink({ open, onNavigate }: { open: OpenFacts | null; onNavigate?: () => void }) {
  if (open === null) return null;
  return (
    <Link
      href="/facts"
      onClick={onNavigate}
      className="flex min-h-[44px] items-center gap-2 border-b border-line/50 px-4 py-2.5 text-sm text-ink-muted transition-colors hover:bg-surface hover:text-ink"
    >
      <span aria-hidden="true">✔️</span>
      <span className="flex-1">Facts</span>
      {open.total > 0 && (
        <span
          data-testid="facts-nav-count"
          aria-label={`${open.total} ${open.total === 1 ? 'fact' : 'facts'} to review`}
          className="inline-flex items-center gap-1 rounded-full bg-bad-bg px-2 py-0.5 text-sm font-bold text-bad"
        >
          <WarnGlyph size={14} />
          {open.total}
        </span>
      )}
    </Link>
  );
}
