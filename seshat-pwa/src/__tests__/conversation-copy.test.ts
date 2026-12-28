/**
 * FRE-2025: the stored copy of conversations (format, owner, limit, size).
 */

import { describe, it, expect } from 'vitest';

import {
  COPY_FORMAT,
  COPY_LIMIT,
  createMemoryStore,
  makeRecord,
  parseRecord,
  toStoredMessage,
} from '@/lib/conversation-copy';

const OWNER_A = '00000000-0000-0000-0000-00000000000a';
const OWNER_B = '00000000-0000-0000-0000-00000000000b';

function record(n: number, owner = OWNER_A, openedAt = n) {
  return makeRecord({
    sessionId: `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`,
    owner,
    openedAt,
    savedAt: 1_000 + n,
    title: `Invented title ${n}`,
    visibility: 'private',
    turnCount: 1,
    outline: null,
    messages: [{ role: 'user', content: `question ${n}` }],
  });
}

describe('stored message', () => {
  it('keeps the fields that the page reads, and drops the rest of metadata', () => {
    const stored = toStoredMessage({
      role: 'user',
      content: 'hi',
      trace_id: 't1',
      metadata: { queued_message_ids: ['q1', 7], attachments: ['secret.pdf'] },
    });
    expect(stored).toEqual({
      role: 'user',
      content: 'hi',
      trace_id: 't1',
      metadata: { queued_message_ids: ['q1'] },
    });
  });
});

describe('parseRecord', () => {
  it('reads a record that fits', () => {
    expect(parseRecord(record(1))?.sessionId).toBe(record(1).sessionId);
  });

  it.each([
    ['another format number', { ...record(1), format: COPY_FORMAT + 1 }],
    ['no owner', { ...record(1), owner: undefined }],
    ['a message of the wrong shape', { ...record(1), messages: [{ role: 'user' }] }],
    ['messages that are no list', { ...record(1), messages: 'text' }],
    ['no value', null],
  ])('drops %s', (_name, value) => {
    expect(parseRecord(value)).toBeNull();
  });
});

describe('memory store', () => {
  it('never returns the record of another user', async () => {
    const store = createMemoryStore();
    await store.put(record(1, OWNER_A));
    expect(await store.get(record(1).sessionId, OWNER_B)).toBeNull();
    expect((await store.get(record(1).sessionId, OWNER_A))?.title).toBe('Invented title 1');
  });

  it('keeps the last 50 openings: the 51st removes the oldest', async () => {
    const store = createMemoryStore();
    for (let n = 1; n <= COPY_LIMIT + 1; n++) await store.put(record(n));
    const ids = await store.ids();
    expect(ids).toHaveLength(COPY_LIMIT);
    expect(ids).not.toContain(record(1).sessionId);
    expect(ids).toContain(record(COPY_LIMIT + 1).sessionId);
  });

  it('removes by the time of the opening, not by the order of the writes', async () => {
    const store = createMemoryStore();
    for (let n = 1; n <= COPY_LIMIT; n++) await store.put(record(n, OWNER_A, 100 + n));
    // Conversation 1 is written last but was opened first.
    await store.put(record(1, OWNER_A, 1));
    await store.put(record(99, OWNER_A, 999));
    const ids = await store.ids();
    expect(ids).not.toContain(record(1).sessionId);
    expect(ids).toContain(record(2).sessionId);
  });

  it('counts the conversations and their size, and clear removes all, also the owner', async () => {
    const store = createMemoryStore();
    await store.setOwner(OWNER_A);
    await store.put(record(1));
    await store.put(record(2));
    const stats = await store.stats();
    expect(stats.count).toBe(2);
    expect(stats.bytes).toBeGreaterThan(100);
    await store.clear();
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
    expect(await store.getOwner()).toBeNull();
    expect(await store.getList(OWNER_A)).toBeNull();
  });

  it('a store that keeps nothing answers as an empty one, with no error', async () => {
    const store = createMemoryStore(false);
    await store.put(record(1));
    await store.setOwner(OWNER_A);
    expect(await store.isAvailable()).toBe(false);
    expect(await store.get(record(1).sessionId, OWNER_A)).toBeNull();
    expect(await store.getOwner()).toBeNull();
    expect(await store.stats()).toEqual({ count: 0, bytes: 0 });
  });

  it('keeps the list of conversations for its owner only', async () => {
    const store = createMemoryStore();
    await store.putList({
      format: COPY_FORMAT,
      owner: OWNER_A,
      savedAt: 5,
      sessions: [
        { session_id: 's1', last_active_at: '2026-12-01T10:00:00Z', title: 'T', turn_count: 1, channel: null },
      ],
    });
    expect((await store.getList(OWNER_A))?.sessions).toHaveLength(1);
    expect(await store.getList(OWNER_B)).toBeNull();
  });
});
