/**
 * FRE-2025: read conversations with no connection.
 *
 * These tests render the real StreamingChat with the real composer. Only the network layer is
 * mocked, and the store of the copy is the one in memory (jsdom has no IndexedDB).
 */

import { render, screen, act, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';
import type { Mock } from 'vitest';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  connectWebSocket: vi.fn(() => ({ send: vi.fn(), close: vi.fn() })),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn(),
  getSession: vi.fn(),
  fetchMe: vi.fn(),
  listSessions: vi.fn().mockResolvedValue([]),
  setSessionSelection: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('@/hooks/useSessionConfig', () => ({
  useSessionConfig: () => ({ roles: {}, hydrated: true, refetch: vi.fn() }),
}));
vi.mock('@/hooks/useSeshatEffort', () => ({
  useSeshatEffort: () => ({ ready: true, level: 'standard', sendLevel: undefined, error: null, change: vi.fn() }),
}));
vi.mock('@/lib/submitTurnRating', () => ({ submitTurnRating: vi.fn().mockResolvedValue(true) }));

import { StreamingChat } from '@/components/StreamingChat';
import { connectWebSocket, fetchMe, getSession, getSessionMessages, LoadError } from '@/lib/agui-client';
import {
  createMemoryStore,
  makeRecord,
  setCopyStoreForTests,
  type CopyStore,
} from '@/lib/conversation-copy';
import { setCopyEnabled } from '@/lib/copy-policy';
import { resetOwnerForTests } from '@/lib/copy-session';

const mockMessages = getSessionMessages as Mock;
const mockSession = getSession as Mock;
const mockMe = fetchMe as Mock;
const mockConnect = connectWebSocket as Mock;

const SID = '00000000-0000-0000-0000-000000002025';
const USER_A = '00000000-0000-0000-0000-00000000000a';
const USER_B = '00000000-0000-0000-0000-00000000000b';
const T0 = '2026-12-01T10:00:00+00:00';

const Q1 = { role: 'user', content: 'What is an invented harbour?', timestamp: T0, trace_id: 't1' };
const A1 = { role: 'assistant', content: 'An invented harbour is a made-up port.', timestamp: T0, trace_id: 't1' };
const Q2 = { role: 'user', content: 'And a second question?', timestamp: T0, trace_id: 't2' };
const A2 = { role: 'assistant', content: 'A second answer.', timestamp: T0, trace_id: 't2' };

const offline = () => new LoadError('offline', 'getSessionMessages');
const SAVED = new Date(2026, 11, 28, 14, 5).getTime();

let store: CopyStore;

async function saveCopy(owner = USER_A, messages = [Q1, A1], extra: Record<string, unknown> = {}) {
  await store.setOwner(owner);
  await store.put(
    makeRecord({
      sessionId: SID,
      owner,
      openedAt: SAVED,
      savedAt: SAVED,
      title: 'Invented harbours',
      visibility: 'private',
      turnCount: 1,
      outline: null,
      messages,
      ...extra,
    }),
  );
}

beforeEach(() => {
  localStorage.clear();
  vi.clearAllMocks();
  resetOwnerForTests();
  store = createMemoryStore();
  setCopyStoreForTests(store);
  setCopyEnabled(true);
  mockMe.mockResolvedValue(USER_A);
  mockSession.mockResolvedValue({ turn_count: 1, cost_usd: 0, title: 'Invented harbours', visibility: 'private' });
});

afterEach(() => {
  cleanup();
  setCopyStoreForTests(null);
});

async function renderChat() {
  const view = render(<StreamingChat sessionId={SID} />);
  await act(async () => {});
  return view;
}

describe('with a copy and no connection', () => {
  it('shows the copy, one quiet line with the time, and a composer that cannot send', async () => {
    await saveCopy();
    mockMessages.mockRejectedValue(offline());
    await renderChat();

    expect(await screen.findByText('What is an invented harbour?')).toBeInTheDocument();
    expect(screen.getByText('An invented harbour is a made-up port.')).toBeInTheDocument();
    expect(screen.getByTestId('copy-line')).toHaveTextContent('Offline. Saved today at 14:05.');
    expect(screen.queryByText('Ask Seshat anything...')).not.toBeInTheDocument();
    // The header shows what the copy holds.
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Invented harbours');

    const box = screen.getByRole('textbox');
    fireEvent.change(box, { target: { value: 'a text typed before' } });
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled();
    expect(box).toHaveValue('a text typed before');
  });

  it('does not open the socket while the server cannot be read', async () => {
    await saveCopy();
    mockMessages.mockRejectedValue(offline());
    await renderChat();
    expect(mockConnect).not.toHaveBeenCalled();
  });

  it('keeps the text that the person typed when the connection comes back, and the line goes', async () => {
    await saveCopy();
    mockMessages.mockRejectedValueOnce(offline());
    await renderChat();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'typed while offline' } });
    expect(screen.getByTestId('copy-line')).toBeInTheDocument();

    mockMessages.mockResolvedValue([Q1, A1, Q2, A2]);
    await act(async () => {
      window.dispatchEvent(new Event('online'));
    });

    await waitFor(() => expect(screen.queryByTestId('copy-line')).not.toBeInTheDocument());
    expect(screen.getByText('A second answer.')).toBeInTheDocument();
    expect(screen.getByRole('textbox')).toHaveValue('typed while offline');
    // The text of the first turn is on the page once.
    expect(screen.getAllByText('What is an invented harbour?')).toHaveLength(1);
    expect(mockConnect).toHaveBeenCalledTimes(1);
  });
});

describe('the copy before the server', () => {
  it('shows the text before the answer of a slow server, and puts the answer under it with no double', async () => {
    await saveCopy();
    let answer!: (value: unknown[]) => void;
    mockMessages.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await renderChat();

    expect(await screen.findByText('What is an invented harbour?')).toBeInTheDocument();
    expect(screen.queryByTestId('copy-line')).not.toBeInTheDocument();
    const firstNode = screen.getByText('What is an invented harbour?');

    // A new message on another device arrives with the answer.
    await act(async () => answer([Q1, A1, Q2, A2]));

    expect(screen.getByText('A second answer.')).toBeInTheDocument();
    expect(screen.getAllByText('What is an invented harbour?')).toHaveLength(1);
    // The message that was there is the same node: nothing remounted, so the page did not jump.
    expect(screen.getByText('What is an invented harbour?')).toBe(firstNode);
  });

  it('a conversation that the server no longer has leaves the device', async () => {
    await saveCopy();
    mockMessages.mockResolvedValue([]);
    await renderChat();
    await waitFor(() => expect(screen.queryByText('What is an invented harbour?')).not.toBeInTheDocument());
    expect(await store.ids()).toEqual([]);
  });

  it('saves the conversation that was read, for the next visit', async () => {
    mockMessages.mockResolvedValue([Q1, A1]);
    await renderChat();
    await waitFor(async () => expect(await store.ids()).toEqual([SID]));
    const saved = await store.get(SID, USER_A);
    expect(saved?.messages.map((m) => m.content)).toEqual([Q1.content, A1.content]);
  });
});

describe('the owner', () => {
  it('never shows the copy of another user: it is deleted first, also when offline later', async () => {
    await saveCopy(USER_A);
    mockMe.mockResolvedValue(USER_B);
    mockMessages.mockRejectedValue(offline());
    await renderChat();

    expect(screen.queryByText('What is an invented harbour?')).not.toBeInTheDocument();
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
    expect(await screen.findByTestId('load-failed')).toBeInTheDocument();
  });

  it('a sign-in that ran out keeps the copy on the device and hides it, and asks for the sign-in', async () => {
    await saveCopy(USER_A);
    mockMe.mockRejectedValue(new LoadError('login', 'fetchMe'));
    mockMessages.mockRejectedValue(new LoadError('login', 'getSessionMessages'));
    await renderChat();

    expect(screen.queryByText('What is an invented harbour?')).not.toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Sign in' })).toBeInTheDocument();
    expect((await store.stats()).count).toBe(1);
  });
});

describe('a failed read with no copy', () => {
  it('says so and offers a retry, with the copy on', async () => {
    mockMessages.mockRejectedValueOnce(offline());
    await renderChat();

    expect(await screen.findByTestId('load-failed')).toHaveTextContent('could not be loaded');
    expect(screen.queryByText('Ask Seshat anything...')).not.toBeInTheDocument();

    mockMessages.mockResolvedValue([Q1, A1]);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('What is an invented harbour?')).toBeInTheDocument();
    expect(screen.queryByTestId('load-failed')).not.toBeInTheDocument();
  });

  it('holds with the copy off, on every platform', async () => {
    setCopyEnabled(false);
    mockMessages.mockRejectedValueOnce(offline());
    await renderChat();

    expect(await screen.findByTestId('load-failed')).toBeInTheDocument();
    expect(screen.queryByText('Ask Seshat anything...')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    // With the switch off, nothing is asked of the identity route and nothing is stored.
    expect(mockMe).not.toHaveBeenCalled();
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
  });

  it('a server error is an error with a retry, not a new conversation', async () => {
    setCopyEnabled(false);
    mockMessages.mockRejectedValueOnce(new LoadError('server', 'getSessionMessages', 503));
    await renderChat();
    expect(await screen.findByTestId('load-failed')).toBeInTheDocument();
  });

  it('a new conversation (404, no copy) is still the page of a new conversation', async () => {
    setCopyEnabled(false);
    mockMessages.mockResolvedValue([]);
    mockSession.mockResolvedValue(null);
    await renderChat();
    expect(await screen.findByText('Ask Seshat anything...')).toBeInTheDocument();
    expect(screen.queryByTestId('load-failed')).not.toBeInTheDocument();
  });
});

describe('the outline on the copy', () => {
  it('shows the outline of the copy when the server cannot be read', async () => {
    await saveCopy(USER_A, [Q1, A1], {
      outline: [{ text: 'Harbours', done: true, turn: 't1', sub: [] }],
    });
    mockMessages.mockRejectedValue(offline());
    await renderChat();
    expect(await screen.findByText('What is an invented harbour?')).toBeInTheDocument();
    // The tab is on the page, with the item of the copy.
    expect(screen.getByRole('button', { name: /outline/i })).toBeInTheDocument();
  });
});
