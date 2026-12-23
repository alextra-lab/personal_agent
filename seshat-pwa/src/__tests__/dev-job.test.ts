/**
 * Tests for the dev_job payload guard and merge (FRE-1688).
 */

import { describe, it, expect } from 'vitest';

import { mergeDevJob, parseDevJobCard } from '@/lib/dev-job';
import type { DevJobCardData } from '@/lib/types';

function payload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    event: 'state',
    job_id: 'job-1',
    mode: 'build',
    state: 'running',
    ended: false,
    step: null,
    spend_usd: '0.1',
    cap_usd: '2.36',
    failure_reason: null,
    check_result: null,
    repo_url: null,
    result_artifact_id: null,
    main_moved: null,
    ...overrides,
  };
}

describe('parseDevJobCard', () => {
  it('accepts a well-formed payload', () => {
    expect(parseDevJobCard(payload())?.job_id).toBe('job-1');
  });

  it.each([
    ['null', null],
    ['a string', 'running'],
    ['an unknown state', payload({ state: 'exploding' })],
    ['a missing job id', payload({ job_id: undefined })],
    ['a numeric spend', payload({ spend_usd: 0.1 })],
  ])('ignores %s', (_name, value) => {
    expect(parseDevJobCard(value)).toBeNull();
  });
});

describe('parseDevJobCard — check_result', () => {
  it('keeps a well-formed result', () => {
    const result = { passed: false, steps: [{ name: 'load', passed: false, messages: ['x'] }] };
    expect(parseDevJobCard(payload({ check_result: result }))?.check_result).toEqual(result);
  });

  it('reads steps that is null as no steps', () => {
    const card = parseDevJobCard(payload({ check_result: { passed: false, steps: null } }));
    expect(card?.check_result).toEqual({ passed: false, steps: [] });
  });

  it.each([
    ['steps that is a string', { passed: false, steps: 'x' }],
    ['a step that is a string', { passed: false, steps: ['x'] }],
    ['a step with no name', { passed: false, steps: [{ passed: false }] }],
    ['messages that is not a list', { passed: false, steps: [{ name: 'a', passed: false, messages: 'x' }] }],
    ['messages with a number', { passed: false, steps: [{ name: 'a', passed: false, messages: [1] }] }],
  ])('drops a result with %s and keeps the card', (_name, result) => {
    const card = parseDevJobCard(payload({ check_result: result }));
    expect(card).not.toBeNull();
    expect(card?.check_result).toBeNull();
  });
});

describe('mergeDevJob', () => {
  const running = parseDevJobCard(payload({ step: 'tool shell' })) as DevJobCardData;
  const ended = parseDevJobCard(
    payload({ event: 'end', state: 'failed', ended: true }),
  ) as DevJobCardData;

  it('takes the first card', () => {
    expect(mergeDevJob(null, running)).toBe(running);
  });

  it('keeps an ended card when an older card of the same job arrives', () => {
    expect(mergeDevJob(ended, running)).toBe(ended);
  });

  it('replaces a card with a newer one', () => {
    expect(mergeDevJob(running, ended)).toBe(ended);
  });

  it('shows the card of another job', () => {
    const other = parseDevJobCard(payload({ job_id: 'job-2' })) as DevJobCardData;
    expect(mergeDevJob(ended, other)).toBe(other);
  });

  it('keeps the latest step when a snapshot of the same running job has none', () => {
    const snapshot = parseDevJobCard(payload({ state: 'checking', step: null })) as DevJobCardData;
    const merged = mergeDevJob(running, snapshot);
    expect(merged.state).toBe('checking');
    expect(merged.step).toBe('tool shell');
  });
});

describe('parseDevJobCard — the branch link and the save problem (FRE-1822)', () => {
  it('keeps both fields', () => {
    const card = parseDevJobCard(
      payload({ branch_url: 'https://github.com/o/r/tree/job/1', save_problem: 'save_failed' }),
    );
    expect(card?.branch_url).toBe('https://github.com/o/r/tree/job/1');
    expect(card?.save_problem).toBe('save_failed');
  });

  it('accepts a card stored before the fields existed', () => {
    const card = parseDevJobCard(payload());
    expect(card).not.toBeNull();
    expect(card?.branch_url).toBeNull();
    expect(card?.save_problem).toBeNull();
  });
});

describe('parseDevJobCard — the budget question (ADR-0159 A1.5, FRE-1826)', () => {
  const budget = {
    step: 1,
    binding_cap: 'month',
    needed_usd: '0.5',
    extend_usd: '5.00',
    answer_by: '2030-01-01T12:15:00+00:00',
  };

  it('accepts the awaiting_budget state with its question', () => {
    const card = parseDevJobCard(payload({ state: 'awaiting_budget', budget }));
    expect(card?.state).toBe('awaiting_budget');
    expect(card?.budget).toEqual(budget);
  });

  it('reads a card without a budget as no question', () => {
    expect(parseDevJobCard(payload())?.budget).toBeNull();
  });

  it.each([
    ['a text step', { ...budget, step: '1' }],
    ['an unknown cap', { ...budget, binding_cap: 'year' }],
    ['a numeric amount', { ...budget, extend_usd: 5 }],
    ['not an object', 'ask'],
  ])('drops a question with %s and still shows the card', (_name, bad) => {
    const card = parseDevJobCard(payload({ state: 'awaiting_budget', budget: bad }));
    expect(card?.state).toBe('awaiting_budget');
    expect(card?.budget).toBeNull();
  });

  it('lets the newest card replace the question', () => {
    const waiting = parseDevJobCard(payload({ state: 'awaiting_budget', budget }))!;
    const running = parseDevJobCard(payload({ state: 'running' }))!;
    expect(mergeDevJob(waiting, running).budget).toBeNull();
  });
});

describe('parseDevJobCard — both amounts and the answer result (review notes 2 and 3)', () => {
  const budget = {
    step: 1,
    binding_cap: 'job',
    needed_usd: '0.5',
    extend_usd: '5.00',
    job_amount_usd: '5.00',
    month_amount_usd: '10.00',
    answer_by: '2030-01-01T12:15:00+00:00',
  };

  it('keeps the job amount and the month amount', () => {
    const card = parseDevJobCard(payload({ state: 'awaiting_budget', budget }));
    expect(card?.budget?.job_amount_usd).toBe('5.00');
    expect(card?.budget?.month_amount_usd).toBe('10.00');
  });

  it('reads a question of an older card with no amounts', () => {
    const { job_amount_usd, month_amount_usd, ...older } = budget;
    void job_amount_usd;
    void month_amount_usd;
    const card = parseDevJobCard(payload({ state: 'awaiting_budget', budget: older }));
    expect(card?.budget?.extend_usd).toBe('5.00');
  });

  it('keeps the result of the owner answer', () => {
    const card = parseDevJobCard(
      payload({ state: 'awaiting_budget', budget, budget_answer: { step: 1, result: 'busy' } }),
    );
    expect(card?.budget_answer).toEqual({ step: 1, result: 'busy' });
  });

  it.each([
    ['a text step', { step: '1', result: 'busy' }],
    ['no result', { step: 1 }],
    ['not an object', 'busy'],
  ])('drops an answer result with %s', (_name, bad) => {
    const card = parseDevJobCard(payload({ budget_answer: bad }));
    expect(card?.budget_answer ?? null).toBeNull();
  });
});

describe('parseDevJobCard — the owner stops a job (FRE-1948)', () => {
  it('accepts the stopped_by_owner end state', () => {
    const card = parseDevJobCard(
      payload({ event: 'end', state: 'stopped_by_owner', ended: true, failure_reason: 'owner_stop' }),
    );
    expect(card?.state).toBe('stopped_by_owner');
  });

  it('keeps the result of a stop request', () => {
    expect(parseDevJobCard(payload({ stop_answer: { result: 'accepted' } }))?.stop_answer).toEqual({
      result: 'accepted',
    });
  });

  it('reads a card with no stop result, or a bad one, as none', () => {
    expect(parseDevJobCard(payload())?.stop_answer).toBeNull();
    expect(parseDevJobCard(payload({ stop_answer: { result: 3 } }))?.stop_answer).toBeNull();
    expect(parseDevJobCard(payload({ stop_answer: 'accepted' }))?.stop_answer).toBeNull();
  });
});
