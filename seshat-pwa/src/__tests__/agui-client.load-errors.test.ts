/**
 * FRE-2025: a failed read is told by what happened. Only a request that did not return is "offline".
 * A login that ran out answers with a redirect, a page, or a 401. It is never stored as data and is
 * never called "offline".
 */

import { vi, describe, it, expect, beforeEach } from 'vitest';

import { fetchMe, getSession, getSessionMessages, listSessions, LoadError } from '@/lib/agui-client';

function respond(init: {
  status?: number;
  type?: string;
  contentType?: string | null;
  body?: unknown;
}): Response {
  const status = init.status ?? 200;
  return {
    ok: status >= 200 && status < 300,
    status,
    type: init.type ?? 'basic',
    headers: new Headers(init.contentType === null ? {} : { 'content-type': init.contentType ?? 'application/json' }),
    json: async () => init.body ?? [],
  } as unknown as Response;
}

function mockFetch(value: Response | Error) {
  const fn = vi.fn(async (..._args: unknown[]) => {
    if (value instanceof Error) throw value;
    return value;
  });
  global.fetch = fn as unknown as typeof fetch;
  return fn;
}

async function kindOf(call: () => Promise<unknown>): Promise<string> {
  try {
    await call();
  } catch (err) {
    if (err instanceof LoadError) return err.kind;
    throw err;
  }
  return 'no error';
}

const SID = '00000000-0000-0000-0000-000000002025';

beforeEach(() => vi.restoreAllMocks());

describe('failed reads', () => {
  it('a request that does not return is offline', async () => {
    mockFetch(new TypeError('Failed to fetch'));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('offline');
  });

  it('does not follow a redirect: a redirect to the login is login, not offline', async () => {
    const fn = mockFetch(respond({ status: 0, type: 'opaqueredirect' }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('login');
    expect(fn.mock.calls[0][1]).toMatchObject({ redirect: 'manual' });
  });

  it('a same-origin redirect status is login', async () => {
    mockFetch(respond({ status: 302 }));
    expect(await kindOf(() => listSessions(20))).toBe('login');
  });

  it('a page with status 200 is login, never data', async () => {
    mockFetch(respond({ status: 200, contentType: 'text/html; charset=utf-8' }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('login');
    expect(await kindOf(() => getSession(SID))).toBe('login');
    expect(await kindOf(() => fetchMe())).toBe('login');
  });

  it('401, and a 403 that is a page, are login', async () => {
    mockFetch(respond({ status: 401 }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('login');
    mockFetch(respond({ status: 403, contentType: 'text/html' }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('login');
  });

  it('a 403 with a JSON body is denied, 429 is rateLimited, 500 is server', async () => {
    mockFetch(respond({ status: 403 }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('denied');
    mockFetch(respond({ status: 429 }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('rateLimited');
    mockFetch(respond({ status: 500 }));
    expect(await kindOf(() => getSessionMessages(SID))).toBe('server');
  });

  it('a 404 still means "no such conversation yet" for the callers that said so', async () => {
    mockFetch(respond({ status: 404 }));
    expect(await getSessionMessages(SID)).toEqual([]);
    expect(await getSession(SID)).toBeNull();
  });

  it('keeps the message of the error in the form that callers know', async () => {
    mockFetch(respond({ status: 500 }));
    await expect(getSessionMessages(SID)).rejects.toThrow('getSessionMessages failed: 500');
  });

  it('a good answer is data', async () => {
    mockFetch(respond({ body: [{ role: 'user', content: 'hi' }] }));
    expect(await getSessionMessages(SID)).toEqual([{ role: 'user', content: 'hi' }]);
  });
});

describe('fetchMe', () => {
  it('returns the id and nothing else', async () => {
    mockFetch(respond({ body: { user_id: '00000000-0000-0000-0000-0000000000aa', email: 'x@example.test' } }));
    expect(await fetchMe()).toBe('00000000-0000-0000-0000-0000000000aa');
  });

  it('refuses a body with no id', async () => {
    mockFetch(respond({ body: {} }));
    expect(await kindOf(() => fetchMe())).toBe('server');
  });
});
