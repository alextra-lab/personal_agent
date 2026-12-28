'use client';

import { Fragment, useEffect, useLayoutEffect, useRef, useState } from 'react';

import { jumpTurn, type OutlineItem, type OutlineSubItem } from '@/lib/outline';

interface OutlineTabProps {
  /** The list, or `null` when the conversation has no outline. With none the tab does not exist. */
  items: OutlineItem[] | null;
  /** True while the session drawer or a full-screen view is open: the tab hides. */
  hidden?: boolean;
  /**
   * Go to the question of a turn. Returns true when it went, and false when that part of the
   * conversation is not on the page. Without it the list is read only.
   */
  onJump?: (turn: string) => boolean;
}

/** Said in the card when a tap leads to a part of the conversation that the page has not loaded. */
export const NOT_LOADED = 'That part of the conversation is not loaded.';

/**
 * The outline of a conversation (FRE-2015): a small tab at the right edge, just below the header.
 * A tap pulls out a compact card with the numbered list. All changes go by words. A covered item
 * with a link (FRE-2024) is a button: a tap closes the card and goes to the question where the
 * subject began.
 *
 * Rules that keep it out of the way of the page:
 * - It answers `click` only. There is no touch or pointer handler and no gesture detection of its
 *   own: a browser gives no click after a scroll, so a scroll that starts on an item never jumps.
 *   The TAB has no `touch-action`, so a swipe from the edge stays with the system, and a vertical
 *   scroll that starts on the tab scrolls the conversation: the tab sits INSIDE the scroll list, as
 *   a sticky box with no height.
 * - A scroll in the CARD never moves the conversation. `overscroll-contain` holds it at the two
 *   ends of a list that scrolls. A list that is too short to scroll has nothing to hold, so it gets
 *   `touch-action: none` instead, and a drag on it does nothing.
 * - It takes no room: the card floats over the conversation, and the conversation does not move.
 * - It sits below the drawer, the dialogs and the cards (z-10), and respects the right safe area.
 *
 * Place it as the first child of the scrolling message list.
 */
export function OutlineTab({ items, hidden = false, onJump }: OutlineTabProps) {
  const [open, setOpen] = useState(false);
  const tabRef = useRef<HTMLButtonElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLElement>(null);
  // True when the list is taller than the card. A card that does not scroll lets the browser pass a
  // drag on to the conversation, unless `touch-action` stops it.
  const [scrollable, setScrollable] = useState(false);
  // The short line of a tap that led nowhere. A new tap, or a close, clears it.
  const [notice, setNotice] = useState<string | null>(null);
  // The card is at most 60 percent of the screen and never taller than the list that holds it: the
  // list clips what lies below it, so a taller card would hide its last items (landscape).
  const [maxHeight, setMaxHeight] = useState<number | null>(null);
  // Set when a close should give the focus back to the tab (Escape and a tap on the tab).
  const returnFocusRef = useRef(false);

  const visible = items !== null && !hidden;
  const shown = visible && open;

  // A conversation with no outline, or a drawer that opens, closes the card.
  useEffect(() => {
    if (!visible) setOpen(false);
  }, [visible]);

  useEffect(() => {
    if (!shown) setNotice(null);
  }, [shown]);

  useLayoutEffect(() => {
    const card = cardRef.current;
    if (!shown || !card) return;
    setScrollable(card.scrollHeight > card.clientHeight + 1);
  }, [shown, maxHeight, items, notice]);

  useLayoutEffect(() => {
    if (!shown) return;
    const measure = () => {
      const list = wrapRef.current?.parentElement;
      const room = list ? list.clientHeight - 16 : Infinity;
      setMaxHeight(Math.max(80, Math.min(window.innerHeight * 0.6, room)));
    };
    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [shown]);

  useEffect(() => {
    if (!shown) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        returnFocusRef.current = true;
        setOpen(false);
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [shown]);

  useEffect(() => {
    if (!shown && returnFocusRef.current) {
      returnFocusRef.current = false;
      tabRef.current?.focus();
    }
  }, [shown]);

  if (!visible || items === null) return null;

  // The tap on an item. Both outcomes are an answer: the card closes and the page moved, or the card
  // stays and says why nothing moved. There is never a tap with no effect.
  const jump = (turn: string) => {
    if (!onJump) return;
    if (onJump(turn)) {
      returnFocusRef.current = false; // the page moved focus to the question
      setOpen(false);
    } else {
      setNotice(NOT_LOADED);
    }
  };

  const toggle = () => {
    returnFocusRef.current = shown;
    setOpen(!shown);
  };

  return (
    <div ref={wrapRef} className="sticky top-2 z-10 h-0">
      {shown && (
        /* Tap outside closes. It covers the screen, so a tap on the page behind does nothing else. */
        <button
          type="button"
          tabIndex={-1}
          aria-hidden="true"
          data-testid="outline-backdrop"
          onClick={() => setOpen(false)}
          className="fixed inset-0 cursor-default"
        />
      )}
      {/* The tab comes before the card in the document, so that Tab goes from the tab into the list. */}
      <button
        ref={tabRef}
        type="button"
        onClick={toggle}
        aria-label="Outline"
        aria-expanded={shown}
        data-testid="outline-tab"
        className="absolute top-0 flex h-14 w-[34px] justify-end"
        style={{
          right: shown
            ? 'calc(var(--safe-right) + min(262px, calc(100vw - 34px)))'
            : 'var(--safe-right)',
        }}
      >
        <span className="flex h-14 w-[17px] flex-col items-center justify-center gap-1 rounded-l-[9px] bg-accent">
          <span className="block h-0.5 w-2 rounded-[1px] bg-bg" />
          <span className="block h-0.5 w-2 rounded-[1px] bg-bg" />
          <span className="block h-0.5 w-2 rounded-[1px] bg-bg" />
        </span>
      </button>
      {shown && (
        <section
          ref={cardRef}
          aria-label="Outline"
          data-testid="outline-card"
          className="absolute top-0 w-[262px] max-w-[calc(100vw-34px)] overflow-y-auto overscroll-contain rounded-bl-xl border border-r-0 border-line bg-surface px-3 py-2 text-sm shadow-lg"
          style={{
            maxHeight: maxHeight ?? '60dvh',
            right: 'var(--safe-right)',
            touchAction: scrollable ? 'pan-y' : 'none',
          }}
        >
          {notice !== null && (
            <p
              role="status"
              data-testid="outline-notice"
              className="sticky top-0 z-10 -mx-3 -mt-2 mb-1 bg-surface px-3 py-2 text-[13px] leading-5 text-ink-muted"
            >
              {notice}
            </p>
          )}
          <OutlineList items={items} onJump={onJump ? jump : undefined} />
        </section>
      )}
    </div>
  );
}

function Check() {
  return (
    <svg width="12" height="12" viewBox="0 0 20 20" aria-hidden="true">
      <path
        d="M4 10.5l4 4 8-9"
        fill="none"
        stroke="currentColor"
        strokeWidth="2.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function keepTap(event: { stopPropagation: () => void }): void {
  event.stopPropagation();
}

function Row({
  number,
  item,
  level,
  onJump,
}: {
  number: string;
  item: OutlineSubItem;
  level: 1 | 2;
  onJump?: (turn: string) => void;
}) {
  const { text, done } = item;
  const turn = onJump ? jumpTurn(item) : null;
  const tone = `${level === 2 ? 'font-normal' : 'font-semibold'} ${done ? 'text-ink-muted' : 'text-ink'}`;
  const body = (
    <>
      <span className={`flex-none ${level === 2 ? 'min-w-6' : 'min-w-4'}`}>
        {number}
        {level === 1 ? '.' : ''}
      </span>
      <span
        className={`min-w-0 flex-1 break-words ${
          turn !== null ? 'underline decoration-ink-muted/40 decoration-1 underline-offset-4' : ''
        }`}
      >
        {text}
      </span>
      <span className="flex w-3 flex-none text-accent">
        {done ? (
          <>
            <Check />
            <span className="sr-only">covered</span>
          </>
        ) : null}
      </span>
    </>
  );
  if (turn === null || !onJump) {
    return (
      <li
        // A plain row takes the tap and does nothing with it. Without a handler, iOS Safari looks for
        // the nearest element that can be tapped, and finds the backdrop (it closes the card) or the
        // link of the next row (it jumps). A row that is plain must stay plain.
        onClick={onJump ? keepTap : undefined}
        className={`flex min-h-[28px] items-center gap-2 text-[14px] leading-5 ${
          level === 2 ? 'pl-5' : ''
        } ${tone}`}
      >
        {body}
      </li>
    );
  }
  // The whole row is the target: the number and the text both lead to the place. It is a real
  // button, so Tab reaches it and Enter or Space press it. 40 px is the least for a finger.
  return (
    <li className={level === 2 ? 'pl-5' : ''}>
      <button
        type="button"
        data-testid="outline-jump"
        onClick={() => onJump(turn)}
        className={`-mx-1 flex min-h-[40px] w-[calc(100%+0.5rem)] items-center gap-2 rounded-md px-1 text-left text-[14px] leading-5 hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent active:bg-bg ${tone}`}
      >
        {body}
      </button>
    </li>
  );
}

function OutlineList({
  items,
  onJump,
}: {
  items: OutlineItem[];
  onJump?: (turn: string) => void;
}) {
  return (
    <ul className="m-0 list-none p-0">
      {items.map((item, i) => (
        <Fragment key={i}>
          <Row number={`${i + 1}`} item={item} level={1} onJump={onJump} />
          {item.sub.map((sub, j) => (
            <Row key={j} number={`${i + 1}.${j + 1}`} item={sub} level={2} onJump={onJump} />
          ))}
        </Fragment>
      ))}
    </ul>
  );
}
