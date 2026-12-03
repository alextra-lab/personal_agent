/**
 * Tests for ArtifactExportMenu (FRE-549).
 *
 * The Export ▾ control calls the FRE-530 endpoint via `fetchArtifactExport`
 * and downloads the returned file. Verifies: both modes call through, the
 * blob is downloaded (object URL created + revoked), the client-suggested
 * filename rides the anchor, and the two endpoint failure shapes (502 vs.
 * other) render the right friendly message instead of crashing.
 */

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

import { ArtifactExportError } from '@/lib/agui-client';

vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>(
    '@/lib/agui-client',
  );
  return {
    ...actual,
    fetchArtifactExport: vi.fn(),
  };
});

import { fetchArtifactExport } from '@/lib/agui-client';
import { ArtifactExportMenu } from '@/components/ArtifactExportMenu';

const mockFetchExport = vi.mocked(fetchArtifactExport);

const BLOCKED_FILE_TEXT =
  "this artifact loads 'lib/katex@0.15.0/katex.min.js', which is not in the pinned toolkit, " +
  'so it cannot be shared or exported';

let createObjectURL: ReturnType<typeof vi.fn>;
let revokeObjectURL: ReturnType<typeof vi.fn>;
let anchorClick: ReturnType<typeof vi.fn>;

beforeEach(() => {
  mockFetchExport.mockReset();
  createObjectURL = vi.fn(() => 'blob:mock-url');
  revokeObjectURL = vi.fn();
  // jsdom does not implement object-URL APIs.
  Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, writable: true });
  Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, writable: true });
  anchorClick = vi.fn();
  // Capture the synthesized download anchor's click without navigating.
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(
    anchorClick as () => void,
  );
});

afterEach(() => {
  vi.restoreAllMocks();
});

function renderMenu(filename = 'My Chart.html') {
  return render(<ArtifactExportMenu artifactId="art-1" filename={filename} />);
}

function openMenu() {
  fireEvent.click(screen.getByRole('button', { name: /export/i }));
}

describe('ArtifactExportMenu', () => {
  it('renders both export modes when opened', () => {
    renderMenu();
    openMenu();
    expect(screen.getByText(/offline/i)).toBeInTheDocument();
    expect(screen.getByText(/online/i)).toBeInTheDocument();
  });

  it('downloads via inline mode and cleans up the object URL', async () => {
    mockFetchExport.mockResolvedValue(new Blob(['<html></html>'], { type: 'text/html' }));
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /offline/i }));

    await waitFor(() => expect(mockFetchExport).toHaveBeenCalledTimes(1));
    expect(mockFetchExport).toHaveBeenCalledWith('art-1', 'inline');
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(anchorClick).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledTimes(1));
  });

  it('downloads via substitute mode for the online option', async () => {
    mockFetchExport.mockResolvedValue(new Blob(['<html></html>'], { type: 'text/html' }));
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /online/i }));

    await waitFor(() => expect(mockFetchExport).toHaveBeenCalledWith('art-1', 'substitute'));
  });

  it('puts the client-suggested filename on the download anchor', async () => {
    mockFetchExport.mockResolvedValue(new Blob(['<html></html>'], { type: 'text/html' }));
    let captured: string | null = null;
    anchorClick.mockImplementation(function (this: HTMLAnchorElement) {
      captured = this.getAttribute('download');
    });
    renderMenu('My Chart.html');
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /offline/i }));

    await waitFor(() => expect(captured).toBe('My Chart.html'));
  });

  it('shows the friendly inline-unavailable message on 502', async () => {
    mockFetchExport.mockRejectedValue(new ArtifactExportError(502, 'asset fetch failed'));
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /offline/i }));

    await waitFor(() =>
      expect(screen.getByText(/offline export unavailable/i)).toBeInTheDocument(),
    );
    // No download was triggered.
    expect(anchorClick).not.toHaveBeenCalled();
  });

  // These run the real client, so they cover the path from the response body to the menu (FRE-1797).
  it.each([
    [
      'the API text of a 422',
      new Response(JSON.stringify({ detail: BLOCKED_FILE_TEXT }), { status: 422 }),
      BLOCKED_FILE_TEXT,
    ],
    [
      'the status for a 422 with no detail',
      new Response('{}', { status: 422 }),
      'Export failed (422).',
    ],
    [
      'the status for a 500 with an HTML body',
      new Response('<html><body>Error</body></html>', { status: 500 }),
      'Export failed (500).',
    ],
    [
      'the 502 text, also when the body has a detail',
      new Response(JSON.stringify({ detail: 'asset fetch failed' }), { status: 502 }),
      'Offline export unavailable — try Online (lean).',
    ],
  ])('shows %s', async (_name, response, text) => {
    const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
    mockFetchExport.mockImplementation(actual.fetchArtifactExport);
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(response);
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /online/i }));

    expect((await screen.findByRole('alert')).textContent).toBe(text);
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('replaces the menu with the message, and the next tap replaces the message with the menu', async () => {
    mockFetchExport.mockRejectedValue(new ArtifactExportError(422, BLOCKED_FILE_TEXT));
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /offline/i }));

    await screen.findByRole('alert');
    expect(screen.queryByRole('menu')).toBeNull();
    openMenu();
    expect(screen.getByRole('menu')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows a message with no status when the request itself fails', async () => {
    mockFetchExport.mockRejectedValue(new TypeError('Failed to fetch'));
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: /online/i }));

    expect((await screen.findByRole('alert')).textContent).toBe('Export failed.');
  });
});
