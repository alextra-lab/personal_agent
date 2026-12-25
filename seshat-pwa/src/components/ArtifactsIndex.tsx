/**
 * ArtifactsIndex — compact list view for the /artifacts route (FRE-368).
 *
 * Tight table-like rows: type chip + title + summary + timestamp + actions.
 * No card grid — one row per artifact, scannable at a glance.
 *
 * MANUAL TEST PLAN
 * ================
 * 1. Navigate to /artifacts from the session drawer.
 *    Expected: compact list of rows, newest first. Each row fits on one line
 *    on iPad landscape; summary truncates with ellipsis on narrow viewports.
 *
 * 2. "← Conversations" back link returns to the most recent session (/).
 *
 * 3. Tap Expand on any row → ArtifactViewer drawer opens.
 *    Tap ESC or backdrop → closes and returns to list.
 *
 * 4. Tap Open ↗ → opens in new tab (Safari on iOS home-screen PWA).
 *
 * 5. Empty state: "No artifacts yet — ask the agent to make you one."
 *
 * 6. Network error: "Could not load artifacts." — no crash.
 *
 * 7. Tap Uploads (FRE-1788) → the list shows uploaded files (photos, PDFs) with
 *    the same row actions. Tap Pages → the agent-made pages show again.
 *    A PDF row has Open ↗ and no Expand (FRE-1794).
 */

'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';

import { listArtifacts, listShareLinks } from '@/lib/agui-client';
import type { ArtifactSummary } from '@/lib/agui-client';
import { builtByLabel } from '@/lib/artifact-builder';
import { ArtifactDownloadButton } from './ArtifactDownloadButton';
import { ArtifactViewer, canExpand, isDownloadOnly } from './ArtifactViewer';
import { useShareSheet } from './ShareSheetProvider';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function relativeTime(iso: string): string {
  const diffMs = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diffMs / 60_000);
  if (mins < 60) return `${Math.max(mins, 1)}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  return `${Math.floor(hrs / 24)}d`;
}

function contentTypeLabel(ct: string): string {
  const map: Record<string, string> = {
    'text/html; charset=utf-8': 'HTML',
    'text/markdown; charset=utf-8': 'MD',
    // Uploads store the media type with no charset (FRE-1788).
    'text/markdown': 'MD',
    'text/plain': 'TXT',
    'text/csv; charset=utf-8': 'CSV',
    'application/json': 'JSON',
    'image/png': 'PNG',
    'image/svg+xml': 'SVG',
  };
  return map[ct] ?? ct.split('/')[1]?.toUpperCase() ?? 'FILE';
}

// The list shows one artifact type at a time (FRE-1788). Pages is the default.
type ListKind = 'artifact' | 'upload';

const KIND_TABS: ReadonlyArray<{ kind: ListKind; label: string }> = [
  { kind: 'artifact', label: 'Pages' },
  { kind: 'upload', label: 'Uploads' },
];

const EMPTY_TEXT: Record<ListKind, string> = {
  artifact: 'No artifacts yet — ask the agent to make you one.',
  upload: 'No uploads yet.',
};

const ERROR_TEXT: Record<ListKind, string> = {
  artifact: 'Could not load artifacts.',
  upload: 'Could not load uploads.',
};

// ---------------------------------------------------------------------------
// Row skeleton
// ---------------------------------------------------------------------------

function ListSkeleton() {
  return (
    <div className="divide-y divide-line">
      {Array.from({ length: 5 }).map((_, i) => (
        <div key={i} className="flex items-center gap-3 px-4 py-3 animate-pulse">
          <div className="h-4 w-10 rounded bg-line flex-shrink-0" />
          <div className="h-4 w-40 rounded bg-line flex-shrink-0" />
          <div className="h-3 flex-1 rounded bg-line/60" />
          <div className="h-3 w-8 rounded bg-line/40 flex-shrink-0" />
        </div>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

/** Compact list view for the /artifacts route. */
export function ArtifactsIndex() {
  const [kind, setKind] = useState<ListKind>('artifact');
  const [items, setItems] = useState<ArtifactSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [viewing, setViewing] = useState<ArtifactSummary | null>(null);
  const shareSheet = useShareSheet();
  // ADR-0153 L9: the view of links is for link creators. The list endpoint answers 403 for any
  // other caller, so a successful read is the signal. The page shows one list at a time, so a
  // creator whose shareable items are in the other list still finds the view.
  const [isLinkCreator, setIsLinkCreator] = useState(false);
  const showSharedLinks = isLinkCreator || items.some((item) => item.can_share_link === true);

  useEffect(() => {
    let cancelled = false;
    listShareLinks()
      .then(() => {
        if (!cancelled) setIsLinkCreator(true);
      })
      .catch(() => {
        // 403 (not a link creator) or a network failure: the link stays hidden.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Clear the old list in the same render as the switch, so it does not show under the new filter.
  const selectKind = (next: ListKind) => {
    if (next === kind) return;
    setItems([]);
    setError(null);
    setLoading(true);
    setKind(next);
  };

  useEffect(() => {
    let cancelled = false;
    listArtifacts({ type: kind, k: 50 })
      .then((next) => {
        if (!cancelled) setItems(next);
      })
      .catch(() => {
        if (!cancelled) setError(ERROR_TEXT[kind]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [kind]);

  return (
    <div className="min-h-full bg-bg text-ink flex flex-col">
      {/* Viewer overlay */}
      {viewing?.public_url && (
        <ArtifactViewer
          key={viewing.artifact_id}
          artifactId={viewing.artifact_id}
          publicUrl={viewing.public_url}
          title={viewing.title}
          contentType={viewing.content_type}
          onClose={() => setViewing(null)}
        />
      )}

      {/* Header */}
      <header className="flex items-center gap-3 px-4 border-b border-line bg-bg/80 backdrop-blur-sm flex-shrink-0"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.75rem)', paddingBottom: '0.75rem' }}
      >
        <Link
          href="/"
          className="flex items-center gap-1 text-sm text-ink-muted hover:text-ink transition-colors"
        >
          ← Conversations
        </Link>
        <span className="text-line" aria-hidden="true">|</span>
        <h1 className="text-sm font-semibold text-ink">Artifacts</h1>
        {showSharedLinks && (
          <Link
            href="/shared-links"
            className="ml-auto text-sm text-ink-muted hover:text-ink transition-colors"
          >
            Shared links
          </Link>
        )}
      </header>

      {/* List filter (FRE-1788): agent-made pages or uploaded files */}
      <div
        role="group"
        aria-label="Show"
        className="flex items-center gap-1 px-4 py-2 border-b border-line flex-shrink-0"
      >
        {KIND_TABS.map((tab) => (
          <button
            key={tab.kind}
            type="button"
            aria-pressed={kind === tab.kind}
            onClick={() => selectKind(tab.kind)}
            className={[
              'text-xs px-2 py-1 rounded transition-colors',
              kind === tab.kind ? 'bg-line text-ink font-semibold' : 'text-ink-muted hover:text-ink',
            ].join(' ')}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* List */}
      <main className="flex-1 overflow-y-auto">
        {loading && <ListSkeleton />}

        {error && (
          <p className="px-4 py-6 text-sm text-red-700 dark:text-red-400">{error}</p>
        )}

        {!loading && !error && items.length === 0 && (
          <div className="flex flex-col items-center justify-center py-24 text-ink-muted">
            <p className="text-sm">{EMPTY_TEXT[kind]}</p>
          </div>
        )}

        {!loading && !error && items.length > 0 && (
          <div className="divide-y divide-line/60">
            {items.map((item) => (
              <div
                key={item.artifact_id}
                className="flex items-center gap-3 px-4 py-2.5 hover:bg-line/40 transition-colors"
              >
                {/* Type chip */}
                <span className="text-xs font-mono font-semibold tracking-wide px-1.5 py-0.5 rounded bg-line text-ink flex-shrink-0 w-10 text-center">
                  {contentTypeLabel(item.content_type)}
                </span>

                {/* Title — fixed width, truncated; FRE-1999: the model(s) that built it below */}
                <div className="w-40 flex-shrink-0 min-w-0">
                  <div className="text-sm font-medium text-ink truncate">
                    {item.title ?? item.slug ?? 'Artifact'}
                  </div>
                  {builtByLabel(item.built_by) && (
                    <div className="text-[11px] text-ink-muted truncate" title={builtByLabel(item.built_by) ?? undefined}>
                      {builtByLabel(item.built_by)}
                    </div>
                  )}
                </div>

                {/* Summary — fills remaining space */}
                <span className="text-xs text-ink-muted truncate flex-1 hidden sm:block">
                  {item.summary ?? ''}
                </span>

                {/* Timestamp */}
                <span className="text-xs text-ink-muted flex-shrink-0 w-8 text-right">
                  {relativeTime(item.created_at)}
                </span>

                {/* Actions */}
                {(item.public_url || isDownloadOnly(item.content_type)) && (
                  <div className="flex items-center gap-2 flex-shrink-0">
                    {canExpand(item.content_type) && (
                      <button
                        onClick={() => setViewing(item)}
                        className="text-xs text-ink-muted hover:text-accent transition-colors"
                      >
                        Expand
                      </button>
                    )}
                    {isDownloadOnly(item.content_type) ? (
                      <ArtifactDownloadButton
                        artifactId={item.artifact_id}
                        filename={`${item.slug ?? item.artifact_id}.zip`}
                      />
                    ) : (
                      <a
                        href={item.public_url ?? undefined}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-xs text-ink-muted hover:text-accent transition-colors"
                      >
                        Open ↗
                      </a>
                    )}
                  </div>
                )}
                {/* A share link does not need the artifact host, so Share does not need public_url. */}
                {shareSheet && item.can_share_link === true && (
                  <button
                    onClick={() => shareSheet.openShareSheet(item.artifact_id, item.title ?? item.slug)}
                    className="text-xs text-ink-muted hover:text-accent transition-colors flex-shrink-0"
                  >
                    Share
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </main>
    </div>
  );
}
