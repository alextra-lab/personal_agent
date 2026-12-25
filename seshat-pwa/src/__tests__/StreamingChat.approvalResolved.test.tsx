/**
 * FRE-1998 part C: a card that the owner answered from the phone leaves the app.
 *
 * The server sends `tool_approval_resolved` (request id, decision, answered_from). The card goes
 * on every screen. A screen that did not answer says where the answer came from.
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


const PHONE_ID = APPROVAL_ID;

async function openCard(): Promise<void> {
  render(<StreamingChat sessionId={SESSION} />);
  await act(async () => {
    fireEvent.click(screen.getByTestId('composer'));
  });
  deliver(approvalRequest('2026-12-05T16:30:51.270783+00:00'));
  expect(screen.getByRole('dialog')).toBeInTheDocument();
}

function resolved(decision: string, answeredFrom: string, requestId = PHONE_ID) {
  return {
    type: 'tool_approval_resolved',
    session_id: SESSION,
    request_id: requestId,
    decision,
    answered_from: answeredFrom,
  };
}

describe('an answer from the phone', () => {
  it('removes the card and says "Allowed from the phone"', async () => {
    await openCard();
    deliver(resolved('approve', 'phone'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('Allowed from the phone')).toBeInTheDocument();
  });

  it('says "Denied from the phone" for a deny', async () => {
    await openCard();
    deliver(resolved('deny', 'phone'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('Denied from the phone')).toBeInTheDocument();
  });

  it('removes the card with no note when another screen of the app answered', async () => {
    await openCard();
    deliver(resolved('approve', 'app'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByText(/from the phone/)).not.toBeInTheDocument();
  });

  it('leaves another card alone', async () => {
    await openCard();
    deliver(resolved('approve', 'phone', 'some-other-request'));
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.queryByText(/from the phone/)).not.toBeInTheDocument();
  });

  it('shows no note for a card that this screen answered itself', async () => {
    await openCard();
    fireEvent.click(screen.getByRole('button', { name: /^allow once|^approve/i }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    deliver(resolved('approve', 'app'));
    expect(screen.queryByText(/from the phone/)).not.toBeInTheDocument();
  });
});
