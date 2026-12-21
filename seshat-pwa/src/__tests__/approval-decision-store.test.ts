/** FRE-1914 — the store of approval decisions: expiry, cap, bad data. */

import { describe, it, expect, beforeEach } from 'vitest';

import {
  APPROVAL_DECISIONS_KEY,
  APPROVAL_DECISION_MAX_AGE_MS,
  APPROVAL_DECISION_MAX_ENTRIES,
  loadApprovalDecision,
  storeApprovalDecision,
} from '@/lib/approval-decision-store';

const NOW = 1_800_000_000_000;

beforeEach(() => localStorage.clear());

describe('approval decision store', () => {
  it('returns a stored decision with its model', () => {
    storeApprovalDecision('r1', 'approve_session', 'model-b', NOW);
    expect(loadApprovalDecision('r1', NOW + 1000)).toEqual({
      decision: 'approve_session',
      model: 'model-b',
      storedAt: NOW,
    });
  });

  it('stores no model for a deny', () => {
    storeApprovalDecision('r1', 'deny', 'model-b', NOW);
    expect(loadApprovalDecision('r1', NOW)?.model).toBeUndefined();
  });

  it('returns undefined for a request with no decision', () => {
    expect(loadApprovalDecision('none', NOW)).toBeUndefined();
  });

  it('drops an entry older than one hour on a read and on a write', () => {
    storeApprovalDecision('old', 'approve', undefined, NOW);
    expect(loadApprovalDecision('old', NOW + APPROVAL_DECISION_MAX_AGE_MS)).toBeUndefined();
    storeApprovalDecision('new', 'deny', undefined, NOW + APPROVAL_DECISION_MAX_AGE_MS);
    const raw = JSON.parse(localStorage.getItem(APPROVAL_DECISIONS_KEY) ?? '{}');
    expect(Object.keys(raw)).toEqual(['new']);
  });

  it('keeps only the newest entries', () => {
    const total = APPROVAL_DECISION_MAX_ENTRIES + 5;
    for (let i = 0; i < total; i += 1) storeApprovalDecision(`r${i}`, 'approve', undefined, NOW + i);
    const raw = JSON.parse(localStorage.getItem(APPROVAL_DECISIONS_KEY) ?? '{}');
    expect(Object.keys(raw)).toHaveLength(APPROVAL_DECISION_MAX_ENTRIES);
    expect(raw[`r${total - 1}`]).toBeDefined();
    expect(raw['r0']).toBeUndefined();
  });

  it('ignores damaged data', () => {
    localStorage.setItem(APPROVAL_DECISIONS_KEY, '{not json');
    expect(loadApprovalDecision('r1', NOW)).toBeUndefined();
    storeApprovalDecision('r1', 'approve', undefined, NOW);
    expect(loadApprovalDecision('r1', NOW)?.decision).toBe('approve');
    localStorage.setItem(
      APPROVAL_DECISIONS_KEY,
      JSON.stringify({ r2: { decision: 'allow-all', storedAt: NOW } }),
    );
    expect(loadApprovalDecision('r2', NOW)).toBeUndefined();
  });
});
