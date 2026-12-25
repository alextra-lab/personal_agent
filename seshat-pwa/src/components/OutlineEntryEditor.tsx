/**
 * OutlineEntryEditor — a bottom sheet to add one entry or to edit one (FRE-2004, stage 2).
 *
 * The sheet is built for a phone at 390 px: fields of 16 px (iOS does not zoom), touch targets of 44 px or
 * more, no horizontal scroll, and an action bar that stays above the keyboard (`useKeyboardInset`). A field
 * that gets focus scrolls to the middle of the sheet.
 *
 * A stale version is not an error to hide. When the entry changed while the sheet was open, the sheet shows
 * both texts side by side and lets the person choose: keep their words (sent again on the new version, only
 * the fields that they changed) or take the saved entry.
 */

'use client';

import { useId, useState } from 'react';

import { useKeyboardInset } from '@/hooks/useKeyboardInset';
import {
  EMPTY_FORM,
  addOp,
  editOps,
  entryToForm,
  firstRefusal,
  sendOps,
} from '@/lib/outlines';
import type { CurrentEntry, EntryForm, OutlineEntry } from '@/lib/outlines';

export type EditorTarget = { mode: 'add'; section?: string } | { mode: 'edit'; entry: OutlineEntry };

interface Props {
  outlineId: string;
  target: EditorTarget;
  /** The sections that exist, for the section field. */
  sections: readonly string[];
  onClose: () => void;
  /** Called after a change was saved, or after the person took the saved entry. */
  onSaved: () => void;
}

const FIELD =
  'w-full min-h-[44px] rounded-lg border border-line bg-surface px-3 py-2 text-base text-ink placeholder:text-ink-muted';

function scrollToMiddle(event: React.FocusEvent<HTMLElement>): void {
  const element = event.currentTarget;
  // The keyboard needs a moment to open before the middle of the visible part is known.
  setTimeout(() => element.scrollIntoView?.({ block: 'center', behavior: 'smooth' }), 300);
}

function Field({
  label,
  htmlFor,
  hint,
  children,
}: {
  label: string;
  htmlFor: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={htmlFor} className="text-xs font-semibold text-ink-muted">
        {label}
      </label>
      {children}
      {hint && <span className="text-[11px] text-ink-muted">{hint}</span>}
    </div>
  );
}

function SideBySide({
  mine,
  saved,
}: {
  mine: { title: string; text: string; when: string };
  saved: { title: string; text: string; when: string };
}) {
  const column = (heading: string, value: { title: string; text: string; when: string }, testId: string) => (
    <div data-testid={testId} className="min-w-0 rounded-lg border border-line bg-surface p-2">
      <div className="text-[11px] font-semibold uppercase tracking-wide text-ink-muted">{heading}</div>
      <div className="mt-1 text-sm font-medium text-ink break-words">{value.title || '(no title)'}</div>
      {value.when && <div className="text-xs text-ink-muted break-words">{value.when}</div>}
      {value.text && <div className="mt-1 text-xs text-ink whitespace-pre-wrap break-words">{value.text}</div>}
    </div>
  );
  return (
    <div className="grid grid-cols-2 gap-2">
      {column('Your words', mine, 'conflict-mine')}
      {column('Saved now', saved, 'conflict-saved')}
    </div>
  );
}

/** The sheet for the `/outlines/{id}` page. */
export function OutlineEntryEditor({ outlineId, target, sections, onClose, onSaved }: Props) {
  const inset = useKeyboardInset();
  const listId = useId();
  const base: EntryForm =
    target.mode === 'edit'
      ? entryToForm(target.entry)
      : { ...EMPTY_FORM, section: target.section ?? '' };
  const [form, setForm] = useState<EntryForm>(base);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState<CurrentEntry | null>(null);

  const set = <K extends keyof EntryForm>(key: K, value: EntryForm[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));

  const canSave =
    !saving && form.title.trim() !== '' && (target.mode === 'edit' || form.section.trim() !== '');

  const run = async (ops: ReturnType<typeof editOps>) => {
    setSaving(true);
    setError(null);
    try {
      const response = await sendOps(outlineId, ops);
      const refusal = firstRefusal(response);
      if (!refusal) {
        onSaved();
        return;
      }
      if (refusal.code === 'stale_version' && refusal.current) {
        setConflict(refusal.current);
      } else {
        setError(refusal.message);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save.');
    } finally {
      setSaving(false);
    }
  };

  const save = async () => {
    if (target.mode === 'add') {
      await run([addOp(form)]);
      return;
    }
    const ops = editOps(target.entry, base, form);
    if (ops.length === 0) {
      setError('Nothing changed.');
      return;
    }
    await run(ops);
  };

  const keepMine = async () => {
    if (target.mode !== 'edit' || !conflict) return;
    // Only the fields that the person changed, on the version that is saved now.
    const ops = editOps({ n: target.entry.n, version: conflict.v }, base, form);
    setConflict(null);
    if (ops.length === 0) {
      onSaved();
      return;
    }
    await run(ops);
  };

  const keyboardOpen = inset > 0;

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
        aria-label={target.mode === 'add' ? 'Add an entry' : 'Edit the entry'}
        data-testid="entry-editor"
        className="flex w-full min-w-0 flex-col rounded-t-2xl border-t border-line bg-bg text-ink"
        style={{ marginBottom: inset, maxHeight: `calc(92dvh - ${inset}px)` }}
      >
        <div className="flex items-center justify-between px-4 pt-3">
          <h2 className="text-sm font-semibold">{target.mode === 'add' ? 'Add an entry' : 'Edit the entry'}</h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="min-h-[44px] min-w-[44px] rounded-lg text-ink-muted hover:text-ink"
          >
            ✕
          </button>
        </div>

        <div className="flex-1 overflow-y-auto overflow-x-hidden overscroll-contain px-4 pb-3">
          {conflict ? (
            <div role="alert" className="flex flex-col gap-3 py-2">
              <p className="text-sm text-ink">
                This entry changed while you were editing it. Choose which words stay.
              </p>
              <SideBySide
                mine={{ title: form.title, text: form.text, when: form.when }}
                saved={{ title: conflict.title, text: conflict.text ?? '', when: conflict.when ?? '' }}
              />
              <p className="text-xs text-ink-muted">
                “Keep mine” saves only the fields that you changed, on top of the saved entry.
              </p>
            </div>
          ) : (
            <div className="flex flex-col gap-3 py-2">
              <Field label="Section" htmlFor={`${listId}-section`}>
                <input
                  id={`${listId}-section`}
                  list={`${listId}-sections`}
                  value={form.section}
                  onChange={(e) => set('section', e.target.value)}
                  onFocus={scrollToMiddle}
                  maxLength={80}
                  placeholder="For example Childhood"
                  className={FIELD}
                />
                <datalist id={`${listId}-sections`}>
                  {sections.map((s) => (
                    <option key={s} value={s} />
                  ))}
                </datalist>
              </Field>
              <Field label="Title" htmlFor={`${listId}-title`}>
                <input
                  id={`${listId}-title`}
                  value={form.title}
                  onChange={(e) => set('title', e.target.value)}
                  onFocus={scrollToMiddle}
                  maxLength={200}
                  className={FIELD}
                />
              </Field>
              <Field label="Details" htmlFor={`${listId}-text`}>
                <textarea
                  id={`${listId}-text`}
                  value={form.text}
                  onChange={(e) => set('text', e.target.value)}
                  onFocus={scrollToMiddle}
                  rows={4}
                  className={`${FIELD} resize-none`}
                />
              </Field>
              <Field label="When, in your words" htmlFor={`${listId}-when`} hint="For example “about 1987”.">
                <input
                  id={`${listId}-when`}
                  value={form.when}
                  onChange={(e) => set('when', e.target.value)}
                  onFocus={scrollToMiddle}
                  maxLength={120}
                  className={FIELD}
                />
              </Field>
              <div className="grid grid-cols-2 gap-2">
                <Field label="From" htmlFor={`${listId}-from`}>
                  <input
                    id={`${listId}-from`}
                    value={form.from}
                    onChange={(e) => set('from', e.target.value)}
                    onFocus={scrollToMiddle}
                    inputMode="numeric"
                    placeholder="1987 or 1987-06-01"
                    className={FIELD}
                  />
                </Field>
                <Field label="To" htmlFor={`${listId}-to`}>
                  <input
                    id={`${listId}-to`}
                    value={form.to}
                    onChange={(e) => set('to', e.target.value)}
                    onFocus={scrollToMiddle}
                    inputMode="numeric"
                    placeholder="1987 or 1987-08-31"
                    className={FIELD}
                  />
                </Field>
              </div>
              <Field label="People" htmlFor={`${listId}-people`} hint="Separate with commas.">
                <input
                  id={`${listId}-people`}
                  value={form.people}
                  onChange={(e) => set('people', e.target.value)}
                  onFocus={scrollToMiddle}
                  className={FIELD}
                />
              </Field>
              <Field label="Places" htmlFor={`${listId}-places`} hint="Separate with commas.">
                <input
                  id={`${listId}-places`}
                  value={form.places}
                  onChange={(e) => set('places', e.target.value)}
                  onFocus={scrollToMiddle}
                  className={FIELD}
                />
              </Field>
              <label className="flex min-h-[44px] items-center gap-3 text-sm text-ink">
                <input
                  type="checkbox"
                  checked={form.toCheck}
                  onChange={(e) => set('toCheck', e.target.checked)}
                  className="h-6 w-6 flex-shrink-0"
                />
                To check: I am not sure of this
              </label>
            </div>
          )}
          {error && (
            <p role="alert" className="pb-2 text-xs text-red-700 dark:text-red-400">
              {error}
            </p>
          )}
        </div>

        <div
          className="flex items-center gap-2 border-t border-line px-4 pt-3"
          style={{ paddingBottom: keyboardOpen ? '0.75rem' : 'calc(env(safe-area-inset-bottom, 0px) + 0.75rem)' }}
        >
          {conflict ? (
            <>
              <button
                type="button"
                onClick={keepMine}
                disabled={saving}
                className="min-h-[48px] flex-1 rounded-lg bg-accent text-sm font-semibold text-white disabled:opacity-50"
              >
                Keep mine
              </button>
              <button
                type="button"
                onClick={onSaved}
                disabled={saving}
                className="min-h-[48px] flex-1 rounded-lg border border-line text-sm font-semibold text-ink disabled:opacity-50"
              >
                Use the saved one
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={save}
                disabled={!canSave}
                className="min-h-[48px] flex-1 rounded-lg bg-accent text-sm font-semibold text-white disabled:opacity-50"
              >
                {saving ? 'Saving…' : 'Save'}
              </button>
              <button
                type="button"
                onClick={onClose}
                className="min-h-[48px] flex-1 rounded-lg border border-line text-sm font-semibold text-ink"
              >
                Cancel
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

