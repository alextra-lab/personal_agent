/**
 * The sign that follows the finger in a pull to refresh (FRE-2025). `usePullToRefresh` moves it by
 * style. With reduced motion the hook never moves it, so it stays hidden.
 */

import { forwardRef } from 'react';

export const PullSign = forwardRef<HTMLDivElement>(function PullSign(_props, ref) {
  return (
    <div
      ref={ref}
      aria-hidden="true"
      data-testid="pull-sign"
      className="pointer-events-none fixed left-1/2 z-10 flex h-10 w-10 items-center justify-center rounded-full border border-line bg-surface text-ink-muted shadow-md"
      style={{ top: -100, opacity: 0, transform: 'translateX(-50%)' }}
    >
      <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        <path d="M10 4v12M4.5 11 10 16.5 15.5 11" />
      </svg>
    </div>
  );
});

/** The short line after a refresh (2 seconds): "Up to date", "2 new messages" with a tap, or the offline line. */
export interface RefreshNoticeData {
  text: string;
  /** Set for "N new messages": a tap goes to the end. */
  onTap?: () => void;
}

export function RefreshNotice({ notice }: { notice: RefreshNoticeData | null }) {
  if (notice === null) return null;
  const className =
    'pointer-events-auto rounded-full border border-line bg-surface px-3 py-1 text-xs text-ink shadow-md';
  // It sticks to the bottom edge of the list with no height of its own, above the way back to the end.
  return (
    <div className="sticky bottom-16 z-10 flex h-0 justify-center">
      {notice.onTap ? (
        <button type="button" role="status" data-testid="refresh-notice" onClick={notice.onTap} className={`-translate-y-full ${className}`}>
          {notice.text}
        </button>
      ) : (
        <p role="status" data-testid="refresh-notice" className={`-translate-y-full ${className}`}>
          {notice.text}
        </p>
      )}
    </div>
  );
}
