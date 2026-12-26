/**
 * The three signs of the facts check (FRE-2011). Shape and colour both tell the state, so that a colour-blind
 * person reads it too: a triangle with a mark (to review), a circle with a check (confirmed), a ring that
 * turns (a check runs). The colours are the theme tokens `bad` and `ok`.
 */

/** Red triangle with an exclamation mark: a fact to review. */
export function WarnGlyph({ size = 20 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 20 20" aria-hidden="true" className="flex-shrink-0">
      <path
        d="M8.6 2.3a1.6 1.6 0 012.8 0l7.2 13a1.6 1.6 0 01-1.4 2.4H2.8a1.6 1.6 0 01-1.4-2.4z"
        fill="currentColor"
      />
      <path d="M10 7v4.6" stroke="rgb(var(--bad-bg))" strokeWidth="2" strokeLinecap="round" />
      <circle cx="10" cy="14.6" r="1.15" fill="rgb(var(--bad-bg))" />
    </svg>
  );
}

/** Green circle with a check mark: confirmed. */
export function OkGlyph({ size = 20 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 20 20" aria-hidden="true" className="flex-shrink-0">
      <circle cx="10" cy="10" r="9" fill="currentColor" />
      <path
        d="M5.8 10.3l2.8 2.8 5.6-6"
        fill="none"
        stroke="rgb(var(--ok-bg))"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/** Grey ring with an open gap: a check runs. It turns, and stands still when the person asks for less motion. */
export function RunningGlyph({ size = 20 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 20 20"
      aria-hidden="true"
      className="flex-shrink-0 animate-spin motion-reduce:animate-none"
      style={{ animationDuration: '1.6s' }}
    >
      <circle cx="10" cy="10" r="7.5" fill="none" stroke="currentColor" strokeOpacity="0.3" strokeWidth="2.5" />
      <path d="M10 2.5a7.5 7.5 0 017.5 7.5" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" />
    </svg>
  );
}
