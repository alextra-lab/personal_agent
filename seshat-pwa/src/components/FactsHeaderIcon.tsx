/**
 * The facts icon in the header of a conversation (FRE-2011).
 *
 * Red triangle with the number of open items, a grey ring while a check runs, a green circle with a check
 * mark when the main facts are confirmed, or nothing. It opens the Facts view of the conversation.
 *
 * Small by design (owner: "too big"): no pill and no background, only an 18 px sign with the number (12 px, bold)
 * beside it. The touch target is still 44 px, and it is invisible. The negative vertical margin keeps the
 * header at its height: the target reaches into the padding of the header, and does not make it taller.
 */

'use client';

import Link from 'next/link';

import { useFacts } from '@/hooks/useSessionFacts';
import { iconState } from '@/lib/facts';
import { OkGlyph, RunningGlyph, WarnGlyph } from './FactIcons';

const BASE =
  'flex-shrink-0 -my-1 inline-flex h-11 min-w-[44px] items-center justify-center gap-[3px] text-xs font-bold leading-none';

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
          className={`${BASE} text-ink-muted`}
        >
          <RunningGlyph size={18} />
        </Link>
      );
    case 'open':
      return (
        <Link
          href={href}
          aria-label={`${state.count} ${state.count === 1 ? 'fact' : 'facts'} to review`}
          data-testid="facts-icon"
          data-state="open"
          className={`${BASE} text-bad`}
        >
          <WarnGlyph size={18} />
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
          className={`${BASE} text-ok`}
        >
          <OkGlyph size={18} />
        </Link>
      );
  }
}
