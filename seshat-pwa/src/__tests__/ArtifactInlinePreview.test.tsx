/**
 * FRE-1870: an HTML artifact shows live inside the chat message, in the same sandboxed frame as
 * the viewer (ADR-0089). FRE-1949: a Markdown artifact does the same. Other content types keep
 * the compact card.
 */

import { act, fireEvent, render, screen } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

import type { ArtifactSummary } from '@/lib/agui-client';

const getArtifactMetadata = vi.fn();
const postCardClick = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return {
    ...actual,
    getArtifactMetadata: (...args: unknown[]) => getArtifactMetadata(...args),
    listShareLinks: () => Promise.reject(new Error('forbidden')),
    postCardClick: (...args: unknown[]) => postCardClick(...args),
    fetchArtifactExport: vi.fn(),
  };
});

import { ArtifactCard } from '@/components/ArtifactCard';
import { ArtifactViewer } from '@/components/ArtifactViewer';
import { ShareSheetProvider } from '@/components/ShareSheetProvider';

const PUBLIC_URL = 'https://artifacts.example.com/a-1';
const HTML = 'text/html; charset=utf-8';

function artifact(contentType: string): ArtifactSummary {
  return {
    artifact_id: 'a-1',
    public_url: PUBLIC_URL,
    slug: null,
    title: 'Click counter',
    summary: 'A button that counts clicks',
    content_type: contentType,
    size_bytes: 10,
    tags: [],
    created_at: new Date().toISOString(),
  };
}

async function renderCard(contentType: string) {
  getArtifactMetadata.mockResolvedValue(artifact(contentType));
  const view = render(<ArtifactCard artifactId="a-1" fallbackHref={PUBLIC_URL} />);
  await screen.findByRole('link', { name: 'Open ↗' });
  return view;
}

/** The attributes that set the sandbox, the referrer rule and the page of a frame. */
function frameRules(frame: Element | null) {
  return {
    sandbox: frame?.getAttribute('sandbox'),
    referrerpolicy: frame?.getAttribute('referrerpolicy'),
    src: frame?.getAttribute('src'),
    csp: frame?.getAttribute('csp'),
  };
}

beforeEach(() => {
  getArtifactMetadata.mockReset();
});

describe('HTML artifact card: live frame with no click', () => {
  it('renders the page in an iframe as soon as the metadata loads', async () => {
    const { container } = await renderCard(HTML);
    const frame = container.querySelector('iframe');
    expect(frame).not.toBeNull();
    expect(frame).toHaveAttribute('src', PUBLIC_URL);
  });

  it('uses the same sandbox, referrer policy, source and content rules as the viewer', async () => {
    const { container } = await renderCard(HTML);
    const inline = container.querySelector('iframe');

    const viewer = render(
      <ArtifactViewer
        artifactId="a-1"
        publicUrl={PUBLIC_URL}
        title="Click counter"
        contentType={HTML}
        onClose={vi.fn()}
      />,
    );
    const overlay = viewer.container.querySelector('iframe');

    expect(frameRules(inline)).toEqual(frameRules(overlay));
    expect(inline).toHaveAttribute('sandbox', 'allow-scripts');
    expect(inline?.getAttribute('sandbox')).not.toContain('allow-same-origin');
    expect(inline).toHaveAttribute('referrerpolicy', 'no-referrer');
    // The content rules come from the artifact host's headers, not from a frame attribute.
    expect(inline).not.toHaveAttribute('csp');
  });

  it('keeps Expand, Open and the title and summary', async () => {
    await renderCard(HTML);
    expect(screen.getByRole('button', { name: 'Expand' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open ↗' })).toHaveAttribute('href', PUBLIC_URL);
    expect(screen.getByText('Click counter')).toBeInTheDocument();
    expect(screen.getByText('A button that counts clicks')).toBeInTheDocument();
  });

  it('Expand opens the viewer with its own frame, and the chat frame stays', async () => {
    const { container } = await renderCard(HTML);
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.querySelector('iframe')).toHaveAttribute('sandbox', 'allow-scripts');
    expect(container.querySelectorAll('iframe')).toHaveLength(2);
  });

  it('gives the frame a fixed height with internal scroll, not a growing card', async () => {
    await renderCard(HTML);
    const box = screen.getByTestId('artifact-inline-preview');
    expect(box.className).toContain('h-80');
    expect(box.className).toContain('md:h-96');
    expect(box.className).toContain('w-full');
  });
});

describe.each([
  ['text/markdown; charset=utf-8'],
  ['text/markdown'],
  ['Text/Markdown; Charset=UTF-8'],
])('%s card (FRE-1949)', (contentType) => {
  it('renders a live frame with no click, with the same rules as the HTML card', async () => {
    const html = await renderCard(HTML);
    const htmlRules = frameRules(html.container.querySelector('iframe'));
    html.unmount();

    const { container } = await renderCard(contentType);
    const frame = container.querySelector('iframe');
    expect(frame).not.toBeNull();
    expect(screen.getByTestId('artifact-inline-preview').className).toContain('h-80');
    expect(frameRules(frame)).toEqual(htmlRules);
    expect(frame).toHaveAttribute('sandbox', 'allow-scripts');
  });
});

describe('Markdown card keeps its actions (FRE-1949)', () => {
  it('keeps Expand, Open and Share', async () => {
    getArtifactMetadata.mockResolvedValue({
      ...artifact('text/markdown; charset=utf-8'),
      can_share_link: true,
    });
    const { container } = render(
      <ShareSheetProvider>
        <ArtifactCard artifactId="a-1" fallbackHref={PUBLIC_URL} />
      </ShareSheetProvider>,
    );
    await screen.findByRole('link', { name: 'Open ↗' });
    expect(screen.getByRole('link', { name: 'Open ↗' })).toHaveAttribute('href', PUBLIC_URL);
    expect(screen.getByRole('button', { name: 'Share' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.querySelector('iframe')).toHaveAttribute('sandbox', 'allow-scripts');
    expect(container.querySelectorAll('iframe')).toHaveLength(2);
  });

  it('keeps the MD type chip, the title and the summary above the frame', async () => {
    await renderCard('text/markdown; charset=utf-8');
    expect(screen.getByText('MD')).toBeInTheDocument();
    expect(screen.getByText('Click counter')).toBeInTheDocument();
    expect(screen.getByText('A button that counts clicks')).toBeInTheDocument();
  });

  it('records the same card_click event as an HTML card: only Expand, none for the frame', async () => {
    for (const type of [HTML, 'text/markdown; charset=utf-8']) {
      postCardClick.mockClear();
      getArtifactMetadata.mockResolvedValue(artifact(type));
      const { unmount } = render(<ArtifactCard artifactId="a-1" fallbackHref={PUBLIC_URL} />);
      await screen.findByRole('link', { name: 'Open ↗' });
      expect(postCardClick).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
      expect(postCardClick).toHaveBeenCalledTimes(1);
      expect(postCardClick).toHaveBeenCalledWith('a-1', 'inline', undefined);
      unmount();
    }
  });
});

describe.each([
  ['application/pdf'],
  ['text/markdown-extra'],
  ['text/x-markdown'],
  ['text/plain'],
  ['text/csv; charset=utf-8'],
  ['application/json'],
  ['image/png'],
  ['image/svg+xml'],
])('%s card keeps the compact card', (contentType) => {
  it('renders no frame in the message', async () => {
    const { container } = await renderCard(contentType);
    expect(container.querySelector('iframe')).toBeNull();
    expect(screen.queryByTestId('artifact-inline-preview')).toBeNull();
  });
});

describe('lazy frames', () => {
  type Callback = (entries: Array<{ isIntersecting: boolean }>) => void;
  let callback: Callback | null = null;
  const disconnect = vi.fn();

  beforeEach(() => {
    callback = null;
    disconnect.mockReset();
    class FakeObserver {
      constructor(cb: Callback) {
        callback = cb;
      }
      observe() {}
      unobserve() {}
      disconnect() {
        disconnect();
      }
    }
    vi.stubGlobal('IntersectionObserver', FakeObserver);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('holds an empty box of the same size until the card is near the viewport', async () => {
    const { container } = await renderCard(HTML);
    expect(screen.getByTestId('artifact-inline-preview')).toBeInTheDocument();
    expect(container.querySelector('iframe')).toBeNull();

    act(() => callback?.([{ isIntersecting: true }]));
    expect(container.querySelector('iframe')).toHaveAttribute('src', PUBLIC_URL);
  });

  it('unloads the frame when the card is far from the viewport', async () => {
    const { container } = await renderCard(HTML);
    act(() => callback?.([{ isIntersecting: true }]));
    expect(container.querySelector('iframe')).not.toBeNull();

    act(() => callback?.([{ isIntersecting: false }]));
    expect(container.querySelector('iframe')).toBeNull();
    expect(screen.getByTestId('artifact-inline-preview')).toBeInTheDocument();
  });

  it('stops observing when the card unmounts', async () => {
    const { unmount } = await renderCard(HTML);
    unmount();
    expect(disconnect).toHaveBeenCalled();
  });
});
