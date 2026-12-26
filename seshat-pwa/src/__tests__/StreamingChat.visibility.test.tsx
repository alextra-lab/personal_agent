/**
 * FRE-674: the Private / Group control and the fixed mark, in the real chat screen.
 *
 * These tests render the real StreamingChat and read what the owner sees and what the chat
 * request carries. Only the network layer is mocked.
 */

import { render, screen, act, cleanup, fireEvent, within } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';
import type { Mock } from 'vitest';

let deliverToSocket: ((event: unknown) => void) | null = null;

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  connectWebSocket: vi.fn((_sessionId: string, onEvent: (e: unknown) => void) => {
    deliverToSocket = onEvent;
    return { send: vi.fn(), close: vi.fn() };
  }),
  sendChatMessage: vi.fn().mockResolvedValue(undefined),
  getSessionMessages: vi.fn().mockResolvedValue([]),
  getSession: vi.fn(),
  getSessionConfig: vi.fn(),
  getConfig: vi.fn(),
  listSessions: vi.fn().mockResolvedValue([]),
  setSessionSelection: vi.fn().mockResolvedValue(undefined),
  setSessionEffort: vi.fn(),
}));

vi.mock('@/lib/queued-messages', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/queued-messages')>()),
  enqueueMessage: vi.fn(),
}));

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

import { StreamingChat } from '@/components/StreamingChat';
import {
  TurnRunningError,
  VisibilityFixedError,
  getConfig,
  getSession,
  getSessionConfig,
  getSessionMessages,
  sendChatMessage,
} from '@/lib/agui-client';
import { QueueApiError, enqueueMessage } from '@/lib/queued-messages';
import { GROUP_HINT } from '@/lib/visibility';

const mockGetSession = getSession as Mock;
const mockGetSessionConfig = getSessionConfig as Mock;
const mockGetConfig = getConfig as Mock;
const mockGetSessionMessages = getSessionMessages as Mock;
const mockSendChatMessage = sendChatMessage as Mock;
const mockEnqueue = enqueueMessage as Mock;

const CONFIG = {
  roles: { primary: { open: true, resolved: 'm', candidates: [] } },
  providers: [],
  effort_levels: { fast: null, standard: null, deep: null },
};

function mockNewSession() {
  mockGetSession.mockResolvedValue(null);
  mockGetSessionConfig.mockResolvedValue(null);
  mockGetConfig.mockResolvedValue(CONFIG);
}

function mockExistingSession(visibility?: string) {
  mockGetSession.mockResolvedValue({
    session_id: 's1',
    seshat_effort: 'standard',
    turn_count: 2,
    ...(visibility === undefined ? {} : { visibility }),
  });
  mockGetSessionConfig.mockResolvedValue({ ...CONFIG, session_id: 's1', seshat_effort: 'standard' });
}

async function renderChat() {
  render(<StreamingChat sessionId="s1" />);
  await act(async () => {});
}

async function send(text = 'hello') {
  fireEvent.change(screen.getByPlaceholderText('Message Seshat...'), { target: { value: text } });
  await act(async () => {
    fireEvent.click(screen.getByLabelText('Send message'));
  });
}

const radio = (name: string) => within(screen.getByRole('radiogroup')).getByRole('radio', { name });
const mark = () => screen.queryByTestId('visibility-mark');

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  deliverToSocket = null;
  for (const m of [mockGetSession, mockGetSessionConfig, mockGetConfig, mockSendChatMessage, mockEnqueue]) {
    m.mockReset();
  }
  mockSendChatMessage.mockResolvedValue(undefined);
  mockGetSessionMessages.mockResolvedValue([]);
  localStorage.clear();
});

afterEach(cleanup);

describe('the control of a new conversation', () => {
  it('shows Private selected, with no line below it, and no mark in the header', async () => {
    mockNewSession();
    await renderChat();

    expect(radio('Private')).toHaveAttribute('aria-checked', 'true');
    expect(radio('Group')).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByTestId('visibility-hint')).toHaveTextContent('');
    expect(mark()).toBeNull();
  });

  it('shows the one line when Group is chosen, and takes it away for Private', async () => {
    mockNewSession();
    await renderChat();

    fireEvent.click(radio('Group'));
    expect(radio('Group')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('visibility-hint')).toHaveTextContent(GROUP_HINT);
    expect(GROUP_HINT).toBe(
      "Every signed-in user can find what Seshat remembers from this conversation. The conversation itself stays in your list only.",
    );

    fireEvent.click(radio('Private'));
    expect(screen.getByTestId('visibility-hint')).toHaveTextContent('');
  });

  it('moves the choice with the arrow keys', async () => {
    mockNewSession();
    await renderChat();

    fireEvent.keyDown(radio('Private'), { key: 'ArrowRight' });
    expect(radio('Group')).toHaveAttribute('aria-checked', 'true');
    fireEvent.keyDown(radio('Group'), { key: 'ArrowLeft' });
    expect(radio('Private')).toHaveAttribute('aria-checked', 'true');
  });

  it('keeps every target at least 44 px (class contract; the pixels are in the e2e test)', async () => {
    mockNewSession();
    await renderChat();
    for (const name of ['Private', 'Group']) {
      expect(radio(name).className).toContain('min-h-[44px]');
    }
  });

  it('holds Send until the session GET answered', async () => {
    let answer!: (v: unknown) => void;
    mockGetSession.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    mockGetSessionConfig.mockResolvedValue(null);
    mockGetConfig.mockResolvedValue(CONFIG);
    await renderChat();
    fireEvent.change(screen.getByPlaceholderText('Message Seshat...'), { target: { value: 'hi' } });
    expect(screen.getByLabelText('Send message')).toBeDisabled();

    await act(async () => answer(null));
    expect(screen.getByLabelText('Send message')).not.toBeDisabled();
  });
});

describe('the value goes with the first /chat/stream', () => {
  it('sends private by default, and the control is gone after the first message', async () => {
    mockNewSession();
    await renderChat();
    await send();

    expect(mockSendChatMessage).toHaveBeenCalledTimes(1);
    expect(mockSendChatMessage.mock.calls[0][0]).toMatchObject({ visibility: 'private' });
    expect(screen.queryByRole('radiogroup')).toBeNull();
  });

  it('sends group when Group was chosen, and the header then shows the group sign', async () => {
    mockNewSession();
    await renderChat();
    fireEvent.click(radio('Group'));
    await send();

    expect(mockSendChatMessage.mock.calls[0][0]).toMatchObject({ visibility: 'group' });
    expect(screen.queryByRole('radiogroup')).toBeNull();
    expect(mark()).toHaveAttribute('data-visibility', 'group');
    expect(screen.getByRole('img', { name: 'Group conversation' })).toBeInTheDocument();
  });

  it('carries the choice again when the first send failed on the network', async () => {
    mockNewSession();
    mockSendChatMessage.mockRejectedValueOnce(new TypeError('network'));
    await renderChat();
    fireEvent.click(radio('Group'));
    await send('one');
    await send('two');

    expect(mockSendChatMessage).toHaveBeenCalledTimes(2);
    expect(mockSendChatMessage.mock.calls[0][0]).toMatchObject({ message: 'one', visibility: 'group' });
    expect(mockSendChatMessage.mock.calls[1][0]).toMatchObject({ message: 'two', visibility: 'group' });
  });

  it('carries the choice when the first message was queued and then goes out as an ordinary send', async () => {
    mockNewSession();
    // The server says a turn runs (another device), then the queue says that none runs any more.
    mockSendChatMessage.mockRejectedValueOnce(new TurnRunningError());
    mockEnqueue.mockRejectedValueOnce(new QueueApiError(409, 'no_turn_running'));
    await renderChat();
    fireEvent.click(radio('Group'));
    await send('queued first');
    await act(async () => {});

    expect(mockSendChatMessage).toHaveBeenCalledTimes(2);
    for (const call of mockSendChatMessage.mock.calls) {
      expect(call[0]).toMatchObject({ message: 'queued first', visibility: 'group' });
    }
  });
});

describe('the fixed mark, from the stored value', () => {
  it('shows Private for an old conversation that stores no value, and no control', async () => {
    mockExistingSession(undefined);
    await renderChat();

    expect(mark()).toHaveAttribute('data-visibility', 'private');
    expect(screen.getByRole('img', { name: 'Private conversation' })).toBeInTheDocument();
    expect(screen.queryByRole('radiogroup')).toBeNull();
  });

  it('shows Group from the session GET (a reload, or another device) and sends no value', async () => {
    mockExistingSession('group');
    await renderChat();

    expect(mark()).toHaveAttribute('data-visibility', 'group');
    await send();
    expect(mockSendChatMessage.mock.calls[0][0].visibility).toBeUndefined();
  });

  it('shows no mark while the value is unknown (the GET failed)', async () => {
    mockGetSession.mockRejectedValue(new Error('down'));
    mockGetSessionConfig.mockResolvedValue(null);
    mockGetConfig.mockResolvedValue(CONFIG);
    await renderChat();

    expect(mark()).toBeNull();
    expect(screen.queryByRole('radiogroup')).toBeNull();
    await send();
    expect(mockSendChatMessage.mock.calls[0][0].visibility).toBeUndefined();
  });

  it('takes the value of a session_visibility event over the choice (the other device won)', async () => {
    mockNewSession();
    await renderChat();
    fireEvent.click(radio('Group'));
    await send();
    expect(mark()).toHaveAttribute('data-visibility', 'group');

    await act(async () => {
      deliverToSocket!({
        type: 'STATE_DELTA',
        seq: null,
        data: { key: 'session_visibility', value: { visibility: 'private' } },
      });
    });
    expect(mark()).toHaveAttribute('data-visibility', 'private');
  });
});

describe('a refused send (409 conversation_visibility_fixed)', () => {
  it('shows one clear line with the stored value, and gives the message back', async () => {
    mockNewSession();
    mockSendChatMessage.mockRejectedValueOnce(new VisibilityFixedError());
    await renderChat();
    fireEvent.click(radio('Private'));
    // The other device created the conversation as Group in the meantime.
    mockGetSession.mockResolvedValue({ session_id: 's1', visibility: 'group', turn_count: 1 });
    await send('my words');
    await act(async () => {});

    expect(screen.getByRole('alert')).toHaveTextContent(
      'This conversation is already Group. The value is fixed after the first message. Your message was not sent.',
    );
    expect(screen.getByPlaceholderText('Message Seshat...')).toHaveValue('my words');
    expect(screen.queryByText('my words', { selector: 'p, div' })).toBeNull(); // not in the transcript
    expect(mark()).toHaveAttribute('data-visibility', 'group');
  });
});
