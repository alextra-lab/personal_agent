/**
 * OutlineHistory — every change of one entry, newest first, with Undo (FRE-2004, stage 2).
 *
 * Shows who changed the entry (you or Seshat), when, the one-line reason and the fields that changed.
 * Only the newest change has an Undo button: the server refuses to undo a change that is not the latest of its
 * entry. An undo is a new change that restores the old value, so the log keeps both.
 */

'use client';

import { useEffect, useState } from 'react';

import { OutlineApiError, getHistory, undoChange } from '@/lib/outlines';
import type { ChangeRecord, OutlineEntry } from '@/lib/outlines';

const SHOWN_FIELDS: readonly [string, string][] = [
  ['section', 'Section'],
  ['title', 'Title'],
  ['text', 'Details'],
  ['when_text', 'When'],
  ['when_from', 'From'],
  ['when_to', 'To'],
  ['people', 'People'],
  ['places', 'Places'],
  ['certainty', 'Certainty'],
  ['state', 'State'],
];

function show(value: unknown): string {
  if (Array.isArray(value)) return value.join(', ');
  if (value === null || value === undefined || value === '') return '(empty)';
  return String(value);
}

/** The fields whose value differs between the old and the new value of a change. */
export function changedFields(change: ChangeRecord): { label: string; before: string; after: string }[] {
  return SHOWN_FIELDS.flatMap(([key, label]) => {
    const before = change.old ? change.old[key] : undefined;
    const after = change.new[key];
    if (JSON.stringify(before) === JSON.stringify(after)) return [];
    return [{ label, before: change.old ? show(before) : '', after: show(after) }];
  });
}

function headline(change: ChangeRecord): string {
  const who = change.by === 'owner' ? 'You' : 'Seshat';
  const what =
    change.op === 'add'
      ? 'added the entry'
      : change.op === 'undo'
        ? 'undid a change'
        : change.op === 'retire'
          ? 'retired the entry'
          : change.op === 'move'
            ? 'moved the entry'
            : 'changed the entry';
  return `${who} ${what}`;
}

interface Props {
  outlineId: string;
  entry: OutlineEntry;
  /** False for a group outline of another person: they read the history and cannot undo. */
  canUndo: boolean;
  onClose: () => void;
  /** Called after an undo, so that the page reloads. */
  onChanged: () => void;
}

/** The history sheet of one entry. */
export function OutlineHistory({ outlineId, entry, canUndo, onClose, onChanged }: Props) {
  const [changes, setChanges] = useState<ChangeRecord[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = () =>
    getHistory(outlineId, entry.n)
      .then(setChanges)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Could not load the history.'));

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [outlineId, entry.n]);

  const undo = async (change: ChangeRecord) => {
    setBusy(true);
    setError(null);
    try {
      await undoChange(outlineId, change.id);
      onChanged();
      await load();
    } catch (err) {
      setError(
        err instanceof OutlineApiError && err.code === 'later_change'
          ? 'A later change exists. Undo that one first.'
          : err instanceof Error
            ? err.message
            : 'Could not undo.',
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-40 flex flex-col justify-end bg-black/50"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="History of the entry"
        data-testid="entry-history"
        className="flex w-full min-w-0 max-h-[85dvh] flex-col rounded-t-2xl border-t border-line bg-bg text-ink"
      >
        <div className="flex items-center justify-between px-4 pt-3">
          <h2 className="min-w-0 truncate text-sm font-semibold">History: {entry.title}</h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="min-h-[44px] min-w-[44px] flex-shrink-0 rounded-lg text-ink-muted hover:text-ink"
          >
            ✕
          </button>
        </div>
        <div
          className="flex-1 overflow-y-auto overflow-x-hidden overscroll-contain px-4"
          style={{ paddingBottom: 'calc(env(safe-area-inset-bottom, 0px) + 1rem)' }}
        >
          {!changes && !error && <p className="py-4 text-sm text-ink-muted">Loading…</p>}
          {error && (
            <p role="alert" className="py-2 text-xs text-red-700 dark:text-red-400">
              {error}
            </p>
          )}
          <ol className="flex flex-col gap-3 py-2">
            {changes?.map((change, index) => (
              <li key={change.id} className="rounded-lg border border-line bg-surface p-3">
                <div className="text-sm font-medium text-ink">{headline(change)}</div>
                <div className="text-xs text-ink-muted">
                  {new Date(change.at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })}
                  {' · version '}
                  {change.new_version}
                </div>
                {change.reason && <div className="mt-1 text-xs text-ink break-words">{change.reason}</div>}
                <ul className="mt-2 flex flex-col gap-1">
                  {changedFields(change).map((field) => (
                    <li key={field.label} className="text-xs break-words">
                      <span className="font-semibold text-ink-muted">{field.label}: </span>
                      {field.before && <span className="text-ink-muted line-through">{field.before}</span>}
                      {field.before && ' → '}
                      <span className="text-ink">{field.after}</span>
                    </li>
                  ))}
                </ul>
                {canUndo && index === 0 && (
                  <button
                    type="button"
                    onClick={() => undo(change)}
                    disabled={busy}
                    className="mt-2 min-h-[44px] rounded-lg border border-line px-4 text-sm font-semibold text-ink disabled:opacity-50"
                  >
                    {busy ? 'Undoing…' : 'Undo this change'}
                  </button>
                )}
              </li>
            ))}
          </ol>
        </div>
      </div>
    </div>
  );
}
