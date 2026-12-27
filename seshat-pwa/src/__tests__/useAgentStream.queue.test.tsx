/**
 * FRE-1997 (stage 1): what the stream does with the events of the queue and with a refused send.
 */

import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';

let capturedOnEvent: ((event: unknown) => void) | null = null;
let capturedOpts: { onWsConnected?: () => void } | undefined;

const agui = vi.hoisted(() => {
  class TurnRunningError extends Error {}
  return { TurnRunningError };
});

vi.mock('@/lib/agui-client', () => ({
  SESHAT_API: 'http://localhost:9000',
  authHeaders: () => ({}),
  BudgetDeniedError: class BudgetDeniedError extends Error {},
  TurnRunningError: agui.TurnRunningError,
  VisibilityFixedError: class VisibilityFixedError extends Error {},
  connectWebSocket: vi.fn((_s: string, onEvent: (e: unknown) => void, _e: unknown, opts?: object) => {
    capturedOnEvent = onEvent;
    capturedOpts = opts;
    return { send: vi.fn(), close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
}));
vi.mock('@/lib/submitTurnRating', () => ({ submitTurnRating: vi.fn().mockResolvedValue(true) }));

import { useAgentStream, type QueueSink } from '@/hooks/useAgentStream';
import { sendChatMessage } from '@/lib/agui-client';

const send = sendChatMessage as Mock;

const sink = (): QueueSink => ({
  onQueueEvent: vi.fn(),
  onTurnStarted: vi.fn(),
  onRefresh: vi.fn(),
  onTurnRunning: vi.fn(),
});

const push = (event: object) => act(() => capturedOnEvent!(event));
const delta = (key: string, value: unknown, seq: number) => ({ type: 'STATE_DELTA', data: { key, value }, seq });

beforeEach(() => {
  capturedOnEvent = null;
  capturedOpts = undefined;
  send.mockReset();
  send.mockResolvedValue(undefined);
});

async function openStream(queue: QueueSink) {
  const hook = renderHook(() => useAgentStream('s1', queue));
  await act(async () => {
    await hook.result.current.sendMessage('first', 's1');
  });
  push({ type: 'TEXT_DELTA', data: { text: 'The first answer.' }, seq: 1 });
  push({ type: 'DONE', seq: null });
  return hook;
}

describe('queue events', () => {
  it('tells the queue that a queued_messages event arrived, with no list, and changes nothing else', async () => {
    const queue = sink();
    const hook = await openStream(queue);
    const before = hook.result.current.messages;
    push(delta('queued_messages', { items: [{ id: 'm1', text: 'a', state: 'draft' }] }, 2));
    expect(queue.onQueueEvent).toHaveBeenCalledTimes(1);
    expect(queue.onQueueEvent).toHaveBeenCalledWith();
    expect(hook.result.current.messages).toBe(before);
  });

  it('ignores a queued_messages frame with a bad shape', async () => {
    const queue = sink();
    await openStream(queue);
    push(delta('queued_messages', { items: 'nope' }, 2));
    expect(queue.onQueueEvent).not.toHaveBeenCalled();
  });

  it('starts the next turn on the screen: the user message is added before any text, and the stream runs', async () => {
    const queue = sink();
    const hook = await openStream(queue);
    expect(hook.result.current.isStreaming).toBe(false);
    push(delta('queue_turn_started', { trace_id: 't2', text: 'one\n\ntwo', items: [] }, 2));
    expect(hook.result.current.isStreaming).toBe(true);
    push({ type: 'TEXT_DELTA', data: { text: 'The second answer.' }, seq: 3 });
    const m = hook.result.current.messages;
    expect(m.map((x) => [x.role, x.content])).toEqual([
      ['user', 'first'],
      ['assistant', 'The first answer.'],
      ['user', 'one\n\ntwo'],
      ['assistant', 'The second answer.'],
    ]);
    expect(queue.onTurnStarted).toHaveBeenCalledWith();
  });

  it('adds the user message once when the same event arrives again', async () => {
    const queue = sink();
    const hook = await openStream(queue);
    push(delta('queue_turn_started', { trace_id: 't2', text: 'again', items: [] }, 2));
    push(delta('queue_turn_started', { trace_id: 't2', text: 'again', items: [] }, 2));
    expect(hook.result.current.messages.filter((x) => x.content === 'again')).toHaveLength(1);
  });

  it('does not add a user message that a history read during the turn already holds', async () => {
    const queue = sink();
    const hook = renderHook(() => useAgentStream('s1', queue));
    act(() => {
      hook.result.current.seedMessages([
        { id: 'u1', role: 'user', content: 'one\n\ntwo', timestamp: new Date(), complete: true },
      ]);
    });
    await act(async () => {
      hook.result.current.attach('s1');
    });
    push(delta('queue_turn_started', { trace_id: 't2', text: 'one\n\ntwo', items: [] }, 5));
    expect(hook.result.current.messages).toHaveLength(1);
    expect(hook.result.current.isStreaming).toBe(true);
  });

  it('tells the queue to fetch its list when the socket connects', async () => {
    const queue = sink();
    await openStream(queue);
    act(() => capturedOpts?.onWsConnected?.());
    expect(queue.onRefresh).toHaveBeenCalled();
  });
});

describe('a stale DONE in front of a queued turn (FRE-1997)', () => {
  it('does not end the queued turn that runs, and the real DONE of that turn does', async () => {
    const queue = sink();
    const hook = await openStream(queue);
    push(delta('queue_turn_started', { trace_id: 'trace-new', text: 'next', items: [] }, 2));
    push({ type: 'DONE', seq: null, trace_id: 'trace-old' }); // left in the session queue by the first turn
    expect(hook.result.current.isStreaming).toBe(true);
    push({ type: 'TEXT_DELTA', data: { text: 'Still running.' }, seq: 3 });
    expect(hook.result.current.messages.at(-1)?.complete).not.toBe(true);
    push({ type: 'DONE', seq: null, trace_id: 'trace-new' });
    expect(hook.result.current.isStreaming).toBe(false);
    expect(hook.result.current.messages.at(-1)?.complete).toBe(true);
  });

  it('ends an ordinary turn on any DONE, as before', async () => {
    const hook = await openStream(sink());
    push({ type: 'TEXT_DELTA', data: { text: 'again' }, seq: 2 });
    push({ type: 'DONE', seq: null, trace_id: 'whatever' });
    expect(hook.result.current.isStreaming).toBe(false);
  });
});

describe('a send that the server refuses because a turn runs', () => {
  it('takes the message out of the transcript, hands it to the queue, and keeps the stream on', async () => {
    const queue = sink();
    send.mockRejectedValue(new agui.TurnRunningError());
    const hook = renderHook(() => useAgentStream('s1', queue));
    await act(async () => {
      await hook.result.current.sendMessage('thought', 's1', undefined, []);
    });
    expect(queue.onTurnRunning).toHaveBeenCalledWith('thought', []);
    expect(hook.result.current.messages).toEqual([]);
    expect(hook.result.current.isStreaming).toBe(true);
  });

  it('still shows an ordinary failure as an error message', async () => {
    const queue = sink();
    send.mockRejectedValue(new Error('boom'));
    const hook = renderHook(() => useAgentStream('s1', queue));
    await act(async () => {
      await hook.result.current.sendMessage('thought', 's1');
    });
    expect(queue.onTurnRunning).not.toHaveBeenCalled();
    expect(hook.result.current.isStreaming).toBe(false);
    expect(hook.result.current.messages.at(-1)?.content).toMatch(/Error contacting Seshat/);
  });

  describe('stage 2: the running turn read a message', () => {
    const read = (ids: string[], text: string, seq: number) =>
      delta('queued_message_read', { trace_id: 't1', message_ids: ids, text }, seq);

    it('adds the message to the conversation, after the request and before the answer, marked as read', async () => {
      const queue = sink();
      const hook = renderHook(() => useAgentStream('s1', queue));
      await act(async () => {
        await hook.result.current.sendMessage('first', 's1');
      });
      push({ type: 'TEXT_DELTA', data: { text: 'Working on it.' }, seq: 1 });
      push(read(['q1'], 'also this', 2));
      push({ type: 'TEXT_DELTA', data: { text: ' More.' }, seq: 3 });
      const m = hook.result.current.messages;
      expect(m.map((x) => [x.role, x.content, x.midTurn ?? null])).toEqual([
        ['user', 'first', null],
        ['user', 'also this', 'read'],
        ['assistant', 'Working on it. More.', null],
      ]);
      expect(queue.onQueueEvent).toHaveBeenCalled();
    });

    it('adds it once when the event replays after a reconnect', async () => {
      const hook = await openStream(sink());
      push(read(['q1'], 'once', 2));
      push(read(['q1'], 'once', 2));
      expect(hook.result.current.messages.filter((x) => x.content === 'once')).toHaveLength(1);
    });

    it('adds nothing when a history read during the turn already holds the message', async () => {
      const hook = renderHook(() => useAgentStream('s1', sink()));
      act(() => {
        hook.result.current.seedMessages([
          { id: 'u1', role: 'user', content: 'first', timestamp: new Date(), complete: true },
          { id: 'u2', role: 'user', content: 'once', timestamp: new Date(), complete: true, midTurn: 'read', queuedIds: ['q1'] },
        ]);
      });
      await act(async () => {
        hook.result.current.attach('s1');
      });
      push(read(['q1'], 'once', 5));
      expect(hook.result.current.messages).toHaveLength(2);
    });

    it('moves a bubble that a reload showed as sent to read when the call returns', async () => {
      const hook = renderHook(() => useAgentStream('s1', sink()));
      act(() => {
        hook.result.current.seedMessages([
          { id: 'u1', role: 'user', content: 'first', timestamp: new Date(), complete: true },
          { id: 'u2', role: 'user', content: 'once', timestamp: new Date(), complete: true, midTurn: 'sent', queuedIds: ['q1'] },
        ]);
      });
      await act(async () => {
        hook.result.current.attach('s1');
      });
      push(read(['q1'], 'once', 5));
      const m = hook.result.current.messages;
      expect(m).toHaveLength(2);
      expect(m[1]!.midTurn).toBe('read');
    });

    it('shows a message of a turn that ended before the call returned as sent, not as read', async () => {
      const hook = await openStream(sink());
      push(delta('queued_message_read', { trace_id: 't1', message_ids: ['q9'], text: 'late', read: false }, 2));
      const bubble = hook.result.current.messages.find((x) => x.content === 'late');
      expect(bubble?.midTurn).toBe('sent');
    });

    it('ignores a read event with a bad shape', async () => {
      const queue = sink();
      const hook = await openStream(queue);
      const before = hook.result.current.messages;
      push(delta('queued_message_read', { message_ids: [], text: 'x' }, 2));
      expect(hook.result.current.messages).toBe(before);
    });
  });
});
