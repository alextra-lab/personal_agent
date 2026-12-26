/** FRE-2011: the `fact_check` event of the stream tells the facts hook to ask the server again. */

import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

let capturedOnEvent: ((event: unknown) => void) | null = null;

vi.mock('@/lib/agui-client', () => ({
  SESHAT_API: 'http://localhost:9000',
  authHeaders: () => ({}),
  BudgetDeniedError: class BudgetDeniedError extends Error {},
  TurnRunningError: class TurnRunningError extends Error {},
  VisibilityFixedError: class VisibilityFixedError extends Error {},
  connectWebSocket: vi.fn((_s: string, onEvent: (e: unknown) => void) => {
    capturedOnEvent = onEvent;
    return { send: vi.fn(), close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
}));
vi.mock('@/lib/submitTurnRating', () => ({ submitTurnRating: vi.fn().mockResolvedValue(true) }));

import { useAgentStream, type QueueSink } from '@/hooks/useAgentStream';

beforeEach(() => {
  capturedOnEvent = null;
});

describe('fact_check event', () => {
  it('calls onFactCheck, and a sink without it still works', async () => {
    const onFactCheck = vi.fn();
    const sink: QueueSink = {
      onQueueEvent: vi.fn(),
      onTurnStarted: vi.fn(),
      onRefresh: vi.fn(),
      onTurnRunning: vi.fn(),
      onFactCheck,
    };
    const hook = renderHook(() => useAgentStream('s1', sink));
    await act(async () => {
      await hook.result.current.sendMessage('hi', 's1');
    });
    act(() => capturedOnEvent!({ type: 'STATE_DELTA', data: { key: 'fact_check', value: { state: 'running' } }, seq: 1 }));
    expect(onFactCheck).toHaveBeenCalledTimes(1);

    const { onFactCheck: _drop, ...bare } = sink;
    void _drop;
    const hook2 = renderHook(() => useAgentStream('s1', bare));
    await act(async () => {
      await hook2.result.current.sendMessage('hi', 's1');
    });
    expect(() =>
      act(() => capturedOnEvent!({ type: 'STATE_DELTA', data: { key: 'fact_check', value: {} }, seq: 1 })),
    ).not.toThrow();
  });
});
