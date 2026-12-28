/**
 * FRE-2025: the list of conversations follows the same rule as a conversation. When the list cannot
 * be read, the list as last seen shows, and a conversation with no copy is greyed out.
 */

import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

const push = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  listSessions: vi.fn(),
  fetchMe: vi.fn(),
}));
vi.mock('@/lib/facts', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/facts')>()),
  getOpenFacts: vi.fn().mockResolvedValue({ enabled: false, counts: {} }),
}));

import { SessionList } from '@/components/SessionList';
import { fetchMe, listSessions, LoadError } from '@/lib/agui-client';
import { createMemoryStore, makeRecord, setCopyStoreForTests, type CopyStore } from '@/lib/conversation-copy';
import { setCopyEnabled } from '@/lib/copy-policy';
import { resetOwnerForTests } from '@/lib/copy-session';

const mockList = listSessions as ReturnType<typeof vi.fn>;
const mockMe = fetchMe as ReturnType<typeof vi.fn>;

const OWNER = '00000000-0000-0000-0000-00000000000a';
const S1 = '00000000-0000-0000-0000-000000000001';
const S2 = '00000000-0000-0000-0000-000000000002';

const session = (id: string, title: string) => ({
  session_id: id,
  created_at: new Date().toISOString(),
  last_active_at: new Date().toISOString(),
  mode: 'NORMAL',
  channel: null,
  primary_selection: '',
  selection_provenance: '',
  message_count: 2,
  title,
  turn_count: 2,
});

let store: CopyStore;

beforeEach(() => {
  localStorage.clear();
  push.mockClear();
  mockList.mockReset();
  mockMe.mockReset();
  resetOwnerForTests();
  store = createMemoryStore();
  setCopyStoreForTests(store);
  setCopyEnabled(true);
  mockMe.mockResolvedValue(OWNER);
});

afterEach(() => setCopyStoreForTests(null));

async function keepConversation(id: string) {
  await store.put(
    makeRecord({
      sessionId: id,
      owner: OWNER,
      openedAt: 1,
      savedAt: 2,
      title: 'x',
      visibility: null,
      turnCount: 1,
      outline: null,
      messages: [{ role: 'user', content: 'invented' }],
    }),
  );
}

describe('the list with no connection', () => {
  it('keeps the list that the server sent, then shows it when the next read fails', async () => {
    mockList.mockResolvedValueOnce([session(S1, 'Invented harbours'), session(S2, 'Invented lighthouses')]);
    const first = render(<SessionList onSelect={() => {}} />);
    await screen.findByText('Invented harbours');
    await waitFor(async () => expect((await store.getList(OWNER))?.sessions).toHaveLength(2));
    first.unmount();

    await keepConversation(S1);
    mockList.mockRejectedValue(new LoadError('offline', 'listSessions'));
    render(<SessionList onSelect={() => {}} />);

    expect(await screen.findByText('Invented harbours')).toBeInTheDocument();
    expect(screen.getByTestId('list-offline-line')).toHaveTextContent('Offline. List saved');
    expect(screen.queryByText('Could not load sessions.')).not.toBeInTheDocument();

    // The conversation with a copy opens. The one with no copy is greyed out and does not.
    const withCopy = screen.getByText('Invented harbours').closest('button')!;
    const without = screen.getByText('Invented lighthouses').closest('button')!;
    expect(withCopy).not.toBeDisabled();
    expect(without).toBeDisabled();
    expect(without).toHaveAttribute('data-unavailable', 'true');
    fireEvent.click(without);
    expect(push).not.toHaveBeenCalled();
    fireEvent.click(withCopy);
    expect(push).toHaveBeenCalledWith(`/c/${S1}`);
  });

  it('shows the error of today when no list was ever kept', async () => {
    mockList.mockRejectedValue(new LoadError('offline', 'listSessions'));
    render(<SessionList onSelect={() => {}} />);
    expect(await screen.findByText('Could not load sessions.')).toBeInTheDocument();
  });

  it('shows the error of today with the copy off, and keeps nothing', async () => {
    setCopyEnabled(false);
    mockList.mockResolvedValueOnce([session(S1, 'Invented harbours')]);
    const first = render(<SessionList onSelect={() => {}} />);
    await screen.findByText('Invented harbours');
    first.unmount();
    expect(await store.getList(OWNER)).toBeNull();
    expect(mockMe).not.toHaveBeenCalled();

    mockList.mockRejectedValue(new LoadError('offline', 'listSessions'));
    render(<SessionList onSelect={() => {}} />);
    expect(await screen.findByText('Could not load sessions.')).toBeInTheDocument();
  });

  it('never shows the list of another user', async () => {
    mockList.mockResolvedValueOnce([session(S1, 'Invented harbours')]);
    const first = render(<SessionList onSelect={() => {}} />);
    await screen.findByText('Invented harbours');
    await waitFor(async () => expect(await store.getList(OWNER)).not.toBeNull());
    first.unmount();

    resetOwnerForTests();
    mockMe.mockResolvedValue('00000000-0000-0000-0000-00000000000b');
    mockList.mockRejectedValue(new LoadError('offline', 'listSessions'));
    render(<SessionList onSelect={() => {}} />);
    expect(await screen.findByText('Could not load sessions.')).toBeInTheDocument();
    expect(screen.queryByText('Invented harbours')).not.toBeInTheDocument();
  });
});
