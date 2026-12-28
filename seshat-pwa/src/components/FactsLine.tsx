/**
 * The line under an answer (FRE-2011): "3 facts checked, 1 to review", "... all confirmed" or
 * "3 facts checked: 2 confirmed, 1 unclear", and when the check ran. It opens the
 * Facts view of the conversation. Plain text, no box. Nothing shows while the check runs or when it found nothing to check.
 */

'use client';

import Link from 'next/link';

import { useFacts } from '@/hooks/useSessionFacts';
import { formatSavedAt } from '@/lib/copy-session';
import { checkedAt, checkForMessage, needsReview, summaryLine } from '@/lib/facts';
import { OkGlyph, UnclearGlyph, WarnGlyph } from './FactIcons';

export function FactsLine({ traceId }: { traceId: string | undefined }) {
  const facts = useFacts();
  if (facts === null) return null;
  const check = checkForMessage(facts.checks, traceId);
  if (check === undefined) return null;
  const line = summaryLine(check);
  if (line === null) return null;

  const at = check.state === 'running' ? null : checkedAt(check);
  const open = check.items.some(needsReview);
  const confirmed = !open && check.items.every((i) => i.verdict === 'confirmed');

  // One plain line, in the style of "Completed · 2 phases · 12s" (small, muted), with a 14 px sign in colour.
  // The 44 px touch area is padding with an equal negative margin: it overlaps the free space around the
  // line and moves no other line. Later siblings (the rating, the time) paint over the overlap.
  return (
    <Link
      href={`/facts?session=${encodeURIComponent(facts.sessionId)}`}
      data-testid="facts-line"
      className="mt-[-6px] -mb-3.5 flex w-fit items-center gap-1.5 py-3.5 text-xs text-ink-muted hover:text-ink"
    >
      {open ? (
        <span className="text-bad">
          <WarnGlyph size={14} />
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
      <span>{line}</span>
      {at !== null && <span data-testid="facts-line-time">· {formatSavedAt(at)}</span>}
    </Link>
  );
}
