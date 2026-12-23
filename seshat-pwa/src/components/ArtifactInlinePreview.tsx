/**
 * ArtifactInlinePreview — an HTML or Markdown artifact shown live inside the chat message
 * (FRE-1870, FRE-1949). The artifact host sends Markdown as a formatted page, so the frame is the
 * same for both.
 *
 * The page runs in ArtifactFrame, the same sandboxed iframe as the viewer overlay, so the sandbox
 * and the content rules are the same. This component only decides WHEN the frame is live.
 *
 * Choices (the design is owner-led; each can change):
 * - Fixed height, h-80 (320 px) on a phone and h-96 (384 px) from md up. A taller page scrolls
 *   inside the frame. The frame is as wide as the card.
 * - Lazy: the frame loads when the placeholder comes within LIVE_MARGIN of the viewport, and
 *   unloads when it is further away. A long session with many artifacts holds a few live frames
 *   at once, not one for each artifact. The cost: a page that scrolled far away loses its state
 *   (a click count, for example) and starts fresh when it comes back. Expand keeps its own copy.
 * - No IntersectionObserver (an old browser, a test DOM): the frame is live at once.
 */

'use client';

import { useEffect, useRef, useState } from 'react';

import { ArtifactFrame } from './ArtifactFrame';

/** How far outside the viewport a frame stays live. */
const LIVE_MARGIN = '600px';

interface ArtifactInlinePreviewProps {
  publicUrl: string;
  title: string;
}

/** A live, lazy, fixed-height frame for one HTML or Markdown artifact. */
export function ArtifactInlinePreview({ publicUrl, title }: ArtifactInlinePreviewProps) {
  const boxRef = useRef<HTMLDivElement>(null);
  const supportsObserver = typeof IntersectionObserver !== 'undefined';
  const [live, setLive] = useState(!supportsObserver);

  useEffect(() => {
    const box = boxRef.current;
    if (!supportsObserver || !box) return;
    const observer = new IntersectionObserver(
      (entries) => {
        const last = entries[entries.length - 1];
        if (last) setLive(last.isIntersecting);
      },
      { rootMargin: LIVE_MARGIN },
    );
    observer.observe(box);
    return () => observer.disconnect();
  }, [supportsObserver]);

  return (
    <div
      ref={boxRef}
      data-testid="artifact-inline-preview"
      className="h-80 md:h-96 w-full overflow-hidden rounded-lg border border-line/60 bg-white"
    >
      {live && <ArtifactFrame src={publicUrl} title={title} className="h-full w-full bg-white" />}
    </div>
  );
}
