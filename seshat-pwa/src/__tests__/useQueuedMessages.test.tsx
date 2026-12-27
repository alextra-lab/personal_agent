/**
 * FRE-1997 (stage 1): the list of waiting messages that the composer shows.
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  fetchQueue: vi.fn(),
  enqueueMessage: vi.fn(),
  editQueued: vi.fn(),
  deleteQueued: vi.fn(),
  sendQueuedDrafts: vi.fn(),
}));

vi.mock('@/lib/queued-messages', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/queued-messages')>()),
  ...api,
}));

import { useQueuedMessages } from '@/hooks/useQueuedMessages';
import { QueueApiError, type QueuedItem } from '@/lib/queued-messages';

const item = (id: string, state: 'waiting' | 'draft' = 'waiting'): QueuedItem => ({
  id,
  clientMsgId: `client-${id}`,
  text: `text ${id}`,
  attachments: [],
  state,
  mode: 'after_turn',
  createdAt: '',
});

beforeEach(() => {
  Object.values(api).forEach((m) => m.mockReset());
  api.fetchQueue.mockResolvedValue({ enabled: true, items: [] });
});

describe('useQueuedMessages', () => {
  it('shows the list of the server when the session opens, and says whether the feature is on', async () => {
    api.fetchQueue.mockResolvedValue({ enabled: true, items: [item('a', 'draft')] });
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.enabled).toBe(true);
  });

  it('shows no queue when the server says the feature is off', async () => {
    api.fetchQueue.mockResolvedValue({ enabled: false, items: [] });
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await waitFor(() => expect(api.fetchQueue).toHaveBeenCalled());
    expect(result.current.enabled).toBe(false);
  });

  it('drops the list of the old session at once when the session changes', async () => {
    api.fetchQueue.mockResolvedValueOnce({ enabled: true, items: [item('a')] });
    const { result, rerender } = renderHook(({ id }) => useQueuedMessages(id), { initialProps: { id: 's1' } });
    await waitFor(() => expect(result.current.items).toHaveLength(1));
    api.fetchQueue.mockResolvedValueOnce({ enabled: true, items: [] });
    rerender({ id: 's2' });
    expect(result.current.items).toEqual([]);
  });

  it('never takes a list from an event: a replayed event only starts a fetch of the true list', async () => {
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await waitFor(() => expect(api.fetchQueue).toHaveBeenCalledTimes(1));
    api.fetchQueue.mockResolvedValue({ enabled: true, items: [item('true', 'draft')] });
    // The old replay carried another list. The hook has no way to show it: the event has no list.
    act(() => result.current.onQueueEvent());
    await waitFor(() => expect(result.current.items.map((i) => i.id)).toEqual(['true']));
    expect(api.fetchQueue).toHaveBeenCalledTimes(2);
  });

  it('applies only the newest of two fetches, whatever the order in which they end', async () => {
    const ends: Array<(v: { enabled: boolean; items: QueuedItem[] }) => void> = [];
    api.fetchQueue.mockImplementation(() => new Promise((r) => ends.push(r)));
    const { result } = renderHook(() => useQueuedMessages('s1'));
    act(() => result.current.onQueueEvent()); // the second fetch
    await act(async () => ends[1]({ enabled: true, items: [item('newer')] }));
    await act(async () => ends[0]({ enabled: true, items: [item('older')] }));
    expect(result.current.items.map((i) => i.id)).toEqual(['newer']);
  });

  it('drops a fetch that started before the answer of a route', async () => {
    let finish!: (v: { enabled: boolean; items: QueuedItem[] }) => void;
    api.fetchQueue.mockReturnValue(new Promise((r) => (finish = r)));
    api.enqueueMessage.mockResolvedValue({ item: item('a'), items: [item('a')], started: false });
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await act(async () => {
      await result.current.enqueue('text a', []);
    });
    await act(async () => finish({ enabled: true, items: [] }));
    expect(result.current.items.map((i) => i.id)).toEqual(['a']);
  });

  it('queues a message and shows the list that the server answers', async () => {
    api.enqueueMessage.mockResolvedValue({ item: item('a'), items: [item('a')], started: false });
    const { result } = renderHook(() => useQueuedMessages('s1'));
    let outcome = '';
    await act(async () => {
      outcome = await result.current.enqueue('text a', []);
    });
    expect(outcome).toBe('queued');
    expect(result.current.items.map((i) => i.id)).toEqual(['a']);
  });

  it('retries a lost connection once, with the same key, after a pause', async () => {
    vi.useFakeTimers();
    try {
      api.enqueueMessage
        .mockRejectedValueOnce(new TypeError('network'))
        .mockResolvedValueOnce({ item: item('a'), items: [item('a')], started: false });
      const { result } = renderHook(() => useQueuedMessages('s1'));
      let pending!: Promise<string>;
      act(() => {
        pending = result.current.enqueue('text a', []);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300);
      });
      expect(api.enqueueMessage).toHaveBeenCalledTimes(1); // the pause is not over
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
        expect(await pending).toBe('queued');
      });
      expect(api.enqueueMessage).toHaveBeenCalledTimes(2);
      expect(api.enqueueMessage.mock.calls[0][1]).toBe(api.enqueueMessage.mock.calls[1][1]);
      expect(result.current.items).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('says that the connection failed when the retry fails too', async () => {
    vi.useFakeTimers();
    try {
      api.enqueueMessage.mockRejectedValue(new TypeError('network'));
      const { result } = renderHook(() => useQueuedMessages('s1'));
      let outcome = '';
      await act(async () => {
        const pending = result.current.enqueue('x', []);
        await vi.advanceTimersByTimeAsync(1500);
        outcome = await pending;
      });
      expect(outcome).toBe('failed');
      expect(result.current.notice).toMatch(/connection failed/i);
    } finally {
      vi.useRealTimers();
    }
  });

  it('tells the caller to send normally when no turn runs any more, and shows no notice', async () => {
    api.enqueueMessage.mockRejectedValue(new QueueApiError(409, 'no_turn_running'));
    const { result } = renderHook(() => useQueuedMessages('s1'));
    let outcome = '';
    await act(async () => {
      outcome = await result.current.enqueue('late', []);
    });
    expect(outcome).toBe('no_turn_running');
    expect(result.current.notice).toBe('');
    expect(result.current.items).toEqual([]);
  });

  it('says why when the queue is full, and keeps the list', async () => {
    api.enqueueMessage.mockRejectedValue(new QueueApiError(409, 'queue_full'));
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await act(async () => {
      expect(await result.current.enqueue('x', [])).toBe('failed');
    });
    expect(result.current.notice).toMatch(/too many/i);
  });

  it('fetches the true list when an edit is refused because the message already started', async () => {
    api.editQueued.mockRejectedValue(new QueueApiError(409, 'delivered'));
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await waitFor(() => expect(api.fetchQueue).toHaveBeenCalledTimes(1));
    await act(async () => {
      expect(await result.current.edit('a', 'new')).toBe(false);
    });
    expect(result.current.notice).toMatch(/already started/i);
    expect(api.fetchQueue).toHaveBeenCalledTimes(2);
  });

  it('reports whether Send started a turn', async () => {
    api.sendQueuedDrafts.mockResolvedValue({ item: null, items: [], started: true });
    const { result } = renderHook(() => useQueuedMessages('s1'));
    await act(async () => {
      expect(await result.current.sendDrafts()).toBe(true);
    });
  });
});
