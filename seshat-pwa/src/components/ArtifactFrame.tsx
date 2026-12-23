/**
 * ArtifactFrame — the one sandboxed iframe that shows an artifact page (ADR-0089 D2/D3).
 *
 * ArtifactViewer (the overlay) and ArtifactCard (the live preview in the chat, FRE-1870, FRE-1949) both
 * render their page through this component, so they cannot drift apart. The sandbox is
 * "allow-scripts": the page runs in a unique opaque origin with no PWA session, no storage, no
 * cookies and no parent navigation. NEVER add allow-same-origin: it would lift the opaque origin
 * and defeat the isolation model.
 *
 * The content rules (the CSP) are not an attribute of the frame. The artifact Worker sets them
 * in the response headers of the page (FRE-509), so the same `src` gives the same rules in every
 * frame. Do not add a `csp` attribute here: a second source of rules could differ from the
 * Worker's.
 */

'use client';

/** The sandbox tokens of every artifact frame. Never add allow-same-origin. */
export const ARTIFACT_FRAME_SANDBOX = 'allow-scripts';

/**
 * Whether the content type is an HTML page, which the chat shows live (FRE-1870).
 *
 * @param contentType The Content-Type of the artifact, with or without parameters.
 */
export function isHtmlArtifact(contentType: string): boolean {
  return contentType.split(';')[0].trim().toLowerCase() === 'text/html';
}

/**
 * Whether the content type is Markdown, which the chat also shows live (FRE-1949). The artifact
 * host sends it as a formatted HTML page under the same content rules as an HTML artifact.
 *
 * @param contentType The Content-Type of the artifact, with or without parameters.
 */
export function isMarkdownArtifact(contentType: string): boolean {
  return contentType.split(';')[0].trim().toLowerCase() === 'text/markdown';
}

interface ArtifactFrameProps {
  src: string;
  title: string;
  className?: string;
}

/** A sandboxed iframe for one artifact page. */
export function ArtifactFrame({ src, title, className }: ArtifactFrameProps) {
  return (
    <iframe
      src={src}
      sandbox={ARTIFACT_FRAME_SANDBOX}
      referrerPolicy="no-referrer"
      className={className}
      title={title}
    />
  );
}
