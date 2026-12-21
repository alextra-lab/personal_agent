/**
 * FRE-1817 — the owner sees the tool approval card after answering a model card.
 *
 * Renders the real StreamingChat and replays the event sequence of the production
 * turn that lost its card: a model card (CONSTRAINT_PAUSE) is answered, the model
 * plans, then the gateway sends `tool_approval_request`.
 */

import { render, screen, act, cleanup, fireEvent } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

interface MockConnection {
  onEvent: (event: unknown) => void;
  send: ReturnType<typeof vi.fn>;
}
let connections: Record<string, MockConnection> = {};

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  connectWebSocket: vi.fn((sessionId: string, onEvent: (e: unknown) => void) => {
    const send = vi.fn().mockReturnValue(true);
    connections[sessionId] = { onEvent, send };
    return { send, close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
  getSession: vi.fn().mockResolvedValue({ turn_count: 1, cost_usd: 0 }),
  listSessions: vi.fn().mockResolvedValue([]),
  setSessionSelection: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

vi.mock('@/hooks/useSessionConfig', () => ({
  useSessionConfig: () => ({ roles: {}, hydrated: true, refetch: vi.fn() }),
}));

vi.mock('@/components/ChatInput', () => ({
  ChatInput: ({ onSend }: { onSend: (text: string, attachments: unknown[]) => void }) => (
    <button data-testid="composer" onClick={() => onSend('build me a page', [])}>
      send
    </button>
  ),
}));

import { StreamingChat } from '@/components/StreamingChat';

const SESSION = '11111111-2222-4333-8444-555555555555';
const TRACE = 'aaaabbbbccccddddeeeeffff00001111';
const PAUSE_ID = '22222222-3333-4444-8555-666666666666';
const APPROVAL_ID = '33333333-4444-4555-8666-777777777777';

let seq = 0;

function deliver(event: Record<string, unknown>): void {
  act(() => {
    connections[SESSION].onEvent({ ...event, seq: ++seq });
  });
}

/** An approval envelope as the gateway stores it: top-level fields, no `data`, no `session_id`. */
function approvalRequest(expiresAt: string): Record<string, unknown> {
  return {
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
  };
}

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  connections = {};
  seq = 0;
  localStorage.clear();
  vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-05T16:27:51.300Z'));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

async function startTurnAndAnswerModelCard(): Promise<void> {
  render(<StreamingChat sessionId={SESSION} />);
  await act(async () => {
    fireEvent.click(screen.getByTestId('composer'));
  });
  deliver({
    type: 'CONSTRAINT_PAUSE',
    session_id: SESSION,
    trace_id: TRACE,
    request_id: PAUSE_ID,
    data: {
      context: 'Choose the model to build this artifact.',
      options: ['glm-5.3-scaleway', 'gpt-6.1-sol'],
      constraint: 'artifact_builder',
      expires_at: '2026-12-05T16:29:57.236425+00:00',
      default_option: 'gpt-6.1-sol',
    },
  });
  fireEvent.click(screen.getByRole('button', { name: /glm-5\.3-scaleway/ }));
  deliver({
    type: 'CONSTRAINT_RESOLVED',
    session_id: SESSION,
    request_id: PAUSE_ID,
    data: { action_id: 'glm-5.3-scaleway', constraint: 'artifact_builder', resolution: 'user_choice' },
  });
  deliver({
    type: 'TOOL_CALL_START',
    session_id: SESSION,
    data: { args: {}, tool_name: 'start_dev_job', tool_call_id: 'call_1' },
  });
}

describe('StreamingChat approval card (FRE-1817)', () => {
  it('shows the approval card after the model card was answered', async () => {
    await startTurnAndAnswerModelCard();
    deliver(approvalRequest('2026-12-05T16:28:51.270783+00:00'));

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent('start_dev_job');
    expect(dialog).toHaveTextContent('Build a click counter page.');
  });

  it('sends approve on the socket when the owner clicks Allow once', async () => {
    await startTurnAndAnswerModelCard();
    deliver(approvalRequest('2026-12-05T16:28:51.270783+00:00'));

    fireEvent.click(screen.getByRole('button', { name: 'Allow once' }));

    expect(connections[SESSION].send).toHaveBeenCalledWith({
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'approve',
    });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('sends deny when the countdown has run out on arrival (a clock ahead of the gateway)', async () => {
    await startTurnAndAnswerModelCard();
    deliver(approvalRequest('2026-12-05T16:26:51.270783+00:00'));

    expect(connections[SESSION].send).toHaveBeenCalledWith({
      type: 'APPROVAL_DECISION',
      request_id: APPROVAL_ID,
      decision: 'deny',
    });
  });
});
