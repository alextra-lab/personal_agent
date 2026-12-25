/**
 * OutlinesNavLink — the "Outlines" entry of the conversation drawer (FRE-2004, stage 2).
 *
 * It asks `GET /api/outlines` once, when the drawer opens, and shows the link only when the server says that
 * outlines are on. With the switch off, or when the answer fails, it renders nothing, so the drawer of an
 * installation without outlines does not change.
 */

'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';

import { listOutlines } from '@/lib/outlines';

/** The link of the drawer. */
export function OutlinesNavLink({ onNavigate }: { onNavigate?: () => void }) {
  const [enabled, setEnabled] = useState(false);

  useEffect(() => {
    let cancelled = false;
    listOutlines()
      .then((body) => {
        if (!cancelled) setEnabled(body.enabled);
      })
      .catch(() => {
        // No link when the answer fails.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!enabled) return null;
  return (
    <Link
      href="/outlines"
      onClick={onNavigate}
      className="flex min-h-[44px] items-center gap-2 border-b border-line/50 px-4 py-2.5 text-sm text-ink-muted transition-colors hover:bg-surface hover:text-ink"
    >
      <span aria-hidden="true">📋</span>
      Outlines
    </Link>
  );
}
