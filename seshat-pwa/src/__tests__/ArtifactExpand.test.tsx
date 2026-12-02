/**
 * Expand follows the content type (FRE-1794 AC-4): a PDF has Open and no Expand, because browsers
 * do not show a PDF inside the sandboxed viewer (ADR-0089). Images keep both.
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

import type { ArtifactSummary } from '@/lib/agui-client';

const getArtifactMetadata = vi.fn();
const listArtifacts = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return {
    ...actual,
    getArtifactMetadata: (...args: unknown[]) => getArtifactMetadata(...args),
    listArtifacts: (...args: unknown[]) => listArtifacts(...args),
    listShareLinks: () => Promise.reject(new Error('forbidden')),
    postCardClick: vi.fn(),
  };
});

import { ArtifactCard } from '@/components/ArtifactCard';
import { ArtifactsIndex } from '@/components/ArtifactsIndex';

const PUBLIC_URL = 'https://artifacts.example.com/a-1';

function upload(contentType: string): ArtifactSummary {
  return {
    artifact_id: 'a-1',
    public_url: PUBLIC_URL,
    slug: null,
    title: 'My upload',
    summary: null,
    content_type: contentType,
    size_bytes: 10,
    tags: [],
    created_at: new Date().toISOString(),
  };
}

const CASES: ReadonlyArray<[string, boolean]> = [
  ['application/pdf', false],
  ['Application/PDF; charset=utf-8', false],
  ['image/jpeg', true],
  ['image/png', true],
  ['image/gif', true],
  ['image/webp', true],
  ['image/svg+xml', true],
  ['text/html; charset=utf-8', true],
];

beforeEach(() => {
  getArtifactMetadata.mockReset();
  listArtifacts.mockReset();
});

async function expectActions(expand: boolean) {
  expect(await screen.findByRole('link', { name: 'Open ↗' })).toHaveAttribute('href', PUBLIC_URL);
  expect(screen.queryAllByRole('button', { name: 'Expand' })).toHaveLength(expand ? 1 : 0);
}

describe.each(CASES)('%s', (contentType, expand) => {
  it(`chat card: Open, ${expand ? 'and' : 'no'} Expand`, async () => {
    getArtifactMetadata.mockResolvedValue(upload(contentType));
    render(<ArtifactCard artifactId="a-1" fallbackHref={PUBLIC_URL} />);
    await expectActions(expand);
  });

  it(`list row: Open, ${expand ? 'and' : 'no'} Expand`, async () => {
    listArtifacts.mockResolvedValue([upload(contentType)]);
    render(<ArtifactsIndex />);
    await expectActions(expand);
  });
});

it('a photo that did not load does not block the next photo from the list', async () => {
  listArtifacts.mockResolvedValue([
    { ...upload('image/jpeg'), title: 'First' },
    { ...upload('image/jpeg'), artifact_id: 'a-2', public_url: `${PUBLIC_URL}-2`, title: 'Second' },
  ]);
  render(<ArtifactsIndex />);
  const [first, second] = await screen.findAllByRole('button', { name: 'Expand' });
  fireEvent.click(first);
  fireEvent.error(screen.getByRole('img', { name: 'First' }));
  expect(screen.getByRole('alert')).toBeInTheDocument();

  // The keyboard can reach the list behind the open viewer.
  fireEvent.click(second);
  expect(screen.getByRole('img', { name: 'Second' })).toHaveAttribute('src', `${PUBLIC_URL}-2`);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
