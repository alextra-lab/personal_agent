/**
 * "Saved conversations on this device" (FRE-2025).
 *
 * The app keeps the text of the last 50 conversations so that they can be read with no connection.
 * The switch is for this device. It is on by default on iOS and off elsewhere. Switching it off deletes
 * the copy. A button deletes the copy and keeps the switch. The line shows how many conversations
 * the device holds and how much space they take.
 */

'use client';

import { useCallback, useEffect, useState } from 'react';

import { getCopyStore, COPY_LIMIT, type CopyStats } from '@/lib/conversation-copy';
import { copyEnabled, setCopyEnabled } from '@/lib/copy-policy';
import { deleteAllCopies } from '@/lib/copy-session';

/** The size as people read it: "0 KB", "340 KB", "1.2 MB". One stored character is about one byte. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function OfflineCopySetting() {
  const [on, setOn] = useState<boolean | null>(null);
  const [available, setAvailable] = useState(true);
  const [stats, setStats] = useState<CopyStats>({ count: 0, bytes: 0 });

  const readStats = useCallback(async () => {
    const store = getCopyStore();
    setAvailable(await store.isAvailable());
    setStats(await store.stats());
  }, []);

  useEffect(() => {
    setOn(copyEnabled());
    void readStats();
  }, [readStats]);

  if (on === null) return null;

  const toggle = async (next: boolean) => {
    setOn(next);
    setCopyEnabled(next);
    // Switching it off deletes the copy. Switching it on starts empty: a conversation is kept when it opens.
    if (!next) await deleteAllCopies();
    await readStats();
  };

  const remove = async () => {
    await deleteAllCopies();
    await readStats();
  };

  return (
    <section data-testid="offline-copy-setting" aria-labelledby="offline-copy-title" className="space-y-2">
      <h2 id="offline-copy-title" className="text-sm font-semibold text-ink">
        Saved conversations on this device
      </h2>
      <label className="flex items-start gap-2 text-sm text-ink">
        <input
          type="checkbox"
          role="switch"
          checked={on}
          onChange={(e) => void toggle(e.target.checked)}
          className="mt-1"
        />
        <span>
          Keep the last {COPY_LIMIT} conversations on this device, to read them with no connection.
          <span className="block text-xs text-ink-muted">
            Text only. Private conversations too. This is a copy for reading, not a backup.
          </span>
        </span>
      </label>
      {!available && (
        <p className="text-xs text-ink-muted">This browser cannot keep a copy (private browsing, or no storage).</p>
      )}
      <p data-testid="offline-copy-stats" className="text-xs text-ink-muted">
        {stats.count} {stats.count === 1 ? 'conversation' : 'conversations'}, {formatBytes(stats.bytes)}.
      </p>
      <button
        type="button"
        onClick={() => void remove()}
        disabled={stats.count === 0}
        className="px-3 py-1.5 rounded-lg text-sm border border-line text-ink hover:bg-surface transition-colors disabled:opacity-40"
      >
        Delete saved conversations from this device
      </button>
    </section>
  );
}
