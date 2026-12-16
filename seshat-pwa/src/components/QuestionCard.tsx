'use client';

import { useEffect, useState } from 'react';

import { isAnswered, MAX_OTHER_CHARS } from '@/lib/ask-owner';
import type { AskOwnerQuestion, QuestionAnswer } from '@/lib/types';

export interface QuestionCardProps {
  questions: AskOwnerQuestion[];
  /**
   * ISO-8601 UTC time after which the gateway no longer waits for the answers. Absent on a
   * read-only card. Past it, Send hands the answers over as a chat message.
   */
  expiresAt?: string;
  /** True once the turn ended: nothing waits for the answers, so Send hands them over as a message. */
  late?: boolean;
  /**
   * True while a late Send must wait: Seshat is still replying, or a decision is open. A message
   * sent then would start a second turn on the same session.
   */
  lateBlocked?: boolean;
  /** True after a send that did not leave on an open socket. */
  sendFailed?: boolean;
  /** The answers of a card the owner sent. A card with answers is read-only. */
  answers?: QuestionAnswer[];
  /** Send all answers at once. `late` is true when the time ran out. */
  onSubmit?: (answers: QuestionAnswer[], late: boolean) => void;
  /** Called once when the time runs out with the card still open. */
  onExpire?: () => void;
}

function secondsRemaining(expiresAt: string | undefined): number {
  if (expiresAt === undefined) return Number.POSITIVE_INFINITY;
  const delta = new Date(expiresAt).getTime() - Date.now();
  return Number.isNaN(delta) ? 0 : Math.max(0, Math.floor(delta / 1000));
}

const EMPTY: QuestionAnswer = { selected: [], other: null };

/**
 * The question card of the `ask_owner` tool (FRE-1874).
 *
 * Each question shows its choices as buttons (toggles for a multi-select question) and a
 * free-text "Other" field. One Send button sends all answers at once. After Send the card shows
 * the answers read-only. Every text from the model is rendered as text, never as HTML or
 * markdown.
 *
 * Like the constraint card, it is inline and non-blocking. The gateway waits for the answers
 * until `expiresAt`. After that the owner can still answer: Send then posts the answers as a
 * chat message, and a new turn reads them.
 */
export function QuestionCard({
  questions,
  expiresAt,
  late = false,
  lateBlocked = false,
  sendFailed = false,
  answers,
  onSubmit,
  onExpire,
}: QuestionCardProps) {
  const readOnly = answers !== undefined;
  const [draft, setDraft] = useState<QuestionAnswer[]>(() => questions.map(() => EMPTY));
  const [countdown, setCountdown] = useState(() => secondsRemaining(expiresAt));
  const expired = !readOnly && (late || countdown <= 0);
  const blocked = expired && lateBlocked;

  useEffect(() => {
    if (readOnly || expiresAt === undefined) return;
    const id = setInterval(() => setCountdown(secondsRemaining(expiresAt)), 1000);
    return () => clearInterval(id);
  }, [readOnly, expiresAt]);

  useEffect(() => {
    if (expired) onExpire?.();
    // onExpire is a callback of the parent: the card reports the expiry once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expired]);

  const update = (index: number, next: QuestionAnswer): void =>
    setDraft((prev) => prev.map((a, i) => (i === index ? next : a)));

  const toggle = (index: number, label: string): void => {
    const current = draft[index];
    const chosen = current.selected.includes(label);
    if (questions[index].multi_select) {
      update(index, {
        ...current,
        selected: chosen
          ? current.selected.filter((l) => l !== label)
          : [...current.selected, label],
      });
    } else {
      // One choice: it replaces the Other text, which would say another thing.
      update(index, { selected: chosen ? [] : [label], other: chosen ? current.other : null });
    }
  };

  const setOther = (index: number, text: string): void => {
    const current = draft[index];
    update(index, {
      selected: questions[index].multi_select ? current.selected : [],
      other: text === '' ? null : text,
    });
  };

  const complete = draft.every(isAnswered);

  const submit = (): void => {
    if (!complete || readOnly || blocked) return;
    onSubmit?.(
      draft.map((a) => ({ selected: a.selected, other: (a.other ?? '').trim() || null })),
      expired,
    );
  };

  return (
    <div
      role="group"
      aria-label={readOnly ? 'Your answers' : 'Questions for you'}
      className="mx-4 my-4 p-4 rounded-xl border border-line bg-surface flex flex-col gap-4"
    >
      <p className="text-sm font-medium text-ink">
        {readOnly ? 'Your answers' : 'Seshat has questions for you'}
      </p>

      {questions.map((question, index) => {
        const shown = readOnly ? answers[index] ?? EMPTY : draft[index];
        return (
          <fieldset key={index} className="flex flex-col gap-2 min-w-0">
            <legend className="text-sm text-ink mb-1">{question.text}</legend>
            {readOnly ? (
              <div className="flex flex-wrap gap-2">
                {shown.selected.map((label) => (
                  <span
                    key={label}
                    className="px-3 py-1 rounded-lg text-sm border border-violet-600 bg-violet-50 text-violet-900 dark:bg-violet-900/30 dark:text-violet-200"
                  >
                    {label}
                  </span>
                ))}
                {shown.other !== null && (
                  <span className="px-3 py-1 rounded-lg text-sm border border-line text-ink break-words">
                    {shown.other}
                  </span>
                )}
              </div>
            ) : (
              <>
                <div className="flex flex-wrap gap-2">
                  {question.choices.map((choice) => {
                    const on = shown.selected.includes(choice.label);
                    return (
                      <button
                        key={choice.label}
                        type="button"
                        aria-pressed={on}
                        title={choice.description}
                        onClick={() => toggle(index, choice.label)}
                        className={`px-3 py-1.5 rounded-lg text-sm border text-left transition-colors ${
                          on
                            ? 'border-violet-600 bg-violet-600 text-white'
                            : 'border-line text-ink hover:bg-bg'
                        }`}
                      >
                        <span className="font-medium">{choice.label}</span>
                        {choice.description !== undefined && (
                          <span className="block text-xs opacity-80">{choice.description}</span>
                        )}
                      </button>
                    );
                  })}
                </div>
                <input
                  type="text"
                  aria-label={`Other answer for: ${question.text}`}
                  placeholder="Other"
                  maxLength={MAX_OTHER_CHARS}
                  value={shown.other ?? ''}
                  onChange={(e) => setOther(index, e.target.value)}
                  className="w-full rounded-lg border border-line bg-bg px-3 py-1.5 text-sm text-ink"
                />
              </>
            )}
          </fieldset>
        );
      })}

      {!readOnly && (
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <p className="text-xs text-ink-muted" role={sendFailed ? 'alert' : undefined}>
            {blocked
              ? 'Time ran out. Wait until Seshat finishes its reply, then send your answers as a message.'
              : expired
                ? 'Time ran out. Send now to answer in a new message.'
                : sendFailed
                  ? 'Not sent: the connection is closed. Try again when it is back.'
                  : 'Answer every question, then send all answers at once.'}
          </p>
          <button
            type="button"
            disabled={!complete || blocked}
            onClick={submit}
            className="px-4 py-1.5 rounded-lg text-sm font-semibold bg-violet-600 text-white hover:bg-violet-500 disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {expired ? 'Send as message' : 'Send'}
          </button>
        </div>
      )}
    </div>
  );
}
