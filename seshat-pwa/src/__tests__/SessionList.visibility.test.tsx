/**
 * FRE-674: the conversation list shows the group sign for Group only.
 */

import { render, screen, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

vi.mock('@/lib/agui-client', () => ({
  listSessions: vi.fn(),
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

import { SessionList } from '@/components/SessionList';
import { listSessions } from '@/lib/agui-client';

const mockListSessions = listSessions as ReturnType<typeof vi.fn>;

const BASE = {
  created_at: new Date(Date.now() - 60_000).toISOString(),
  last_active_at: new Date(Date.now() - 60_000).toISOString(),
  mode: 'NORMAL',
  channel: null,
  message_count: 4,
  turn_count: 2,
};

beforeEach(() => mockListSessions.mockReset());

describe('SessionList — the group sign', () => {
  it('shows it for a Group conversation, and for no other', async () => {
    mockListSessions.mockResolvedValue([
      { ...BASE, session_id: 'g', title: 'Shared plan', visibility: 'group' },
      { ...BASE, session_id: 'p', title: 'Mine', visibility: 'private' },
      { ...BASE, session_id: 'o', title: 'Old one' }, // an older server sends no value
    ]);
    render(<SessionList onSelect={() => {}} />);
    await waitFor(() => expect(screen.getByText('Shared plan')).toBeInTheDocument());

    const signs = screen.getAllByTestId('session-group-sign');
    expect(signs).toHaveLength(1);
    expect(signs[0]).toHaveAttribute('aria-label', 'Group conversation');
    // The sign sits in the row of the Group conversation.
    expect(screen.getByText('Shared plan').closest('p')).toContainElement(signs[0]);
    expect(screen.queryByLabelText('Private conversation')).toBeNull();
  });
});
