/**
 * FRE-1953: the notes of a turn are shown in their place, saved, and shown again.
 *
 * The real StreamingChat renders. The first test follows a live turn: note, tool step, note,
 * tool step, answer. The others read what the owner sees after a page reload, in the middle
 * of a turn (a replay after a reconnect), and from a chat that has no notes. Every text is
 * invented.
 */

import { render, screen, act, cleanup, fireEvent, within } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';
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

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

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

import { StreamingChat } from '@/components/StreamingChat';
import { getSessionMessages } from '@/lib/agui-client';

let seq = 0;
const ev = (type: string, data: object) => ({ type, seq: ++seq, session_id: 'sess-n', data });
const delta = (text: string) => ev('TEXT_DELTA', { text });
const note = (text: string, toolsBefore: number) => ev('TEXT_NOTE', { text, tools_before: toolsBefore });
const snapshot = (text: string) => ev('TEXT_SNAPSHOT', { text });
const toolStart = (name: string, id: string) => ev('TOOL_CALL_START', { tool_name: name, tool_call_id: id });
const toolEnd = (name: string, id: string) =>
  ev('TOOL_CALL_END', { tool_name: name, tool_call_id: id, result: '' });

function deliver(event: unknown) {
  act(() => {
    connections['sess-n'].onEvent(event);
  });
}

const noteTexts = () => screen.queryAllByTestId('turn-note').map((n) => n.textContent);
const stepNames = () => screen.queryAllByTestId('note-tool-name').map((n) => n.textContent);

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  connections = {};
  seq = 0;
  localStorage.clear();
  (getSessionMessages as Mock).mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

async function startTurn() {
  render(<StreamingChat sessionId="sess-n" />);
  await act(async () => {});
  await act(async () => {
    fireEvent.click(screen.getByTestId('composer'));
  });
}

describe('StreamingChat — notes (FRE-1953)', () => {
  it('shows note, tool step, note, tool step, answer in that order, live', async () => {
    await startTurn();

    deliver(delta('First I check the config.'));
    deliver(note('First I check the config.', 0));
    deliver(snapshot(''));
    // The note is on the screen at every step: it never goes away and comes back.
    expect(noteTexts()).toEqual(['First I check the config.']);
    deliver(toolStart('read_file', 'c1'));
    expect(noteTexts()).toEqual(['First I check the config.']);
    expect(stepNames()).toEqual(['read_file']);
    deliver(toolEnd('read_file', 'c1'));
    deliver(delta('Now the logs.'));
    deliver(note('Now the logs.', 1));
    deliver(snapshot(''));
    deliver(toolStart('grep', 'c2'));
    deliver(delta('The config is wrong.'));

    const trail = screen.getByTestId('turn-notes');
    const order = Array.from(trail.children).map((c) => c.getAttribute('data-testid'));
    expect(order).toEqual(['turn-note', 'note-tool-steps', 'turn-note', 'note-tool-steps']);
    expect(noteTexts()).toEqual(['First I check the config.', 'Now the logs.']);
    expect(stepNames()).toEqual(['read_file', 'grep']);
    expect(screen.getByText('The config is wrong.')).toBeInTheDocument();
    // The live footer does not show the same tool steps a second time.
    expect(screen.queryByText(/Using \d+ tools/)).toBeNull();
  });

  it('keeps the notes, in place, when the turn ends, and does not fold them', async () => {
    await startTurn();
    deliver(note('I will look at the cache.', 0));
    deliver(snapshot(''));
    deliver(toolStart('grep', 'c1'));
    deliver(toolEnd('grep', 'c1'));
    deliver(delta('It was the cache.'));
    deliver({ type: 'DONE', seq: null, trace_id: 'trace-1' });

    expect(noteTexts()).toEqual(['I will look at the cache.']);
    expect(stepNames()).toEqual(['grep']);
    expect(screen.getByText('It was the cache.')).toBeInTheDocument();
    // A note is plain text in the page: no <details> holds it.
    expect(screen.getByTestId('turn-notes').closest('details')).toBeNull();
    expect(screen.getByTestId('turn-notes').querySelector('details')).toBeNull();
  });

  it('shows the same notes in the same place after a reload, and on a second device', async () => {
    (getSessionMessages as Mock).mockResolvedValue([
      { role: 'user', content: 'hello', timestamp: '2026-12-23T10:00:00+00:00', trace_id: 't1' },
      {
        role: 'assistant',
        content: 'It was the cache.',
        timestamp: '2026-12-23T10:00:30+00:00',
        trace_id: 't1',
        notes: [
          { text: 'I will look at the cache.', tools_before: 0 },
          { text: 'The cache is cold. Next the source.', tools_before: 1 },
        ],
        turn_summary: {
          phases: [],
          tools: [
            { name: 'grep', status: 'completed', error_code: null, error_message: null },
            { name: 'read_file', status: 'completed', error_code: null, error_message: null },
          ],
          terminal_state: 'completed',
        },
      },
    ]);

    render(<StreamingChat sessionId="sess-n" />);
    await act(async () => {});

    const trail = screen.getByTestId('turn-notes');
    const order = Array.from(trail.children).map((c) => c.getAttribute('data-testid'));
    expect(order).toEqual(['turn-note', 'note-tool-steps', 'turn-note', 'note-tool-steps']);
    expect(noteTexts()).toEqual(['I will look at the cache.', 'The cache is cold. Next the source.']);
    expect(within(trail).getAllByTestId('note-tool-name').map((s) => s.textContent)).toEqual([
      'grep',
      'read_file',
    ]);
  });

  it('a chat with no notes loads as before, and a malformed notes field is ignored', async () => {
    (getSessionMessages as Mock).mockResolvedValue([
      { role: 'user', content: 'hello', timestamp: '2026-12-23T10:00:00+00:00' },
      { role: 'assistant', content: 'plain answer', timestamp: '2026-12-23T10:00:30+00:00' },
      { role: 'user', content: 'again', timestamp: '2026-12-23T10:01:00+00:00' },
      { role: 'assistant', content: 'second answer', timestamp: '2026-12-23T10:01:30+00:00', notes: 'broken' },
    ]);

    render(<StreamingChat sessionId="sess-n" />);
    await act(async () => {});

    expect(screen.getByText('plain answer')).toBeInTheDocument();
    expect(screen.getByText('second answer')).toBeInTheDocument();
    expect(screen.queryByTestId('turn-notes')).toBeNull();
  });

  it('a reconnect in the middle of a turn replays the notes in order', async () => {
    await startTurn();
    // The first socket saw the first note. The replay after the reconnect sends everything again.
    const events = [
      delta('One.'),
      note('One.', 0),
      snapshot(''),
      toolStart('grep', 'c1'),
      delta('Two.'),
      note('Two.', 1),
      snapshot(''),
    ];
    for (const e of events.slice(0, 3)) deliver(e);
    for (const e of events) deliver(e);

    expect(noteTexts()).toEqual(['One.', 'Two.']);
    expect(stepNames()).toEqual(['grep']);
  });
});
