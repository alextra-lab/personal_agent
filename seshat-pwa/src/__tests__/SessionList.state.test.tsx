/**
 * FRE-1998 part C: the conversation list shows what each conversation does.
 *
 * "Waits for you" (a card is open), "Works" (a turn runs), "New answer" (an answer came after the
 * last visit on this device). The list refreshes about every 20 s, never faster than 15 s, and
 * only while it is on screen and the page is visible.
 */

import { act, render, screen } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

vi.mock('@/lib/agui-client', () => ({
  listSessions: vi.fn(),
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

import { SessionList } from '@/components/SessionList';
import { listSessions } from '@/lib/agui-client';
import { markSessionSeen, sessionStateOf } from '@/lib/session-seen';

const mockListSessions = listSessions as ReturnType<typeof vi.fn>;

const NOW = new Date('2026-12-25T12:00:00Z').getTime();
const iso = (offsetMs: number) => new Date(NOW + offsetMs).toISOString();

function session(id: string, title: string, extra: Record<string, unknown> = {}) {
  return {
    session_id: id,
    created_at: iso(-3_600_000),
    last_active_at: iso(-60_000),
    mode: 'NORMAL',
    channel: null,
    message_count: 4,
    title,
    turn_count: 2,
    ...extra,
  };
}

const flush = (ms = 0) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

function setVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state });
  document.dispatchEvent(new Event('visibilitychange'));
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  window.localStorage.clear();
  mockListSessions.mockReset();
  setVisibility('visible');
});

afterEach(() => {
  vi.useRealTimers();
});

describe('sessionStateOf', () => {
  it('lets a waiting card win over a running turn, and a running turn over a new answer', () => {
    const answer = iso(-1000);
    expect(sessionStateOf({ activity: 'waits', last_answer_at: answer }, iso(-5000))).toBe('waits');
    expect(sessionStateOf({ activity: 'works', last_answer_at: answer }, iso(-5000))).toBe('works');
    expect(sessionStateOf({ activity: 'idle', last_answer_at: answer }, iso(-5000))).toBe(
      'new_answer',
    );
  });

  it('shows nothing when the answer is older than the last visit, or the server sends no state', () => {
    expect(sessionStateOf({ activity: 'idle', last_answer_at: iso(-9000) }, iso(-5000))).toBeNull();
    expect(sessionStateOf({ activity: 'idle', last_answer_at: null }, iso(-5000))).toBeNull();
    expect(sessionStateOf({}, iso(-5000))).toBeNull();
  });
});

describe('SessionList — state of each conversation', () => {
  it('shows the three states, and nothing for a quiet conversation', async () => {
    // The device has its baseline one hour back: an answer older than that is no news.
    markSessionSeen('seed', NOW - 3_600_000);
    mockListSessions.mockResolvedValue([
      session('s-wait', 'Waiting chat', { activity: 'waits' }),
      session('s-work', 'Working chat', { activity: 'works' }),
      session('s-new', 'Answered chat', { activity: 'idle', last_answer_at: iso(-30_000) }),
      session('s-old', 'Old chat', { activity: 'idle', last_answer_at: iso(-86_400_000) }),
      session('s-none', 'Plain chat'),
    ]);
    render(<SessionList onSelect={() => {}} />);
    await flush();

    expect(screen.getByText('Waits for you')).toBeInTheDocument();
    expect(screen.getByText('Works')).toBeInTheDocument();
    expect(screen.getByText('New answer')).toBeInTheDocument();
    expect(screen.getAllByTestId('session-state')).toHaveLength(3);
  });

  it('shows no "new answer" for a visit that came after the answer', async () => {
    markSessionSeen('seed', NOW - 3_600_000);
    markSessionSeen('s-new', NOW - 10_000);
    mockListSessions.mockResolvedValue([
      session('s-new', 'Answered chat', { activity: 'idle', last_answer_at: iso(-30_000) }),
    ]);
    render(<SessionList onSelect={() => {}} />);
    await flush();

    expect(screen.queryByText('New answer')).not.toBeInTheDocument();
  });

  it('counts the open conversation as seen', async () => {
    markSessionSeen('seed', NOW - 3_600_000);
    mockListSessions.mockResolvedValue([
      session('s-here', 'Open chat', { activity: 'idle', last_answer_at: iso(-30_000) }),
    ]);
    render(<SessionList currentSessionId="s-here" onSelect={() => {}} />);
    await flush();

    expect(screen.queryByText('New answer')).not.toBeInTheDocument();
  });
});

describe('SessionList — refresh', () => {
  it('refreshes every 20 s while visible, and the state follows the server', async () => {
    mockListSessions
      .mockResolvedValueOnce([session('s-1', 'Chat', { activity: 'works' })])
      .mockResolvedValue([session('s-1', 'Chat', { activity: 'waits' })]);
    render(<SessionList onSelect={() => {}} />);
    await flush();
    expect(screen.getByText('Works')).toBeInTheDocument();
    expect(mockListSessions).toHaveBeenCalledTimes(1);

    await flush(19_999);
    expect(mockListSessions).toHaveBeenCalledTimes(1);
    await flush(1);
    expect(mockListSessions).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Waits for you')).toBeInTheDocument();
    // No "Loading…" flash on a refresh.
    expect(screen.queryByText('Loading…')).not.toBeInTheDocument();
  });

  it('does not ask while the page is hidden, and asks once when it shows again', async () => {
    mockListSessions.mockResolvedValue([session('s-1', 'Chat')]);
    render(<SessionList onSelect={() => {}} />);
    await flush();
    setVisibility('hidden');
    await flush(120_000);
    expect(mockListSessions).toHaveBeenCalledTimes(1);

    setVisibility('visible');
    await flush();
    expect(mockListSessions).toHaveBeenCalledTimes(2);
  });

  it('never asks twice within 15 s, however often the page flips', async () => {
    mockListSessions.mockResolvedValue([session('s-1', 'Chat')]);
    render(<SessionList onSelect={() => {}} />);
    await flush();
    for (let i = 0; i < 5; i += 1) {
      setVisibility('hidden');
      setVisibility('visible');
      await flush(1_000);
    }
    expect(mockListSessions).toHaveBeenCalledTimes(1);
  });

  it('stops when the list is closed', async () => {
    mockListSessions.mockResolvedValue([session('s-1', 'Chat')]);
    const { unmount } = render(<SessionList onSelect={() => {}} />);
    await flush();
    unmount();
    await flush(300_000);
    expect(mockListSessions).toHaveBeenCalledTimes(1);
  });
});
