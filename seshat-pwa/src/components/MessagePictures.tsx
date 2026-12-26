'use client';

/**
 * The row of pictures under an answer (FRE-2006): each with its title, its site and a link to the page.
 *
 * - The pictures come from the gateway only, as object URLs. No foreign address is ever an image source.
 * - After the retention (7 days by default) the row is one line: "Pictures expired. Ask again to see them."
 * - A place whose picture is missing, failed on the server or fails to load keeps its title and its link,
 *   and shows a plain box instead of a broken image.
 * - Tap on a picture opens it large. Swipe (or the arrow buttons, or the arrow keys) goes to the next one.
 *   Escape or the close button leaves. The link opens the page in a new tab.
 * - Titles and sites are plain text, never Markdown.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

import {
  SHOW_PICTURES_TOOL,
  fetchPictureUrl,
  listPictures,
  safeHttpUrl,
  type PicturePlace,
} from '@/lib/pictures';
import type { ToolSummaryEntry } from '@/lib/types';

/** Whether the stored call history of a turn holds a `show_pictures` call that did not fail. */
export function turnShowedPictures(tools: readonly ToolSummaryEntry[] | undefined): boolean {
  return (tools ?? []).some((t) => t.name === SHOW_PICTURES_TOOL && t.status !== 'failed');
}

interface MessagePicturesProps {
  sessionId?: string;
  traceId?: string;
  /** True when the turn called `show_pictures`: only then the places are asked for. */
  expected: boolean;
}

type Urls = Readonly<Record<string, string | 'error'>>;

function PageLink({ place, className }: { place: PicturePlace; className?: string }) {
  const href = safeHttpUrl(place.link);
  if (href === null) return null;
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className={`underline text-accent hover:text-accent-hover ${className ?? ''}`}
    >
      Open page
    </a>
  );
}

export function MessagePictures({ sessionId, traceId, expected }: MessagePicturesProps) {
  const [places, setPlaces] = useState<PicturePlace[]>([]);
  const [urls, setUrls] = useState<Urls>({});
  const [open, setOpen] = useState<number | null>(null);
  const created = useRef<string[]>([]);

  useEffect(() => {
    if (!expected || !sessionId || !traceId) return;
    let cancelled = false;
    listPictures(sessionId, traceId)
      .then((list) => {
        if (!cancelled) setPlaces(list);
      })
      .catch(() => {
        // No row of pictures: the answer reads as before.
      });
    return () => {
      cancelled = true;
    };
  }, [expected, sessionId, traceId]);

  useEffect(() => {
    let cancelled = false;
    for (const place of places) {
      if (place.status !== 'ok') continue;
      fetchPictureUrl(place.id)
        .then((url) => {
          if (cancelled) {
            URL.revokeObjectURL(url);
            return;
          }
          created.current.push(url);
          setUrls((prev) => ({ ...prev, [place.id]: url }));
        })
        .catch(() => {
          if (!cancelled) setUrls((prev) => ({ ...prev, [place.id]: 'error' }));
        });
    }
    return () => {
      cancelled = true;
    };
  }, [places]);

  useEffect(
    () => () => {
      for (const url of created.current) URL.revokeObjectURL(url);
      created.current = [];
    },
    [],
  );

  // The pictures that can be opened, in order. A place with no picture is not part of the swipe.
  const shown = places.filter((p) => p.status === 'ok' && urls[p.id] !== undefined && urls[p.id] !== 'error');

  if (places.length === 0) return null;
  // The retention ended (7 days by default): nothing of the search result is shown, only this note.
  if (places.some((p) => p.status === 'expired')) {
    return (
      <p data-testid="pictures-expired" className="mt-3 text-sm text-ink-muted">
        Pictures expired. Ask again to see them.
      </p>
    );
  }
  const current = open === null ? null : (shown[open] ?? null);

  return (
    <div data-testid="message-pictures" className="mt-3">
      <ul className="flex gap-3 overflow-x-auto pb-2 snap-x snap-mandatory list-none p-0 m-0">
        {places.map((place) => {
          const url = urls[place.id];
          const index = shown.findIndex((p) => p.id === place.id);
          return (
            <li key={place.id} className="snap-start shrink-0 w-40" data-testid="picture-place">
              {index >= 0 && typeof url === 'string' ? (
                <button
                  type="button"
                  onClick={() => setOpen(index)}
                  className="block w-full h-28 rounded-lg overflow-hidden border border-line bg-surface"
                  aria-label={`Open picture: ${place.title}`}
                >
                  {/* eslint-disable-next-line @next/next/no-img-element -- an object URL made from the gateway's own bytes */}
                  <img src={url} alt={place.title} className="w-full h-full object-cover" />
                </button>
              ) : (
                <div
                  data-testid="picture-placeholder"
                  className="w-full h-28 rounded-lg border border-line bg-surface text-ink-muted text-xs flex items-center justify-center text-center px-2"
                >
                  {place.status === 'ok' && url === undefined ? 'Loading…' : 'Picture not available'}
                </div>
              )}
              <p className="mt-1 text-xs text-ink leading-snug break-words line-clamp-2">{place.title}</p>
              <p className="text-xs text-ink-muted break-words truncate">{place.site}</p>
              <PageLink place={place} className="text-xs" />
            </li>
          );
        })}
      </ul>
      {current !== null && open !== null && (
        <Lightbox
          place={current}
          url={urls[current.id] as string}
          index={open}
          count={shown.length}
          onMove={(next) => setOpen(next)}
          onClose={() => setOpen(null)}
        />
      )}
    </div>
  );
}

interface LightboxProps {
  place: PicturePlace;
  url: string;
  index: number;
  count: number;
  onMove: (next: number) => void;
  onClose: () => void;
}

const SWIPE_PX = 50;

function Lightbox({ place, url, index, count, onMove, onClose }: LightboxProps) {
  const startX = useRef<number | null>(null);

  const go = useCallback(
    (step: number) => {
      const next = index + step;
      if (next >= 0 && next < count) onMove(next);
    },
    [index, count, onMove],
  );

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
      else if (event.key === 'ArrowRight') go(1);
      else if (event.key === 'ArrowLeft') go(-1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [go, onClose]);

  // A portal: no ancestor of the message (a transform, an overflow) can place or clip the full-screen view.
  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Picture ${index + 1} of ${count}`}
      data-testid="picture-lightbox"
      className="fixed inset-0 z-50 bg-black/90 flex flex-col"
    >
      <div className="flex items-center justify-between px-4 py-2 text-white text-sm">
        <span>
          {index + 1} / {count}
        </span>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close picture"
          className="min-w-[44px] min-h-[44px] text-2xl leading-none"
        >
          ×
        </button>
      </div>
      <div
        className="relative flex-1 min-h-0 flex items-center justify-center touch-pan-y select-none"
        onPointerDown={(e) => {
          startX.current = e.clientX;
        }}
        onPointerUp={(e) => {
          if (startX.current === null) return;
          const dx = e.clientX - startX.current;
          startX.current = null;
          if (dx <= -SWIPE_PX) go(1);
          else if (dx >= SWIPE_PX) go(-1);
        }}
        onPointerCancel={() => {
          startX.current = null;
        }}
        data-testid="picture-swipe-area"
      >
        {/* eslint-disable-next-line @next/next/no-img-element -- an object URL made from the gateway's own bytes */}
        <img
          src={url}
          alt={place.title}
          draggable={false}
          className="max-w-full max-h-full object-contain"
          data-testid="picture-large"
        />
        {index > 0 && (
          <button
            type="button"
            onClick={() => go(-1)}
            aria-label="Previous picture"
            className="absolute left-1 top-1/2 -translate-y-1/2 min-w-[44px] min-h-[44px] rounded-full bg-black/50 text-white text-xl"
          >
            ‹
          </button>
        )}
        {index < count - 1 && (
          <button
            type="button"
            onClick={() => go(1)}
            aria-label="Next picture"
            className="absolute right-1 top-1/2 -translate-y-1/2 min-w-[44px] min-h-[44px] rounded-full bg-black/50 text-white text-xl"
          >
            ›
          </button>
        )}
      </div>
      <div className="px-4 py-3 text-white text-sm space-y-0.5 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
        <p className="break-words">{place.title}</p>
        <p className="text-xs opacity-70 break-words">{place.site}</p>
        <PageLink place={place} className="text-xs !text-sky-300" />
      </div>
    </div>,
    document.body,
  );
}
