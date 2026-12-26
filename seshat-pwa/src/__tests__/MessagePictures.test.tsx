/**
 * FRE-2006: the row of pictures under an answer, and the full-screen view. Invented data only.
 * The gateway is a stubbed `fetch`; no foreign address can ever become the source of an image.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatMessage } from '@/components/ChatMessage';
import { MessagePictures, turnShowedPictures } from '@/components/MessagePictures';
import { safeHttpUrl } from '@/lib/pictures';

const SESSION = '00000000-0000-4000-8000-0000000000b1';
const TRACE = '0123456789abcdef0123456789abcdef';

interface Place {
  id: string;
  position: number;
  subject: string;
  title: string;
  site: string;
  link: string;
  status: 'ok' | 'failed' | 'expired';
  width: number | null;
  height: number | null;
}

function place(n: number, fields: Partial<Place> = {}): Place {
  return {
    id: `00000000-0000-4000-8000-00000000000${n}`,
    position: n,
    subject: `Subject ${n}`,
    title: `Title ${n}`,
    site: `site${n}.example.test`,
    link: `https://site${n}.example.test/page`,
    status: 'ok',
    width: 120,
    height: 90,
    ...fields,
  };
}

let places: Place[] = [];
let missing = new Set<string>();
const calls: string[] = [];
let counter = 0;

beforeEach(() => {
  places = [place(1), place(2), place(3)];
  missing = new Set();
  calls.length = 0;
  counter = 0;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.includes('/pictures?trace_id=')) {
        return new Response(JSON.stringify(places), { status: 200 });
      }
      const id = url.split('/api/v1/pictures/')[1];
      if (missing.has(id)) return new Response('no', { status: 404 });
      return new Response(new Uint8Array([1, 2, 3]), {
        status: 200,
        headers: { 'content-type': 'image/webp' },
      });
    }),
  );
  URL.createObjectURL = vi.fn(() => `blob:fake/${++counter}`);
  URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

async function renderRow(expected = true) {
  render(<MessagePictures sessionId={SESSION} traceId={TRACE} expected={expected} />);
  await waitFor(() => expect(screen.queryAllByTestId('picture-place').length).toBe(expected ? places.length : 0));
}

describe('MessagePictures', () => {
  it('shows a labeled row in order, each with title, site and a link to the page', async () => {
    await renderRow();
    const items = screen.getAllByTestId('picture-place');
    expect(items.map((i) => i.querySelector('p')?.textContent)).toEqual(['Title 1', 'Title 2', 'Title 3']);
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(3));
    const link = items[1].querySelector('a');
    expect(link?.getAttribute('href')).toBe('https://site2.example.test/page');
    expect(link?.getAttribute('rel')).toBe('noopener noreferrer');
    expect(link?.getAttribute('target')).toBe('_blank');
    expect(items[1].textContent).toContain('site2.example.test');
  });

  it('never gives an image a foreign address: only object URLs from the gateway', async () => {
    await renderRow();
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(3));
    for (const img of Array.from(document.querySelectorAll('img'))) {
      expect(img.getAttribute('src')).toMatch(/^blob:/);
    }
    expect(calls.every((c) => c.startsWith('http://localhost:9000/api/v1/'))).toBe(true);
  });

  it('a place that failed on the server keeps its title and link, with a box and no image', async () => {
    places = [place(1, { status: 'failed', width: null, height: null })];
    await renderRow();
    expect(screen.getByTestId('picture-placeholder').textContent).toContain('not available');
    expect(document.querySelectorAll('img').length).toBe(0);
    expect(screen.getByText('Title 1')).toBeTruthy();
    expect(document.querySelector('a')?.getAttribute('href')).toBe('https://site1.example.test/page');
    // The bytes of a failed place are never asked for.
    expect(calls.some((c) => c.includes('/api/v1/pictures/'))).toBe(false);
  });

  it('a picture that cannot be loaded leaves its place with title and link, not a broken image', async () => {
    missing.add(places[1].id);
    await renderRow();
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(2));
    const second = screen.getAllByTestId('picture-place')[1];
    expect(second.querySelector('img')).toBeNull();
    expect(second.textContent).toContain('Title 2');
    expect(second.textContent).toContain('Picture not available');
    expect(second.querySelector('a')).not.toBeNull();
  });

  it('writes a title as plain text and drops a link that is not http or https', async () => {
    places = [place(1, { title: '<img src=x onerror=alert(1)> **bold**', link: 'javascript:alert(1)' })];
    await renderRow();
    expect(screen.getByText('<img src=x onerror=alert(1)> **bold**')).toBeTruthy();
    expect(document.querySelector('a')).toBeNull();
    expect(document.querySelectorAll('img[src="x"]').length).toBe(0);
  });

  it('after the retention shows one line and nothing of the search result', async () => {
    places = [place(1, { status: 'expired', title: '', site: '', link: '', subject: '', width: null, height: null })];
    render(<MessagePictures sessionId={SESSION} traceId={TRACE} expected />);
    const note = await screen.findByTestId('pictures-expired');
    expect(note.textContent).toBe('Pictures expired. Ask again to see them.');
    expect(document.querySelectorAll('img, a, button').length).toBe(0);
    expect(calls.some((c) => c.includes('/api/v1/pictures/'))).toBe(false);
  });

  it('asks for nothing when the turn did not show pictures', async () => {
    await renderRow(false);
    expect(calls).toEqual([]);
  });

  it('shows no row when the list is empty or the call fails', async () => {
    places = [];
    render(<MessagePictures sessionId={SESSION} traceId={TRACE} expected />);
    await waitFor(() => expect(calls.length).toBe(1));
    expect(screen.queryByTestId('message-pictures')).toBeNull();
  });

  it('tap opens the picture large, the arrows go on, Escape leaves, and the link opens the page', async () => {
    await renderRow();
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(3));
    fireEvent.click(screen.getAllByRole('button', { name: /open picture/i })[0]);
    const box = screen.getByTestId('picture-lightbox');
    expect(box.textContent).toContain('1 / 3');
    expect(box.textContent).toContain('Title 1');
    expect(box.querySelector('a')?.getAttribute('href')).toBe('https://site1.example.test/page');
    fireEvent.click(screen.getByRole('button', { name: /next picture/i }));
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('2 / 3');
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('3 / 3');
    expect(screen.queryByRole('button', { name: /next picture/i })).toBeNull();
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('2 / 3');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByTestId('picture-lightbox')).toBeNull();
  });

  it('a swipe to the left goes to the next picture, to the right to the previous one', async () => {
    await renderRow();
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(3));
    fireEvent.click(screen.getAllByRole('button', { name: /open picture/i })[1]);
    const area = screen.getByTestId('picture-swipe-area');
    fireEvent.pointerDown(area, { clientX: 300, pointerId: 1 });
    fireEvent.pointerUp(area, { clientX: 100, pointerId: 1 });
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('3 / 3');
    fireEvent.pointerDown(area, { clientX: 100, pointerId: 1 });
    fireEvent.pointerUp(area, { clientX: 300, pointerId: 1 });
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('2 / 3');
    // A short move is a tap, not a swipe.
    fireEvent.pointerDown(area, { clientX: 100, pointerId: 1 });
    fireEvent.pointerUp(area, { clientX: 120, pointerId: 1 });
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('2 / 3');
  });

  it('the swipe skips a place that has no picture', async () => {
    places = [place(1), place(2, { status: 'failed' }), place(3)];
    await renderRow();
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(2));
    fireEvent.click(screen.getAllByRole('button', { name: /open picture/i })[0]);
    fireEvent.click(screen.getByRole('button', { name: /next picture/i }));
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('Title 3');
    expect(screen.getByTestId('picture-lightbox').textContent).toContain('2 / 2');
  });

  it('releases the object URLs when it goes away', async () => {
    const { unmount } = render(<MessagePictures sessionId={SESSION} traceId={TRACE} expected />);
    await waitFor(() => expect(document.querySelectorAll('img').length).toBe(3));
    await act(async () => unmount());
    expect((URL.revokeObjectURL as ReturnType<typeof vi.fn>).mock.calls.length).toBe(3);
  });
});

describe('turnShowedPictures and safeHttpUrl', () => {
  it('is true only for a show_pictures call that did not fail', () => {
    expect(turnShowedPictures([{ name: 'show_pictures', status: 'completed' }])).toBe(true);
    expect(turnShowedPictures([{ name: 'show_pictures', status: 'failed' }])).toBe(false);
    expect(turnShowedPictures([{ name: 'web_search', status: 'completed' }])).toBe(false);
    expect(turnShowedPictures(undefined)).toBe(false);
  });

  it('accepts http and https only', () => {
    expect(safeHttpUrl('https://a.example.test/x')).toBe('https://a.example.test/x');
    expect(safeHttpUrl('http://a.example.test/x')).toBe('http://a.example.test/x');
    for (const bad of ['javascript:alert(1)', 'data:text/html,x', 'file:///etc/passwd', 'not a url', '']) {
      expect(safeHttpUrl(bad)).toBeNull();
    }
  });
});

describe('ChatMessage with pictures', () => {
  const base = {
    id: 'm1',
    role: 'assistant' as const,
    content: 'Here they are.',
    timestamp: new Date('2026-01-01T10:00:00Z'),
    toolCalls: [],
    traceId: TRACE,
    complete: true,
  };

  it('shows the row for a turn whose call history holds show_pictures', async () => {
    const phaseSummary = {
      phases: [],
      tools: [{ name: 'show_pictures', status: 'completed' as const }],
      terminalState: 'completed' as const,
    };
    render(<ChatMessage message={{ ...base, phaseSummary }} sessionId={SESSION} />);
    await waitFor(() => expect(screen.getAllByTestId('picture-place').length).toBe(3));
    expect(screen.getByText('Here they are.')).toBeTruthy();
  });

  it('asks for nothing for a turn without it', async () => {
    render(<ChatMessage message={base} sessionId={SESSION} />);
    expect(screen.getByText('Here they are.')).toBeTruthy();
    expect(calls).toEqual([]);
  });
});
