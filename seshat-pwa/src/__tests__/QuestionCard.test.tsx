/**
 * FRE-1874 — the question card of the `ask_owner` tool.
 *
 * Unit tests of the card, then the real StreamingChat over a mocked socket: the card replaces the
 * approval modal, one Send posts one answer set, and the card turns read-only.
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
  ChatInput: ({
    onSend,
    disabled,
  }: {
    onSend: (text: string, attachments: unknown[]) => void;
    disabled?: boolean;
  }) => (
    <button
      data-testid="composer"
      data-disabled={disabled ? 'true' : 'false'}
      onClick={() => onSend('Plan a 3-day trip to Lisbon for me.', [])}
    >
      send
    </button>
  ),
}));

import { QuestionCard } from '@/components/QuestionCard';
import { StreamingChat } from '@/components/StreamingChat';
import type { AskOwnerQuestion } from '@/lib/types';

const SESSION = '11111111-2222-4333-8444-555555555555';
const TRACE = 'aaaabbbbccccddddeeeeffff00001111';
const REQUEST = '33333333-4444-4555-8666-777777777777';

const QUESTIONS: AskOwnerQuestion[] = [
  {
    text: 'When do you travel?',
    choices: [{ label: 'January' }, { label: 'February', description: 'Cool and quiet' }],
    multi_select: false,
  },
  {
    text: 'What do you like?',
    choices: [{ label: 'Museums' }, { label: 'Food' }, { label: 'Beaches' }],
    multi_select: true,
  },
];

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  connections = {};
  seq = 0;
  localStorage.clear();
  vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-16T10:00:00.000Z'));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('QuestionCard', () => {
  it('shows each question with its choices and an Other field', () => {
    render(<QuestionCard questions={QUESTIONS} onSubmit={vi.fn()} />);

    expect(screen.getByText('When do you travel?')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /January/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /February/ })).toBeInTheDocument();
    expect(screen.getByText('Cool and quiet')).toBeInTheDocument();
    expect(screen.getAllByPlaceholderText('Other')).toHaveLength(2);
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
  });

  it('toggles a multi-select choice on and off, and replaces a single choice', () => {
    render(<QuestionCard questions={QUESTIONS} onSubmit={vi.fn()} />);
    const museums = screen.getByRole('button', { name: 'Museums' });
    const food = screen.getByRole('button', { name: 'Food' });

    fireEvent.click(museums);
    fireEvent.click(food);
    expect(museums).toHaveAttribute('aria-pressed', 'true');
    expect(food).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(museums);
    expect(museums).toHaveAttribute('aria-pressed', 'false');

    const january = screen.getByRole('button', { name: /January/ });
    const february = screen.getByRole('button', { name: /February/ });
    fireEvent.click(january);
    fireEvent.click(february);
    expect(january).toHaveAttribute('aria-pressed', 'false');
    expect(february).toHaveAttribute('aria-pressed', 'true');
  });

  it('sends one answer set, with choices and Other text, when every question has an answer', () => {
    const onSubmit = vi.fn();
    render(<QuestionCard questions={QUESTIONS} onSubmit={onSubmit} />);

    fireEvent.click(screen.getByRole('button', { name: /January/ }));
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Museums' }));
    fireEvent.change(screen.getAllByPlaceholderText('Other')[1], { target: { value: ' fado ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith(
      [
        { selected: ['January'], other: null },
        { selected: ['Museums'], other: 'fado' },
      ],
      false,
    );
  });

  it('takes Other text alone as the answer of a single-choice question', () => {
    const onSubmit = vi.fn();
    render(<QuestionCard questions={QUESTIONS} onSubmit={onSubmit} />);

    fireEvent.change(screen.getAllByPlaceholderText('Other')[0], { target: { value: 'March' } });
    fireEvent.click(screen.getByRole('button', { name: 'Food' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    expect(onSubmit).toHaveBeenCalledWith(
      [
        { selected: [], other: 'March' },
        { selected: ['Food'], other: null },
      ],
      false,
    );
  });

  it('renders the model text as text, never as HTML', () => {
    const hostile: AskOwnerQuestion[] = [
      {
        text: '<img src=x onerror=alert(1)> Which?',
        choices: [{ label: '<b>bold</b>' }, { label: '**md**' }],
        multi_select: false,
      },
    ];
    const { container } = render(<QuestionCard questions={hostile} onSubmit={vi.fn()} />);

    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
    expect(screen.getByText('<img src=x onerror=alert(1)> Which?')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '<b>bold</b>' })).toBeInTheDocument();
  });

  it('shows the answers read-only', () => {
    render(
      <QuestionCard
        questions={QUESTIONS}
        answers={[
          { selected: ['January'], other: null },
          { selected: ['Museums', 'Food'], other: 'fado' },
        ]}
      />,
    );

    expect(screen.getByText('Museums')).toBeInTheDocument();
    expect(screen.getByText('fado')).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByPlaceholderText('Other')).toBeNull();
  });

  it('after the time ran out, Send hands the answers over as a late answer', () => {
    const onSubmit = vi.fn();
    const onExpire = vi.fn();
    render(
      <QuestionCard
        questions={[QUESTIONS[0]]}
        expiresAt="2026-12-16T10:00:03.000Z"
        onSubmit={onSubmit}
        onExpire={onExpire}
      />,
    );
    act(() => {
      vi.advanceTimersByTime(4000);
    });

    expect(onExpire).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /January/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Send as message' }));
    expect(onSubmit).toHaveBeenCalledWith([{ selected: ['January'], other: null }], true);
  });
});

let seq = 0;

function deliver(event: Record<string, unknown>): void {
  act(() => {
    connections[SESSION].onEvent({ ...event, seq: ++seq });
  });
}

function questionRequest(expiresAt: string): Record<string, unknown> {
  return {
    type: 'tool_approval_request',
    trace_id: TRACE,
    request_id: REQUEST,
    tool: 'ask_owner',
    args: { questions: QUESTIONS },
    risk_level: 'high',
    reason: 'Seshat has 2 question(s) for you.',
    expires_at: expiresAt,
    worker: null,
    session_option: false,
  };
}

function decisionsSent(): Record<string, unknown>[] {
  const sends = connections[SESSION].send.mock.calls.map((c) => c[0] as Record<string, unknown>);
  return sends.filter((m) => m.type === 'APPROVAL_DECISION');
}

async function startTurn(): Promise<void> {
  render(<StreamingChat sessionId={SESSION} />);
  await act(async () => {
    fireEvent.click(screen.getByTestId('composer'));
  });
}

describe('StreamingChat question card (FRE-1874)', () => {
  it('shows the card, not the approval modal, for an ask_owner request', async () => {
    await startTurn();
    deliver(questionRequest('2026-12-16T10:03:00.000Z'));

    expect(screen.getByText('When do you travel?')).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
    // The composer waits while the card is live.
    expect(screen.getByTestId('composer')).toHaveAttribute('data-disabled', 'true');
  });

  it('scrolls to the card when it arrives with no other change (FRE-1974)', async () => {
    await startTurn();
    const scroll = vi.mocked(Element.prototype.scrollIntoView);
    scroll.mockClear();

    deliver(questionRequest('2026-12-16T10:03:00.000Z'));

    expect(scroll).toHaveBeenCalled();
  });

  it('posts one APPROVAL_DECISION with all answers, then shows them read-only', async () => {
    await startTurn();
    deliver(questionRequest('2026-12-16T10:03:00.000Z'));

    fireEvent.click(screen.getByRole('button', { name: /February/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Museums' }));
    fireEvent.click(screen.getByRole('button', { name: 'Food' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    const sends = connections[SESSION].send.mock.calls.map((c) => c[0] as Record<string, unknown>);
    const decisions = sends.filter((m) => m.type === 'APPROVAL_DECISION');
    expect(decisions).toEqual([
      {
        type: 'APPROVAL_DECISION',
        request_id: REQUEST,
        decision: 'approve',
        answers: [
          { selected: ['February'], other: null },
          { selected: ['Museums', 'Food'], other: null },
        ],
      },
    ]);
    // Read-only: the answers stay on the screen, the controls are gone.
    expect(screen.getByText('February')).toBeInTheDocument();
    expect(screen.getByText('Food')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
    expect(screen.queryByPlaceholderText('Other')).toBeNull();
  });

  it('does not show an answered card again when a reconnect replays its request', async () => {
    await startTurn();
    deliver(questionRequest('2026-12-16T10:03:00.000Z'));
    fireEvent.click(screen.getByRole('button', { name: /February/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Museums' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    deliver(questionRequest('2026-12-16T10:03:00.000Z'));

    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
    expect(screen.getAllByText('When do you travel?')).toHaveLength(1);
  });

  it('while Seshat still replies after the time ran out, the late Send waits', async () => {
    const { sendChatMessage } = await import('@/lib/agui-client');
    await startTurn();
    const before = vi.mocked(sendChatMessage).mock.calls.length;
    deliver(questionRequest('2026-12-16T10:00:02.000Z'));
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    fireEvent.click(screen.getByRole('button', { name: /January/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Beaches' }));

    const send = screen.getByRole('button', { name: 'Send as message' });
    expect(send).toBeDisabled();
    await act(async () => {
      fireEvent.click(send);
    });

    expect(vi.mocked(sendChatMessage).mock.calls.length).toBe(before);
    expect(decisionsSent()).toEqual([]);
    expect(screen.getByRole('button', { name: 'Send as message' })).toBeInTheDocument();
  });

  it('after DONE the late Send posts the owner answers only, as a new message', async () => {
    const { sendChatMessage } = await import('@/lib/agui-client');
    await startTurn();
    const before = vi.mocked(sendChatMessage).mock.calls.length;
    deliver(questionRequest('2026-12-16T10:00:02.000Z'));
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    fireEvent.click(screen.getByRole('button', { name: /January/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Beaches' }));
    deliver({ type: 'DONE', session_id: SESSION, trace_id: TRACE });

    expect(screen.getByTestId('composer')).toHaveAttribute('data-disabled', 'false');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Send as message' }));
    });

    expect(decisionsSent()).toEqual([]);
    const calls = vi.mocked(sendChatMessage).mock.calls;
    expect(calls.length).toBe(before + 1);
    const message = String(calls[calls.length - 1][0].message);
    expect(message).toBe('Answers to your questions:\n1) January\n2) Beaches');
    // The model's question text is not in the owner's message.
    expect(message).not.toContain('When do you travel?');
  });

  it('treats an open card as late at DONE and at RUN_ERROR', async () => {
    for (const end of [
      { type: 'DONE', session_id: SESSION, trace_id: TRACE },
      {
        type: 'RUN_ERROR',
        session_id: SESSION,
        trace_id: TRACE,
        data: { category: 'unknown', reason: 'x', next_step: 'y', actions: [], partial: false },
      },
    ]) {
      cleanup();
      connections = {};
      await startTurn();
      deliver(questionRequest('2026-12-16T10:30:00.000Z'));
      expect(screen.queryByRole('button', { name: 'Send as message' })).toBeNull();
      deliver(end);
      fireEvent.click(screen.getByRole('button', { name: /January/ }));
      fireEvent.click(screen.getByRole('button', { name: 'Food' }));
      expect(screen.getByRole('button', { name: 'Send as message' })).toBeEnabled();
    }
  });

  it('keeps the card open and says so when the answers did not leave on a socket', async () => {
    await startTurn();
    deliver(questionRequest('2026-12-16T10:03:00.000Z'));
    connections[SESSION].send.mockReturnValue(false);
    fireEvent.click(screen.getByRole('button', { name: /February/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Museums' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    expect(screen.getByRole('alert')).toHaveTextContent('Not sent');
    // Not the read-only card: the controls and the owner's choices stay.
    expect(screen.getByRole('button', { name: /February/ })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByText('Your answers')).toBeNull();

    // The socket is back: the same card sends, and only then turns read-only.
    connections[SESSION].send.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(screen.getByText('Your answers')).toBeInTheDocument();
  });
});
