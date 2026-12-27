'use client';

import { useState } from 'react';

import type { QueueMode, QueuedItem } from '@/lib/queued-messages';

interface QueuedMessagesProps {
  items: QueuedItem[];
  /** A refusal of the server in words for the owner; empty when there is none. */
  notice?: string;
  /** Save a text. With `mode`, the same call also sets the mode (the way back to the running turn). */
  onEdit: (id: string, text: string, mode?: QueueMode) => Promise<boolean>;
  /** True when a running turn can read a waiting message. Without it no mode choice shows. */
  midturnEnabled?: boolean;
  /** Change when a waiting message is read. */
  onSetMode?: (id: string, mode: QueueMode) => Promise<boolean>;
  onDelete: (id: string) => Promise<void>;
  /** Send the drafts. The server starts one turn with all of them. */
  onSendDrafts: () => Promise<boolean>;
}

/** The line above a message: when Seshat reads it. */
function stateLabel(item: QueuedItem, midturnEnabled: boolean): string {
  if (item.state === 'delivered') return 'Sent to Seshat';
  if (item.state === 'draft') return 'Not sent';
  if (midturnEnabled && item.mode === 'running_turn' && item.attachments.length === 0) {
    return 'Seshat reads it at its next step';
  }
  return 'Waits for the answer to end';
}

/**
 * The messages that the owner sent while a turn ran (FRE-1997, stages 1 and 2), below the running answer.
 *
 * A waiting message starts by itself when the turn ends well. A draft does not: it stays after
 * Stop, an error, or an open card, and the button sends all drafts in one turn. Each message can
 * be edited or deleted until its turn starts. A waiting message without a file is read by the running
 * turn at its next step, or waits for the end of the answer; the owner can switch it. A message that
 * the running turn took shows as sent until the model call returns, then it moves into the
 * conversation. The list is the server's list; this component keeps
 * only the text that the owner types while an edit is open.
 */
export function QueuedMessages({
  items,
  notice = '',
  onEdit,
  midturnEnabled = false,
  onSetMode,
  onDelete,
  onSendDrafts,
}: QueuedMessagesProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftText, setDraftText] = useState('');
  const [busy, setBusy] = useState(false);
  // The mode that a message had before its editor opened. While the editor is open the message
  // waits for the end of the answer, so the running turn cannot take it under the owner's hands.
  const [restoreMode, setRestoreMode] = useState<QueueMode | null>(null);
  // A text that the server refused to save (the message was taken meanwhile). It stays on the
  // screen, so the owner can copy it.
  const [unsaved, setUnsaved] = useState('');

  // The editor is open for a message that left the list (the turn ended and claimed it): the
  // typed text stays on the screen, so the owner can copy it.
  const lostText =
    editingId !== null && !items.some((i) => i.id === editingId) ? draftText.trim() : '';
  const orphan = unsaved !== '' ? unsaved : lostText;

  if (items.length === 0 && notice === '' && orphan === '') return null;

  const drafts = items.filter((i) => i.state === 'draft');

  const startEdit = async (item: QueuedItem) => {
    if (busy) return;
    // A second editor is a cancel of the first: give the first message back to the running turn.
    if (editingId !== null && editingId !== item.id) await cancel(editingId);
    setUnsaved('');
    const wasRunning =
      midturnEnabled && onSetMode && item.state === 'waiting' && item.mode === 'running_turn';
    if (wasRunning) {
      setBusy(true);
      const ok = await onSetMode(item.id, 'after_turn');
      setBusy(false);
      if (!ok) return; // the turn took the message first: the list shows it as sent
    }
    setRestoreMode(wasRunning ? 'running_turn' : null);
    setEditingId(item.id);
    setDraftText(item.text);
  };

  const closeEditor = () => {
    setEditingId(null);
    setRestoreMode(null);
  };

  const cancel = async (id: string) => {
    if (restoreMode !== null && onSetMode) await onSetMode(id, restoreMode);
    closeEditor();
  };

  const save = async (id: string) => {
    const text = draftText.trim();
    if (text === '' || busy) return;
    setBusy(true);
    const done = restoreMode ? await onEdit(id, text, restoreMode) : await onEdit(id, text);
    setBusy(false);
    if (done) closeEditor();
    else setUnsaved(text);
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
            {stateLabel(item, midturnEnabled)}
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
                <button type="button" onClick={() => void cancel(item.id)} className="text-ink-muted">
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void save(item.id)}
                  disabled={busy || draftText.trim() === '' || item.state === 'delivered'}
                  className="font-medium text-ink disabled:opacity-50"
                >
                  Save
                </button>
              </div>
            </>
          ) : item.state === 'delivered' ? (
            <p className="whitespace-pre-wrap break-words">{item.text}</p>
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
                  onClick={() => void startEdit(item)}
                  className="py-1 text-ink-muted hover:text-ink"
                >
                  Edit
                </button>
                {midturnEnabled &&
                  onSetMode &&
                  item.state === 'waiting' &&
                  item.attachments.length === 0 && (
                    <button
                      type="button"
                      aria-label={
                        item.mode === 'running_turn' ? 'Send after this answer' : 'Send during this answer'
                      }
                      onClick={() =>
                        void onSetMode(item.id, item.mode === 'running_turn' ? 'after_turn' : 'running_turn')
                      }
                      className="py-1 text-ink-muted hover:text-ink"
                    >
                      {item.mode === 'running_turn' ? 'Send after this answer' : 'Send during this answer'}
                    </button>
                  )}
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
      {orphan !== '' && (
        <div className="w-full max-w-[85%] rounded-2xl border border-line bg-surface px-3 py-2 text-xs text-ink-muted">
          <p>The edit was not saved, because the message is not waiting any more. Your text:</p>
          <p className="mt-1 whitespace-pre-wrap break-words text-sm text-ink">{orphan}</p>
          <button
            type="button"
            onClick={() => {
              setUnsaved('');
              closeEditor();
            }}
            className="mt-1 py-1 hover:text-ink"
          >
            Dismiss
          </button>
        </div>
      )}
      {notice !== '' && (
        <p role="status" className="text-xs text-ink-muted">
          {notice}
        </p>
      )}
    </section>
  );
}
