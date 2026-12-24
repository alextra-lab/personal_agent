'use client';

/**
 * RepoDeleteControl — the delete of one job's repo, with a second tap (FRE-1976, ADR-0159 D8.3).
 *
 * The job card and the Projects view both use it. The first tap only asks: the text names the repo
 * and says what GitHub keeps and what stays here. The second tap sends the request, which names
 * the job and nothing else. A refusal shows the server's reason, and the owner can try again.
 *
 * The text about the restore is what the GitHub documentation says today (Restoring a deleted
 * repository): 90 days, owners of the organization, in the organization's settings.
 */

import { useRef, useState } from 'react';

import { DevJobRepoError, deleteDevJobRepo } from '@/lib/agui-client';
import type { DevJobRepoDeleted } from '@/lib/agui-client';

export interface RepoDeleteControlProps {
  jobId: string;
  /** The repo name, for the question. The server never reads it. */
  repo: string;
  /** Called once with the server's answer after a delete that marked the rows. */
  onDeleted: (result: DevJobRepoDeleted) => void;
}

const FAILED_TEXT = 'Could not delete the repo. Try again.';

export function RepoDeleteControl({ jobId, repo, onDeleted }: RepoDeleteControlProps) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A ref, not state: two taps in one frame both see the state before the first render.
  const inFlight = useRef(false);

  const confirm = async (): Promise<void> => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const result = await deleteDevJobRepo(jobId);
      onDeleted(result);
    } catch (err) {
      setError(err instanceof DevJobRepoError ? err.message : FAILED_TEXT);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  };

  if (!asking) {
    return (
      <button
        type="button"
        onClick={() => setAsking(true)}
        className="rounded border border-red-600 px-3 py-1 text-xs text-red-700 dark:text-red-300"
      >
        Delete repo
      </button>
    );
  }

  return (
    <div className="space-y-2 text-xs" data-testid="repo-delete-confirm">
      <p className="font-medium">{`Delete the repo ${repo}?`}</p>
      <p className="text-ink-muted">
        The code and its history go from GitHub. GitHub can restore a deleted repo for 90 days. Only
        an owner of the GitHub organization can do it, in the organization settings. Seshat cannot
        restore it. A program file that the job built is deleted too, and you cannot download it
        again. The job, its cost and its history stay here. A published page stays too.
      </p>
      {error !== null && (
        <p role="alert" className="text-red-700 dark:text-red-400">
          {error}
        </p>
      )}
      <div className="flex gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={() => void confirm()}
          className="rounded border border-red-600 px-3 py-1 text-red-700 disabled:opacity-60 dark:text-red-300"
        >
          Delete the repo
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setAsking(false);
            setError(null);
          }}
          className="rounded border border-line px-3 py-1 text-ink disabled:opacity-60"
        >
          Keep repo
        </button>
      </div>
    </div>
  );
}
