/**
 * FRE-675 — the live thinking line's hook-level state.
 *
 * THINKING_DELTA is live-only (seq null). It builds one bounded line of text that is
 * never part of an assistant message, and it goes away at the first answer text, at a
 * tool call, and when the turn ends.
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

const thinking = (text: string) => ({
  type: 'THINKING_DELTA',
  seq: null,
  session_id: 'session-1',
  data: { text },
});

const textDelta = (seq: number, text: string) => ({
  type: 'TEXT_DELTA',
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

beforeEach(() => {
  capturedOnEvent = null;
  mockConnect.mockClear();
});

describe('useAgentStream — thinking line', () => {
  it('is empty before any THINKING_DELTA', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    expect(hook.result.current.thinking).toBe('');
  });

  it('accumulates deltas into one line, newlines folded to spaces', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(thinking('Let me weigh\nthe options'));
    push(thinking('\n\nfirst.'));

    expect(hook.result.current.thinking).toBe('Let me weigh the options first.');
    expect(hook.result.current.thinking).not.toMatch(/[\r\n]/);
  });

  it('joins a word that two deltas split', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(thinking('weigh'));
    push(thinking('ing the options'));

    expect(hook.result.current.thinking).toBe('weighing the options');
  });

  it('keeps only a bounded tail, the newest text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(thinking('a'.repeat(1000)));
    push(thinking('THE-NEWEST'));

    const line = hook.result.current.thinking;
    expect(line.length).toBeLessThanOrEqual(400);
    expect(line.endsWith('THE-NEWEST')).toBe(true);
  });

  it('never enters an assistant message', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(thinking('secret reasoning'));
    expect(hook.result.current.messages.filter((m) => m.role === 'assistant')).toEqual([]);

    push(textDelta(1, 'The answer.'));
    const assistant = hook.result.current.messages.filter((m) => m.role === 'assistant');
    expect(assistant).toHaveLength(1);
    expect(assistant[0].content).toBe('The answer.');
  });

  it('does not use up a sequence number: the next persisted event still applies', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(thinking('a'));
    push(textDelta(1, 'x'));

    const last = hook.result.current.messages.at(-1);
    expect(last?.content).toBe('x');
  });

  it('goes away at the first answer text', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    push(thinking('hmm'));
    expect(hook.result.current.thinking).toBe('hmm');

    push(textDelta(1, 'Hi'));

    expect(hook.result.current.thinking).toBe('');
  });

  it('goes away at a tool call', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    push(thinking('I need a search'));

    push({
      type: 'TOOL_CALL_START',
      seq: 1,
      session_id: 'session-1',
      data: { tool_name: 'web_search', args: {} },
    });

    expect(hook.result.current.thinking).toBe('');
  });

  it.each([
    ['DONE', { type: 'DONE', seq: null, trace_id: 't1' }],
    ['CANCELLED', { type: 'CANCELLED', seq: 1, session_id: 'session-1', data: {} }],
    [
      'RUN_ERROR',
      {
        type: 'RUN_ERROR',
        seq: 1,
        session_id: 'session-1',
        data: { category: 'generic', reason: 'x', next_step: 'y', actions: [], partial: false },
      },
    ],
  ])('goes away when the turn ends with %s', async (_name, terminal) => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    push(thinking('still thinking'));

    push(terminal);

    expect(hook.result.current.thinking).toBe('');
  });

  it('is cleared by the next send', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    push(thinking('old thought'));

    await startTurn(hook);

    expect(hook.result.current.thinking).toBe('');
  });
});
