/** FRE-2011: parsing, the state of the icon, the line under an answer and the link rule. */

import { describe, expect, it } from 'vitest';

import { iconState, parseItem, parseOpenFacts, parseSessionFacts, safeHref, summaryLine } from '@/lib/facts';
import type { FactCheck } from '@/lib/facts';
import { item } from './facts-fake-server';

function check(items: ReturnType<typeof item>[], state: FactCheck['state'] = 'done', id = 'c1'): FactCheck {
  return { id, message_id: `t-${id}`, state, created_at: null, items };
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
  it('is none without checks or items', () => {
    expect(iconState([])).toEqual({ kind: 'none' });
    expect(iconState([check([])])).toEqual({ kind: 'none' });
  });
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
    expect(iconState([check([item('a', { verdict: 'unclear' })])])).toEqual({ kind: 'none' });
    expect(iconState([check([item('a', { verdict: 'no_source' }), item('b', { verdict: 'confirmed' })])])).toEqual({
      kind: 'none',
    });
  });
});

describe('summaryLine', () => {
  it('counts the facts and the open ones', () => {
    const c = check([item('a'), item('b', { verdict: 'confirmed' }), item('c', { verdict: 'confirmed' })]);
    expect(summaryLine(c)).toBe('3 facts checked, 1 to review');
  });
  it('says all confirmed only when every item is confirmed', () => {
    expect(summaryLine(check([item('a', { verdict: 'confirmed' })]))).toBe('1 fact checked, all confirmed');
    expect(summaryLine(check([item('a', { verdict: 'confirmed' }), item('b', { verdict: 'unclear' })]))).toBe(
      '2 facts checked, none to review',
    );
  });
  it('says nothing while the check runs, when it failed, or when it has no items', () => {
    expect(summaryLine(check([item('a')], 'running'))).toBeNull();
    expect(summaryLine(check([item('a')], 'failed'))).toBeNull();
    expect(summaryLine(check([]))).toBeNull();
  });
});

describe('parsing', () => {
  it('drops an item with an unknown verdict or no id, and keeps text as it is', () => {
    expect(parseItem({ id: 'x', verdict: 'nonsense' })).toBeNull();
    expect(parseItem({ verdict: 'wrong' })).toBeNull();
    const parsed = parseItem({ id: 'x', verdict: 'wrong', statement: '<img src=x onerror=alert(1)>', start: -1, end: 4 });
    expect(parsed?.statement).toBe('<img src=x onerror=alert(1)>');
    expect(parsed?.start).toBeNull();
    expect(parsed?.end).toBe(4);
    expect(parsed?.decision).toBe('open');
  });
  it('survives a body of the wrong shape', () => {
    expect(parseSessionFacts(null)).toEqual({ checks: [], paused: null });
    expect(parseSessionFacts({ checks: 'x' })).toEqual({ checks: [], paused: null });
    expect(parseOpenFacts(42)).toEqual({ items: [], sessions: {}, total: 0 });
  });
  it('sums the open count of all conversations', () => {
    const open = parseOpenFacts({ items: [], sessions: [{ session_id: 'a', open: 2 }, { session_id: 'b', count: 1 }, { session_id: 'c', open: 0 }] });
    expect(open.sessions).toEqual({ a: 2, b: 1 });
    expect(open.total).toBe(3);
  });
});
