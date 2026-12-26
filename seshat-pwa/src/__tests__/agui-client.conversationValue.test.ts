/**
 * FRE-674: sendChatMessage carries the value of a new conversation, and names the 409 that
 * the server answers when a conversation already holds another value.
 */

import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

import { TurnRunningError, VisibilityFixedError, sendChatMessage } from '@/lib/agui-client';

function mockFetch(response: Partial<Response> & { json?: () => Promise<unknown> }) {
  const fn = vi.fn().mockResolvedValue({ ok: true, status: 200, ...response });
  global.fetch = fn as unknown as typeof fetch;
  return fn;
}

beforeEach(() => vi.restoreAllMocks());
afterEach(() => vi.restoreAllMocks());

describe('sendChatMessage — visibility', () => {
  it('sends the value in the form body', async () => {
    const fn = mockFetch({});
    await sendChatMessage({ message: 'hi', sessionId: 's1', visibility: 'group' });
    const body = new URLSearchParams(fn.mock.calls[0][1].body as string);
    expect(body.get('visibility')).toBe('group');
  });

  it('sends no value when none is given (an existing conversation)', async () => {
    const fn = mockFetch({});
    await sendChatMessage({ message: 'hi', sessionId: 's1' });
    const body = new URLSearchParams(fn.mock.calls[0][1].body as string);
    expect(body.has('visibility')).toBe(false);
  });

  it('turns 409 conversation_visibility_fixed into a VisibilityFixedError', async () => {
    mockFetch({
      ok: false,
      status: 409,
      json: async () => ({ detail: 'conversation_visibility_fixed' }),
    });
    await expect(
      sendChatMessage({ message: 'hi', sessionId: 's1', visibility: 'group' }),
    ).rejects.toBeInstanceOf(VisibilityFixedError);
  });

  it('keeps turn_running as its own error', async () => {
    mockFetch({ ok: false, status: 409, json: async () => ({ detail: 'turn_running' }) });
    await expect(sendChatMessage({ message: 'hi', sessionId: 's1' })).rejects.toBeInstanceOf(
      TurnRunningError,
    );
  });
});
