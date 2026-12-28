/**
 * FRE-2024: a tap on a covered item of the outline goes to the question where its subject began.
 *
 * Three levels: the pure rules (what an item leads to, which message is the question of a turn), the
 * card (a real button, the answers of a tap), and the real StreamingChat (the question stands at the
 * top, the page does not move back at the next token). jsdom has no layout, so the last group gives
 * each message a place with a stub of `getBoundingClientRect`. The touch and the scroll of a real
 * browser are in `e2e/outline-jump.spec.ts`. Every text is invented.
 */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';

interface MockConnection {
  onEvent: (event: unknown) => void;
}
let connections: Record<string, MockConnection> = {};

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  connectWebSocket: vi.fn((sessionId: string, onEvent: (e: unknown) => void) => {
    connections[sessionId] = { onEvent };
    return { send: vi.fn(), close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
  getSession: vi.fn().mockResolvedValue({ turn_count: 1, cost_usd: 0.09 }),
  listSessions: vi.fn().mockResolvedValue([]),
  setSessionSelection: vi.fn().mockResolvedValue(undefined),
}));
vi.mock('@/lib/submitTurnRating', () => ({ submitTurnRating: vi.fn().mockResolvedValue(true) }));
vi.mock('@/hooks/useSessionConfig', () => ({
  useSessionConfig: () => ({ roles: {}, hydrated: true, refetch: vi.fn() }),
}));
vi.mock('@/components/ChatInput', () => ({
  ChatInput: ({ onSend }: { onSend: (text: string, attachments: unknown[]) => void }) => (
    <button data-testid="composer" onClick={() => onSend('hello', [])}>
      send
    </button>
  ),
}));

import { NOT_LOADED, OutlineTab } from '@/components/OutlineTab';
import { StreamingChat } from '@/components/StreamingChat';
import { getSessionMessages } from '@/lib/agui-client';
import { jumpTurn, parseOutline, questionOfTurn, type OutlineItem } from '@/lib/outline';

const T1 = 'a0000001-0000-4000-8000-000000000001';
const T2 = 'a0000002-0000-4000-8000-000000000002';
const T3 = 'a0000003-0000-4000-8000-000000000003';
const T4 = 'a0000004-0000-4000-8000-000000000004';

const ITEMS: OutlineItem[] = [
  {
    text: 'The pyramids',
    done: false,
    sub: [
      { text: 'How the blocks were moved', done: true, turn: T2 },
      { text: 'Who the workers were', done: false },
    ],
  },
  { text: 'Religion', done: true, turn: T3, sub: [] },
  { text: 'Daily life', done: false, sub: [] },
  { text: 'Old topic that has no link', done: true, sub: [] },
  { text: 'Writing', done: true, sub: [{ text: 'Scribes', done: true, turn: T4 }] },
];

describe('the link of an item', () => {
  it('is read from the server, and a value that is not a plain id is dropped', () => {
    const items = parseOutline([
      { text: 'A', done: true, turn: T2, sub: [{ text: 'A1', done: true, turn: 'x" onclick="y' }] },
      { text: 'B', done: true, turn: 5, sub: [] },
      { text: 'C', done: false, sub: [] },
    ]);
    expect(items).toEqual([
      { text: 'A', done: true, turn: T2, sub: [{ text: 'A1', done: true }] },
      { text: 'B', done: true, sub: [] },
      { text: 'C', done: false, sub: [] },
    ]);
  });

  it('leads only a covered item, or a covered top item through its first covered sub item', () => {
    expect(jumpTurn(ITEMS[1])).toBe(T3);
    expect(jumpTurn(ITEMS[0].sub[0])).toBe(T2);
    // Open items do nothing, also an open item that has a covered sub item with a link.
    expect(jumpTurn(ITEMS[0])).toBeNull();
    expect(jumpTurn(ITEMS[2])).toBeNull();
    expect(jumpTurn(ITEMS[0].sub[1])).toBeNull();
    // Covered, but no link at all (an outline from before FRE-2024).
    expect(jumpTurn(ITEMS[3])).toBeNull();
    // A covered top item with no link of its own leads to its first covered sub item.
    expect(jumpTurn(ITEMS[4])).toBe(T4);
  });
});

describe('the question of a turn', () => {
  const read = [
    { id: 'u1', role: 'user' as const, traceId: T1 },
    { id: 'a1', role: 'assistant' as const, traceId: T1 },
    { id: 'u2', role: 'user' as const, traceId: T2 },
    { id: 'a2', role: 'assistant' as const, traceId: T2 },
  ];

  it('is the message of the person that carries the trace id', () => {
    expect(questionOfTurn(read, T1)).toBe('u1');
    expect(questionOfTurn(read, T2)).toBe('u2');
  });

  it('is the first message of the person after the answer before, for a message sent on this page', () => {
    // A message that was sent in this page has no trace id. A second message was sent during the
    // answer, so it stands between the question and the answer.
    const live = [
      ...read,
      { id: 'u3', role: 'user' as const },
      { id: 'u3b', role: 'user' as const },
      { id: 'a3', role: 'assistant' as const, traceId: T3 },
    ];
    expect(questionOfTurn(live, T3)).toBe('u3');
  });

  it('finds nothing for a turn that is not on the page, or a value that is not a trace id', () => {
    expect(questionOfTurn(read, T4)).toBeNull();
    expect(questionOfTurn(read, '')).toBeNull();
    expect(questionOfTurn(read, 'u1" ] [data-x')).toBeNull();
    expect(questionOfTurn(read, 'u1')).toBeNull(); // a message id is not a turn
  });
});

describe('the card with a jump', () => {
  it('shows a button for each covered item with a link, and plain text for the others', () => {
    render(<OutlineTab items={ITEMS} onJump={() => true} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const buttons = screen.getAllByTestId('outline-jump');
    expect(buttons.map((b) => b.textContent)).toEqual([
      '1.1How the blocks were moved',
      '2.Religion',
      '5.Writing',
      '5.1Scribes',
    ].map((t) => expect.stringContaining(t.slice(0, 4))));
    // The open item and the covered item without a link are not buttons.
    const card = screen.getByTestId('outline-card');
    expect(card.querySelectorAll('li > button')).toHaveLength(4);
    expect(screen.getByText('Daily life').closest('button')).toBeNull();
    expect(screen.getByText('Old topic that has no link').closest('button')).toBeNull();
    expect(screen.getByText('The pyramids').closest('button')).toBeNull();
  });

  it('the number and the text are both part of the target, and a row is 40 px or more', () => {
    render(<OutlineTab items={ITEMS} onJump={() => true} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const button = screen.getAllByTestId('outline-jump')[1];
    expect(button.className).toContain('min-h-[40px]');
    expect(button).toContainElement(screen.getByText('2.'));
    expect(button).toContainElement(screen.getByText('Religion'));
  });

  it('a tap goes to the turn, closes the card and does not take the focus back to the tab', () => {
    const onJump = vi.fn().mockReturnValue(true);
    render(<OutlineTab items={ITEMS} onJump={onJump} />);
    const tab = screen.getByTestId('outline-tab');
    fireEvent.click(tab);
    fireEvent.click(screen.getAllByTestId('outline-jump')[1]);
    expect(onJump).toHaveBeenCalledExactlyOnceWith(T3);
    expect(screen.queryByTestId('outline-card')).toBeNull();
    expect(tab).toHaveAttribute('aria-expanded', 'false');
    expect(document.activeElement).not.toBe(tab);
  });

  it('a sub item and a top item with no link of its own lead to their turns', () => {
    const onJump = vi.fn().mockReturnValue(true);
    render(<OutlineTab items={ITEMS} onJump={onJump} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getAllByTestId('outline-jump')[0]);
    expect(onJump).toHaveBeenLastCalledWith(T2);
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getAllByTestId('outline-jump')[2]);
    expect(onJump).toHaveBeenLastCalledWith(T4);
  });

  it('an open item does nothing', () => {
    const onJump = vi.fn().mockReturnValue(true);
    render(<OutlineTab items={ITEMS} onJump={onJump} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    for (const text of ['The pyramids', 'Daily life', 'Who the workers were', 'Old topic that has no link']) {
      fireEvent.click(screen.getByText(text));
    }
    expect(onJump).not.toHaveBeenCalled();
    expect(screen.getByTestId('outline-card')).toBeInTheDocument();
  });

  it('a turn that is not on the page gives one short line, and the card stays', () => {
    render(<OutlineTab items={ITEMS} onJump={() => false} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getAllByTestId('outline-jump')[1]);
    expect(screen.getByRole('status')).toHaveTextContent(NOT_LOADED);
    expect(screen.getByTestId('outline-card')).toBeInTheDocument();
    // Escape closes, and the line is gone when the card opens again.
    fireEvent.keyDown(document, { key: 'Escape' });
    fireEvent.click(screen.getByTestId('outline-tab'));
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('the tab comes before the list in the document, so that Tab goes from the tab into the list', () => {
    render(<OutlineTab items={ITEMS} onJump={() => true} />);
    const tab = screen.getByTestId('outline-tab');
    fireEvent.click(tab);
    const focusable = Array.from(
      document.querySelectorAll<HTMLElement>('button:not([tabindex="-1"])'),
    );
    expect(focusable[0]).toBe(tab);
    expect(focusable[1]).toBe(screen.getAllByTestId('outline-jump')[0]);
    expect(focusable).toHaveLength(5);
  });

  it('a card that does not scroll stops a drag on it from reaching the conversation', () => {
    render(<OutlineTab items={ITEMS} onJump={() => true} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const card = screen.getByTestId('outline-card');
    // jsdom has no layout: nothing is taller than the card, so the card does not scroll.
    expect(card.style.touchAction).toBe('none');
    expect(card.className).toContain('overscroll-contain');
  });

  it('a card that scrolls keeps the vertical pan, and holds the scroll at both ends', () => {
    const tall = vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(900);
    const room = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(300);
    try {
      render(<OutlineTab items={ITEMS} onJump={() => true} />);
      fireEvent.click(screen.getByTestId('outline-tab'));
      const card = screen.getByTestId('outline-card');
      expect(card.style.touchAction).toBe('pan-y');
      expect(card.className).toContain('overscroll-contain');
    } finally {
      tall.mockRestore();
      room.mockRestore();
    }
  });

  it('has no handler for touch or pointer, on the rows either: a click only', () => {
    render(<OutlineTab items={ITEMS} onJump={() => true} />);
    fireEvent.click(screen.getByTestId('outline-tab'));
    const onJump = screen.getAllByTestId('outline-jump')[1];
    for (const name of ['touchstart', 'touchmove', 'touchend', 'pointerdown', 'pointermove', 'pointerup']) {
      const event = new Event(name, { bubbles: true, cancelable: true });
      onJump.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(false);
    }
    expect(screen.getByTestId('outline-card').outerHTML).not.toMatch(/ontouch|onpointer/i);
  });
});

// -- the real StreamingChat -----------------------------------------------------------------------------

interface Stored {
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
  trace_id: string;
}
const NOW = '2026-12-28T10:00:00.000Z';
const HISTORY: Stored[] = [T1, T2, T3, T4].flatMap((t, i) => [
  { role: 'user' as const, content: `Question ${i + 1}`, timestamp: NOW, trace_id: t },
  { role: 'assistant' as const, content: `Answer ${i + 1}`, timestamp: NOW, trace_id: t },
]);

let seq = 0;
const ev = (type: string, data: object) => ({ type, seq: ++seq, session_id: 'sess-j', data });
const deliver = (event: unknown) => act(() => connections['sess-j'].onEvent(event));

// A place for each element. The list is 600 px high. A question stands 400 px below the one before (only the questions hold `data-message-id`).
let endTop = 5000;
let rectSpy: ReturnType<typeof vi.spyOn>;
function stubLayout(list: HTMLElement) {
  rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    let top = 0;
    let bottom = 0;
    if (this === list) bottom = 600;
    else if (this instanceof HTMLElement && this.dataset.messageId) {
      const all = Array.from(list.querySelectorAll('[data-message-id]'));
      top = all.indexOf(this) * 400 - list.scrollTop;
      bottom = top + 100;
    } else if (this.parentElement === list && this.childElementCount === 0 && this.getAttribute('aria-hidden') !== 'true') {
      top = endTop - list.scrollTop; // the end marker
      bottom = top;
    }
    return { top, bottom, left: 0, right: 0, width: 0, height: bottom - top, x: 0, y: top, toJSON: () => ({}) };
  });
}

async function openChat(outline: OutlineItem[]) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) =>
      String(url).includes('/outline')
        ? new Response(JSON.stringify({ items: outline }), { status: 200 })
        : new Response('{}', { status: 404 }),
    ),
  );
  (getSessionMessages as Mock).mockResolvedValue(HISTORY);
  render(<StreamingChat sessionId="sess-j" />);
  await act(async () => {});
  await screen.findByTestId('outline-tab');
  const list = document.querySelector('main') as HTMLElement;
  stubLayout(list);
  return list;
}

const questions = () => Array.from(document.querySelectorAll('[data-message-id]')).filter((n) => n.textContent?.includes('You said'));

describe('StreamingChat with the outline jump', () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    connections = {};
    seq = 0;
    endTop = 5000;
    localStorage.clear();
  });
  afterEach(() => {
    cleanup();
    rectSpy?.mockRestore();
    vi.unstubAllGlobals();
  });

  it('a tap on a covered item puts the right question at the top, with a highlight', async () => {
    const list = await openChat([
      { text: 'Early', done: true, turn: T2, sub: [] },
      { text: 'Late', done: true, turn: T4, sub: [] },
      { text: 'Open', done: false, sub: [] },
    ]);
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getAllByTestId('outline-jump')[0]);
    const q = questions();
    expect(q).toHaveLength(4);
    // The questions stand 400 px apart: the question of turn 2 is the second, 400 px down. The list
    // moved by that much.
    expect(list.scrollTop).toBe(400);
    expect(q[1]).toHaveTextContent('Question 2');
    expect(q[1]).toHaveClass('outline-flash');
    expect(document.activeElement).toBe(q[1]);
    expect(screen.queryByTestId('outline-card')).toBeNull();
    // A tap on an open item moves nothing.
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getByText('Open'));
    expect(list.scrollTop).toBe(400);
  });

  it('a turn that the page does not hold gives the line, and the page stays', async () => {
    const list = await openChat([{ text: 'Far', done: true, turn: 'f0000000-0000-4000-8000-00000000ffff', sub: [] }]);
    fireEvent.click(screen.getByTestId('outline-tab'));
    fireEvent.click(screen.getByTestId('outline-jump'));
    expect(screen.getByRole('status')).toHaveTextContent(NOT_LOADED);
    expect(list.scrollTop).toBe(0);
  });

  it.each([
    ['pinned by the send', false],
    ['following the end', true],
  ])('a jump during a running answer stays where it is, also when the end is in view (%s)', async (_name, follow) => {
    const list = await openChat([{ text: 'Early', done: true, turn: T3, sub: [] }]);
    // The owner sends a message. The page is pinned to it, and the answer grows below.
    await act(async () => {
      fireEvent.click(screen.getByTestId('composer'));
    });
    deliver(ev('TEXT_DELTA', { text: 'The answer begins.' }));
    if (follow) {
      // The owner scrolls to the end by hand: the page follows the end of the text.
      endTop = 500;
      fireEvent.touchStart(list);
      fireEvent.scroll(list);
      fireEvent.touchEnd(list);
      endTop = 5000;
      const at = list.scrollTop;
      deliver(ev('TEXT_DELTA', { text: ' Still short.' }));
      expect(list.scrollTop).toBeGreaterThan(at); // control: this page does follow
    }
    // The owner taps the item. The touch is on the list, so it counts as input of the owner.
    fireEvent.click(screen.getByTestId('outline-tab'));
    const tap = screen.getByTestId('outline-jump');
    fireEvent.touchStart(tap);
    fireEvent.touchEnd(tap);
    fireEvent.click(tap);
    const placed = list.scrollTop;
    expect(placed).toBe(800); // the question of turn 3 is the third
    // The scroll event of the jump comes after the touch, with the end in view: it must not turn
    // "follow" on again.
    endTop = placed + 500;
    fireEvent.scroll(list);
    // The answer grows by a long text, and the end moves far away.
    endTop = 9000;
    deliver(ev('TEXT_DELTA', { text: ' And it goes on for a long time.' }));
    deliver(ev('TEXT_DELTA', { text: ' And on.' }));
    expect(list.scrollTop).toBe(placed);
    // The way back to the end is there, as after a scroll by hand.
    fireEvent.click(screen.getByLabelText('Scroll to the end'));
    expect(list.scrollTop).toBeGreaterThan(placed);
  });
});

