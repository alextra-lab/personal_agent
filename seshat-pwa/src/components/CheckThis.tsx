/**
 * "Check this" (FRE-2010): the person selects text inside an answer of Seshat, and a button above the composer
 * offers to check it. The server searches and judges. The result opens as a card.
 *
 * A web app cannot add an entry to the text menu of iOS, so the native menu stays and this button shows beside
 * it. On iOS the selection is gone when the button is tapped, before `click`. So the text is stored at every
 * `selectionchange`, and the button sends the stored text, never the live selection. A press on the button
 * holds the stored text for as long as the press lasts.
 *
 * The server answers 202 at once and checks in the background. The result comes as the `fact_check` event and in
 * the next list. This component asks the list until the check of that answer is no longer running, and shows
 * the new item of this selection (an item with origin `ask` that was not there before) as a card.
 *
 * From 8 to 300 characters. Another length shows the button off, with the reason. The text is sent as it is
 * selected: the server finds it in the stored answer, and refuses a text that crosses the marks of Markdown.
 */

'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { useFacts } from '@/hooks/useSessionFacts';
import { FactsApiError, MAX_SELECTION, MIN_SELECTION, checkForMessage, decideItem, getSessionFacts, startCheck } from '@/lib/facts';
import type { FactDecision, FactItem } from '@/lib/facts';
import { FactCard } from './FactCard';

/** How often the result is asked for, in milliseconds, and how many times at most. */
const RESULT_POLL_MS = 1_500;
const RESULT_POLL_MAX = 60;

/** How long the stored text outlives an empty selection, so that a tap on the button can still use it. */
const CLEAR_GRACE_MS = 400;

interface Selected {
  text: string;
  messageId: string;
}

/** The answer element that holds a node, or null. */
function answerOf(node: Node | null): HTMLElement | null {
  const el = node instanceof Element ? node : (node?.parentElement ?? null);
  return el?.closest<HTMLElement>('[data-answer-trace]') ?? null;
}

/** The text for the reason code of a check that ended early. */
function reasonText(reason: string): string {
  if (reason === 'daily_limit') return 'The limit of the day for facts checks is reached. Try again tomorrow.';
  if (reason === 'search_limit') return 'This answer has used all its searches already.';
  if (reason === 'search_unavailable') return 'The search is not available now. Try again later.';
  return 'The check did not finish. Try again later.';
}

export function CheckThis() {
  const facts = useFacts();
  const [selected, setSelected] = useState<Selected | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<FactItem | null>(null);
  // A text that looks private waits for the answer of the person. It holds its own copy of the text.
  const [privateAsk, setPrivateAsk] = useState<Selected | null>(null);
  const pressing = useRef(false);
  const clearTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => {
    const cancelClear = () => clearTimeout(clearTimer.current);
    const scheduleClear = () => {
      cancelClear();
      if (pressing.current) return;
      clearTimer.current = setTimeout(() => {
        if (!pressing.current) setSelected(null);
      }, CLEAR_GRACE_MS);
    };
    const read = () => {
      const sel = document.getSelection();
      if (sel === null || sel.rangeCount === 0 || sel.isCollapsed) {
        scheduleClear();
        return;
      }
      const range = sel.getRangeAt(0);
      const start = answerOf(range.startContainer);
      const end = answerOf(range.endContainer);
      const text = sel.toString().trim();
      const messageId = start?.dataset.answerTrace ?? '';
      if (start === null || start !== end || text === '' || messageId === '') {
        scheduleClear();
        return;
      }
      cancelClear();
      setSelected({ text, messageId });
    };
    document.addEventListener('selectionchange', read);
    return () => {
      document.removeEventListener('selectionchange', read);
      cancelClear();
    };
  }, []);

  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const run = useCallback(async (target: Selected | null = selected, confirmPrivate = false) => {
    if (facts === null || target === null) return;
    if (target.text.length > MAX_SELECTION || target.text.length < MIN_SELECTION) return;
    const { messageId, text } = target;
    setBusy(true);
    setError(null);
    setPrivateAsk(null);
    try {
      // The items of "Check this" that exist now. The new one is the one that is not in this set.
      const known = new Set(
        (checkForMessage(facts.checks, messageId)?.items ?? []).filter((i) => i.origin === 'ask').map((i) => i.id),
      );
      await startCheck(facts.sessionId, messageId, text, confirmPrivate);
      setSelected(null);
      document.getSelection()?.removeAllRanges();
      for (let n = 0; n < RESULT_POLL_MAX && mounted.current; n += 1) {
        const list = await getSessionFacts(facts.sessionId);
        const check = checkForMessage(list.checks, messageId);
        if (check !== undefined && check.state !== 'running') {
          facts.refresh();
          const fresh = check.items.filter((i) => i.origin === 'ask' && !known.has(i.id));
          const item = fresh[fresh.length - 1];
          if (item !== undefined) setResult(item);
          else if (check.reason !== '') setError(reasonText(check.reason));
          else setError('Nothing to check in this text.');
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, RESULT_POLL_MS));
      }
      if (mounted.current) setError('The check takes long. Look at the Facts list later.');
    } catch (err: unknown) {
      if (!mounted.current) return;
      if (err instanceof FactsApiError && err.status === 409 && err.code === 'private_text') {
        setPrivateAsk(target);
        setSelected(null);
      } else {
        setError(err instanceof Error ? err.message : 'Could not check this. Try again.');
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  }, [facts, selected]);

  const handleDecide = useCallback(
    async (item: FactItem, decision: FactDecision, correction?: string) => {
      const updated = await decideItem(item.id, decision, correction);
      setResult(updated);
      facts?.refresh();
    },
    [facts],
  );

  if (facts === null) return null;
  const tooLong = selected !== null && selected.text.length > MAX_SELECTION;
  const tooShort = selected !== null && selected.text.length < MIN_SELECTION;

  return (
    <>
      {privateAsk !== null && (
        <div role="alertdialog" aria-label="This text looks private" data-testid="check-private" className="space-y-2 px-4 pb-1 pt-2">
          <p className="text-sm text-ink">This looks private, so it is not searched on the internet.</p>
          <div className="flex gap-2.5">
            {/* The safe choice is the first one, and it has the focus. */}
            <button
              type="button"
              autoFocus
              onClick={() => setPrivateAsk(null)}
              className="min-h-[44px] flex-1 rounded-[10px] bg-accent px-3 text-[15px] font-semibold text-bg hover:bg-accent-hover"
            >
              Do not search
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void run(privateAsk, true)}
              className="min-h-[44px] flex-1 rounded-[10px] border border-line bg-surface px-3 text-[15px] font-semibold text-ink hover:bg-bg disabled:opacity-50"
            >
              Search anyway
            </button>
          </div>
        </div>
      )}
      {(selected !== null || error !== null) && (
        <div className="flex flex-col items-start gap-1 px-4 pb-1 pt-2">
          {selected !== null && (
            <button
              type="button"
              data-testid="check-this"
              disabled={busy || tooLong || tooShort}
              // Keeps the selection on a desktop browser, and holds the stored text on a phone.
              onMouseDown={(e) => e.preventDefault()}
              onPointerDown={() => {
                pressing.current = true;
                clearTimeout(clearTimer.current);
              }}
              onPointerUp={() => {
                pressing.current = false;
              }}
              onPointerCancel={() => {
                pressing.current = false;
              }}
              onClick={() => {
                pressing.current = false;
                void run(selected);
              }}
              className="min-h-[44px] rounded-full border border-line bg-surface px-4 text-[15px] font-semibold text-ink shadow-sm hover:bg-bg disabled:opacity-60"
            >
              {busy ? 'Checking…' : 'Check this'}
            </button>
          )}
          {tooShort && (
            <p className="text-sm text-ink-muted">Select at least {MIN_SELECTION} characters to check.</p>
          )}
          {tooLong && (
            <p className="text-sm text-ink-muted">Select at most {MAX_SELECTION} characters to check.</p>
          )}
          {error !== null && (
            <p role="alert" className="text-sm text-bad">
              {error}
            </p>
          )}
        </div>
      )}
      {result !== null && (
        <div
          role="dialog"
          aria-label="Result of the check"
          className="absolute inset-0 z-40 flex items-end bg-black/50"
          onClick={() => setResult(null)}
        >
          <div
            className="max-h-[80%] w-full space-y-3 overflow-y-auto rounded-t-2xl bg-bg p-3.5"
            style={{ paddingBottom: 'calc(env(safe-area-inset-bottom, 0px) + 0.875rem)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <p className="text-[13px] text-ink-muted">This is a help. Please review important facts yourself.</p>
            <FactCard item={result} onDecide={handleDecide} />
            <button
              type="button"
              onClick={() => setResult(null)}
              className="min-h-[44px] w-full rounded-[10px] border border-line bg-surface text-[15px] font-semibold text-ink"
            >
              Close
            </button>
          </div>
        </div>
      )}
    </>
  );
}
