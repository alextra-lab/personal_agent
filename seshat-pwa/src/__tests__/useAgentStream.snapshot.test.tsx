/**
 * FRE-675 — TEXT_SNAPSHOT: the server's correction of the streamed answer text.
 *
 * The answer streams as TEXT_DELTA pieces. A snapshot carries the whole current text and
 * replaces what the client shows: it takes a streamed preface back before a tool call, and
 * it fixes the text at the end of a turn when it differs from what streamed.
 */

import { renderHook, act } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';
import type { Mock } from 'vitest';

let capturedOnEvent: ((event: unknown) => void) | null = null;

vi.mock('@/lib/agui-client', () => ({
  SESHAT_API: 'http://localhost:9000',
  authHeaders: () => ({}),
  BudgetDeniedError: class BudgetDeniedError extends Error {},
  connectWebSocket: vi.fn((_sessionId: string, onEvent: (e: unknown) => void) => {
    capturedOnEvent = onEvent;
    return { send: vi.fn(), close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
}));

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

vi.mock('@/lib/uuid', () => ({
  generateUUID: vi.fn(() => 'test-uuid'),
}));

import { useAgentStream } from '@/hooks/useAgentStream';
import { connectWebSocket } from '@/lib/agui-client';

const mockConnect = connectWebSocket as Mock;

function push(event: object): void {
  if (!capturedOnEvent) throw new Error('No onEvent captured — call sendMessage first');
  act(() => {
    capturedOnEvent!(event);
  });
}

const delta = (seq: number, text: string) => ({
  type: 'TEXT_DELTA',
  seq,
  session_id: 'session-1',
  data: { text },
});

const snapshot = (seq: number, text: string) => ({
  type: 'TEXT_SNAPSHOT',
  seq,
  session_id: 'session-1',
  data: { text },
});

async function startTurn(
  hook: ReturnType<typeof renderHook<ReturnType<typeof useAgentStream>, unknown>>,
): Promise<void> {
  await act(async () => {
    await hook.result.current.sendMessage('hello', 'session-1', 'local');
  });
}

const assistantTexts = (hook: ReturnType<typeof renderHook<ReturnType<typeof useAgentStream>, unknown>>) =>
  hook.result.current.messages.filter((m) => m.role === 'assistant').map((m) => m.content);

beforeEach(() => {
  capturedOnEvent = null;
  mockConnect.mockClear();
});

describe('useAgentStream — TEXT_SNAPSHOT', () => {
  it('replaces the streamed answer with the snapshot text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'The answer [1]'));
    push(snapshot(2, 'The answer'));

    expect(assistantTexts(hook)).toEqual(['The answer']);
  });

  it('keeps appending from the snapshot text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Draft'));
    push(snapshot(2, 'Final'));
    push(delta(3, ' text'));

    expect(assistantTexts(hook)).toEqual(['Final text']);
  });

  it('an empty snapshot takes a streamed preface back, and the next text starts clean', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Let me search for that.'));
    expect(assistantTexts(hook)).toEqual(['Let me search for that.']);
    push(snapshot(2, ''));
    expect(assistantTexts(hook)).toEqual([]);

    push(delta(3, 'Here is what I found.'));
    expect(assistantTexts(hook)).toEqual(['Here is what I found.']);
  });

  it('creates the answer when it is the first text of the turn', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(snapshot(1, 'Whole reply'));

    expect(assistantTexts(hook)).toEqual(['Whole reply']);
  });

  it('a replay of the deltas and the snapshot, in seq order, ends in the same text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Let me look. '));
    push(snapshot(2, ''));
    push(delta(3, 'It is '));
    push(delta(4, 'raining [2]'));
    push(snapshot(5, 'It is raining'));

    expect(assistantTexts(hook)).toEqual(['It is raining']);
  });

  it('clears the thinking line when the snapshot carries answer text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    push({ type: 'THINKING_DELTA', seq: null, session_id: 'session-1', data: { text: 'hmm' } });

    push(snapshot(1, 'Answer'));

    expect(hook.result.current.thinking).toBe('');
  });
});
