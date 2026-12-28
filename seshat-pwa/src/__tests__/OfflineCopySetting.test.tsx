/**
 * FRE-2025: the Settings part. The switch is for this device, switching it off deletes the copy, and a
 * button deletes the copy and shows the number and the size.
 */

import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  fetchMe: vi.fn(),
}));

import { OfflineCopySetting, formatBytes } from '@/components/OfflineCopySetting';
import { createMemoryStore, makeRecord, setCopyStoreForTests, type CopyStore } from '@/lib/conversation-copy';
import { copyEnabled } from '@/lib/copy-policy';

const OWNER = '00000000-0000-0000-0000-00000000000a';
let store: CopyStore;

async function keep(n: number) {
  for (let i = 1; i <= n; i++) {
    await store.put(
      makeRecord({
        sessionId: `00000000-0000-0000-0000-00000000000${i}`,
        owner: OWNER,
        openedAt: i,
        savedAt: i,
        title: 't',
        visibility: null,
        turnCount: 1,
        outline: null,
        messages: [{ role: 'user', content: 'x'.repeat(2048) }],
      }),
    );
  }
}

beforeEach(() => {
  localStorage.clear();
  store = createMemoryStore();
  setCopyStoreForTests(store);
});
afterEach(() => setCopyStoreForTests(null));

describe('OfflineCopySetting', () => {
  it('shows the number and the size of the saved conversations', async () => {
    await keep(2);
    render(<OfflineCopySetting />);
    await waitFor(() => expect(screen.getByTestId('offline-copy-stats')).toHaveTextContent('2 conversations, 4 KB.'));
  });

  it('the button deletes the saved conversations and keeps the switch', async () => {
    localStorage.setItem('seshat.offlineCopy.v1', 'on');
    await keep(1);
    render(<OfflineCopySetting />);
    await waitFor(() => expect(screen.getByTestId('offline-copy-stats')).toHaveTextContent('1 conversation,'));
    fireEvent.click(screen.getByRole('button', { name: 'Delete saved conversations from this device' }));
    await waitFor(() => expect(screen.getByTestId('offline-copy-stats')).toHaveTextContent('0 conversations, 0 KB.'));
    expect(copyEnabled()).toBe(true);
  });

  it('switching it off deletes the copy and saves the choice for this device', async () => {
    localStorage.setItem('seshat.offlineCopy.v1', 'on');
    await keep(1);
    render(<OfflineCopySetting />);
    const toggle = await screen.findByRole('switch');
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() => expect(screen.getByTestId('offline-copy-stats')).toHaveTextContent('0 conversations'));
    expect(copyEnabled()).toBe(false);
    expect(await store.ids()).toEqual([]);
  });

  it('tells when the browser cannot keep a copy', async () => {
    setCopyStoreForTests(createMemoryStore(false));
    render(<OfflineCopySetting />);
    expect(await screen.findByText(/cannot keep a copy/)).toBeInTheDocument();
  });
});

describe('formatBytes', () => {
  it('reads as KB and MB', () => {
    expect(formatBytes(0)).toBe('0 KB');
    expect(formatBytes(340 * 1024)).toBe('340 KB');
    expect(formatBytes(1.2 * 1024 * 1024)).toBe('1.2 MB');
  });
});
