/**
 * FRE-1824 (ADR-0159 Amendment 1, Q2) — the owner chooses the dev-job model on the approval card.
 *
 * The list, the labels and the prices come from the gateway in `model_choice`. The PWA holds no
 * list. The card selects the gateway's default, shows each catalog price, and sends the owner's
 * choice in the decision. A card with no `model_choice` is the old card.
 */

import { render, screen, fireEvent, act, renderHook } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

import { ApprovalModal } from '@/components/ApprovalModal';
import { formatModelPrice, parseModelChoice } from '@/lib/model-choice';
import type { ModelChoice, ToolApprovalRequestData } from '@/lib/types';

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

const CHOICE: ModelChoice = {
  default: 'glm-5.3-scaleway',
  options: [
    { id: 'glm-5.3-scaleway', label: 'GLM-5.3', input_usd_per_mtok: '2.12', output_usd_per_mtok: '6.49' },
    { id: 'claude_sonnet', label: 'Sonnet 5', input_usd_per_mtok: '2.00', output_usd_per_mtok: '10.00' },
    { id: 'gpt-6.1-sol', label: 'GPT-6.1 Sol', input_usd_per_mtok: '2.00', output_usd_per_mtok: '10.00' },
  ],
};

function request(overrides: Partial<ToolApprovalRequestData> = {}): ToolApprovalRequestData {
  return {
    request_id: 'req-1824',
    trace_id: 'trace-1824',
    tool: 'start_dev_job',
    args: { task: 'Build a counter page.', mode: 'build' },
    risk_level: 'high',
    reason: 'Starts a development agent job.',
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    worker: null,
    session_option: false,
    model_choice: CHOICE,
    ...overrides,
  };
}

function renderModal(data: ToolApprovalRequestData) {
  const handlers = { onApprove: vi.fn(), onApproveSession: vi.fn(), onDeny: vi.fn() };
  render(<ApprovalModal data={data} {...handlers} />);
  return handlers;
}

describe('ApprovalModal model choice', () => {
  it('shows the three models with their catalog prices and selects the default', () => {
    renderModal(request());

    const radios = screen.getAllByRole('radio');
    expect(radios.map((r) => (r as HTMLInputElement).value)).toEqual([
      'glm-5.3-scaleway',
      'claude_sonnet',
      'gpt-6.1-sol',
    ]);
    expect(screen.getByRole('radio', { name: /GLM-5\.3/ })).toBeChecked();
    expect(screen.getByRole('radio', { name: /Sonnet 5/ })).not.toBeChecked();
    expect(screen.getByText('$2.12 in / $6.49 out per M tokens')).toBeInTheDocument();
    expect(screen.getAllByText('$2.00 in / $10.00 out per M tokens')).toHaveLength(2);
  });

  it('sends the default when the owner does not touch the selector', () => {
    const handlers = renderModal(request());
    fireEvent.click(screen.getByRole('button', { name: 'Allow once' }));
    expect(handlers.onApprove).toHaveBeenCalledWith('glm-5.3-scaleway');
  });

  it('sends the model that the owner picked', () => {
    const handlers = renderModal(request());
    fireEvent.click(screen.getByRole('radio', { name: /GPT-6\.1 Sol/ }));
    expect(screen.getByRole('radio', { name: /GPT-6\.1 Sol/ })).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: 'Allow once' }));
    expect(handlers.onApprove).toHaveBeenCalledWith('gpt-6.1-sol');
  });

  it('sends the pick with an answer for the session too', () => {
    const handlers = renderModal(request({ session_option: true }));
    fireEvent.click(screen.getByRole('radio', { name: /Sonnet 5/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Allow for this session' }));
    expect(handlers.onApproveSession).toHaveBeenCalledWith('claude_sonnet');
  });

  it('denies with no model', () => {
    const handlers = renderModal(request());
    fireEvent.click(screen.getByRole('button', { name: 'Deny' }));
    expect(handlers.onDeny).toHaveBeenCalledTimes(1);
    expect(handlers.onApprove).not.toHaveBeenCalled();
  });

  it('shows no selector on a card with no choice, and approves with no model', () => {
    const handlers = renderModal(request({ model_choice: undefined, tool: 'bash' }));
    expect(screen.queryByRole('radio')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Allow once' }));
    expect(handlers.onApprove).toHaveBeenCalledWith(undefined);
  });

  it('shows whatever list the gateway sends (the PWA holds none)', () => {
    renderModal(
      request({
        model_choice: {
          default: 'x-1',
          options: [{ id: 'x-1', label: 'Only one', input_usd_per_mtok: '1.00', output_usd_per_mtok: '2.00' }],
        },
      }),
    );
    expect(screen.getAllByRole('radio')).toHaveLength(1);
    expect(screen.queryByText(/Sonnet/)).not.toBeInTheDocument();
  });
});

describe('parseModelChoice', () => {
  it('accepts the wire shape', () => {
    expect(parseModelChoice(CHOICE)).toEqual(CHOICE);
  });

  it.each([
    ['null', null],
    ['a string', 'glm'],
    ['no options', { default: 'a', options: [] }],
    ['an option with no price', { default: 'a', options: [{ id: 'a', label: 'A' }] }],
    ['a numeric price', { default: 'a', options: [{ id: 'a', label: 'A', input_usd_per_mtok: 2, output_usd_per_mtok: '3' }] }],
    ['a default that is not offered', { ...CHOICE, default: 'nope' }],
  ])('drops %s', (_name, value) => {
    expect(parseModelChoice(value)).toBeUndefined();
  });

  it('formats a price line', () => {
    expect(formatModelPrice(CHOICE.options[1])).toBe('$2.00 in / $10.00 out per M tokens');
  });
});

describe('useAgentStream approval with a model choice', () => {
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
    constructor() {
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
  let sockets: FakeSocket[] = [];
  const SESSION = '11111111-2222-4333-8444-555555555555';
  const APPROVAL_ID = '33333333-4444-4555-8666-777777777777';

  function envelope(seq: number, extra: Record<string, unknown>): Record<string, unknown> {
    return {
      type: 'tool_approval_request',
      seq,
      trace_id: 'aaaabbbbccccddddeeeeffff00001111',
      request_id: APPROVAL_ID,
      tool: 'start_dev_job',
      args: { mode: 'build', task: 'Build a click counter page.' },
      risk_level: 'high',
      reason: 'Starts a development agent job.',
      expires_at: '2026-12-05T16:28:51.270783+00:00',
      worker: null,
      session_option: false,
      ...extra,
    };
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

  async function open() {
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

  it('keeps the model choice of a replayed card', async () => {
    const { hook, socket } = await open();
    act(() => socket.deliver(envelope(1, { model_choice: CHOICE })));
    expect(hook.result.current.pendingApproval?.model_choice).toEqual(CHOICE);
  });

  it('sends the chosen model in the approval', async () => {
    const { hook, socket } = await open();
    act(() => socket.deliver(envelope(1, { model_choice: CHOICE })));
    act(() => hook.result.current.handleApprovalDecision('approve', 'claude_sonnet'));
    expect(socket.sent).toContainEqual({
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'approve',
      model: 'claude_sonnet',
    });
  });

  it('sends no model in a denial, and none for a card with no choice', async () => {
    const { hook, socket } = await open();
    act(() => socket.deliver(envelope(1, { model_choice: CHOICE })));
    act(() => hook.result.current.handleApprovalDecision('deny', 'claude_sonnet'));
    expect(socket.sent).toContainEqual({
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'deny',
    });
    act(() => socket.deliver(envelope(2, { request_id: 'other' })));
    expect(hook.result.current.pendingApproval?.model_choice).toBeUndefined();
    act(() => hook.result.current.handleApprovalDecision('approve'));
    expect(socket.sent).toContainEqual({
      type: 'APPROVAL_DECISION',
      request_id: 'other',
      decision: 'approve',
    });
  });

  it('shows a card with a malformed choice as a card with no choice', async () => {
    const { hook, socket } = await open();
    act(() => socket.deliver(envelope(1, { model_choice: { default: 'x', options: 'nope' } })));
    expect(hook.result.current.pendingApproval).not.toBeNull();
    expect(hook.result.current.pendingApproval?.model_choice).toBeUndefined();
  });
});
