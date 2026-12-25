/**
 * The API client and the pure helpers of the outline page (FRE-2004, stage 2). Invented data only.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  EMPTY_FORM,
  OutlineApiError,
  addOp,
  editOps,
  entriesBySection,
  entryToForm,
  exportFileName,
  getOutline,
  listOutlines,
  openContradictions,
  openQuestions,
  sendOps,
  settleOps,
  whenLabel,
} from '@/lib/outlines';
import { OUTLINE_ID, entry, installFakeServer, makeWhole } from './outline-fake-server';

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('the client', () => {
  it('asks for fresh data and never caches', async () => {
    const server = installFakeServer([entry(1)]);
    await listOutlines();
    await getOutline(OUTLINE_ID);
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    expect(calls.map((c) => (c[1] as RequestInit).cache)).toEqual(['no-store', 'no-store']);
    expect(server.calls.map((c) => c.path)).toEqual(['/api/outlines', `/api/outlines/${OUTLINE_ID}`]);
  });

  it('gives every operation a reason, and keeps one that is set', async () => {
    const server = installFakeServer([entry(1)]);
    await sendOps(OUTLINE_ID, [
      { op: 'retire', n: 1, v: 1 },
      { op: 'add', section: 'S', title: 'T', reason: 'My own reason.' },
    ]);
    const sent = (server.calls[0].body as { ops: { reason: string }[] }).ops;
    expect(sent.map((o) => o.reason)).toEqual(['Changed in the app.', 'My own reason.']);
  });

  it('reads the code and the message of an error answer', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ detail: { code: 'later_change', message: 'A later change exists.' } }), {
            status: 409,
          }),
        ),
      ),
    );
    await expect(getOutline(OUTLINE_ID)).rejects.toMatchObject({
      status: 409,
      code: 'later_change',
      message: 'A later change exists.',
    });
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response('<html>', { status: 502 }))));
    const error = await getOutline(OUTLINE_ID).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(OutlineApiError);
    expect((error as OutlineApiError).message).toBe('The server answered 502.');
  });
});

describe('the helpers', () => {
  it('groups the active entries by section in the order of the outline, and can add the retired ones', () => {
    const whole = makeWhole([
      entry(1, { section: 'School', position: 2 }),
      entry(2, { section: 'Childhood', position: 1 }),
      entry(3, { section: 'School', position: 1 }),
      entry(4, { section: 'School', state: 'retired' }),
      entry(5, { kind: 'question', section: '' }),
    ]);
    expect(entriesBySection(whole, false).map((g) => [g.section, g.entries.map((e) => e.n)])).toEqual([
      ['School', [3, 1]],
      ['Childhood', [2]],
    ]);
    expect(entriesBySection(whole, true)[0].entries.map((e) => e.n)).toEqual([3, 1, 4]);
  });

  it('lists the open questions and the open contradictions only', () => {
    const whole = makeWhole([
      entry(1, { kind: 'question', state: 'active' }),
      entry(2, { kind: 'question', state: 'resolved' }),
      entry(3, { kind: 'contradiction', links: [4, 5] }),
      entry(4, { kind: 'contradiction', state: 'resolved', links: [1, 2] }),
    ]);
    expect(openQuestions(whole).map((e) => e.n)).toEqual([1]);
    expect(openContradictions(whole).map((e) => e.n)).toEqual([3]);
  });

  it('writes the date of an entry: the words, and the exact period when it adds something', () => {
    expect(whenLabel({ when_text: 'about 1987', when_from: '1987-01-01', when_to: '1987-12-31' })).toBe('about 1987');
    expect(whenLabel({ when_text: 'the summer', when_from: '1988-06-01', when_to: '1988-08-31' })).toBe(
      'the summer (1988-06-01 to 1988-08-31)',
    );
    expect(whenLabel({ when_text: '', when_from: '1990-01-01', when_to: '1990-12-31' })).toBe('1990');
    expect(whenLabel({ when_text: '', when_from: null, when_to: null })).toBe('');
  });

  it('builds an add operation with only the fields that are filled', () => {
    expect(addOp({ ...EMPTY_FORM, section: ' School ', title: ' Left school ', toCheck: true })).toEqual({
      op: 'add',
      section: 'School',
      title: 'Left school',
      certainty: 'to_check',
    });
    expect(addOp({ ...EMPTY_FORM, section: 'S', title: 'T', people: 'Ada, ,Bo', when: 'about 1990' })).toEqual({
      op: 'add',
      section: 'S',
      title: 'T',
      when: 'about 1990',
      people: ['Ada', 'Bo'],
    });
  });

  it('builds a correct operation for the changed fields, and a move on the next version', () => {
    const e = entry(7, { version: 3, title: 'Old', section: 'A' });
    const before = entryToForm(e);
    expect(editOps(e, before, before)).toEqual([]);
    expect(editOps(e, before, { ...before, title: 'New', toCheck: true })).toEqual([
      { op: 'correct', n: 7, v: 3, title: 'New', certainty: 'to_check' },
    ]);
    expect(editOps(e, before, { ...before, section: 'B' })).toEqual([{ op: 'move', n: 7, v: 3, section: 'B' }]);
    expect(editOps(e, before, { ...before, text: 'More.', section: 'B' })).toEqual([
      { op: 'correct', n: 7, v: 3, text: 'More.' },
      { op: 'move', n: 7, v: 4, section: 'B' },
    ]);
  });

  it('answers a contradiction with a resolve and a retire of the wrong entry', () => {
    expect(settleOps({ n: 9, version: 1 }, { n: 2 }, { n: 3, version: 2 }, ' It was June. ')).toEqual([
      { op: 'resolve', n: 9, v: 1, note: 'It was June.', keep: 2 },
      { op: 'retire', n: 3, v: 2 },
    ]);
    expect(settleOps({ n: 9, version: 1 }, { n: 2 }, { n: 3, version: 2 }, '')[0]).toMatchObject({
      note: 'Settled in the app.',
    });
  });

  it('makes a safe file name', () => {
    expect(exportFileName('My life / 2026!')).toBe('My-life-2026.md');
    expect(exportFileName('???')).toBe('outline.md');
  });
});
