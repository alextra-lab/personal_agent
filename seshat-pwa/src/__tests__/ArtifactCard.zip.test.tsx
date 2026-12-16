/**
 * A zip artifact is a download and nothing else (FRE-1872, ADR-0089 Addendum B).
 * The card shows Download, no Expand, no Open link and no frame.
 */

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

import type { ArtifactSummary } from '@/lib/agui-client';

const getArtifactMetadata = vi.fn();
const fetchArtifactDownload = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return {
    ...actual,
    getArtifactMetadata: (...args: unknown[]) => getArtifactMetadata(...args),
    fetchArtifactDownload: (...args: unknown[]) => fetchArtifactDownload(...args),
    postCardClick: vi.fn(),
  };
});

import { ArtifactCard } from '@/components/ArtifactCard';
import { MarkdownContent } from '@/components/MarkdownContent';
import { canExpand, isDownloadOnly } from '@/components/ArtifactViewer';

function meta(extra: Partial<ArtifactSummary>): ArtifactSummary {
  return {
    artifact_id: 'z-1',
    public_url: 'https://artifacts.example.com/z-1',
    slug: 'iban-validator',
    title: 'IBAN validator',
    summary: 'Python package with 19 tests',
    content_type: 'application/zip',
    size_bytes: 1234,
    tags: [],
    created_at: new Date().toISOString(),
    ...extra,
  };
}

beforeEach(() => {
  getArtifactMetadata.mockReset();
  fetchArtifactDownload.mockReset();
});

describe('zip artifact card', () => {
  it('shows Download, and no Expand, no Open link and no frame', async () => {
    getArtifactMetadata.mockResolvedValue(meta({}));
    const { container } = render(
      <ArtifactCard artifactId="z-1" fallbackHref="https://artifacts.example.com/z-1" />,
    );

    expect(await screen.findByRole('button', { name: 'Download' })).toBeInTheDocument();
    expect(screen.getByText('ZIP')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Expand' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /Open/ })).not.toBeInTheDocument();
    expect(container.querySelector('iframe')).toBeNull();
  });

  it('renders a zip card from a summary with no public URL, and no link at all', async () => {
    getArtifactMetadata.mockResolvedValue(meta({ public_url: null }));
    render(<ArtifactCard artifactId="z-1" fallbackHref="https://artifacts.example.com/z-1" />);

    expect(await screen.findByRole('button', { name: 'Download' })).toBeInTheDocument();
    expect(screen.queryAllByRole('link')).toHaveLength(0);
  });

  it('shows no public link in the fallback of a download card', async () => {
    getArtifactMetadata.mockRejectedValue(new Error('404'));
    render(
      <ArtifactCard
        artifactId="z-1"
        fallbackHref="/api/v1/artifacts/z-1/download"
        downloadOnly
      />,
    );

    expect(await screen.findByText('Download unavailable.')).toBeInTheDocument();
    expect(screen.queryAllByRole('link')).toHaveLength(0);
  });

  it('makes a download card from a gateway download link in the answer', async () => {
    const id = '3f2b9c1e-8a4d-4f6e-9b2a-1c7d5e8f0a12';
    getArtifactMetadata.mockResolvedValue(meta({ artifact_id: id, public_url: null }));
    render(<MarkdownContent content={`[iban](/api/v1/artifacts/${id}/download)`} />);

    expect(await screen.findByRole('button', { name: 'Download' })).toBeInTheDocument();
    expect(getArtifactMetadata).toHaveBeenCalledWith(id);
    expect(screen.queryAllByRole('link')).toHaveLength(0);
  });

  it('downloads the bytes from the gateway as <slug>.zip', async () => {
    getArtifactMetadata.mockResolvedValue(meta({}));
    fetchArtifactDownload.mockResolvedValue(new Blob(['PK'], { type: 'application/zip' }));
    const createObjectURL = vi.fn(() => 'blob:zip');
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const names: string[] = [];
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        names.push(this.download);
      });

    render(<ArtifactCard artifactId="z-1" fallbackHref="https://artifacts.example.com/z-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Download' }));

    await waitFor(() => expect(names).toEqual(['iban-validator.zip']));
    expect(fetchArtifactDownload).toHaveBeenCalledWith('z-1');
    // Safari on iPhone can lose the blob when the URL is revoked at once: revoke it later.
    expect(revokeObjectURL).not.toHaveBeenCalled();
    await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:zip'), {
      timeout: 3000,
    });
    click.mockRestore();
  });

  it('shows a message when the download fails', async () => {
    getArtifactMetadata.mockResolvedValue(meta({}));
    fetchArtifactDownload.mockRejectedValue(new Error('boom'));

    render(<ArtifactCard artifactId="z-1" fallbackHref="https://artifacts.example.com/z-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Download' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Download failed.');
  });

  it('keeps Expand and Open for an HTML artifact', async () => {
    getArtifactMetadata.mockResolvedValue(meta({ content_type: 'text/html; charset=utf-8' }));
    render(<ArtifactCard artifactId="z-1" fallbackHref="https://artifacts.example.com/z-1" />);

    expect(await screen.findByRole('button', { name: 'Expand' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Open/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Download' })).not.toBeInTheDocument();
  });
});

describe('download-only type', () => {
  it('is a zip, with or without parameters, and cannot expand', () => {
    expect(isDownloadOnly('application/zip')).toBe(true);
    expect(isDownloadOnly('Application/ZIP; foo=bar')).toBe(true);
    expect(canExpand('application/zip')).toBe(false);
    expect(isDownloadOnly('text/html; charset=utf-8')).toBe(false);
    expect(canExpand('text/html; charset=utf-8')).toBe(true);
  });
});
