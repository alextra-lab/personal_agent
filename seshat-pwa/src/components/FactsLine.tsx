/**
 * The line under an answer (FRE-2011): "3 facts checked, 1 to review" or "... all confirmed". It opens the
 * Facts view of the conversation. Nothing shows while the check runs or when it found nothing to check.
 */

'use client';

import Link from 'next/link';

import { useFacts } from '@/hooks/useSessionFacts';
import { checkForMessage, needsReview, summaryLine } from '@/lib/facts';
import { OkGlyph, WarnGlyph } from './FactIcons';

export function FactsLine({ traceId }: { traceId: string | undefined }) {
  const facts = useFacts();
  if (facts === null) return null;
  const check = checkForMessage(facts.checks, traceId);
  if (check === undefined) return null;
  const line = summaryLine(check);
  if (line === null) return null;

  const open = check.items.some(needsReview);
  const confirmed = !open && check.items.every((i) => i.verdict === 'confirmed');
  const tone = open
    ? 'border-bad/30 bg-bad-bg text-bad'
    : confirmed
      ? 'border-ok/30 bg-ok-bg text-ok'
      : 'border-line bg-surface text-ink-muted';

  return (
    <Link
      href={`/facts?session=${encodeURIComponent(facts.sessionId)}`}
      data-testid="facts-line"
      className={`mt-2 inline-flex min-h-[44px] items-center gap-2 rounded-xl border px-3.5 text-[15px] font-semibold ${tone}`}
    >
      {open ? <WarnGlyph size={18} /> : confirmed ? <OkGlyph size={18} /> : null}
      <span>{line}</span>
    </Link>
  );
}
