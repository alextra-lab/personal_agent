/** FRE-2011: parsing, the state of the icon, the line under an answer and the link rule. */

import { describe, expect, it } from 'vitest';

import { checkedAt, iconState, parseItem, parseOpenFacts, parseSessionFacts, safeHref, summaryLine, upsertCheck } from '@/lib/facts';
import type { FactCheck } from '@/lib/facts';
import { item } from './facts-fake-server';

function check(items: ReturnType<typeof item>[], state: FactCheck['state'] = 'done', id = 'c1'): FactCheck {
  return { id, message_id: `t-${id}`, state, reason: '', created_at: null, items, pending: 0, listed: 0, rounds: 0 };
}

describe('safeHref', () => {
  it('lets http and https through', () => {
    expect(safeHref('https://example.org/a?b=1')).toBe('https://example.org/a?b=1');
    expect(safeHref('http://example.org/')).toBe('http://example.org/');
  });
  it.each(['javascript:alert(1)', 'data:text/html,<b>x</b>', '/relative/path', 'ftp://example.org', '', 'JaVaScRiPt:alert(1)'])(
    'refuses %s',
    (url) => {
      expect(safeHref(url)).toBeNull();
    },
  );
});

describe('iconState', () => {
  it('is red with the number of open wrong and values_differ items only', () => {
    const c = check([
      item('a', { verdict: 'wrong' }),
      item('b', { verdict: 'values_differ' }),
      item('c', { verdict: 'unclear' }),
      item('d', { verdict: 'no_source' }),
      item('e', { verdict: 'wrong', decision: 'kept' }),
    ]);
    expect(iconState([c])).toEqual({ kind: 'open', count: 2 });
  });
  it('is grey while a check runs, and red wins over grey', () => {
    expect(iconState([check([], 'running')])).toEqual({ kind: 'running' });
    expect(iconState([check([item('a')]), check([], 'running', 'c2')])).toEqual({ kind: 'open', count: 1 });
  });
  it('is green when the main statement is confirmed and nothing is open', () => {
    expect(iconState([check([item('a', { verdict: 'confirmed' })])])).toEqual({ kind: 'confirmed' });
    // After the person decided on the only red item, the main one decides.
    const decided = check([item('a', { verdict: 'confirmed', main: true }), item('b', { decision: 'corrected' })]);
    expect(iconState([decided])).toEqual({ kind: 'confirmed' });
  });
  it('is not green when the main statement is unclear, and unclear or no_source alone never turn red', () => {
    expect(iconState([check([item('a', { verdict: 'unclear' })])])).toEqual({ kind: 'unclear' });
    expect(iconState([check([item('a', { verdict: 'no_source' }), item('b', { verdict: 'confirmed' })])])).toEqual({
      kind: 'unclear',
    });
  });
});

describe('the sign is always there and says the status of the last check', () => {
  it('is grey when no check ran', () => {
    expect(iconState([])).toEqual({ kind: 'idle' });
  });
  it('says that nothing was to verify, and that a check did not finish', () => {
    expect(iconState([check([])])).toEqual({ kind: 'nothing' });
    expect(iconState([check([], 'failed')])).toEqual({ kind: 'failed' });
  });
  it('follows the last check that ended', () => {
    const good = check([item('a', { verdict: 'confirmed' })]);
    expect(iconState([good, check([], 'done', 'c2')])).toEqual({ kind: 'nothing' });
    expect(iconState([check([]), check([item('b', { verdict: 'confirmed' })], 'done', 'c2')])).toEqual({ kind: 'confirmed' });
    expect(iconState([good, check([], 'running', 'c2')])).toEqual({ kind: 'running' });
  });
  it('knows when the check ended', () => {
    expect(checkedAt({ ...check([]), finished_at: '2026-12-28T21:15:46Z' })).toBe(Date.parse('2026-12-28T21:15:46Z'));
    expect(checkedAt(undefined)).toBeNull();
  });
});

describe('summaryLine', () => {
  it('counts the facts and the open ones', () => {
    const c = check([item('a'), item('b', { verdict: 'confirmed' }), item('c', { verdict: 'confirmed' })]);
    expect(summaryLine(c)).toBe('3 facts · 1 to review');
  });
  it('says all confirmed only when every item is confirmed', () => {
    expect(summaryLine(check([item('a', { verdict: 'confirmed' })]))).toBe('1 fact · confirmed');
    expect(summaryLine(check([item('a', { verdict: 'confirmed' }), item('b', { verdict: 'unclear' })]))).toBe(
      '2 facts · 1 confirmed · 1 unclear',
    );
  });
  it('says nothing when there are no items, and keeps the line while a check on demand runs again', () => {
    expect(summaryLine(check([]))).toBeNull();
    expect(summaryLine(check([], 'running'))).toBeNull();
    expect(summaryLine(check([item('a')], 'running'))).toBe('1 fact · 1 to review');
    expect(summaryLine(check([item('a', { verdict: 'confirmed' })], 'failed'))).toBe('1 fact · confirmed');
  });
});

describe('the rounds (FRE-2031)', () => {
  const rounds = (items: ReturnType<typeof item>[], pending: number, state: FactCheck['state'] = 'running'): FactCheck => ({
    ...check(items, state),
    pending,
  });
  const three = [item('a', { verdict: 'confirmed' }), item('b', { verdict: 'confirmed' }), item('c', { verdict: 'unclear' })];

  it('says "3 of 9 facts" while the rounds go, also before the first round ends', () => {
    expect(summaryLine(rounds(three, 6))).toBe('3 of 9 facts');
    expect(summaryLine(rounds([], 12))).toBe('0 of 12 facts');
  });
  it('names the red items during the rounds, and a stop in the middle', () => {
    expect(summaryLine(rounds([item('a'), item('b', { verdict: 'confirmed' })], 7))).toBe('2 of 9 facts · 1 to review');
    expect(summaryLine(rounds(three, 6, 'failed'))).toBe('3 of 9 facts · stopped');
  });
  it('goes back to the final line when no statement waits', () => {
    expect(summaryLine(rounds(three, 0))).toBe('3 facts · 2 confirmed · 1 unclear');
    expect(summaryLine(rounds(three, 0, 'done'))).toBe('3 facts · 2 confirmed · 1 unclear');
  });
  it('reads pending, listed, rounds, relevance and round, and never trusts a wrong shape', () => {
    const parsed = parseSessionFacts({
      enabled: true,
      lookup: 'on',
      limits: { daily_usd: null, paused: null },
      checks: [
        {
          id: 'c1',
          message_id: 't1',
          state: 'running',
          pending: 6,
          listed: 9,
          rounds: 1,
          items: [{ id: 'i1', verdict: 'wrong', relevance: 'core', round: 1 }, { id: 'i2', verdict: 'wrong', relevance: 'huge', round: -2 }],
        },
        { id: 'c2', message_id: 't2', state: 'done', pending: 'many', items: [] },
      ],
    });
    expect(parsed.paused).toBeNull();
    expect(parsed.checks[0]).toMatchObject({ pending: 6, listed: 9, rounds: 1 });
    expect(parsed.checks[0].items.map((i) => [i.relevance, i.round])).toEqual([['core', 1], [null, null]]);
    expect(parsed.checks[1]).toMatchObject({ pending: 0, listed: 0, rounds: 0 });
  });
});

describe('parsing', () => {
  it('drops an item with an unknown verdict or no id, and keeps text as it is', () => {
    expect(parseItem({ id: 'x', verdict: 'nonsense' })).toBeNull();
    expect(parseItem({ verdict: 'wrong' })).toBeNull();
    const parsed = parseItem({ id: 'x', verdict: 'wrong', statement: '<img src=x onerror=alert(1)>', start: -1, end: 4, origin: 'ask' });
    expect(parsed?.statement).toBe('<img src=x onerror=alert(1)>');
    expect(parsed?.start).toBeNull();
    expect(parsed?.end).toBe(4);
    expect(parsed?.decision).toBe('open');
    expect(parsed?.origin).toBe('ask');
  });
  it('survives a body of the wrong shape, and reads a switch that is off', () => {
    expect(parseSessionFacts(null)).toEqual({ enabled: false, lookup: null, checks: [], paused: null, unchecked: null, run: null });
    expect(parseSessionFacts({ checks: 'x' }).checks).toEqual([]);
    expect(parseSessionFacts({ enabled: false, lookup: 'off', limits: null, checks: [] }).enabled).toBe(false);
    expect(parseOpenFacts(42)).toEqual({ enabled: false, total: 0, counts: {}, sessions: [] });
  });
  it('reads the pause code of the limits, and the lookup', () => {
    const facts = parseSessionFacts({ enabled: true, lookup: 'on_demand', limits: { paused: 'daily_limit' }, checks: [] });
    expect(facts.lookup).toBe('on_demand');
    expect(facts.paused).toMatch(/limit of the day/);
    expect(parseSessionFacts({ enabled: true, lookup: 'nonsense', limits: { paused: null }, checks: [] }).lookup).toBeNull();
  });
  it('reads the open route: the red count of each conversation and the total', () => {
    const open = parseOpenFacts({
      enabled: true,
      total_open: 3,
      sessions: [
        { session_id: 'a', open_count: 2, checks: [] },
        { session_id: 'b', open_count: 1, checks: [] },
        { session_id: 'c', open_count: 0, checks: [] },
      ],
    });
    expect(open.counts).toEqual({ a: 2, b: 1 });
    expect(open.total).toBe(3);
    expect(open.sessions).toHaveLength(3);
  });
});

describe('upsertCheck', () => {
  it('replaces the check of the same answer, and adds a check of a new one', () => {
    const a = check([item('a')], 'running', 'c1');
    const done = { ...a, state: 'done' as const };
    expect(upsertCheck([a], done)).toEqual([done]);
    const other = check([], 'running', 'c2');
    expect(upsertCheck([a], other)).toEqual([a, other]);
  });
});
