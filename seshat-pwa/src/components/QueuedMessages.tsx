'use client';

import { useState } from 'react';

import type { QueuedItem } from '@/lib/queued-messages';

interface QueuedMessagesProps {
  items: QueuedItem[];
  /** A refusal of the server in words for the owner; empty when there is none. */
  notice?: string;
  onEdit: (id: string, text: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<void>;
  /** Send the drafts. The server starts one turn with all of them. */
  onSendDrafts: () => Promise<boolean>;
}

/**
 * The messages that the owner sent while a turn ran (FRE-1997, stage 1), below the running answer.
 *
 * A waiting message starts by itself when the turn ends well. A draft does not: it stays after
 * Stop, an error, or an open card, and the button sends all drafts in one turn. Each message can
 * be edited or deleted until its turn starts. The list is the server's list; this component keeps
 * only the text that the owner types while an edit is open.
 */
export function QueuedMessages({ items, notice = '', onEdit, onDelete, onSendDrafts }: QueuedMessagesProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftText, setDraftText] = useState('');
  const [busy, setBusy] = useState(false);

  if (items.length === 0 && notice === '') return null;

  const drafts = items.filter((i) => i.state === 'draft');

  const save = async (id: string) => {
    const text = draftText.trim();
    if (text === '' || busy) return;
    setBusy(true);
    const done = await onEdit(id, text);
    setBusy(false);
    if (done) setEditingId(null);
  };

  const sendDrafts = async () => {
    if (busy) return; // a double tap sends once
    setBusy(true);
    await onSendDrafts();
    setBusy(false);
  };

  return (
    <section
      data-testid="queued-messages"
      aria-label="Messages that wait"
      className="px-4 py-2 flex flex-col gap-2 items-end"
    >
      {items.map((item) => (
        <div
          key={item.id}
          data-testid="queued-message"
          data-state={item.state}
          className="w-full max-w-[85%] rounded-2xl border border-dashed border-line bg-surface px-3 py-2 text-sm text-ink"
        >
          <div className="mb-1 text-xs text-ink-muted">
            {item.state === 'waiting' ? 'Waits for the answer to end' : 'Not sent'}
          </div>
          {editingId === item.id ? (
            <>
              <textarea
                aria-label="Edit the waiting message"
                value={draftText}
                onChange={(e) => setDraftText(e.target.value)}
                rows={3}
                className="w-full resize-none rounded-lg border border-line bg-bg px-2 py-1 text-base text-ink focus:outline-none"
              />
              <div className="mt-1 flex justify-end gap-3 text-xs">
                <button type="button" onClick={() => setEditingId(null)} className="text-ink-muted">
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void save(item.id)}
                  disabled={busy || draftText.trim() === ''}
                  className="font-medium text-ink disabled:opacity-50"
                >
                  Save
                </button>
              </div>
            </>
          ) : (
            <>
              <p className="whitespace-pre-wrap break-words">{item.text}</p>
              {item.attachments.length > 0 && (
                <p className="mt-1 text-xs text-ink-muted">
                  {item.attachments.map((a) => a.title || a.artifact_id).join(', ')}
                </p>
              )}
              <div className="mt-1 flex justify-end gap-4 text-xs">
                <button
                  type="button"
                  aria-label="Edit message"
                  onClick={() => {
                    setEditingId(item.id);
                    setDraftText(item.text);
                  }}
                  className="py-1 text-ink-muted hover:text-ink"
                >
                  Edit
                </button>
                <button
                  type="button"
                  aria-label="Delete message"
                  onClick={() => void onDelete(item.id)}
                  className="py-1 text-ink-muted hover:text-ink"
                >
                  Delete
                </button>
              </div>
            </>
          )}
        </div>
      ))}
      {drafts.length > 0 && (
        <button
          type="button"
          onClick={() => void sendDrafts()}
          disabled={busy}
          className="rounded-full bg-ink px-4 py-2 text-sm font-medium text-bg hover:opacity-90 disabled:opacity-50"
        >
          {drafts.length === 1 ? 'Send the message' : `Send ${drafts.length} messages`}
        </button>
      )}
      {notice !== '' && (
        <p role="status" className="text-xs text-ink-muted">
          {notice}
        </p>
      )}
    </section>
  );
}
