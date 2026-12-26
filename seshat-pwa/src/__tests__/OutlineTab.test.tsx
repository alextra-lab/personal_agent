import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { OutlineTab } from '@/components/OutlineTab';
import { parseOutlineEvent, useSessionOutline, type ServerOutline } from '@/hooks/useSessionOutline';
import { parseOutline, type OutlineItem } from '@/lib/outline';

const ITEMS: OutlineItem[] = [
  {
    text: 'The pyramids',
    done: false,
    sub: [
      { text: 'How the blocks were moved', done: true },
      { text: 'Who the workers were', done: false },
    ],
  },
  { text: 'Religion', done: true, sub: [] },
];

describe('parseOutline', () => {
  it('reads the list of the server and drops what does not fit', () => {
    expect(
      parseOutline([
        { text: 'A', done: true, sub: [{ text: 'A1', done: false }, 3, { text: 5 }] },
        'nonsense',
        { text: 'B' },
      ]),
    ).toEqual([
      { text: 'A', done: true, sub: [{ text: 'A1', done: false }] },
      { text: 'B', done: false, sub: [] },
    ]);
  });
  it('gives null for no outline', () => {
    expect(parseOutline(null)).toBeNull();
    expect(parseOutline([])).toBeNull();
    expect(parseOutline('x')).toBeNull();
    expect(parseOutline([5])).toBeNull();
  });
});

describe('OutlineTab', () => {
  it('does not exist for a conversation with no outline', () => {
    const { container } = render(<OutlineTab items={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('is a real button named Outline, closed at first', () => {
    render(<OutlineTab items={ITEMS} />);
    const tab = screen.getByRole('button', { name: 'Outline' });
    expect(tab).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('outline-card')).toBeNull();
  });

  it('a tap pulls out the numbered list with the check marks, read only', () => {
    render(<OutlineTab items={ITEMS} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const card = screen.getByTestId('outline-card');
    expect(screen.getByTestId('outline-tab')).toHaveAttribute('aria-expanded', 'true');
    expect(card).toHaveTextContent('1.The pyramids');
    expect(card).toHaveTextContent('1.1How the blocks were moved');
    expect(card).toHaveTextContent('1.2Who the workers were');
    expect(card).toHaveTextContent('2.Religion');
    // Two covered items, two check marks that a screen reader names.
    expect(card.querySelectorAll('svg')).toHaveLength(2);
    expect(card.querySelectorAll('.sr-only')).toHaveLength(2);
    // Read only: no field, no button inside the card.
    expect(card.querySelectorAll('input, textarea, button')).toHaveLength(0);
  });

  it('a second tap on the tab closes it, and so do Escape and a tap outside', () => {
    render(<OutlineTab items={ITEMS} />);
    const tab = screen.getByTestId('outline-tab');
    fireEvent.click(tab);
    fireEvent.click(tab);
    expect(screen.queryByTestId('outline-card')).toBeNull();
    fireEvent.click(tab);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByTestId('outline-card')).toBeNull();
    expect(document.activeElement).toBe(tab);
    fireEvent.click(tab);
    fireEvent.click(screen.getByTestId('outline-backdrop'));
    expect(screen.queryByTestId('outline-card')).toBeNull();
    expect(tab).toHaveAttribute('aria-expanded', 'false');
  });

  it('answers a click only: no touch, pointer or key handler on the tab, and no touch-action', () => {
    render(<OutlineTab items={ITEMS} />);
    const tab = screen.getByTestId('outline-tab');
    const handlers = ['touchstart', 'touchmove', 'touchend', 'pointerdown', 'pointermove', 'pointerup'];
    for (const name of handlers) {
      const event = new Event(name, { bubbles: true, cancelable: true });
      tab.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(false);
    }
    expect(tab.outerHTML).not.toMatch(/touch-action|touch-none|ontouch|onpointer/i);
    expect(tab.style.touchAction).toBe('');
  });

  it('keeps the tab at least 8 px below the header and inside the right safe area', () => {
    render(<OutlineTab items={ITEMS} />);
    const wrap = screen.getByTestId('outline-tab').parentElement as HTMLElement;
    expect(wrap.className).toContain('sticky');
    expect(wrap.className).toContain('top-2'); // 8 px below the top of the list, which sits under the header
    expect(screen.getByTestId('outline-tab').style.right).toBe('var(--safe-right)');
    expect(wrap.className).toContain('z-10'); // below the drawer (z-20), the dialogs (z-50)
  });

  it('hides while the drawer is open, and closes the card', () => {
    const { rerender } = render(<OutlineTab items={ITEMS} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    rerender(<OutlineTab items={ITEMS} hidden />);
    expect(screen.queryByTestId('outline-tab')).toBeNull();
    expect(screen.queryByTestId('outline-card')).toBeNull();
    rerender(<OutlineTab items={ITEMS} />);
    expect(screen.getByTestId('outline-tab')).toHaveAttribute('aria-expanded', 'false');
  });

  it('the card is at most 60 percent of the height and scrolls inside', () => {
    render(<OutlineTab items={ITEMS} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const card = screen.getByTestId('outline-card');
    // jsdom has no layout: the list is 0 px high, so the card takes its smallest height.
    expect(card.style.maxHeight).toBe('80px');
    expect(card.className).toContain('overflow-y-auto');
    expect(card.className).toContain('overscroll-contain');
  });
});

describe('useSessionOutline', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn());
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const answer = (items: unknown, status = 200) =>
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ items }), { status }));

  it('reads the list when the conversation opens, and a 404 means none', async () => {
    answer([{ text: 'A', done: false, sub: [] }]);
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) => useSessionOutline(id, null),
      { initialProps: { id: 's1' } },
    );
    await waitFor(() => expect(result.current.items).toHaveLength(1));
    answer(null, 404);
    rerender({ id: 's2' });
    expect(result.current.items).toBeNull();
    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2));
    expect(result.current.items).toBeNull();
    expect(String(vi.mocked(fetch).mock.calls[0][0])).toContain('/api/sessions/s1/outline');
  });

  it('takes the whole list of an outline event, and the event is newer than a fetch under way', async () => {
    let finish: (r: Response) => void = () => {};
    vi.mocked(fetch).mockReturnValueOnce(new Promise<Response>((r) => (finish = r)));
    const event: ServerOutline = {
      sessionId: 's1',
      items: [{ text: 'Fresh', done: true, sub: [] }],
    };
    const { result, rerender } = renderHook(
      ({ ev }: { ev: ServerOutline | null }) => useSessionOutline('s1', ev),
      { initialProps: { ev: null as ServerOutline | null } },
    );
    rerender({ ev: event });
    expect(result.current.items?.[0].text).toBe('Fresh');
    await act(async () => {
      finish(new Response(JSON.stringify({ items: [{ text: 'Old', done: false }] }), { status: 200 }));
    });
    expect(result.current.items?.[0].text).toBe('Fresh');
  });

  it('an event of another conversation, or one that was there before this one opened, never applies', async () => {
    answer(null);
    const stale: ServerOutline = { sessionId: 's1', items: [{ text: 'Stale', done: false, sub: [] }] };
    const { result } = renderHook(() => useSessionOutline('s1', stale));
    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalled());
    expect(result.current.items).toBeNull();
    const other: ServerOutline = { sessionId: 's9', items: [{ text: 'Other', done: false, sub: [] }] };
    const hook2 = renderHook(({ ev }: { ev: ServerOutline | null }) => useSessionOutline('s1', ev), {
      initialProps: { ev: null as ServerOutline | null },
    });
    hook2.rerender({ ev: other });
    expect(hook2.result.current.items).toBeNull();
  });

  it('a null list in an event removes the tab', async () => {
    answer([{ text: 'A', done: false, sub: [] }]);
    const { result, rerender } = renderHook(
      ({ ev }: { ev: ServerOutline | null }) => useSessionOutline('s1', ev),
      { initialProps: { ev: null as ServerOutline | null } },
    );
    await waitFor(() => expect(result.current.items).not.toBeNull());
    rerender({ ev: parseOutlineEvent('s1', { items: null }) });
    expect(result.current.items).toBeNull();
  });
});
