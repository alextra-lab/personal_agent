/**
 * FRE-1953 — TEXT_NOTE: a text before a tool call stays in the conversation.
 *
 * The server says that a text is a note. The text on the screen changes role in place: it
 * leaves the answer and joins the notes of the same message, with no step where it is gone.
 * The empty snapshot that follows (the answer goes back to nothing) must not drop the message.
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

let uuidCount = 0;
vi.mock('@/lib/uuid', () => ({
  generateUUID: vi.fn(() => `uuid-${++uuidCount}`),
}));

import { useAgentStream } from '@/hooks/useAgentStream';
import { connectWebSocket } from '@/lib/agui-client';

const mockConnect = connectWebSocket as Mock;
type Hook = ReturnType<typeof renderHook<ReturnType<typeof useAgentStream>, unknown>>;

function push(event: object): void {
  if (!capturedOnEvent) throw new Error('No onEvent captured — call sendMessage first');
  act(() => {
    capturedOnEvent!(event);
  });
}

const base = { session_id: 'session-1' };
const delta = (seq: number, text: string) => ({ type: 'TEXT_DELTA', seq, ...base, data: { text } });
const snapshot = (seq: number, text: string) => ({ type: 'TEXT_SNAPSHOT', seq, ...base, data: { text } });
const note = (seq: number, text: string, toolsBefore: number) => ({
  type: 'TEXT_NOTE',
  seq,
  ...base,
  data: { text, tools_before: toolsBefore },
});
const toolStart = (seq: number, name: string, id: string) => ({
  type: 'TOOL_CALL_START',
  seq,
  ...base,
  data: { tool_name: name, tool_call_id: id },
});
const done = { type: 'DONE', seq: null, ...base, data: {} };

async function startTurn(hook: Hook): Promise<void> {
  await act(async () => {
    await hook.result.current.sendMessage('hello', 'session-1', 'local');
  });
}

const lastAssistant = (hook: Hook) =>
  [...hook.result.current.messages].reverse().find((m) => m.role === 'assistant');

beforeEach(() => {
  capturedOnEvent = null;
  uuidCount = 0;
  mockConnect.mockClear();
});

describe('useAgentStream — TEXT_NOTE', () => {
  it('turns the streamed text into a note of the same message, in place', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Let me look that up.'));
    const bubbleId = lastAssistant(hook)!.id;
    push(note(2, 'Let me look that up.', 0));

    const after = lastAssistant(hook)!;
    expect(after.id).toBe(bubbleId); // the same message: nothing was removed and made again
    expect(after.content).toBe('');
    expect(after.notes).toEqual([{ text: 'Let me look that up.', toolsBefore: 0 }]);
  });

  it('keeps the message when the empty snapshot of the old stream follows', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Let me look that up.'));
    push(note(2, 'Let me look that up.', 0));
    push(snapshot(3, ''));

    expect(lastAssistant(hook)!.notes).toEqual([{ text: 'Let me look that up.', toolsBefore: 0 }]);
  });

  it('is never a step where the text is gone: every state shows the text once', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    const seen: string[] = [];
    const shown = () => {
      const m = lastAssistant(hook);
      return m === undefined ? '' : [...(m.notes ?? []).map((n) => n.text), m.content].filter(Boolean).join('|');
    };

    push(delta(1, 'Checking the cache.'));
    seen.push(shown());
    push(note(2, 'Checking the cache.', 0));
    seen.push(shown());
    push(snapshot(3, ''));
    seen.push(shown());

    expect(seen).toEqual(['Checking the cache.', 'Checking the cache.', 'Checking the cache.']);
  });

  it('creates the message when the note is the first thing of the turn (a model that does not stream)', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(note(1, 'I will read the file.', 0));

    expect(lastAssistant(hook)!.notes).toEqual([{ text: 'I will read the file.', toolsBefore: 0 }]);
  });

  it('keeps the notes in order with the tool steps, and the answer after them', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'First I check the config.'));
    push(note(2, 'First I check the config.', 0));
    push(snapshot(3, ''));
    push(toolStart(4, 'read_file', 'c1'));
    push(delta(5, 'Now the logs.'));
    push(note(6, 'Now the logs.', 1));
    push(snapshot(7, ''));
    push(toolStart(8, 'grep', 'c2'));
    push(delta(9, 'The config is wrong.'));
    push(done);

    const message = lastAssistant(hook)!;
    expect(message.notes).toEqual([
      { text: 'First I check the config.', toolsBefore: 0 },
      { text: 'Now the logs.', toolsBefore: 1 },
    ]);
    expect(message.content).toBe('The config is wrong.');
    expect(message.complete).toBe(true);
    expect(message.phaseSummary?.tools.map((t) => t.name)).toEqual(['read_file', 'grep']);
  });

  it('replays the same notes in the same order (the events arrive again after a reconnect)', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);
    const events = [
      delta(1, 'One.'),
      note(2, 'One.', 0),
      snapshot(3, ''),
      toolStart(4, 'grep', 'c1'),
      delta(5, 'Two.'),
      note(6, 'Two.', 1),
      snapshot(7, ''),
    ];

    for (const e of events) push(e);
    for (const e of events) push(e); // a replay: seq at or below the watermark are ignored

    expect(lastAssistant(hook)!.notes?.map((n) => n.text)).toEqual(['One.', 'Two.']);
  });

  it('a note stays when the user stops the turn', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Looking.'));
    push(note(2, 'Looking.', 0));
    push(snapshot(3, ''));
    push({ type: 'CANCELLED', seq: 4, ...base, data: { reason: 'user' } });

    expect(lastAssistant(hook)!.notes).toEqual([{ text: 'Looking.', toolsBefore: 0 }]);
  });

  it('a note stays when the turn ends in an error', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(note(1, 'Trying the second source.', 0));
    push({
      type: 'RUN_ERROR',
      seq: 2,
      ...base,
      data: { category: 'x', reason: 'failed', next_step: '', actions: [], partial: true },
    });

    expect(lastAssistant(hook)!.notes).toEqual([{ text: 'Trying the second source.', toolsBefore: 0 }]);
  });

  it('ignores a blank or malformed note, and falls back to the live tool count', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push({ type: 'TEXT_NOTE', seq: 1, ...base, data: { text: '   ', tools_before: 0 } });
    push({ type: 'TEXT_NOTE', seq: 2, ...base, data: { text: 5, tools_before: 0 } });
    expect(lastAssistant(hook)).toBeUndefined();

    push(toolStart(3, 'grep', 'c1'));
    push({ type: 'TEXT_NOTE', seq: 4, ...base, data: { text: 'A note.' } });
    expect(lastAssistant(hook)!.notes).toEqual([{ text: 'A note.', toolsBefore: 1 }]);
  });

  it('an older server (no notes): the preface is taken back, as before', async () => {
    const hook = renderHook(() => useAgentStream());
    await startTurn(hook);

    push(delta(1, 'Let me search for that.'));
    push(snapshot(2, ''));

    expect(lastAssistant(hook)).toBeUndefined();
  });
});
