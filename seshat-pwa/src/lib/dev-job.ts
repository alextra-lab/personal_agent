/**
 * Helpers for the `dev_job` STATE_DELTA (ADR-0159 D10.6, FRE-1688): the shape guard, the merge
 * of a new card onto the shown one, and the money format.
 */

import type {
  DevJobBudget,
  DevJobBudgetAnswer,
  DevJobCardData,
  DevJobCheckResult,
  DevJobCheckStep,
  DevJobProgram,
  DevJobState,
  DevJobStopAnswer,
} from '@/lib/types';

const STATES: readonly DevJobState[] = [
  'queued',
  'running',
  'awaiting_budget',
  'checking',
  'delivering',
  'succeeded',
  'failed',
  'failed_check',
  'cap_reached',
  'cost_unknown',
  'timed_out',
  'cancelled',
  'stopped_by_owner',
];

function isStringOrNull(value: unknown): value is string | null {
  return value === null || typeof value === 'string';
}

/**
 * Keep the check result only when every field that the card reads has its shape. A bad result
 * is dropped and the card still shows, so a malformed field cannot throw in the render.
 */
function parseCheckResult(value: unknown): DevJobCheckResult | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  const rawSteps = v.steps ?? [];
  if (!Array.isArray(rawSteps)) return null;
  const steps: DevJobCheckStep[] = [];
  for (const raw of rawSteps) {
    if (raw === null || typeof raw !== 'object') return null;
    const r = raw as Record<string, unknown>;
    if (typeof r.name !== 'string' || typeof r.passed !== 'boolean') return null;
    const messages = r.messages ?? [];
    if (!Array.isArray(messages) || !messages.every((m) => typeof m === 'string')) return null;
    steps.push({ name: r.name, passed: r.passed, messages: messages as string[] });
  }
  return { passed: v.passed === true, steps };
}

/**
 * Keep the programs of a card (FRE-1975). A program that lacks a field is dropped, so a bad entry
 * never shows a button that cannot work. A card with no `programs` field (older than FRE-1975)
 * gives an empty list.
 */
function parsePrograms(value: unknown): DevJobProgram[] {
  if (!Array.isArray(value)) return [];
  const programs: DevJobProgram[] = [];
  for (const raw of value) {
    if (raw === null || typeof raw !== 'object') continue;
    const r = raw as Record<string, unknown>;
    if (typeof r.system !== 'string' || r.system.length === 0) continue;
    if (typeof r.file_name !== 'string' || r.file_name.length === 0) continue;
    if (typeof r.size_bytes !== 'number' || !Number.isFinite(r.size_bytes)) continue;
    if (typeof r.sha256 !== 'string') continue;
    programs.push({
      system: r.system,
      file_name: r.file_name,
      size_bytes: r.size_bytes,
      sha256: r.sha256,
      libc_floor: typeof r.libc_floor === 'string' ? r.libc_floor : null,
    });
  }
  return programs;
}

/** Keep the budget question only when every field has its shape. A bad one is dropped. */
function parseBudget(value: unknown): DevJobBudget | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.step !== 'number' || !Number.isInteger(v.step)) return null;
  if (v.binding_cap !== 'job' && v.binding_cap !== 'month') return null;
  if (typeof v.needed_usd !== 'string' || typeof v.extend_usd !== 'string') return null;
  if (typeof v.answer_by !== 'string') return null;
  return {
    step: v.step,
    binding_cap: v.binding_cap,
    needed_usd: v.needed_usd,
    extend_usd: v.extend_usd,
    job_amount_usd: typeof v.job_amount_usd === 'string' ? v.job_amount_usd : undefined,
    month_amount_usd: typeof v.month_amount_usd === 'string' ? v.month_amount_usd : undefined,
    answer_by: v.answer_by,
  };
}

/** Keep the answer result only when it has its shape. */
function parseBudgetAnswer(value: unknown): DevJobBudgetAnswer | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.step !== 'number' || !Number.isInteger(v.step)) return null;
  if (typeof v.result !== 'string') return null;
  return { step: v.step, result: v.result };
}

/** Keep the stop result only when it has its shape. */
function parseStopAnswer(value: unknown): DevJobStopAnswer | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.result !== 'string') return null;
  return { result: v.result };
}

/**
 * Check the shape of a `dev_job` payload. A malformed payload is ignored, never thrown on.
 *
 * @param value - The STATE_DELTA value.
 * @returns The card, or null when the value is not a card.
 */
export function parseDevJobCard(value: unknown): DevJobCardData | null {
  if (value === null || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (typeof v.job_id !== 'string' || v.job_id.length === 0) return null;
  if (!STATES.includes(v.state as DevJobState)) return null;
  if (v.event !== 'state' && v.event !== 'step' && v.event !== 'end') return null;
  if (typeof v.ended !== 'boolean') return null;
  for (const key of ['step', 'spend_usd', 'cap_usd', 'failure_reason', 'repo_url', 'result_artifact_id']) {
    if (!isStringOrNull(v[key])) return null;
  }
  if (v.main_moved !== null && typeof v.main_moved !== 'boolean') return null;
  return {
    event: v.event,
    job_id: v.job_id,
    mode: v.mode === 'fix' ? 'fix' : 'build',
    state: v.state as DevJobState,
    ended: v.ended,
    step: v.step as string | null,
    spend_usd: v.spend_usd as string | null,
    cap_usd: v.cap_usd as string | null,
    failure_reason: v.failure_reason as string | null,
    check_result: parseCheckResult(v.check_result),
    // Cards before FRE-1976 have neither field.
    repo: typeof v.repo === 'string' ? v.repo : null,
    repo_deleted_at: typeof v.repo_deleted_at === 'string' ? v.repo_deleted_at : null,
    repo_url: v.repo_url as string | null,
    // Cards stored before FRE-1822 have neither field. They stay valid.
    branch_url: typeof v.branch_url === 'string' ? v.branch_url : null,
    save_problem: typeof v.save_problem === 'string' ? v.save_problem : null,
    result_artifact_id: v.result_artifact_id as string | null,
    main_moved: v.main_moved as boolean | null,
    // Cards before FRE-1826 have no budget field.
    budget: parseBudget(v.budget),
    budget_answer: parseBudgetAnswer(v.budget_answer),
    // Cards before FRE-1948 have no stop result.
    stop_answer: parseStopAnswer(v.stop_answer),
    // Cards before FRE-1975 have neither field.
    programs: parsePrograms(v.programs),
    program_note: typeof v.program_note === 'string' ? v.program_note : null,
  };
}

/**
 * Fold a new card onto the shown one.
 *
 * An ended card of a job is never replaced by an older card of the same job. A card of the same
 * running job without a step keeps the latest step: the attach snapshot has none.
 *
 * @param prev - The shown card, or null.
 * @param next - The card that arrived.
 * @returns The card to show.
 */
export function mergeDevJob(prev: DevJobCardData | null, next: DevJobCardData): DevJobCardData {
  if (prev === null || prev.job_id !== next.job_id) return next;
  if (prev.ended && !next.ended) return prev;
  if (next.step === null && !next.ended && prev.step !== null) {
    return { ...next, step: prev.step };
  }
  return next;
}

/**
 * Format a decimal USD string from the job row.
 *
 * @param value - The row's decimal string, or null.
 * @returns Two decimals; four for an amount below one cent; a dash for null.
 */
export function formatUsd(value: string | null): string {
  if (value === null) return '—';
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return `$${n > 0 && n < 0.01 ? n.toFixed(4) : n.toFixed(2)}`;
}
