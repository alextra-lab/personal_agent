/**
 * The facts icon in the header of a conversation (FRE-2011).
 *
 * Red triangle with the number of open items, a grey ring while a check runs, a green circle with a check
 * mark when the main facts are confirmed, or nothing. It opens the Facts view of the conversation.
 *
 * The touch target is 44 px. The negative vertical margin keeps the header at its height: the target reaches
 * into the padding of the header, and does not make the header taller.
 */

'use client';

import Link from 'next/link';

import { useFacts } from '@/hooks/useSessionFacts';
import { iconState } from '@/lib/facts';
import { OkGlyph, RunningGlyph, WarnGlyph } from './FactIcons';

const BASE =
  'flex-shrink-0 -my-1 inline-flex h-11 min-w-[44px] items-center justify-center gap-1.5 rounded-full px-3 text-[15px] font-bold transition-colors';

export function FactsHeaderIcon() {
  const facts = useFacts();
  if (facts === null) return null;
  const state = iconState(facts.checks);
  const href = `/facts?session=${encodeURIComponent(facts.sessionId)}`;

  switch (state.kind) {
    case 'none':
      return null;
    case 'running':
      return (
        <Link
          href={href}
          aria-label="Facts check is running"
          data-testid="facts-icon"
          data-state="running"
          className={`${BASE} bg-line/60 text-ink-muted`}
        >
          <RunningGlyph />
        </Link>
      );
    case 'open':
      return (
        <Link
          href={href}
          aria-label={`${state.count} ${state.count === 1 ? 'fact' : 'facts'} to review`}
          data-testid="facts-icon"
          data-state="open"
          className={`${BASE} bg-bad-bg text-bad`}
        >
          <WarnGlyph />
          <span>{state.count}</span>
        </Link>
      );
    case 'confirmed':
      return (
        <Link
          href={href}
          aria-label="Main facts confirmed"
          data-testid="facts-icon"
          data-state="confirmed"
          className={`${BASE} bg-ok-bg text-ok`}
        >
          <OkGlyph />
        </Link>
      );
  }
}
