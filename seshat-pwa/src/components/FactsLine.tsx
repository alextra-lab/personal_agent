/**
 * The line under an answer (FRE-2011): "3 facts · 1 to review · 21:27", "3 facts · all confirmed"
 * or "3 facts · 2 confirmed · 1 unclear". One short line that never wraps on a phone. It opens the
 * Facts view of the conversation. Plain text, no box. During the rounds (FRE-2031) it says "3 of 9 facts". Nothing shows
 * when the check found nothing to check.
 */

'use client';

import Link from 'next/link';

import { useFacts } from '@/hooks/useSessionFacts';
import { checkedAt, checkForMessage, needsReview, shortTime, summaryLine } from '@/lib/facts';
import { OkGlyph, RunningGlyph, UnclearGlyph, WarnGlyph } from './FactIcons';

export function FactsLine({ traceId }: { traceId: string | undefined }) {
  const facts = useFacts();
  if (facts === null) return null;
  const check = checkForMessage(facts.checks, traceId);
  if (check === undefined) return null;
  const line = summaryLine(check);
  if (line === null) return null;

  const at = check.state === 'running' ? null : checkedAt(check);
  const open = check.items.some(needsReview);
  const inRounds = check.pending > 0 && check.state === 'running';
  const confirmed = !open && !inRounds && check.items.every((i) => i.verdict === 'confirmed');

  // One plain line, in the style of "Completed · 2 phases · 12s" (small, muted), with a 14 px sign in colour.
  // The 44 px touch area is padding with an equal negative margin: it overlaps the free space around the
  // line and moves no other line. Later siblings (the rating, the time) paint over the overlap.
  return (
    <Link
      href={`/facts?session=${encodeURIComponent(facts.sessionId)}`}
      data-testid="facts-line"
      className="mt-[-6px] -mb-3.5 flex w-fit max-w-full items-center gap-1.5 whitespace-nowrap py-3.5 text-xs text-ink-muted hover:text-ink"
    >
      {open ? (
        <span className="text-bad">
          <WarnGlyph size={14} />
        </span>
      ) : inRounds ? (
        <span className="text-ink-muted">
          <RunningGlyph size={14} />
        </span>
      ) : confirmed ? (
        <span className="text-ok">
          <OkGlyph size={14} />
        </span>
      ) : (
        <span className="text-warn">
          <UnclearGlyph size={14} />
        </span>
      )}
      <span>
        {line}
        {at !== null && ` · ${shortTime(at)}`}
      </span>
    </Link>
  );
}
