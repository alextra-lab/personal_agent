'use client';

import { Fragment, useEffect, useLayoutEffect, useRef, useState } from 'react';

import type { OutlineItem } from '@/lib/outline';

interface OutlineTabProps {
  /** The list, or `null` when the conversation has no outline. With none the tab does not exist. */
  items: OutlineItem[] | null;
  /** True while the session drawer or a full-screen view is open: the tab hides. */
  hidden?: boolean;
}

/**
 * The outline of a conversation (FRE-2015): a small tab at the right edge, just below the header.
 * A tap pulls out a compact card with the numbered list. It is read only. All changes go by words.
 *
 * Rules that keep it out of the way of the page:
 * - It answers `click` only. There is no touch or pointer handler and no `touch-action`, so a swipe
 *   from the edge stays with the system, and a vertical scroll that starts on the tab scrolls the
 *   conversation: the tab sits INSIDE the scroll list, as a sticky box with no height.
 * - It takes no room: the card floats over the conversation, and the conversation does not move.
 * - It sits below the drawer, the dialogs and the cards (z-10), and respects the right safe area.
 *
 * Place it as the first child of the scrolling message list.
 */
export function OutlineTab({ items, hidden = false }: OutlineTabProps) {
  const [open, setOpen] = useState(false);
  const tabRef = useRef<HTMLButtonElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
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

  const toggle = () => {
    returnFocusRef.current = shown;
    setOpen(!shown);
  };

  return (
    <div ref={wrapRef} className="sticky top-2 z-10 h-0">
      {shown && (
        <>
          {/* Tap outside closes. It covers the screen, so a tap on the page behind does nothing else. */}
          <button
            type="button"
            tabIndex={-1}
            aria-hidden="true"
            data-testid="outline-backdrop"
            onClick={() => setOpen(false)}
            className="fixed inset-0 cursor-default"
          />
          <section
            aria-label="Outline"
            data-testid="outline-card"
            className="absolute top-0 w-[262px] max-w-[calc(100vw-34px)] overflow-y-auto overscroll-contain rounded-bl-xl border border-r-0 border-line bg-surface px-3 py-2 text-sm shadow-lg"
            style={{ maxHeight: maxHeight ?? '60dvh', right: 'var(--safe-right)' }}
          >
            <OutlineList items={items} />
          </section>
        </>
      )}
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

function Row({
  number,
  text,
  done,
  level,
}: {
  number: string;
  text: string;
  done: boolean;
  level: 1 | 2;
}) {
  return (
    <li
      className={`flex min-h-[28px] items-center gap-2 text-[14px] leading-5 ${
        level === 2 ? 'pl-5 font-normal' : 'font-semibold'
      } ${done ? 'text-ink-muted' : 'text-ink'}`}
    >
      <span className={`flex-none ${level === 2 ? 'min-w-6' : 'min-w-4'}`}>
        {number}
        {level === 1 ? '.' : ''}
      </span>
      <span className="min-w-0 flex-1 break-words">{text}</span>
      <span className="flex w-3 flex-none text-accent">
        {done ? (
          <>
            <Check />
            <span className="sr-only">covered</span>
          </>
        ) : null}
      </span>
    </li>
  );
}

function OutlineList({ items }: { items: OutlineItem[] }) {
  return (
    <ul className="m-0 list-none p-0">
      {items.map((item, i) => (
        <Fragment key={i}>
          <Row number={`${i + 1}`} text={item.text} done={item.done} level={1} />
          {item.sub.map((sub, j) => (
            <Row key={j} number={`${i + 1}.${j + 1}`} text={sub.text} done={sub.done} level={2} />
          ))}
        </Fragment>
      ))}
    </ul>
  );
}
