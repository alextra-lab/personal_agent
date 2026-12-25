/**
 * ArtifactCard — inline card rendered in chat when an assistant message
 * contains an artifacts.example.com/{uuid} URL (FRE-368, ADR-0070 Tier 3).
 *
 * Fetches metadata from GET /api/v1/artifacts/{id} on mount. On success
 * renders a compact card (title, summary, content-type chip, Expand button,
 * Open standalone link). On failure falls back to a plain external link so
 * a broken artifact never breaks the chat transcript.
 *
 * MANUAL TEST PLAN
 * ================
 * Prerequisites: backend running with PR #A merged; at least one artifact
 * written via artifact_write.
 *
 * 1. Ask the agent to write an HTML artifact. The assistant reply should
 *    contain the public_url (artifacts.example.com/{id}).
 *    Expected: the URL renders as a card with the artifact's title and a
 *    one-line summary — NOT as a bare hyperlink.
 *
 * 2. Card loading state.
 *    Expected: skeleton pulse animation visible briefly before metadata loads.
 *
 * 3. Card error/404 fallback.
 *    Type a message containing a made-up artifacts URL (wrong UUID).
 *    Expected: card degrades to a plain blue underlined hyperlink — no crash,
 *    no empty box.
 *
 * 4. "Expand" opens the ArtifactViewer.
 *    Expected: drawer/sheet slides in with the sandboxed iframe.
 *    Viewer closes on ESC or backdrop tap.
 *    DevTools Network shows POST /api/v1/telemetry/card_click → 204.
 *
 * 5. "Open standalone ↗" opens in a new tab.
 *    Expected: target=_blank opens artifacts.example.com/{id} in Safari
 *    (not in-app WebView) when triggered from an installed iOS home-screen
 *    PWA. CF Access SSO covers the tab — no re-auth prompt.
 *
 * 6. Multiple artifact cards in one message all load independently.
 *    Expected: each card fetches its own metadata; one 404 doesn't affect
 *    the others.
 *
 * 7. A PDF card shows "Open" and no "Expand" (FRE-1794).
 *    A zip card shows "Download" and no "Expand" and no "Open" (FRE-1872).
 *
 * 8. Unmount before fetch completes (navigate away quickly after send).
 *    Expected: no "Can't perform state update on unmounted component" warning
 *    in the console (AbortController cancels the in-flight request).
 *
 * 9. An HTML artifact shows live in the message (FRE-1870). Ask the agent for a page with a
 *    button that counts clicks. A Markdown artifact shows live too (FRE-1949): publish a Markdown
 *    file, and the formatted page shows in the message with no tap, in the same frame.
 *    Expected: the page shows inside the card with no click, 320 px high on a phone and 384 px
 *    from md up, and the button works at once. The card keeps Expand, Open ↗ and Share. A page
 *    taller than the frame scrolls inside the frame.
 *
 * 10. Lazy frames (FRE-1870). Open a session with many HTML artifact cards and scroll.
 *    Expected: DevTools Elements shows an iframe only in the cards near the viewport (within
 *    600 px). A card far above or below shows an empty box of the same size. A page that was
 *    far away starts fresh when it comes back.
 *
 * 11. Only HTML and Markdown show live. A CSV, JSON, SVG, image or PDF card keeps the compact
 *    card, with no frame in the message (steps 1-7 hold for it).
 */

'use client';

import { useEffect, useState } from 'react';

import { getArtifactMetadata, postCardClick } from '@/lib/agui-client';
import type { ArtifactSummary } from '@/lib/agui-client';
import { ArtifactDownloadButton } from './ArtifactDownloadButton';
import { isHtmlArtifact, isMarkdownArtifact } from './ArtifactFrame';
import { ArtifactInlinePreview } from './ArtifactInlinePreview';
import { ArtifactViewer, canExpand, isDownloadOnly } from './ArtifactViewer';
import { builtByLabel } from '@/lib/artifact-builder';
import { useShareSheet } from './ShareSheetProvider';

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

// ---------------------------------------------------------------------------
// Loading skeleton
// ---------------------------------------------------------------------------

function CardSkeleton() {
  return (
    <div className="inline-flex flex-col gap-1.5 rounded-xl border border-line/60 bg-surface/60 px-3 py-2.5 my-1 w-full max-w-sm animate-pulse">
      <div className="flex items-center gap-2">
        <div className="h-4 w-10 rounded bg-line" />
        <div className="h-4 flex-1 rounded bg-line" />
      </div>
      <div className="h-3 w-4/5 rounded bg-line/70" />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

interface ArtifactCardProps {
  artifactId: string;
  fallbackHref: string;
  sessionId?: string;
  /**
   * True when the card was made from a gateway download link (a zip, FRE-1872). Its fallback is
   * plain text: a zip has no public URL to link to (ADR-0089 Addendum B).
   */
  downloadOnly?: boolean;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

/**
 * Inline artifact card for Tier 3 chat content (ADR-0070 D5).
 *
 * Rendered by MarkdownContent's link handler when an href matches the
 * artifacts host. Fetches metadata asynchronously; falls back to a plain
 * link on any error.
 */
export function ArtifactCard({
  artifactId,
  fallbackHref,
  sessionId,
  downloadOnly = false,
}: ArtifactCardProps) {
  const [meta, setMeta] = useState<ArtifactSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [viewerOpen, setViewerOpen] = useState(false);
  const shareSheet = useShareSheet();

  useEffect(() => {
    const ctrl = new AbortController();

    getArtifactMetadata(artifactId)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          setMeta(data);
        }
      })
      .catch(() => {
        // 404 or network error — fall back to plain link (meta stays null)
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoading(false);
      });

    return () => ctrl.abort();
  }, [artifactId]);

  if (loading) return <CardSkeleton />;

  // A zip has no public URL (the Worker would serve it as a page): it never links there.
  const isZip = meta ? isDownloadOnly(meta.content_type) : false;

  // Fallback — artifact not found or fetch failed
  if (!meta || (!isZip && !meta.public_url)) {
    if (downloadOnly) {
      return <span className="text-xs text-ink-muted">Download unavailable.</span>;
    }
    return (
      <a
        href={fallbackHref}
        target="_blank"
        rel="noopener noreferrer"
        className="text-accent underline underline-offset-2 hover:text-accent-hover"
      >
        {fallbackHref}
      </a>
    );
  }

  const label = contentTypeLabel(meta.content_type);
  const builtBy = builtByLabel(meta.built_by);
  const live = isHtmlArtifact(meta.content_type) || isMarkdownArtifact(meta.content_type);

  const handleExpand = () => {
    postCardClick(artifactId, 'inline', sessionId);
    setViewerOpen(true);
  };

  return (
    <>
      {/* Inline card. An HTML or Markdown artifact is wider: it shows the live page (FRE-1870, FRE-1949). */}
      <div
        className={`inline-flex flex-col gap-1 rounded-xl border border-line/60 bg-surface/60 px-3 py-2.5 my-1 w-full ${
          live ? 'max-w-xl' : 'max-w-sm'
        }`}
      >
        {/* Header row: type chip + title */}
        <div className="flex items-center gap-2">
          <span
            className="text-xs font-mono font-semibold tracking-wide px-1.5 py-0.5 rounded bg-line text-ink flex-shrink-0"
            aria-label={`Content type: ${meta.content_type}`}
          >
            {label}
          </span>
          <span className="text-sm font-medium text-ink truncate">
            {meta.title ?? meta.slug ?? 'Artifact'}
          </span>
        </div>

        {/* Summary */}
        {meta.summary && (
          <p className="text-xs text-ink-muted leading-relaxed line-clamp-2">
            {meta.summary}
          </p>
        )}

        {/* FRE-1999: the model that built the page, and the one that changed it. */}
        {builtBy && <p className="text-xs text-ink-muted">{builtBy}</p>}

        {live && meta.public_url && (
          <ArtifactInlinePreview publicUrl={meta.public_url} title={meta.title ?? 'Artifact'} />
        )}

        {/* Actions */}
        <div className="flex items-center gap-2 mt-0.5">
          {canExpand(meta.content_type) && (
            <button
              onClick={handleExpand}
              className="flex items-center gap-1 text-xs px-1.5 py-0.5 rounded hover:text-accent hover:bg-line/40 text-ink-muted transition-colors"
            >
              Expand
            </button>
          )}
          {isDownloadOnly(meta.content_type) ? (
            <ArtifactDownloadButton
              artifactId={artifactId}
              filename={`${meta.slug ?? artifactId}.zip`}
              onDownload={() => postCardClick(artifactId, 'standalone', sessionId)}
            />
          ) : (
            <a
              href={meta.public_url ?? undefined}
              target="_blank"
              rel="noopener noreferrer"
              onClick={() => postCardClick(artifactId, 'standalone', sessionId)}
              className="flex items-center gap-1 text-xs px-1.5 py-0.5 rounded hover:text-accent hover:bg-line/40 text-ink-muted transition-colors"
            >
              Open ↗
            </a>
          )}
          {/* ADR-0153 L9: Share only where the gateway says a link works. */}
          {shareSheet && meta.can_share_link === true && (
            <button
              onClick={() => shareSheet.openShareSheet(artifactId, meta.title ?? meta.slug)}
              className="flex items-center gap-1 text-xs px-1.5 py-0.5 rounded hover:text-accent hover:bg-line/40 text-ink-muted transition-colors"
            >
              Share
            </button>
          )}
        </div>
      </div>

      {/* Viewer overlay — rendered in place so it sits above the chat */}
      {viewerOpen && meta.public_url && (
        <ArtifactViewer
          artifactId={artifactId}
          publicUrl={meta.public_url}
          title={meta.title}
          contentType={meta.content_type}
          sessionId={sessionId}
          onClose={() => setViewerOpen(false)}
        />
      )}
    </>
  );
}
