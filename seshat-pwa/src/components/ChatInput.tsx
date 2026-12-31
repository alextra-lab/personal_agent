'use client';

import {
  useState,
  useRef,
  useCallback,
  useEffect,
  type KeyboardEvent,
  type FormEvent,
  type ClipboardEvent,
  type DragEvent,
} from 'react';

import type { DeploymentView } from '@/lib/types';
import type { UploadedAttachment, UploadState } from '@/lib/agui-client';
import { presignUpload, uploadToR2, completeUpload } from '@/lib/agui-client';
import { EffortSelector, type EffortSelectorProps } from './EffortSelector';
import { ModelPicker } from './ModelPicker';

/** A message that failed to leave, with its uploads (FRE-1997). A new `id` is a new restore. */
export interface RestoredDraft {
  id: number;
  text: string;
  attachments: UploadedAttachment[];
}

interface ChatInputProps {
  onSend: (text: string, attachments: UploadedAttachment[]) => void;
  disabled?: boolean;
  placeholder?: string;
  /** The `primary` role's selectable candidates (ADR-0121 §3). */
  candidates: DeploymentView[];
  selectedModelKey: string | null;
  modelHydrated: boolean;
  onModelChange: (key: string) => void;
  /** The Seshat effort selector, shown next to the model picker (ADR-0157 D2); omitted → hidden. */
  effort?: EffortSelectorProps;
  /** While true the action button becomes a Stop control (ADR-0076). */
  isStreaming?: boolean;
  /** Invoked when the Stop button is tapped (sends USER_CANCEL). */
  onStop?: () => void;
  /**
   * FRE-1997: a message that could not be queued, to put back in the composer. A new `id` puts the
   * text in front of what the owner typed meanwhile.
   */
  restore?: RestoredDraft | null;
  /**
   * FRE-1997: queue a message behind the running turn. When set, a Send button stands beside
   * Stop while a turn runs, and a send then goes here and not to `onSend`. Omitted → as before.
   */
  onQueue?: (text: string, attachments: UploadedAttachment[]) => void;
}

const ACCEPTED_TYPES =
  'image/png,image/jpeg,image/gif,image/webp,image/svg+xml,application/pdf,text/plain,text/markdown,text/csv,application/json';
const ACCEPTED_TYPE_SET = new Set(ACCEPTED_TYPES.split(','));

// Keep in sync with the `max-h-[200px]` Tailwind class on the textarea below —
// Tailwind's static scanner can't see a value built from this constant.
const MAX_TEXTAREA_HEIGHT = 200;

/**
 * Fit the height of the draft box to its text, up to MAX_TEXTAREA_HEIGHT (FRE-2034).
 *
 * The box has to be set to `auto` to read how tall its text is. For that moment it has one row, the
 * composer is shorter, and the list above it is taller. The browser then clamps the `scrollTop` of
 * the list, which scrolls it away from where it stood, and the list does not go back by itself (the
 * list is as tall again when the task ends, so nothing tells it). The owner saw the section above
 * the box flicker at each character. Here the holder of the box keeps its height while the box is
 * measured, so no layout above it changes. One helper serves the change, the paste and the restore.
 */
function fitTextareaHeight(el: HTMLTextAreaElement): void {
  const holder = el.parentElement;
  if (holder) {
    holder.style.height = `${holder.getBoundingClientRect().height}px`;
    holder.style.overflow = 'hidden';
  }
  el.style.height = 'auto';
  el.style.height = `${Math.min(el.scrollHeight, MAX_TEXTAREA_HEIGHT)}px`;
  if (holder) {
    holder.style.height = '';
    holder.style.overflow = '';
  }
}

/**
 * Chat input bar with textarea, model picker, send button, and user-upload
 * support (FRE-369): file picker, drag-drop, paste-image.
 *
 * Behaviour:
 * - Cmd+Enter (macOS) or Ctrl+Enter (Win/Linux) sends; Enter inserts a newline.
 * - Paste: image files trigger upload; text falls through to the textarea.
 * - Two-row composer (FRE-1263, corrected FRE-1266): the textarea spans the
 *   full width on its own row, starting at a single line and auto-growing up
 *   to the 200px ceiling before it scrolls; the model picker, effort selector, attach,
 *   and send/stop controls sit on the row beneath.
 * - Footer padding accounts for iOS home-indicator via safe-area-inset-bottom.
 * - Send is blocked while any upload is in-progress (status !== 'complete').
 * - Attachments carry no local/cloud override (ADR-0121 T5): vision is a
 *   pinned role, resolved server-side with no per-attachment choice.
 */
export function ChatInput({
  onSend,
  disabled = false,
  placeholder = 'Message Seshat...',
  candidates,
  selectedModelKey,
  modelHydrated,
  onModelChange,
  effort,
  isStreaming = false,
  onStop,
  onQueue,
  restore = null,
}: ChatInputProps) {
  const [text, setText] = useState('');
  const [uploads, setUploads] = useState<UploadState[]>([]);
  const [isDragOver, setIsDragOver] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // ---------------------------------------------------------------------------
  // Upload flow
  // ---------------------------------------------------------------------------

  const startUpload = useCallback(async (file: File) => {
    const clientId = crypto.randomUUID();
    setUploads((prev) => [...prev, { id: clientId, file, status: 'uploading' }]);

    try {
      const { upload_url, artifact_id } = await presignUpload(file);
      await uploadToR2(upload_url, file);
      const attachment = await completeUpload(artifact_id);
      setUploads((prev) =>
        prev.map((u) =>
          u.id === clientId ? { ...u, status: 'complete', artifact_id: attachment.artifact_id } : u,
        ),
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Upload failed';
      setUploads((prev) =>
        prev.map((u) => (u.id === clientId ? { ...u, status: 'error', error: msg } : u)),
      );
    }
  }, []);

  const handleFiles = useCallback(
    (files: FileList | File[]) => {
      for (const file of Array.from(files)) {
        if (ACCEPTED_TYPE_SET.has(file.type)) {
          void startUpload(file);
        } else {
          // Show a visible error chip rather than silently dropping the file.
          // Browsers report empty type for .md, .csv, OS-drag, and extensionless sources.
          const clientId = crypto.randomUUID();
          const label = file.type ? `unsupported type: ${file.type}` : 'unknown file type';
          setUploads((prev) => [
            ...prev,
            { id: clientId, file, status: 'error', error: label },
          ]);
        }
      }
    },
    [startUpload],
  );

  const removeUpload = (id: string) => {
    setUploads((prev) => prev.filter((u) => u.id !== id));
  };

  // FRE-1997: a send that failed gives its text and uploads back. What the owner typed since goes
  // after it, so that nothing is lost and the order is the order of writing.
  const restoreId = restore?.id;
  useEffect(() => {
    if (restore === null || restoreId === undefined) return;
    setText((now) => (now.trim() === '' ? restore.text : `${restore.text}\n\n${now}`));
    setUploads((now) => [
      ...restore.attachments.map(
        (a): UploadState => ({
          id: crypto.randomUUID(),
          file: new File([], a.title, { type: a.content_type }),
          status: 'complete',
          artifact_id: a.artifact_id,
        }),
      ),
      ...now,
    ]);
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (!el) return;
      fitTextareaHeight(el);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [restoreId]);

  // ---------------------------------------------------------------------------
  // Send
  // ---------------------------------------------------------------------------

  const handleSubmit = (e?: FormEvent) => {
    e?.preventDefault();
    const trimmed = text.trim();
    const anyUploading = uploads.some((u) => u.status === 'uploading');
    if (!trimmed || disabled || anyUploading) return;

    const completed: UploadedAttachment[] = uploads
      .filter((u) => u.status === 'complete' && u.artifact_id)
      .map((u) => ({
        artifact_id: u.artifact_id!,
        content_type: u.file.type,
        title: u.file.name,
      }));

    (isStreaming && onQueue ? onQueue : onSend)(trimmed, completed);
    setText('');
    setUploads([]);
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
    }
  };

  // ---------------------------------------------------------------------------
  // Keyboard / change / paste / drag
  // ---------------------------------------------------------------------------

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== 'Enter') return;
    if (!(e.metaKey || e.ctrlKey)) return;
    e.preventDefault();
    handleSubmit();
  };

  const handleChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setText(e.target.value);
    fitTextareaHeight(e.target);
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    // Check for image files FIRST; only then prevent default (FRE-369 guard order).
    const files = Array.from(e.clipboardData.files).filter((f) =>
      ACCEPTED_TYPE_SET.has(f.type),
    );
    if (files.length > 0) {
      e.preventDefault();
      handleFiles(files);
      return;
    }
    // No image files — fall through to plain-text normalisation.
    e.preventDefault();
    const plain = e.clipboardData.getData('text/plain');
    const el = textareaRef.current;
    if (!el) return;
    const start = el.selectionStart;
    const end = el.selectionEnd;
    const newValue = text.slice(0, start) + plain + text.slice(end);
    setText(newValue);
    requestAnimationFrame(() => {
      el.selectionStart = el.selectionEnd = start + plain.length;
      fitTextareaHeight(el);
    });
  };

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setIsDragOver(true);
  };

  const handleDragLeave = () => setIsDragOver(false);

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setIsDragOver(false);
    if (e.dataTransfer.files.length > 0) {
      handleFiles(e.dataTransfer.files);
    }
  };

  // ---------------------------------------------------------------------------
  // Render
  // ---------------------------------------------------------------------------

  const anyUploading = uploads.some((u) => u.status === 'uploading');
  const canSend = text.trim().length > 0 && !disabled && !anyUploading;

  return (
    <div
      className={`border-t border-line bg-bg ${isDragOver ? 'ring-2 ring-inset ring-ink-muted' : ''}`}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {/* Attachment chips */}
      {uploads.length > 0 && (
        <div className="flex flex-wrap gap-1.5 px-4 pt-2">
          {uploads.map((u) => (
            <div
              key={u.id}
              className={`flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full border ${
                u.status === 'error'
                  ? 'border-red-700 bg-red-950 text-red-300'
                  : u.status === 'complete'
                    ? 'border-emerald-800 bg-emerald-950 text-emerald-300'
                    : 'border-line bg-surface text-ink-muted'
              }`}
            >
              {u.status === 'uploading' && (
                <svg
                  className="animate-spin h-3 w-3"
                  xmlns="http://www.w3.org/2000/svg"
                  fill="none"
                  viewBox="0 0 24 24"
                >
                  <circle
                    className="opacity-25"
                    cx="12"
                    cy="12"
                    r="10"
                    stroke="currentColor"
                    strokeWidth="4"
                  />
                  <path
                    className="opacity-75"
                    fill="currentColor"
                    d="M4 12a8 8 0 018-8v8H4z"
                  />
                </svg>
              )}
              {u.status === 'complete' && <span>✓</span>}
              {u.status === 'error' && <span>✗</span>}
              <span className="max-w-[120px] truncate">{u.file.name}</span>
              <button
                type="button"
                onClick={() => removeUpload(u.id)}
                className="ml-0.5 opacity-60 hover:opacity-100"
                aria-label={`Remove ${u.file.name}`}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      <form onSubmit={handleSubmit} className="px-4 pt-2 pb-5">
        {/*
          Two-row composer (FRE-1263): the textarea's own wrapper holds nothing
          else, so it stays out of the controls' flex row entirely — the fix
          is structural, not just a wider textarea (see AC-1 in the ticket).
        */}
        {/*
          Filled panel, no border (FRE-1267): the safe-area-inset-bottom lives
          here as the container's own paddingBottom — internal space below the
          controls row — rather than on the <form> as space outside the card,
          so the card absorbs the physical home-indicator clearance rather
          than floating above it with nothing reserving that space at all.
          FRE-1269 (round 11, widened round 12): the form's own pb-5 (below,
          separate from this padding) restores a small deliberate gap between
          the card and the true screen edge — the owner found a fully
          edge-to-edge panel felt oversized (round 11's pb-3/12px still had
          the card's rounded bottom corners clipped by the true edge on
          device, widened here) — this is intentionally much smaller than the
          pre-FRE-1267 gap, which was an unreserved, unreachable dead zone,
          not a margin.
          The controls row's own vertical padding (pt-1 pb-2 -> pt-0.5 pb-1,
          round 12) and the textarea's own top padding (pt-2 -> pt-1.5) were
          tightened further in the same pass, independent of the inset
          handling.
        */}
        <div
          data-testid="composer-container"
          className="flex flex-col rounded-2xl bg-surface focus-within:ring-2 focus-within:ring-ink-muted transition-colors duration-150"
          style={{ paddingBottom: 'var(--safe-bottom, 0px)' }}
        >
          <div>
            <textarea
              ref={textareaRef}
              value={text}
              onChange={handleChange}
              onKeyDown={handleKeyDown}
              onPaste={handlePaste}
              placeholder={placeholder}
              rows={1}
              className="
                w-full resize-none rounded-t-2xl px-4 pt-1.5 pb-1 text-base leading-6
                bg-transparent border-0
                text-ink placeholder-ink-muted
                focus:outline-none
                disabled:opacity-50 disabled:cursor-not-allowed
                transition-colors duration-150
                max-h-[200px]
              "
            />
          </div>

          <div data-testid="composer-controls" className="flex items-center gap-2 px-3 pb-1 pt-0.5">
            <ModelPicker
              candidates={candidates}
              selectedKey={selectedModelKey}
              hydrated={modelHydrated}
              onSelect={onModelChange}
            />

            {effort && <EffortSelector {...effort} />}

            {/* Hidden file input */}
            <input
              ref={fileInputRef}
              type="file"
              accept={ACCEPTED_TYPES}
              multiple
              className="hidden"
              onChange={(e) => {
                if (e.target.files) {
                  handleFiles(e.target.files);
                  e.target.value = '';
                }
              }}
            />

            {/* Paperclip attach button */}
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              aria-label="Attach file"
              className="flex-shrink-0 w-8 h-8 flex items-center justify-center rounded-lg text-ink-muted hover:text-ink hover:bg-line/40 transition-colors"
            >
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 20 20"
                fill="currentColor"
                className="w-4 h-4"
              >
                <path
                  fillRule="evenodd"
                  d="M15.621 4.379a3 3 0 00-4.242 0l-7 7a1.5 1.5 0 002.122 2.121L13.243 7a.75.75 0 011.06 1.061l-6.742 6.5A3 3 0 013.318 9.379l7-7a4.5 4.5 0 016.364 6.364l-7 7A6 6 0 011.19 7.257l6.5-6.5a.75.75 0 011.06 1.061l-6.5 6.5a4.5 4.5 0 006.364 6.363l7-7a3 3 0 000-4.242z"
                  clipRule="evenodd"
                />
              </svg>
            </button>

            <div className="flex-1" />

            {/* FRE-1997: while a turn runs, Send keeps a message for the end of the turn. Stop and
                Send must not be taken for each other: a wrong tap would stop a turn of many
                minutes. Send keeps the look of Send (the dark circle at the right edge). Stop is
                an outline in red, on its left, 16 px away. Both are 44 px, the size of a thumb. */}
            {isStreaming && onQueue && (
              <div className="flex flex-shrink-0 items-center gap-4">
                <button
                  type="button"
                  onClick={() => onStop?.()}
                  aria-label="Stop generating"
                  title="Stop"
                  className="w-11 h-11 rounded-full flex items-center justify-center border-2 border-red-600 text-red-600 bg-transparent hover:bg-red-600/10 transition-colors cursor-pointer"
                >
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="w-4 h-4">
                    <rect x="5" y="5" width="10" height="10" rx="1.5" />
                  </svg>
                </button>
                <button
                  type="submit"
                  disabled={!canSend}
                  aria-label="Queue message"
                  title="Send after the answer (⌘+Enter)"
                  className={`w-11 h-11 rounded-full flex items-center justify-center transition-all duration-150 ${
                    canSend ? 'bg-ink hover:opacity-90 text-bg cursor-pointer' : 'bg-line text-ink-muted cursor-not-allowed'
                  }`}
                >
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="w-5 h-5">
                    <path
                      fillRule="evenodd"
                      d="M10 17a.75.75 0 01-.75-.75V5.612L5.29 9.77a.75.75 0 01-1.08-1.04l5.25-5.5a.75.75 0 011.08 0l5.25 5.5a.75.75 0 11-1.08 1.04L10.75 5.612V16.25A.75.75 0 0110 17z"
                      clipRule="evenodd"
                    />
                  </svg>
                </button>
              </div>
            )}

            {isStreaming && onQueue ? null : isStreaming ? (
              <button
                type="button"
                onClick={() => onStop?.()}
                aria-label="Stop generating"
                className="flex-shrink-0 w-9 h-9 rounded-full flex items-center justify-center transition-all duration-150 bg-ink hover:opacity-90 text-bg cursor-pointer"
              >
                <svg
                  xmlns="http://www.w3.org/2000/svg"
                  viewBox="0 0 20 20"
                  fill="currentColor"
                  className="w-4 h-4"
                >
                  <rect x="5" y="5" width="10" height="10" rx="1.5" />
                </svg>
              </button>
            ) : (
              <button
                type="submit"
                disabled={!canSend}
                aria-label="Send message"
                title="Send (⌘+Enter)"
                className={`
                  flex-shrink-0 w-9 h-9 rounded-full flex items-center justify-center
                  transition-all duration-150
                  ${
                    canSend
                      ? 'bg-ink hover:opacity-90 text-bg cursor-pointer'
                      : 'bg-line text-ink-muted cursor-not-allowed'
                  }
                `}
              >
                <svg
                  xmlns="http://www.w3.org/2000/svg"
                  viewBox="0 0 20 20"
                  fill="currentColor"
                  className="w-5 h-5"
                >
                  <path
                    fillRule="evenodd"
                    d="M10 17a.75.75 0 01-.75-.75V5.612L5.29 9.77a.75.75 0 01-1.08-1.04l5.25-5.5a.75.75 0 011.08 0l5.25 5.5a.75.75 0 11-1.08 1.04L10.75 5.612V16.25A.75.75 0 0110 17z"
                    clipRule="evenodd"
                  />
                </svg>
              </button>
            )}
          </div>
        </div>
      </form>
    </div>
  );
}
