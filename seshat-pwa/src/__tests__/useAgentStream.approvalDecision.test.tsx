/**
 * FRE-1914 — an approval click on a dropped socket is not lost, and a replay does not show an
 * answered approval card as waiting.
 *
 * The real `connectWebSocket` runs here over a fake socket, as in the FRE-1817 replay test.
 */

import { renderHook, act } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

vi.mock('@/lib/agui-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/agui-client')>();
  return {
    ...actual,
    sendChatMessage: vi.fn().mockResolvedValue(undefined),
    getSessionMessages: vi.fn().mockResolvedValue([]),
  };
});

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

import { useAgentStream } from '@/hooks/useAgentStream';
import { APPROVAL_DECISIONS_KEY } from '@/lib/approval-decision-store';

let sockets: FakeSocket[] = [];

class FakeSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readyState = FakeSocket.OPEN;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  sent: Record<string, unknown>[] = [];

  constructor(_url: string) {
    sockets.push(this);
  }

  send(raw: string): void {
    this.sent.push(JSON.parse(raw) as Record<string, unknown>);
  }

  close(): void {
    this.readyState = FakeSocket.CLOSED;
  }

  deliver(payload: Record<string, unknown>): void {
    this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(payload) }));
  }
}

const SESSION = '11111111-2222-4333-8444-555555555555';
const TRACE = 'aaaabbbbccccddddeeeeffff00001111';
const APPROVAL_ID = '33333333-4444-4555-8666-777777777777';

function approvalCard(seq: number, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    seq,
    type: 'tool_approval_request',
    trace_id: TRACE,
    request_id: APPROVAL_ID,
    tool: 'start_dev_job',
    args: { mode: 'build', task: 'Build a click counter page.' },
    risk_level: 'high',
    reason: 'Starts a development agent job.',
    expires_at: '2026-12-05T16:28:51.270783+00:00',
    worker: null,
    session_option: true,
    ...extra,
  };
}

const MODEL_CHOICE = {
  default: 'model-a',
  options: [
    { id: 'model-a', label: 'Model A', input_usd_per_mtok: '1', output_usd_per_mtok: '2' },
    { id: 'model-b', label: 'Model B', input_usd_per_mtok: '1', output_usd_per_mtok: '2' },
  ],
};

beforeEach(() => {
  sockets = [];
  localStorage.clear();
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-12-05T16:27:51.300Z'));
  vi.stubGlobal('WebSocket', FakeSocket);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  localStorage.clear();
});

async function openTurn() {
  const hook = renderHook(() => useAgentStream(SESSION));
  await act(async () => {
    await hook.result.current.sendMessage('build me a page', SESSION, 'local');
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  const socket = sockets[sockets.length - 1];
  act(() => socket.onopen?.(new Event('open')));
  return { hook, socket };
}

/**
 * The server replays the card to a page that holds the hook state. An attach resets the client
 * watermark to 0 first (FRE-1543), and the history load calls `seedMessages` before it attaches.
 * That call resets the hook's own seq mark. Without both resets the hook drops the replayed seq.
 */
function replay(
  hook: ReturnType<typeof renderHook<ReturnType<typeof useAgentStream>, unknown>>,
  socket: FakeSocket,
  card: Record<string, unknown>,
): void {
  localStorage.setItem(`seshat_last_seq_${SESSION}`, '0');
  act(() => hook.result.current.seedMessages([]));
  act(() => socket.deliver(card));
}

const decisionsOn = (socket: FakeSocket) =>
  socket.sent.filter((m) => m.type === 'APPROVAL_DECISION');

describe('FRE-1914 a decision on a closed socket', () => {
  it('keeps the card open with the not-sent state, and sends on a second click', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    expect(hook.result.current.pendingApproval?.send_failed).toBeFalsy();

    socket.readyState = FakeSocket.CLOSED;
    act(() => hook.result.current.handleApprovalDecision('approve'));
    expect(decisionsOn(socket)).toHaveLength(0);
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(hook.result.current.pendingApproval?.send_failed).toBe(true);

    socket.readyState = FakeSocket.OPEN;
    act(() => hook.result.current.handleApprovalDecision('approve'));
    expect(decisionsOn(socket)).toEqual([
      { type: 'APPROVAL_DECISION', request_id: APPROVAL_ID, decision: 'approve' },
    ]);
    expect(hook.result.current.pendingApproval).toBeNull();
  });

  it('a card that was not answered still shows after a replay, without a not-sent state', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    socket.readyState = FakeSocket.CLOSED;
    act(() => hook.result.current.handleApprovalDecision('deny'));
    socket.readyState = FakeSocket.OPEN;
    replay(hook, socket, approvalCard(1));
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(decisionsOn(socket)).toHaveLength(0);
  });
});

describe('FRE-1914 a replayed card that the owner answered', () => {
  it('shows no card and sends the stored decision again, with its model', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1, { model_choice: MODEL_CHOICE })));
    act(() => hook.result.current.handleApprovalDecision('approve_session', 'model-b'));
    const first = {
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'approve_session',
      model: 'model-b',
    };
    expect(decisionsOn(socket)).toEqual([first]);
    expect(hook.result.current.pendingApproval).toBeNull();

    // The page reconnects and the server replays the whole turn.
    replay(hook, socket, approvalCard(1, { model_choice: MODEL_CHOICE }));
    expect(hook.result.current.pendingApproval).toBeNull();
    expect(decisionsOn(socket)).toEqual([first, first]);
  });

  it('keeps a deny as a deny', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    act(() => hook.result.current.handleApprovalDecision('deny'));
    replay(hook, socket, approvalCard(1));
    expect(hook.result.current.pendingApproval).toBeNull();
    expect(decisionsOn(socket).map((m) => m.decision)).toEqual(['deny', 'deny']);
  });

  it('shows the card with the not-sent state when the re-send fails', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    act(() => hook.result.current.handleApprovalDecision('approve'));
    socket.readyState = FakeSocket.CLOSED;
    replay(hook, socket, approvalCard(1));
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(hook.result.current.pendingApproval?.send_failed).toBe(true);
  });

  it('does not send for a different request that the owner never answered', async () => {
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    act(() => hook.result.current.handleApprovalDecision('approve'));
    const other = 'aaaaaaaa-4444-4555-8666-777777777777';
    act(() => socket.deliver(approvalCard(2, { request_id: other })));
    expect(hook.result.current.pendingApproval?.request_id).toBe(other);
    expect(decisionsOn(socket)).toHaveLength(1);
  });
});

/** A page that reloaded: a new hook instance attaches, and the server replays the turn. */
async function reloadAndAttach() {
  const hook = renderHook(() => useAgentStream(SESSION));
  await act(async () => {
    hook.result.current.attach(SESSION);
    await vi.advanceTimersByTimeAsync(0);
  });
  const socket = sockets[sockets.length - 1];
  act(() => socket.onopen?.(new Event('open')));
  return { hook, socket };
}

describe('FRE-1914 a decision survives a page reload', () => {
  it('a fresh hook instance sends the stored decision again and shows no card', async () => {
    const first = await openTurn();
    act(() => first.socket.deliver(approvalCard(1, { model_choice: MODEL_CHOICE })));
    act(() => first.hook.result.current.handleApprovalDecision('approve', 'model-b'));
    first.hook.unmount();

    const { hook, socket } = await reloadAndAttach();
    expect(socket).not.toBe(first.socket);
    act(() => socket.deliver(approvalCard(1, { model_choice: MODEL_CHOICE })));
    expect(hook.result.current.pendingApproval).toBeNull();
    expect(decisionsOn(socket)).toEqual([
      {
        type: 'APPROVAL_DECISION',
        request_id: APPROVAL_ID,
        decision: 'approve',
        model: 'model-b',
      },
    ]);
  });

  it('a fresh instance shows a card that the owner never answered', async () => {
    const { hook, socket } = await reloadAndAttach();
    act(() => socket.deliver(approvalCard(1)));
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(decisionsOn(socket)).toHaveLength(0);
  });

  it('a fresh instance shows the card when the stored decision is older than one hour', async () => {
    const first = await openTurn();
    act(() => first.socket.deliver(approvalCard(1)));
    act(() => first.hook.result.current.handleApprovalDecision('approve'));
    first.hook.unmount();
    vi.setSystemTime(new Date('2026-12-05T17:28:00.000Z'));

    const { hook, socket } = await reloadAndAttach();
    act(() => socket.deliver(approvalCard(1)));
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(decisionsOn(socket)).toHaveLength(0);
  });

  it('keeps the decision in the page when localStorage throws, and logs nothing', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { hook, socket } = await openTurn();
    act(() => socket.deliver(approvalCard(1)));
    const boom = () => {
      throw new Error('QuotaExceededError');
    };
    // Only the key of the store throws: the client keeps its own watermark in localStorage.
    const realSet = Storage.prototype.setItem;
    const realGet = Storage.prototype.getItem;
    const set = vi
      .spyOn(Storage.prototype, 'setItem')
      .mockImplementation(function (this: Storage, key: string, value: string) {
        if (key === APPROVAL_DECISIONS_KEY) boom();
        realSet.call(this, key, value);
      });
    const get = vi
      .spyOn(Storage.prototype, 'getItem')
      .mockImplementation(function (this: Storage, key: string) {
        if (key === APPROVAL_DECISIONS_KEY) boom();
        return realGet.call(this, key);
      });
    try {
      act(() => hook.result.current.handleApprovalDecision('deny'));
      expect(hook.result.current.pendingApproval).toBeNull();
      replay(hook, socket, approvalCard(1));
      expect(hook.result.current.pendingApproval).toBeNull();
      expect(decisionsOn(socket).map((m) => m.decision)).toEqual(['deny', 'deny']);
      expect(log).not.toHaveBeenCalled();
      expect(warn).not.toHaveBeenCalled();
    } finally {
      set.mockRestore();
      get.mockRestore();
      log.mockRestore();
      warn.mockRestore();
    }
  });
});
