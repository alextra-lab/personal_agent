'use client';

/**
 * DevJobCard — the card of a development-agent job (ADR-0159 D10.6, FRE-1688).
 *
 * Shows the state, the latest step of the OpenCode event stream and the spend against the cap.
 * At the end it shows the artifact card (success) or the failure with the repo link and the
 * check result, and the branch link when the gateway pushed a head (A2.5). A running job has a Stop
 * button (ADR-0159 Amendment 2, FRE-1948); a job that the owner stopped is not a failure. When main did not move
 * to the result (D8.9), it says so. For a program job (every kind but `page`: Python, Rust, Go) it says so
 * whenever `main_moved` is not true, because `main` is the only delivery of that kind. A program job (A3.5,
 * FRE-1827; ADR-0159 Amendment 2, FRE-1963) shows the repo link and the result of its check, and no artifact
 * card. While any check runs, the card says that the check ends by itself and cannot be stopped.
 * A Rust job that succeeded shows its program as a download (FRE-1975, ADR-0159 D8.3, status update of 2026-12-24): the
 * system, the file, its size and hash, what it needs and how to start it. A failed or stopped job, an
 * old card and a deleted repo show none. When a job that succeeded has no program, a short line says why.
 * An ended job with a repo has a Delete button (FRE-1976, ADR-0159 D8.3). The owner confirms with a
 * second tap. The card then says "Deleted by you" and shows no repo or branch link. The job, its
 * cost and its page stay.
 */

import { useEffect, useState } from 'react';

import type { DevJobCardData, DevJobState } from '@/lib/types';
import { formatUsd } from '@/lib/dev-job';
import { jobKindLabel } from '@/lib/devJobKinds';
import { programNoteText } from '@/lib/devJobPrograms';
import { ArtifactCard } from './ArtifactCard';
import { DevJobProgramDownload } from './DevJobProgramDownload';
import { RepoDeleteControl } from './RepoDeleteControl';

export interface DevJobCardProps {
  card: DevJobCardData;
  /**
   * Send the owner's answer to the budget question (ADR-0159 A1.6). It names the job, the step
   * and the decision. It names no amount: the server holds the amount of the step.
   */
  onBudgetDecision?: (jobId: string, step: number, decision: 'extend' | 'stop') => void;
  /**
   * Ask the server to stop the job (FRE-1948). It names the job and nothing else. The button shows
   * on a running job only. A job that waits for a budget answer has its own Stop.
   */
  onStop?: (jobId: string) => void;
  /** True while the socket reconnects: a send then would be lost, so the buttons stay off. */
  reconnecting?: boolean;
}

/** An answer with no card in reply after this long is taken as lost. */
const ANSWER_REPLY_MS = 10_000;

export const STATE_LABELS: Record<DevJobState, string> = {
  queued: 'Waiting to start',
  running: 'Building',
  awaiting_budget: 'Waiting for your answer: budget',
  checking: 'Checking the page',
  delivering: 'Publishing',
  succeeded: 'Done',
  failed: 'Failed',
  failed_check: 'Check failed',
  cap_reached: 'Stopped: spend cap reached',
  cost_unknown: 'Stopped: cost unknown',
  timed_out: 'Stopped: time limit reached',
  cancelled: 'Cancelled',
  stopped_by_owner: 'Stopped by you',
};

/** A3.5: a job of any kind but `page` builds a program, not a page. */
const PROGRAM_STATE_LABELS: Partial<Record<DevJobState, string>> = {
  checking: 'Checking the program',
};

const REASON_TEXT: Record<string, string> = {
  supervisor_restart: 'The gateway restarted during the job.',
  broker_not_started:
    'The model service did not start, so the job did not run. No money was spent. Try again in a minute.',
  check_failed: 'The page did not pass the check.',
  time_limit: 'The job reached its time limit.',
  no_result: 'The agent ended without a result.',
  volume_too_large: 'The build files grew too large for the job. The job was stopped. Committed work is kept.',
  volume_unreadable:
    'The size of the build files could not be read, so the job was stopped. Committed work is kept.',
  source_repo_deleted:
    'You deleted the repo of this page, so it cannot be fixed. Ask for a new build instead.',
};

/** What the card says for the server's result of a Stop request. `accepted` shows "Stopping". */
const STOP_REFUSED_TEXT: Record<string, string> = {
  not_started: 'The job is still starting. Try again in a moment.',
  finishing:
    'The job is finishing: it saves the work and runs the check. The check ends by itself and cannot be stopped.',
  already_ended: 'The job has ended already.',
};
const STOP_FAILED_TEXT = 'The stop did not take. Try again.';
const STOPPING_RESULTS = new Set(['accepted', 'already_stopped']);

const SAVE_PROBLEM_TEXT: Record<string, string> = {
  save_too_large: 'The files that were not committed were too large to save. Committed work is kept.',
  save_failed: 'The files that were not committed could not be saved. Committed work is kept.',
};

function answerBy(iso: string): string | null {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return null;
  return at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function deletedOn(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  return at.toLocaleDateString([], { dateStyle: 'medium' });
}

function amountsText(budget: NonNullable<DevJobCardData['budget']>): string {
  const job = Number(budget.job_amount_usd ?? budget.extend_usd);
  const month = Number(budget.month_amount_usd ?? 0);
  const parts: string[] = [];
  if (budget.job_amount_usd === undefined && budget.month_amount_usd === undefined) {
    return formatUsd(budget.extend_usd);
  }
  if (job > 0) parts.push(`${formatUsd(budget.job_amount_usd ?? budget.extend_usd)} to the job`);
  if (month > 0) parts.push(`${formatUsd(budget.month_amount_usd ?? null)} to the month`);
  return parts.join(' and ');
}

/**
 * The card of the session's current job. The key gives each job its own state: the answers of one
 * job (a stop, a budget step) never turn off the buttons of the next job in the same chat.
 */
export function DevJobCard(props: DevJobCardProps) {
  return <DevJobCardForJob key={props.card.job_id} {...props} />;
}

function DevJobCardForJob({ card, onBudgetDecision, onStop, reconnecting = false }: DevJobCardProps) {
  // One answer for each step: the buttons stop working after the first click.
  const [answeredStep, setAnsweredStep] = useState<number | null>(null);
  const budget = card.state === 'awaiting_budget' ? (card.budget ?? null) : null;
  useEffect(() => {
    if (budget === null) setAnsweredStep(null);
  }, [budget]);
  // A send can be lost (the socket drops, no supervisor, a busy row). Turn the buttons on again
  // when no reply comes in time, when the server says the answer did not take, and on reconnect.
  useEffect(() => {
    if (answeredStep === null) return undefined;
    const timer = setTimeout(() => setAnsweredStep(null), ANSWER_REPLY_MS);
    return () => clearTimeout(timer);
  }, [answeredStep]);
  const reply = card.budget_answer ?? null;
  useEffect(() => {
    if (reply !== null && reply.result !== 'accepted') {
      setAnsweredStep((current) => (current === reply.step ? null : current));
    }
  }, [reply]);
  useEffect(() => {
    if (reconnecting) setAnsweredStep(null);
  }, [reconnecting]);
  const answered = reconnecting || (budget !== null && answeredStep === budget.step);
  const decide = (decision: 'extend' | 'stop'): void => {
    if (budget === null || answered || onBudgetDecision === undefined) return;
    setAnsweredStep(budget.step);
    onBudgetDecision(card.job_id, budget.step, decision);
  };
  // One stop request: the button stops working after the click. It turns on again when the server
  // refused the request, when no reply comes in time, and on reconnect (the request may be lost).
  const [stopSent, setStopSent] = useState(false);
  const stopReply = card.stop_answer?.result ?? null;
  // An accepted stop stays accepted: the next card (a step event) has no stop result.
  const [stopAccepted, setStopAccepted] = useState(false);
  useEffect(() => {
    if (!stopSent) return undefined;
    const timer = setTimeout(() => setStopSent(false), ANSWER_REPLY_MS);
    return () => clearTimeout(timer);
  }, [stopSent]);
  useEffect(() => {
    if (stopReply === null) return;
    if (STOPPING_RESULTS.has(stopReply)) setStopAccepted(true);
    else setStopSent(false);
  }, [stopReply]);
  useEffect(() => {
    if (reconnecting) setStopSent(false);
  }, [reconnecting]);
  const stopping = stopAccepted || (stopReply !== null && STOPPING_RESULTS.has(stopReply));
  const stopRefusal =
    stopReply === null || stopping ? null : (STOP_REFUSED_TEXT[stopReply] ?? STOP_FAILED_TEXT);
  const canStop = card.state === 'running' && !card.ended && onStop !== undefined;
  const requestStop = (): void => {
    if (!canStop || stopSent || stopping || reconnecting) return;
    setStopSent(true);
    onStop(card.job_id);
  };
  const deadline = budget === null ? null : answerBy(budget.answer_by);
  // Every kind but `page` builds a program (ADR-0159 Amendment 2, B1.3). A card with no kind is a page.
  const program = card.kind !== undefined && card.kind !== 'page';
  const kindLabel = jobKindLabel(card.kind);
  const stateLabel = (program && PROGRAM_STATE_LABELS[card.state]) || STATE_LABELS[card.state];
  const failed = card.ended && card.state !== 'succeeded' && card.state !== 'stopped_by_owner';
  const spend =
    card.cap_usd === null
      ? formatUsd(card.spend_usd)
      : `${formatUsd(card.spend_usd)} of ${formatUsd(card.cap_usd)}`;
  const failedSteps = (card.check_result?.steps ?? []).filter((s) => !s.passed);
  // The repo is deleted when the card says so, or when the owner just deleted it here.
  const [deletedNow, setDeletedNow] = useState<string | null>(null);
  const repoDeletedAt = card.repo_deleted_at ?? deletedNow;
  const repoUrl = repoDeletedAt === null ? card.repo_url : null;
  const branchUrl = repoDeletedAt === null ? (card.branch_url ?? null) : null;
  // FRE-1975: the server sends programs only for a job that succeeded. The card checks again.
  const programs =
    card.state === 'succeeded' && repoDeletedAt === null ? (card.programs ?? []) : [];
  const programNote =
    card.state === 'succeeded' && repoDeletedAt === null && programs.length === 0
      ? programNoteText(card.program_note, card.kind)
      : null;
  const canDeleteRepo =
    card.ended && repoDeletedAt === null && typeof card.repo === 'string' && card.repo !== '';

  return (
    <section
      role="status"
      aria-live={card.ended ? 'off' : 'polite'}
      aria-label="Build job"
      className="rounded-lg border border-line bg-surface px-4 py-3 text-sm text-ink"
    >
      <div className="flex items-baseline justify-between gap-3">
        <span>
          <span className="font-medium">{stateLabel}</span>
          {kindLabel !== null && (
            <span data-testid="dev-job-kind" className="ml-2 text-xs text-ink-muted">
              {kindLabel}
            </span>
          )}
        </span>
        <span data-testid="dev-job-spend" className="text-xs text-ink-muted tabular-nums">
          {spend}
        </span>
      </div>

      {card.state === 'running' && card.step !== null && (
        <p className="mt-1 truncate text-xs text-ink-muted">{card.step}</p>
      )}

      {canStop && (
        <div className="mt-2 flex items-center gap-3 text-xs" data-testid="dev-job-stop">
          <button
            type="button"
            disabled={stopSent || stopping || reconnecting}
            onClick={requestStop}
            className="rounded border border-line px-3 py-1 text-ink disabled:opacity-50"
          >
            Stop job
          </button>
          {(stopSent || stopping) && stopRefusal === null && (
            <span className="text-ink-muted">Stopping. The work so far is saved.</span>
          )}
          {stopRefusal !== null && <span className="text-ink-muted">{stopRefusal}</span>}
        </div>
      )}

      {budget !== null && (
        <div className="mt-2 space-y-2 text-xs" data-testid="dev-job-budget">
          <p>
            The {budget.binding_cap === 'month' ? 'month ceiling' : 'job budget'} has no room for
            the next call. Extend adds {amountsText(budget)}.
            {deadline !== null && ` The job stops at ${deadline} if nobody answers.`}
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={answered}
              onClick={() => decide('extend')}
              className="rounded border border-line px-3 py-1 text-ink disabled:opacity-50"
            >
              Extend
            </button>
            <button
              type="button"
              disabled={answered}
              onClick={() => decide('stop')}
              className="rounded border border-line px-3 py-1 text-ink disabled:opacity-50"
            >
              Stop
            </button>
          </div>
        </div>
      )}

      {card.state === 'checking' && (
        <p className="mt-2 text-xs text-ink-muted" data-testid="dev-job-check-note">
          The check runs and ends by itself. It cannot be stopped.
        </p>
      )}

      {card.state === 'stopped_by_owner' && (
        <p className="mt-2 text-xs text-ink-muted">You stopped the job. The work so far is saved.</p>
      )}

      {failed && (
        <div className="mt-2 space-y-1 text-xs">
          {card.failure_reason !== null && (
            <p>
              {program && card.failure_reason === 'check_failed'
                ? 'The program did not pass the check.'
                : (REASON_TEXT[card.failure_reason] ?? card.failure_reason)}
            </p>
          )}
          {failedSteps.map((step) => (
            <p key={step.name} className="text-ink-muted">
              {step.name}: {(step.messages ?? []).join(' ') || 'failed'}
            </p>
          ))}
        </div>
      )}

      {program && card.state === 'succeeded' && card.check_result?.passed === true && (
        <p className="mt-2 text-xs text-ink-muted">
          Check passed: {(card.check_result.steps ?? []).map((s) => s.name).join(', ')}.
        </p>
      )}

      {programs.map((entry) => (
        <DevJobProgramDownload key={entry.system} jobId={card.job_id} program={entry} />
      ))}

      {programNote !== null && (
        <p className="mt-2 text-xs text-ink-muted" data-testid="dev-job-program-note">
          {programNote}
        </p>
      )}

      {card.ended && repoUrl !== null && (
        <a
          href={repoUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="mt-2 inline-block text-xs text-accent underline"
        >
          Repo
        </a>
      )}

      {card.ended && branchUrl !== null && (
        <a
          href={branchUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="mt-2 ml-3 inline-block text-xs text-accent underline"
        >
          Branch
        </a>
      )}

      {card.ended && repoDeletedAt !== null && (
        <p className="mt-2 text-xs text-ink-muted" data-testid="dev-job-repo-deleted">
          {`Deleted by you on ${deletedOn(repoDeletedAt)}. The job, its cost and its history stay here.`}
        </p>
      )}

      {canDeleteRepo && (
        <div className="mt-2" data-testid="dev-job-repo-delete">
          <RepoDeleteControl
            jobId={card.job_id}
            repo={card.repo as string}
            onDeleted={(result) => setDeletedNow(result.repo_deleted_at)}
          />
        </div>
      )}

      {card.ended && card.save_problem != null && (
        <p className="mt-2 text-xs text-ink-muted">
          {SAVE_PROBLEM_TEXT[card.save_problem] ?? card.save_problem}
        </p>
      )}

      {card.ended && (card.main_moved === false || (program && card.main_moved !== true)) && (
        <p className="mt-2 text-xs text-ink-muted">main did not move to this result.</p>
      )}

      {card.state === 'succeeded' && card.result_artifact_id !== null && (
        <div className="mt-3">
          <ArtifactCard artifactId={card.result_artifact_id} fallbackHref="/artifacts" />
        </div>
      )}
    </section>
  );
}
