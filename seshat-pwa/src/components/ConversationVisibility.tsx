'use client';

import type { KeyboardEvent } from 'react';

import {
  GROUP_HINT,
  VISIBILITY_NAMES,
  VISIBILITY_VALUES,
  type ConversationVisibility,
} from '@/lib/visibility';

/** The lock of a Private conversation. Decorative: the parent names it. */
function LockIcon({ size }: { size: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
      <path d="M8 1a3.5 3.5 0 00-3.5 3.5V6H4a1 1 0 00-1 1v6a1 1 0 001 1h8a1 1 0 001-1V7a1 1 0 00-1-1h-.5V4.5A3.5 3.5 0 008 1zm2 5H6V4.5a2 2 0 114 0V6z" />
    </svg>
  );
}

/** The sign of a Group conversation: two people. Decorative: the parent names it. */
function GroupIcon({ size }: { size: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
      <path d="M5.5 7a2.25 2.25 0 100-4.5 2.25 2.25 0 000 4.5zM11 7a2 2 0 100-4 2 2 0 000 4zM5.5 8.5C3.4 8.5 1 9.6 1 11.25V13h9v-1.75C10 9.6 7.6 8.5 5.5 8.5zM11 9c-.4 0-.8.05-1.2.15 1 .7 1.7 1.6 1.7 2.6V13H15v-1.5C15 10.2 13 9 11 9z" />
    </svg>
  );
}

/** The sign of one value, for the control and for the list. */
export function VisibilityIcon({
  value,
  size = 12,
}: {
  value: ConversationVisibility;
  size?: number;
}) {
  return value === 'group' ? <GroupIcon size={size} /> : <LockIcon size={size} />;
}

/**
 * The fixed small mark of a conversation in the header: a lock for Private, a group sign for
 * Group. It is a status, not a button: the value cannot change after the first message.
 */
export function VisibilityMark({ value }: { value: ConversationVisibility }) {
  const label = `${VISIBILITY_NAMES[value]} conversation`;
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-testid="visibility-mark"
      data-visibility={value}
      className="inline-flex items-center text-ink-muted"
    >
      <VisibilityIcon value={value} size={12} />
    </span>
  );
}

interface VisibilityControlProps {
  value: ConversationVisibility;
  onChange: (next: ConversationVisibility) => void;
}

/**
 * The choice of a new conversation: Private (selected) or Group. One line below it says what
 * Group does. The two buttons are 44 px high, and the control sits in the empty message area, so
 * it never moves the composer.
 */
export function VisibilityControl({ value, onChange }: VisibilityControlProps) {
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
    e.preventDefault();
    const next = value === 'private' ? 'group' : 'private';
    onChange(next);
    // The radio that was chosen takes the focus (roving tab stop).
    const target = e.currentTarget.querySelector<HTMLElement>(`[data-value="${next}"]`);
    target?.focus();
  };
  return (
    <div className="flex flex-col items-center gap-2 px-4" data-testid="visibility-control">
      <div
        role="radiogroup"
        aria-label="Who can find what Seshat remembers from this conversation"
        onKeyDown={onKeyDown}
        className="inline-flex rounded-lg border border-line bg-surface p-0.5"
      >
        {VISIBILITY_VALUES.map((v) => {
          const selected = v === value;
          return (
            <button
              key={v}
              type="button"
              role="radio"
              aria-checked={selected}
              data-value={v}
              tabIndex={selected ? 0 : -1}
              onClick={() => onChange(v)}
              className={[
                'inline-flex min-h-[44px] min-w-[44px] items-center justify-center gap-1.5 rounded-md px-4 text-sm transition-colors',
                selected ? 'bg-bg text-ink shadow-sm' : 'text-ink-muted hover:text-ink',
              ].join(' ')}
            >
              <VisibilityIcon value={v} size={14} />
              <span>{VISIBILITY_NAMES[v]}</span>
            </button>
          );
        })}
      </div>
      <p
        aria-live="polite"
        data-testid="visibility-hint"
        className="max-w-xs min-h-[2.5rem] text-center text-xs text-ink-muted"
      >
        {value === 'group' ? GROUP_HINT : ''}
      </p>
    </div>
  );
}

/**
 * The line after a refused send: the conversation already holds a value, and the message was not
 * sent (it is back in the composer).
 */
export function VisibilityRefusalLine({ stored }: { stored: ConversationVisibility | null }) {
  return (
    <p
      role="alert"
      data-testid="visibility-refusal"
      className="px-4 py-2 text-xs text-center text-red-700 dark:text-red-400 border-b border-line bg-surface"
    >
      {stored === null
        ? 'The value of this conversation is fixed after its first message. Your message was not sent.'
        : `This conversation is already ${VISIBILITY_NAMES[stored]}. The value is fixed after the first message. Your message was not sent.`}
    </p>
  );
}
