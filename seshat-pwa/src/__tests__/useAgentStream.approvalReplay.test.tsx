/**
 * FRE-1817 — the tool approval card must appear after a model card was resolved.
 *
 * Replays the real event sequence of the production turn that lost its card: a
 * model card (CONSTRAINT_PAUSE) opens and is resolved, the model plans, then the
 * gateway sends a `tool_approval_request`. The real `connectWebSocket` runs here
 * over a fake socket, so the sequence buffer and the stall timer take part.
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
const PAUSE_ID = '22222222-3333-4444-8555-666666666666';
const APPROVAL_ID = '33333333-4444-4555-8666-777777777777';

/** Wire shapes copied from the `session_events` rows of the production turn. */
function turnEvents(expiresAt: string): Record<string, unknown>[] {
  const withSeq = (seq: number, e: Record<string, unknown>) => ({ ...e, seq });
  return [
    withSeq(1, { type: 'STATE_DELTA', session_id: SESSION, data: { key: 'session_effort', value: { seshat_effort: 'standard', effort_provenance: 'server-hydrated' } } }),
    withSeq(2, { type: 'STATE_DELTA', session_id: SESSION, data: { key: 'session_selection', value: { role: 'primary', deployment_key: 'qwen4-35b-a3b' } } }),
    withSeq(3, { type: 'PHASE_START', session_id: SESSION, data: { phase: 'waiting_for_choice', detail: 'artifact_builder', phase_id: 'p1', parent_id: null, started_at: '2026-12-05T16:26:57.237733+00:00' } }),
    withSeq(4, { type: 'CONSTRAINT_PAUSE', session_id: SESSION, trace_id: TRACE, request_id: PAUSE_ID, data: { context: 'Choose the model to build this artifact.', options: ['glm-5.3-scaleway', 'gpt-6.1-sol'], constraint: 'artifact_builder', expires_at: '2026-12-05T16:29:57.236425+00:00', default_option: 'gpt-6.1-sol' } }),
    withSeq(5, { type: 'PHASE_END', session_id: SESSION, data: { ok: true, phase: 'waiting_for_choice', ended_at: '2026-12-05T16:27:30.762053+00:00', phase_id: 'p1', parent_id: null } }),
    withSeq(6, { type: 'CONSTRAINT_RESOLVED', session_id: SESSION, request_id: PAUSE_ID, data: { action_id: 'glm-5.3-scaleway', constraint: 'artifact_builder', resolution: 'user_choice' } }),
    withSeq(7, { type: 'TOOL_CALL_START', session_id: SESSION, data: { args: {}, tool_name: 'start_dev_job', tool_call_id: 'call_1' } }),
    withSeq(8, { type: 'PHASE_START', session_id: SESSION, data: { phase: 'waiting_for_choice', detail: 'start_dev_job', phase_id: 'p2', parent_id: null, started_at: '2026-12-05T16:27:51.254097+00:00' } }),
    // The approval envelope has top-level fields, no `data`, and no `session_id`.
    withSeq(9, {
      type: 'tool_approval_request',
      trace_id: TRACE,
      request_id: APPROVAL_ID,
      tool: 'start_dev_job',
      args: { mode: 'build', task: 'Build a click counter page.' },
      risk_level: 'high',
      reason: 'Starts a development agent job.',
      expires_at: expiresAt,
      worker: null,
      session_option: false,
    }),
  ];
}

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

describe('FRE-1817 approval card after a resolved model card', () => {
  it('shows the card when the approval arrives after the model card was resolved', async () => {
    const { hook, socket } = await openTurn();
    const events = turnEvents('2026-12-05T16:28:51.270783+00:00');
    act(() => {
      for (const e of events) socket.deliver(e);
    });
    expect(hook.result.current.pendingApproval).not.toBeNull();
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
    expect(hook.result.current.pendingConstraint).toBeNull();
  });

  it('sends the decision on the live socket', async () => {
    const { hook, socket } = await openTurn();
    act(() => {
      for (const e of turnEvents('2026-12-05T16:28:51.270783+00:00')) socket.deliver(e);
    });
    act(() => hook.result.current.handleApprovalDecision('approve'));
    expect(socket.sent).toContainEqual({
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'approve',
    });
  });

  it('shows the card when the page returns and the server replays it', async () => {
    // The phone slept while the card was sent. It returns inside the window with the
    // watermark at the last event it had handled (seq 8) and reads the card by replay.
    localStorage.setItem(`seshat_last_seq_${SESSION}`, '8');
    const { hook, socket } = await openTurn();
    const card = turnEvents('2026-12-05T16:28:51.270783+00:00')[8];
    act(() => {
      socket.deliver(card);
      socket.deliver({ type: 'REPLAY_COMPLETE', seq: null });
    });
    expect(hook.result.current.pendingApproval?.request_id).toBe(APPROVAL_ID);
  });
});
