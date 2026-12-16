/**
 * ArtifactDownloadButton — the one action of a download-only artifact (FRE-1872).
 *
 * A zip is never shown in a frame and has no public link in the card. The button fetches the
 * bytes from the gateway (`GET /api/v1/artifacts/{id}/download`, served as an attachment) and
 * hands them to the browser as a file: fetch → blob → object URL → anchor[download] → click.
 */

'use client';

import { useState } from 'react';

import { fetchArtifactDownload } from '@/lib/agui-client';

interface ArtifactDownloadButtonProps {
  artifactId: string;
  /** Suggested filename, such as `iban-validator.zip`. */
  filename: string;
  onDownload?: () => void;
}

/** Stream a fetched Blob to the user as a file download, then release the URL. */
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

/** Download button for a zip artifact. Shows a short message when the download fails. */
export function ArtifactDownloadButton({
  artifactId,
  filename,
  onDownload,
}: ArtifactDownloadButtonProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleClick = async () => {
    setBusy(true);
    setError(null);
    onDownload?.();
    try {
      saveBlob(await fetchArtifactDownload(artifactId), filename);
    } catch {
      setError('Download failed.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <button
        type="button"
        onClick={handleClick}
        disabled={busy}
        className="flex items-center gap-1 text-xs px-1.5 py-0.5 rounded hover:text-accent hover:bg-line/40 text-ink-muted transition-colors disabled:opacity-60"
      >
        {busy ? 'Downloading…' : 'Download'}
      </button>
      {error && (
        <span role="alert" className="text-xs text-red-700 dark:text-red-400">
          {error}
        </span>
      )}
    </>
  );
}
