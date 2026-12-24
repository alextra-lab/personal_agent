'use client';

/**
 * DevJobProgramDownload — the download of one program that a finished job built (FRE-1975,
 * ADR-0159 D8.3, status update of 2026-12-24).
 *
 * The card names the system, the file, its size and its SHA-256, says what the program needs, and
 * says how to start it (a Mac program also says how to get past the first-start block of macOS). The button fetches the bytes with the owner's own request headers
 * (`GET /api/v1/dev-jobs/{job}/programs/{system}`) and hands them to the browser as a file. There is
 * no link to copy: a request without the owner's identity gets nothing.
 */

import { useState } from 'react';

import { DevJobRepoError, fetchDevJobProgram } from '@/lib/agui-client';
import type { DevJobProgram } from '@/lib/types';
import {
  programNeeds,
  programSize,
  programStartText,
  programSystemLabel,
} from '@/lib/devJobPrograms';

export interface DevJobProgramDownloadProps {
  jobId: string;
  program: DevJobProgram;
}

/** Hand a fetched Blob to the browser as a file, then release the URL. */
function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Safari on iPhone can lose the blob when the URL is revoked at once, so revoke it later.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function DevJobProgramDownload({ jobId, program }: DevJobProgramDownloadProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const needs = programNeeds(program.libc_floor);

  const download = async (): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      saveBlob(await fetchDevJobProgram(jobId, program.system), program.file_name);
    } catch (err) {
      setError(err instanceof DevJobRepoError ? err.message : 'The download failed. Try again.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 space-y-1 text-xs" data-testid="dev-job-program">
      <p className="font-medium">{`Program for ${programSystemLabel(program.system)}`}</p>
      <p className="text-ink-muted">
        {`${program.file_name} · ${programSize(program.size_bytes)}`}
        {needs !== null && ` · ${needs}`}
      </p>
      <p className="break-all text-ink-muted" data-testid="dev-job-program-hash">
        {`SHA-256 ${program.sha256}`}
      </p>
      <p className="text-ink-muted" data-testid="dev-job-program-start">
        {programStartText(program.file_name, program.system)}
      </p>
      <button
        type="button"
        disabled={busy}
        onClick={() => void download()}
        className="rounded border border-line px-3 py-1 text-ink disabled:opacity-60"
      >
        {busy ? 'Downloading…' : `Download ${program.file_name}`}
      </button>
      {error !== null && (
        <p role="alert" className="text-red-700 dark:text-red-400">
          {error}
        </p>
      )}
    </div>
  );
}
