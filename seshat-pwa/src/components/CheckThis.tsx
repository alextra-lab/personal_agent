/**
 * "Check this" (FRE-2010): the person selects text inside an answer of Seshat, and a button above the composer
 * offers to check it. The server searches and judges. The result opens as a card.
 *
 * A web app cannot add an entry to the text menu of iOS, so the native menu stays and this button shows beside
 * it. On iOS the selection is gone when the button is tapped, before `click`. So the text is stored at every
 * `selectionchange`, and the button sends the stored text, never the live selection. A press on the button
 * holds the stored text for as long as the press lasts.
 *
 * At most 300 characters. A longer selection shows the button off, with the reason.
 */

'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { useFacts } from '@/hooks/useSessionFacts';
import { MAX_SELECTION, checkSelection, decideItem } from '@/lib/facts';
import type { FactDecision, FactItem } from '@/lib/facts';
import { FactCard } from './FactCard';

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

export function CheckThis() {
  const facts = useFacts();
  const [selected, setSelected] = useState<Selected | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<FactItem | null>(null);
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
      const text = sel.toString().replace(/\s+/g, ' ').trim();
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

  const run = useCallback(async () => {
    if (facts === null || selected === null || selected.text.length > MAX_SELECTION) return;
    setBusy(true);
    setError(null);
    try {
      const item = await checkSelection(facts.sessionId, selected.messageId, selected.text);
      setResult(item);
      setSelected(null);
      document.getSelection()?.removeAllRanges();
      facts.refresh();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Could not check this. Try again.');
    } finally {
      setBusy(false);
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

  return (
    <>
      {(selected !== null || error !== null) && (
        <div className="flex flex-col items-start gap-1 px-4 pb-1 pt-2">
          {selected !== null && (
            <button
              type="button"
              data-testid="check-this"
              disabled={busy || tooLong}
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
                void run();
              }}
              className="min-h-[44px] rounded-full border border-line bg-surface px-4 text-[15px] font-semibold text-ink shadow-sm hover:bg-bg disabled:opacity-60"
            >
              {busy ? 'Checking…' : 'Check this'}
            </button>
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
