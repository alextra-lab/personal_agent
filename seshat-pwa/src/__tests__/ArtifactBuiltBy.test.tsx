/**
 * FRE-1999 AC-5: the artifact card and the artifact list show the model that built the page.
 * A page that another model changed later shows both, in order. An old page shows nothing.
 */

import { render, screen } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

import type { ArtifactSummary } from '@/lib/agui-client';

const getArtifactMetadata = vi.fn();
const listArtifacts = vi.fn();
const listShareLinks = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return {
    ...actual,
    getArtifactMetadata: (...args: unknown[]) => getArtifactMetadata(...args),
    listArtifacts: (...args: unknown[]) => listArtifacts(...args),
    listShareLinks: (...args: unknown[]) => listShareLinks(...args),
    postCardClick: vi.fn(),
  };
});

import { ShareLinkError } from '@/lib/agui-client';
import { ArtifactCard } from '@/components/ArtifactCard';
import { ArtifactsIndex } from '@/components/ArtifactsIndex';
import { ShareSheetProvider } from '@/components/ShareSheetProvider';
import { builtByLabel } from '@/lib/artifact-builder';

function meta(id: string, extra: Partial<ArtifactSummary>): ArtifactSummary {
  return {
    artifact_id: id,
    public_url: `https://artifacts.example.com/${id}`,
    slug: id,
    title: `Title ${id}`,
    summary: null,
    content_type: 'text/html; charset=utf-8',
    size_bytes: 10,
    tags: [],
    created_at: new Date().toISOString(),
    ...extra,
  };
}

beforeEach(() => {
  getArtifactMetadata.mockReset();
  listArtifacts.mockReset();
  listShareLinks.mockReset();
  listShareLinks.mockRejectedValue(new ShareLinkError(403, 'Forbidden'));
});

describe('builtByLabel', () => {
  it.each([
    [undefined, null],
    [[], null],
    [['model-a'], 'Built by model-a'],
    [['model-a', 'model-b'], 'Built by model-a, changed by model-b'],
    [['model-a', 'model-b', 'model-c'], 'Built by model-a, changed by model-b, then by model-c'],
  ])('%j gives %j', (input, expected) => {
    expect(builtByLabel(input as string[] | undefined)).toBe(expected);
  });
});

describe('the artifact card', () => {
  it('shows the model that built the page', async () => {
    getArtifactMetadata.mockResolvedValue(meta('a-1', { built_by: ['model-a'] }));
    render(<ArtifactCard artifactId="a-1" fallbackHref="https://artifacts.example.com/a-1" />);
    expect(await screen.findByText('Built by model-a')).toBeInTheDocument();
  });

  it('shows both models, in order, for a page that another model changed', async () => {
    getArtifactMetadata.mockResolvedValue(meta('a-2', { built_by: ['model-a', 'model-b'] }));
    render(<ArtifactCard artifactId="a-2" fallbackHref="https://artifacts.example.com/a-2" />);
    expect(await screen.findByText('Built by model-a, changed by model-b')).toBeInTheDocument();
  });

  it.each([
    ['an empty list', { built_by: [] }],
    ['no field (an old page)', {}],
  ])('shows nothing for %s', async (_label, extra) => {
    getArtifactMetadata.mockResolvedValue(meta('a-3', extra));
    render(<ArtifactCard artifactId="a-3" fallbackHref="https://artifacts.example.com/a-3" />);
    await screen.findByRole('button', { name: 'Expand' });
    expect(screen.queryByText(/Built by/)).not.toBeInTheDocument();
  });
});

describe('the artifact list', () => {
  it('shows the model on each row, and nothing for an old page', async () => {
    listArtifacts.mockResolvedValue([
      meta('l-1', { built_by: ['model-a', 'model-b'] }),
      meta('l-2', { built_by: ['model-c'] }),
      meta('l-3', { built_by: [] }),
    ]);
    render(
      <ShareSheetProvider>
        <ArtifactsIndex />
      </ShareSheetProvider>,
    );
    expect(await screen.findByText('Built by model-a, changed by model-b')).toBeInTheDocument();
    expect(screen.getByText('Built by model-c')).toBeInTheDocument();
    expect(screen.getAllByText(/Built by/)).toHaveLength(2);
  });
});
