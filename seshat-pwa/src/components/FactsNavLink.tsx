/**
 * FactsNavLink — the "Facts" entry of the conversation drawer (FRE-2011).
 *
 * It shows the number of open items of all conversations, in red, and opens the list of all of them. The
 * session list asks `GET /api/facts/open` once when the drawer opens and passes the answer here. With the
 * server switch off (no answer), the entry does not show.
 *
 * FRE-2017: in an open conversation a second row, "Check this conversation", opens the Facts page of that
 * conversation. The button is on that page. No sign stands in the chat.
 */

'use client';

import Link from 'next/link';

import type { OpenFacts } from '@/lib/facts';
import { WarnGlyph } from './FactIcons';

const ROW =
  'flex min-h-[44px] items-center gap-2 border-b border-line/50 px-4 py-2.5 text-sm text-ink-muted transition-colors hover:bg-surface hover:text-ink';

export function FactsNavLink({
  open,
  sessionId,
  onNavigate,
}: {
  open: OpenFacts | null;
  /** The open conversation. Without it only the "Facts" row shows. */
  sessionId?: string;
  onNavigate?: () => void;
}) {
  if (open === null) return null;
  return (
    <>
      <Link href="/facts" onClick={onNavigate} className={ROW}>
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
      {sessionId && (
        <Link href={`/facts?session=${encodeURIComponent(sessionId)}`} onClick={onNavigate} className={ROW}>
          <span aria-hidden="true">☑️</span>
          <span className="flex-1">Check this conversation</span>
        </Link>
      )}
    </>
  );
}
