/**
 * ArtifactViewer — overlay for artifacts: a sandboxed iframe, or an image for a photo (FRE-368).
 *
 * Implements ADR-0070 D5/D6: single-surface progressive disclosure with a
 * right-side drawer on desktop and a bottom sheet on mobile. The iframe uses
 * sandbox="allow-scripts" per ADR-0089 D2/D3 (supersedes ADR-0070 D7):
 * scripts run inside a unique opaque origin — no PWA session, no storage,
 * no cookies, no parent navigation. The load-bearing boundary is the Worker
 * CSP envelope on artifacts.example.com (FRE-509); this attribute is
 * defense-in-depth on the embedded path. NEVER add allow-same-origin —
 * it would lift the opaque origin and defeat the isolation model.
 *
 * PNG, JPEG, GIF and WebP show in an <img>, not in the iframe (FRE-1794): a
 * browser does not scale an image document inside an iframe, and an <img> runs
 * no script. Every other type, SVG included, stays in the sandboxed iframe.
 *
 * MANUAL TEST PLAN
 * ================
 * Prerequisites: at least one artifact written via artifact_write with
 * content_type 'text/html; charset=utf-8'.
 *
 * 1. Expand an ArtifactCard inline (the Expand button, also under the live frame of an HTML card).
 *    Expected: viewer slides in from the right on laptop (width ≤ max-w-3xl),
 *    slides up from the bottom on iPhone (90% of the screen height, rounded top corners).
 *
 * 2. Verify sandbox posture (ADR-0089 D2/D3):
 *    Write an artifact containing
 *    <p id="t">static</p><script>document.getElementById('t').textContent='script ran'</script>.
 *    Expand it. Expected: the iframe shows "script ran" (scripts execute),
 *    but the PWA tab title and session are untouched. An artifact calling
 *    localStorage.setItem(...) throws (opaque origin denies storage).
 *
 * 3. Verify iframe cannot navigate parent:
 *    Write an artifact with <script>parent.location='https://evil.com'</script>
 *    or <a href="javascript:parent.location='https://evil.com'">click</a>.
 *    Expected: nothing happens — allow-top-navigation is omitted, so the
 *    sandbox blocks parent navigation even with scripts enabled.
 *
 * 4. ESC key closes the viewer.
 *    Expected: drawer/sheet slides out, chat is fully visible again.
 *
 * 5. Tap the backdrop (dark overlay) on mobile.
 *    Expected: viewer closes.
 *
 * 6. "Open standalone ↗" button.
 *    Expected: artifact opens in a new tab (target=_blank) at
 *    artifacts.example.com/{id}. On an installed iOS home-screen PWA,
 *    the tab opens in Safari (not in-app WebView), confirming the
 *    WKWebView→Safari handoff fix.
 *
 * 7. Telemetry: DevTools Network tab shows POST /api/v1/telemetry/card_click
 *    with surface='drawer' when opened via the Expand button, and
 *    surface='standalone' when the standalone link is clicked.
 *    Both return 204.
 *
 * 8. Replay cost: open a session with 3 artifact cards expanded then closed.
 *    DevTools Performance → DOM Nodes should stay well under 1 MB (no inline
 *    HTML payload in the transcript, only the iframe URL).
 *
 * 9. Expand a portrait photo and a landscape photo on iPhone (FRE-1794).
 *    Expected: the whole photo is visible, with no scroll and no crop. A small
 *    GIF or PNG keeps its own size. An SVG and an HTML artifact still show.
 *
 * 10. Delete the cookies of the artifact host, then expand a photo that the
 *    browser did not load in the last minute.
 *    Expected: "This photo did not load. Use Open ↗ to see it." After Open and
 *    sign-in, close the viewer and expand again: the photo shows.
 *
 * 11. Expand an HTML or Markdown artifact that the chat already shows live (FRE-1870, FRE-1949).
 *    Expected: the viewer holds the same page in the same sandbox as the chat frame (both come
 *    from ArtifactFrame). The page in the viewer starts fresh; it does not keep the state of the
 *    chat frame.
 */

'use client';

import { useEffect, useRef, useState } from 'react';

import { postCardClick } from '@/lib/agui-client';
import { ArtifactExportMenu } from './ArtifactExportMenu';
import { ArtifactFrame } from './ArtifactFrame';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function contentTypeLabel(ct: string): string {
  const map: Record<string, string> = {
    'text/html; charset=utf-8': 'HTML',
    'text/markdown; charset=utf-8': 'MD',
    'text/csv; charset=utf-8': 'CSV',
    'application/json': 'JSON',
    'image/png': 'PNG',
    'image/svg+xml': 'SVG',
  };
  return map[ct] ?? ct.split('/')[1]?.toUpperCase() ?? 'FILE';
}

/** The media type in lower case, with no parameters. */
function mediaType(contentType: string): string {
  return contentType.split(';')[0].trim().toLowerCase();
}

/**
 * Whether the viewer can show this content type (FRE-1794). Browsers do not show a PDF inside
 * the sandboxed iframe, and the sandbox must stay (ADR-0089), so a PDF has only Open.
 */
export function canExpand(contentType: string): boolean {
  return mediaType(contentType) !== 'application/pdf' && !isDownloadOnly(contentType);
}

/**
 * Whether the artifact is a download and nothing else (FRE-1872, ADR-0089 Addendum B): a zip.
 * It has a Download button, no Expand, no frame and no Open link.
 */
export function isDownloadOnly(contentType: string): boolean {
  return mediaType(contentType) === 'application/zip';
}

// The photo types that the artifact Worker serves as themselves (ADR-0089). Not SVG: it can run
// script when it is opened as a document, so it keeps the sandboxed iframe.
const PHOTO_TYPES: ReadonlySet<string> = new Set([
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
]);

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

interface ArtifactViewerProps {
  artifactId: string;
  publicUrl: string;
  title: string | null;
  contentType: string;
  sessionId?: string;
  onClose: () => void;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

/**
 * Artifact viewer rendered as a right-side drawer (desktop) or
 * bottom sheet (mobile). Closes on ESC or backdrop tap.
 */
export function ArtifactViewer({
  artifactId,
  publicUrl,
  title,
  contentType,
  sessionId,
  onClose,
}: ArtifactViewerProps) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const [photoFailed, setPhotoFailed] = useState(false);

  // Focus the close button on mount for keyboard accessibility.
  useEffect(() => {
    closeRef.current?.focus();
  }, []);

  // ESC closes the viewer.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [onClose]);

  const handleStandaloneClick = () => {
    postCardClick(artifactId, 'standalone', sessionId);
  };

  const label = contentTypeLabel(contentType);
  const displayTitle = title ?? 'Artifact';

  const isPhoto = PHOTO_TYPES.has(mediaType(contentType));

  // Export-to-standalone (FRE-549) is HTML-only — the endpoint 400s otherwise.
  const isHtml = contentType.toLowerCase().startsWith('text/html');
  const exportFilename = `${
    (title ?? 'artifact').replace(/[/\\?%*:|"<>]/g, '-').trim() || artifactId
  }.html`;

  return (
    <>
      {/* Backdrop — z-40 so it sits below the panel (z-50) */}
      <div
        className="fixed inset-0 z-40 bg-black/60"
        aria-hidden="true"
        onClick={onClose}
      />

      {/* Panel — right drawer on md+, bottom sheet on mobile */}
      <div
        role="dialog"
        aria-modal="true"
        aria-label={displayTitle}
        className={[
          'fixed z-50 bg-surface border-line shadow-2xl flex flex-col',
          // Mobile: bottom sheet. It needs a height, or its content is only 150px high.
          // dvh, so that the header stays on the screen under Safari's toolbars.
          'inset-x-0 bottom-0 h-[90dvh] max-h-[90vh] rounded-t-2xl border-t',
          // Desktop: right-side drawer
          'md:inset-x-auto md:inset-y-0 md:right-0 md:h-auto md:w-full md:max-w-3xl',
          'md:rounded-none md:border-t-0 md:border-l',
        ].join(' ')}
      >
        {/* Header */}
        <div className="flex items-center gap-2 px-4 py-3 border-b border-line flex-shrink-0">
          {/* Drag handle — mobile affordance */}
          <div className="md:hidden absolute top-2 left-1/2 -translate-x-1/2 w-10 h-1 rounded-full bg-line" />

          <span
            // text-ink (not ink-muted) — ink-muted on a bg-line fill measured
            // under WCAG AA in both themes (3.80/3.44:1); matches ArtifactCard's
            // own content-type chip, which already used text-ink correctly.
            className="text-xs font-mono px-1.5 py-0.5 rounded bg-line text-ink flex-shrink-0"
            aria-label={`Content type: ${contentType}`}
          >
            {label}
          </span>

          <h2 className="flex-1 text-sm font-semibold text-ink truncate">
            {displayTitle}
          </h2>

          {isHtml && (
            <ArtifactExportMenu artifactId={artifactId} filename={exportFilename} />
          )}

          <a
            href={publicUrl}
            target="_blank"
            rel="noopener noreferrer"
            onClick={handleStandaloneClick}
            className="flex items-center gap-1 text-xs px-1.5 py-0.5 rounded text-ink-muted hover:text-accent hover:bg-line/40 transition-colors flex-shrink-0"
            aria-label="Open standalone in new tab"
          >
            Open ↗
          </a>

          <button
            ref={closeRef}
            onClick={onClose}
            aria-label="Close viewer"
            className="flex items-center justify-center w-6 h-6 rounded text-ink-muted hover:text-ink hover:bg-line/60 transition-colors flex-shrink-0"
          >
            ✕
          </button>
        </div>

        {isPhoto && !photoFailed && (
          // object-scale-down: the whole photo fits the panel, and a small one keeps its size.
          // A plain img: next/image would fetch the private photo on the server, with no session.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={publicUrl}
            alt={displayTitle}
            referrerPolicy="no-referrer"
            onError={() => setPhotoFailed(true)}
            className="flex-1 min-h-0 w-full bg-white object-scale-down"
          />
        )}

        {/* For example, the sign-in on the artifact host expired: Open can sign in again. */}
        {isPhoto && photoFailed && (
          <p role="alert" className="flex-1 px-4 py-6 text-sm text-ink">
            This photo did not load. Use Open ↗ to see it.
          </p>
        )}

        {/* Sandboxed iframe — opaque origin, scripts only (ADR-0089 D2/D3).
            NEVER add allow-same-origin. */}
        {!isPhoto && (
          <ArtifactFrame
            src={publicUrl}
            className="flex-1 w-full bg-white"
            title={displayTitle}
          />
        )}
      </div>
    </>
  );
}
