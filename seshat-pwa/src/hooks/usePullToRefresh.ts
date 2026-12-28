'use client';

/**
 * Pull down at the top of a list to refresh it (FRE-2025).
 *
 * The rules, from the owner:
 *
 * - The pull starts only when the list already stands at its very top when the finger goes down, and
 *   no scroll was rolling just before. A scroll that arrives at the top with speed never refreshes.
 * - The finger moves down more than sideways. Up, or sideways, is an ordinary touch.
 * - A small sign follows the finger. Past {@link PULL_THRESHOLD_PX}, letting go refreshes. A shorter pull
 *   does nothing.
 * - It does not start in the outline card, in a dialog, or in a field. Other parts opt out with
 *   `data-no-pull`. While a refresh runs, a second pull does nothing.
 *
 * iOS bounces at the top by itself. So the listeners are native and `passive: false`, and
 * `preventDefault` is called only for a pull that really started at the top and goes down, never for
 * an ordinary scroll. Reduced motion: no sign, the caller shows its line.
 *
 * The sign is moved by style, not by state, so that a pull does not render the page on each touch move.
 */

import { useEffect, useRef, type RefObject } from 'react';

/** The finger distance, in px, past which letting go refreshes. */
export const PULL_THRESHOLD_PX = 70;
/** A touch that starts less than this many ms after the list scrolled is a roll that the finger stops. */
const ROLLING_MS = 200;
/** A refresh takes about 0.1 s, too short to see. The sign turns at least this long. */
const MIN_REFRESH_MS = 600;

/** Wait for a refresh that a pull started, and at least until the eye sees that the sign turns. */
export async function atLeastVisible<T>(work: Promise<T>): Promise<T> {
  const [result] = await Promise.all([work, new Promise((resolve) => setTimeout(resolve, MIN_REFRESH_MS))]);
  return result;
}
const NO_PULL = '[data-testid^="outline-"], [role="dialog"], [data-no-pull], input, textarea, select';

export interface UsePullToRefreshOptions {
  /** The element that receives the touches. */
  containerRef: RefObject<HTMLElement | null>;
  /** The element that scrolls. Default: the container. `null` counts as at the top. */
  scrollerRef?: RefObject<HTMLElement | null>;
  /** The sign that follows the finger. It is `position: fixed`, moved by style. */
  indicatorRef: RefObject<HTMLElement | null>;
  /** The refresh. The sign stays until it ends. */
  onRefresh: () => Promise<unknown>;
  /** True while a pull must do nothing (for example a dialog is open). */
  disabled?: boolean;
}

export function usePullToRefresh({
  containerRef,
  scrollerRef,
  indicatorRef,
  onRefresh,
  disabled = false,
}: UsePullToRefreshOptions): void {
  const refreshRef = useRef(onRefresh);
  refreshRef.current = onRefresh;
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const runningRef = useRef(false);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const scroller = () => scrollerRef?.current ?? container;
    const reduced = () =>
      typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    let lastScrollAt = 0;
    const onScroll = () => {
      lastScrollAt = Date.now();
    };
    // `scroll` does not bubble, so the scroller is observed itself. A scroller that mounts later (a list
    // behind a loading state) is found at the touch.
    let observed: HTMLElement | null = null;
    const observe = () => {
      const now = scroller();
      if (now === observed) return;
      observed?.removeEventListener('scroll', onScroll);
      observed = now;
      observed.addEventListener('scroll', onScroll, { passive: true });
    };
    observe();

    type Phase = 'idle' | 'undecided' | 'pulling' | 'ignored';
    let phase: Phase = 'idle';
    let startX = 0;
    let startY = 0;
    let dy = 0;

    const sign = (y: number, visible: boolean, spin = false) => {
      const el = indicatorRef.current;
      if (!el || reduced()) return;
      const top = scroller().getBoundingClientRect().top;
      const shown = Math.min(y, 120);
      el.style.top = `${top + shown * 0.6 - 24}px`;
      el.style.opacity = visible ? String(Math.min(1, y / PULL_THRESHOLD_PX)) : '0';
      el.style.transform = `translateX(-50%) rotate(${spin ? 0 : Math.min(180, (y / PULL_THRESHOLD_PX) * 180)}deg)`;
      el.dataset.state = !visible ? 'idle' : spin ? 'refreshing' : y >= PULL_THRESHOLD_PX ? 'ready' : 'pulling';
    };

    const reset = () => {
      phase = 'idle';
      dy = 0;
      if (!runningRef.current) sign(0, false);
    };

    const onStart = (e: TouchEvent) => {
      observe();
      phase = 'ignored';
      if (disabledRef.current || runningRef.current || e.touches.length !== 1) return;
      const target = e.target;
      if (target instanceof Element && target.closest(NO_PULL)) return;
      // Only a list that already stands at its very top, and did not roll a moment ago.
      if (scroller().scrollTop > 0 || Date.now() - lastScrollAt < ROLLING_MS) return;
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
      dy = 0;
      phase = 'undecided';
    };

    const onMove = (e: TouchEvent) => {
      if (phase === 'idle' || phase === 'ignored') return;
      const t = e.touches[0];
      const moveY = t.clientY - startY;
      const moveX = t.clientX - startX;
      if (phase === 'undecided') {
        if (Math.abs(moveY) < 3 && Math.abs(moveX) < 3) return;
        // Down, and more down than sideways. At the very top, that is never a scroll of the list, so
        // it can be taken at once, before the page starts to bounce. Everything else is ordinary.
        if (moveY <= 0 || Math.abs(moveY) <= Math.abs(moveX)) {
          phase = 'ignored';
          return;
        }
        phase = 'pulling';
      }
      // The list moved (it was not at the top after all): an ordinary scroll.
      if (scroller().scrollTop > 0 || moveY <= 0) {
        phase = 'ignored';
        sign(0, false);
        return;
      }
      dy = moveY;
      // The page would bounce, or pull its own reload, now. This pull is ours.
      if (e.cancelable) e.preventDefault();
      sign(dy, true);
    };

    const onEnd = () => {
      if (phase === 'pulling' && dy >= PULL_THRESHOLD_PX && !runningRef.current) {
        runningRef.current = true;
        phase = 'idle';
        sign(PULL_THRESHOLD_PX, true, true);
        void Promise.resolve()
          .then(() => refreshRef.current())
          .catch(() => undefined)
          .finally(() => {
            runningRef.current = false;
            sign(0, false);
          });
        return;
      }
      reset();
    };

    container.addEventListener('touchstart', onStart, { passive: true });
    container.addEventListener('touchmove', onMove, { passive: false });
    container.addEventListener('touchend', onEnd, { passive: true });
    container.addEventListener('touchcancel', reset, { passive: true });
    return () => {
      container.removeEventListener('touchstart', onStart);
      container.removeEventListener('touchmove', onMove);
      container.removeEventListener('touchend', onEnd);
      container.removeEventListener('touchcancel', reset);
      observed?.removeEventListener('scroll', onScroll);
    };
  }, [containerRef, scrollerRef, indicatorRef]);
}
