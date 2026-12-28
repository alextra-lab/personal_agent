/**
 * FRE-2025: who owns the copy. The copy of one user is deleted before anything is shown to another.
 */

import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

const mockFetchMe = vi.fn();
vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  fetchMe: (...args: unknown[]) => mockFetchMe(...args),
}));

import { LoadError } from '@/lib/agui-client';
import { createMemoryStore, makeRecord, setCopyStoreForTests, type CopyStore } from '@/lib/conversation-copy';
import { formatSavedAt, onOwnerChange, OWNER_TIMEOUT_MS, resetOwnerForTests, resolveOwner } from '@/lib/copy-session';

const A = '00000000-0000-0000-0000-00000000000a';
const B = '00000000-0000-0000-0000-00000000000b';
const SID = '00000000-0000-0000-0000-000000002025';

let store: CopyStore;

beforeEach(async () => {
  mockFetchMe.mockReset();
  resetOwnerForTests();
  store = createMemoryStore();
  setCopyStoreForTests(store);
  await store.setOwner(A);
  await store.put(
    makeRecord({
      sessionId: SID,
      owner: A,
      openedAt: 1,
      savedAt: 2,
      title: 'Invented',
      visibility: 'private',
      turnCount: 1,
      outline: null,
      messages: [{ role: 'user', content: 'invented question' }],
    }),
  );
});

describe('resolveOwner', () => {
  it('the same user: the copy stays, and the owner is known', async () => {
    mockFetchMe.mockResolvedValue(A);
    expect(await resolveOwner()).toEqual({ kind: 'known', userId: A });
    expect((await store.stats()).count).toBe(1);
  });

  it('another user: everything is deleted before the answer, and the new owner is stored', async () => {
    mockFetchMe.mockResolvedValue(B);
    expect(await resolveOwner()).toEqual({ kind: 'known', userId: B });
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
    expect(await store.getOwner()).toBe(B);
    expect(await store.get(SID, A)).toBeNull();
  });

  it('no answer (offline): the stored owner stands, and the copy stays', async () => {
    mockFetchMe.mockRejectedValue(new LoadError('offline', 'fetchMe'));
    expect(await resolveOwner()).toEqual({ kind: 'unverified', userId: A });
    expect((await store.stats()).count).toBe(1);
  });

  it('a sign-in that ran out keeps the copy and hides it', async () => {
    mockFetchMe.mockRejectedValue(new LoadError('login', 'fetchMe'));
    expect(await resolveOwner()).toEqual({ kind: 'login' });
    expect((await store.stats()).count).toBe(1);
  });

  it('asks once for the life of the page, and again on request', async () => {
    mockFetchMe.mockResolvedValue(A);
    await resolveOwner();
    await resolveOwner();
    expect(mockFetchMe).toHaveBeenCalledTimes(1);
    await resolveOwner(true);
    expect(mockFetchMe).toHaveBeenCalledTimes(2);
  });

  it.each([
    ['a server error', new LoadError('server', 'fetchMe', 500)],
    ['a missing route', new LoadError('server', 'fetchMe', 404)],
    ['a request limit', new LoadError('rateLimited', 'fetchMe', 429)],
  ])('%s: somebody is signed in and nobody knows who, so the copy is hidden and not deleted', async (_name, error) => {
    mockFetchMe.mockRejectedValue(error);
    expect(await resolveOwner()).toEqual({ kind: 'unknown' });
    expect((await store.stats()).count).toBe(1);
    expect(await store.getOwner()).toBe(A);
  });

  it('asks again after an error answer, because the page cannot trust it', async () => {
    mockFetchMe.mockRejectedValueOnce(new LoadError('server', 'fetchMe', 500));
    expect((await resolveOwner()).kind).toBe('unknown');
    mockFetchMe.mockResolvedValue(A);
    expect(await resolveOwner()).toEqual({ kind: 'known', userId: A });
  });
});

describe('an answer that comes after the limit of 3 seconds', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('the stored owner stands for now, and the request is not dropped: another id deletes everything', async () => {
    let answer!: (id: string) => void;
    mockFetchMe.mockReturnValue(new Promise<string>((resolve) => (answer = resolve)));
    const changed = vi.fn();
    const off = onOwnerChange(changed);

    const first = resolveOwner();
    await vi.advanceTimersByTimeAsync(OWNER_TIMEOUT_MS);
    expect(await first).toEqual({ kind: 'unverified', userId: A });
    expect((await store.stats()).count).toBe(1);
    expect(changed).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(2000);
    answer(B);
    await vi.advanceTimersByTimeAsync(0);

    expect(changed).toHaveBeenCalledWith(B);
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
    expect(await store.getOwner()).toBe(B);
    off();
  });

  it('a late answer with the same id changes nothing and tells nobody', async () => {
    let answer!: (id: string) => void;
    mockFetchMe.mockReturnValue(new Promise<string>((resolve) => (answer = resolve)));
    const changed = vi.fn();
    const off = onOwnerChange(changed);
    const first = resolveOwner();
    await vi.advanceTimersByTimeAsync(OWNER_TIMEOUT_MS);
    await first;
    answer(A);
    await vi.advanceTimersByTimeAsync(0);
    expect(changed).not.toHaveBeenCalled();
    expect((await store.stats()).count).toBe(1);
    off();
  });

  it('a late failure is not an unhandled rejection and changes nothing', async () => {
    let fail!: (e: Error) => void;
    mockFetchMe.mockReturnValue(new Promise<string>((_, reject) => (fail = reject)));
    const first = resolveOwner();
    await vi.advanceTimersByTimeAsync(OWNER_TIMEOUT_MS);
    await first;
    fail(new LoadError('offline', 'fetchMe'));
    await vi.advanceTimersByTimeAsync(0);
    expect((await store.stats()).count).toBe(1);
  });
});

describe('formatSavedAt', () => {
  const now = new Date(2026, 11, 28, 16, 0).getTime();
  it('says today, yesterday, and the date', () => {
    expect(formatSavedAt(new Date(2026, 11, 28, 14, 5).getTime(), now)).toBe('today at 14:05');
    expect(formatSavedAt(new Date(2026, 11, 27, 9, 30).getTime(), now)).toBe('yesterday at 09:30');
    expect(formatSavedAt(new Date(2026, 11, 3, 18, 0).getTime(), now)).toBe('3 Dec at 18:00');
  });
});
