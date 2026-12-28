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
      className="pointer-events-none group fixed left-1/2 z-10 flex h-10 w-10 items-center justify-center rounded-full border border-line bg-surface text-ink-muted shadow-md"
      style={{ top: -100, opacity: 0, transform: 'translateX(-50%)' }}
    >
      <svg className="group-data-[state=refreshing]:animate-spin" width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        <path d="M16 10a6 6 0 1 1-1.8-4.3M16 2.8v3.4h-3.4" />
      </svg>
    </div>
  );
});

/**
 * The short line after a refresh (3 seconds): "Up to date, 14:05", "2 new messages" with a tap, or the offline
 * line. It shows at the top, where the person pulled.
 */
export interface RefreshNoticeData {
  text: string;
  /** Set for "N new messages": a tap goes to the end. */
  onTap?: () => void;
}

export function RefreshNotice({ notice }: { notice: RefreshNoticeData | null }) {
  if (notice === null) return null;
  const className =
    'pointer-events-auto absolute top-2 rounded-full border border-line bg-surface px-4 py-1.5 text-sm text-ink shadow-md';
  // It stands over the top edge of the list with no height of its own, so the text does not move.
  return (
    <div className="relative z-10 flex h-0 justify-center">
      {notice.onTap ? (
        <button type="button" role="status" data-testid="refresh-notice" onClick={notice.onTap} className={className}>
          {notice.text}
        </button>
      ) : (
        <p role="status" data-testid="refresh-notice" className={className}>
          {notice.text}
        </p>
      )}
    </div>
  );
}
