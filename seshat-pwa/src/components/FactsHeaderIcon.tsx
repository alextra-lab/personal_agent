/**
 * The facts icon in the header of a conversation (FRE-2011). It is always there while the facts check exists on
 * the server (owner, 2026-12-28), and it opens the Facts view of the conversation, which says when the last check ran.
 *
 * Grey magnifying glass: no check yet. Turning ring: a check runs. After a check: red triangle with the number of
 * open items, green check mark (main fact confirmed), amber question mark (not clear, or the check did not
 * finish), or a ring with a dash (no fact to verify).
 *
 * Small by design (owner: "too big"): no pill and no background, only an 18 px sign with the number (12 px, bold)
 * beside it. The touch target is still 44 px, and it is invisible. The negative vertical margin keeps the
 * header at its height: the target reaches into the padding of the header, and does not make it taller.
 */

'use client';

import Link from 'next/link';
import type { ComponentType } from 'react';

import { useFacts } from '@/hooks/useSessionFacts';
import { iconState, STATUS_TEXT, type IconState } from '@/lib/facts';
import { IdleGlyph, NothingGlyph, OkGlyph, RunningGlyph, UnclearGlyph, WarnGlyph } from './FactIcons';

const BASE =
  'flex-shrink-0 -my-1 inline-flex h-11 min-w-[44px] items-center justify-center gap-[3px] text-xs font-bold leading-none';

const SIGNS: Record<IconState['kind'], { Glyph: ComponentType<{ size?: number }>; colour: string }> = {
  idle: { Glyph: IdleGlyph, colour: 'text-ink-muted' },
  running: { Glyph: RunningGlyph, colour: 'text-ink-muted' },
  open: { Glyph: WarnGlyph, colour: 'text-bad' },
  confirmed: { Glyph: OkGlyph, colour: 'text-ok' },
  unclear: { Glyph: UnclearGlyph, colour: 'text-warn' },
  nothing: { Glyph: NothingGlyph, colour: 'text-ink' },
  failed: { Glyph: UnclearGlyph, colour: 'text-warn' },
};

export function FactsHeaderIcon() {
  const facts = useFacts();
  if (facts === null) return null;
  const state = iconState(facts.checks);
  const { Glyph, colour } = SIGNS[state.kind];
  const label =
    state.kind === 'open' ? `${state.count} ${state.count === 1 ? 'fact' : 'facts'} to review` : STATUS_TEXT[state.kind];
  return (
    <Link
      href={`/facts?session=${encodeURIComponent(facts.sessionId)}`}
      aria-label={label}
      data-testid="facts-icon"
      data-state={state.kind}
      className={`${BASE} ${colour}`}
    >
      <Glyph size={18} />
      {state.kind === 'open' && <span>{state.count}</span>}
    </Link>
  );
}
