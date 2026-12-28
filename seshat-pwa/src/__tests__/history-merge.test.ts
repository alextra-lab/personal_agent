/**
 * FRE-2025: a fresh answer of the server goes under the messages of the page with no doubled
 * message. The ids of the page are random, so the comparison uses role, trace id and content.
 */

import { describe, it, expect } from 'vitest';

import type { ServerMessage } from '@/lib/agui-client';
import { mergeHistory, toChatMessage } from '@/lib/history-merge';

const T = '2026-12-01T10:00:00+00:00';
const q = (n: number, extra: Partial<ServerMessage> = {}): ServerMessage => ({
  role: 'user',
  content: `question ${n}`,
  timestamp: T,
  trace_id: `trace-${n}`,
  ...extra,
});
const a = (n: number, extra: Partial<ServerMessage> = {}): ServerMessage => ({
  role: 'assistant',
  content: `answer ${n}`,
  timestamp: T,
  trace_id: `trace-${n}`,
  ...extra,
});

describe('mergeHistory', () => {
  it('changes nothing when the server holds what the page shows', () => {
    const page = [q(1), a(1)].map(toChatMessage);
    const result = mergeHistory(page, [q(1), a(1)]);
    expect(result.changed).toBe(false);
    expect(result.messages).toBe(page);
  });

  it('adds the new messages, keeps the ids and the objects of the others, and counts them', () => {
    const page = [q(1), a(1)].map(toChatMessage);
    const result = mergeHistory(page, [q(1), a(1), q(2), a(2)]);
    expect(result.changed).toBe(true);
    expect(result.added).toBe(2);
    expect(result.messages).toHaveLength(4);
    expect(result.messages[0]).toBe(page[0]);
    expect(result.messages[1]).toBe(page[1]);
  });

  it('matches a message that the page sent live (no trace id) with its stored twin, with no double', () => {
    const live = toChatMessage(q(1, { trace_id: undefined }));
    const result = mergeHistory([live, toChatMessage(a(1))], [q(1), a(1)]);
    expect(result.messages).toHaveLength(2);
    expect(result.messages[0].id).toBe(live.id);
    expect(result.added).toBe(0);
  });

  it('matches two equal messages in turn', () => {
    const page = [q(1, { content: 'ok', trace_id: undefined }), a(1), q(2, { content: 'ok', trace_id: undefined })].map(
      toChatMessage,
    );
    const result = mergeHistory(page, [
      q(1, { content: 'ok', trace_id: undefined }),
      a(1),
      q(2, { content: 'ok', trace_id: undefined }),
      a(2),
    ]);
    expect(result.messages.map((m) => m.id).slice(0, 3)).toEqual(page.map((m) => m.id));
    expect(result.added).toBe(1);
  });

  it('keeps the id when a field changes (a rating), and flags the change', () => {
    const page = [q(1), a(1)].map(toChatMessage);
    const result = mergeHistory(page, [q(1), a(1, { rating: 3 })]);
    expect(result.changed).toBe(true);
    expect(result.added).toBe(0);
    expect(result.messages[1].id).toBe(page[1].id);
    expect(result.messages[1].rating).toBe(3);
  });

  it('does nothing when the page holds a message that the server lacks', () => {
    const own = { ...toChatMessage(q(9)), content: 'typed just now' };
    const page = [toChatMessage(q(1)), own];
    const result = mergeHistory(page, [q(1)]);
    expect(result.merged).toBe(false);
    expect(result.changed).toBe(false);
    expect(result.messages).toBe(page);
  });

  it('lets the server win when the page shows a copy only: a message that left the server leaves', () => {
    const page = [q(1), a(1), q(2)].map(toChatMessage);
    const result = mergeHistory(page, [q(1), a(1)], true);
    expect(result.merged).toBe(true);
    expect(result.messages).toHaveLength(2);
    expect(result.messages[0]).toBe(page[0]);
  });
});
