/**
 * ProjectsView — the owner's coding jobs that have a repo, with Delete (FRE-1976).
 *
 * Implements the project list of ADR-0159 D8.3. It lists `GET /api/v1/dev-jobs` (the caller's own
 * jobs only). One row per job: repo name, kind, date, end state and a link to the repo. A repo that
 * the owner deleted shows "Deleted by you" and no link. The job row, its cost and its history stay.
 * Several jobs can name one repo (a fix keeps the repo of the job that built the page), so a delete
 * marks every row of that repo.
 */

'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';

import { listDevJobs } from '@/lib/agui-client';
import type { DevJobRepoDeleted, DevJobRepoItem } from '@/lib/agui-client';
import { jobKindLabel } from '@/lib/devJobKinds';
import { formatUsd } from '@/lib/dev-job';
import type { DevJobState } from '@/lib/types';
import { STATE_LABELS } from './DevJobCard';
import { RepoDeleteControl } from './RepoDeleteControl';

type ListState =
  | { phase: 'loading' }
  | { phase: 'failed'; message: string }
  | { phase: 'loaded'; jobs: DevJobRepoItem[] };

function formatDate(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  return at.toLocaleDateString([], { dateStyle: 'medium' });
}

function stateLabel(state: string): string {
  return STATE_LABELS[state as DevJobState] ?? state;
}

/** The Projects view for the /projects route. */
export function ProjectsView() {
  const [state, setState] = useState<ListState>({ phase: 'loading' });
  // What the server said for each job that the owner deleted in this view (the text of the answer).
  const [notes, setNotes] = useState<Readonly<Record<string, string>>>({});

  useEffect(() => {
    let cancelled = false;
    listDevJobs()
      .then((jobs) => {
        if (!cancelled) setState({ phase: 'loaded', jobs });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setState({
            phase: 'failed',
            message: err instanceof Error ? err.message : 'Could not load the projects.',
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleDeleted = (jobId: string, result: DevJobRepoDeleted): void => {
    setState((prev) =>
      prev.phase === 'loaded'
        ? {
            phase: 'loaded',
            jobs: prev.jobs.map((job) =>
              job.repo === result.repo
                ? { ...job, repo_deleted_at: result.repo_deleted_at, repo_url: null, can_delete: false }
                : job,
            ),
          }
        : prev,
    );
    setNotes((prev) => ({ ...prev, [jobId]: result.message }));
  };

  return (
    <div className="min-h-full bg-bg text-ink flex flex-col">
      <header
        className="flex items-center gap-3 px-4 border-b border-line bg-bg/80 backdrop-blur-sm flex-shrink-0"
        style={{ paddingTop: 'calc(env(safe-area-inset-top, 0px) + 0.75rem)', paddingBottom: '0.75rem' }}
      >
        <Link
          href="/"
          className="flex items-center gap-1 text-sm text-ink-muted hover:text-ink transition-colors"
        >
          ← Conversations
        </Link>
        <span className="text-line" aria-hidden="true">|</span>
        <h1 className="text-sm font-semibold text-ink">Projects</h1>
      </header>

      <main className="flex-1 overflow-y-auto">
        {state.phase === 'loading' && <p className="px-4 py-6 text-sm text-ink-muted">Loading…</p>}

        {state.phase === 'failed' && (
          <p role="alert" className="px-4 py-6 text-sm text-red-700 dark:text-red-400">
            {state.message}
          </p>
        )}

        {state.phase === 'loaded' && state.jobs.length === 0 && (
          <p className="px-4 py-24 text-center text-sm text-ink-muted">No projects yet.</p>
        )}

        {state.phase === 'loaded' && state.jobs.length > 0 && (
          <ul className="divide-y divide-line/60">
            {state.jobs.map((job) => (
              <li key={job.job_id} className="px-4 py-3 text-sm">
                <div className="flex items-baseline justify-between gap-3">
                  <span className="font-medium text-ink truncate">{job.repo}</span>
                  <span className="flex-shrink-0 text-xs text-ink-muted">{formatDate(job.created_at)}</span>
                </div>
                <div className="mt-0.5 text-xs text-ink-muted">
                  <span>{jobKindLabel(job.kind) ?? job.kind}</span>
                  {' · '}
                  <span>{stateLabel(job.state)}</span>
                  {job.spend_usd !== null && (
                    <>
                      {' · '}
                      <span>{formatUsd(job.spend_usd)}</span>
                    </>
                  )}
                </div>
                {job.repo_deleted_at !== null ? (
                  <p className="mt-1 text-xs text-ink-muted">
                    Deleted by you on {formatDate(job.repo_deleted_at)}. The job, its cost and its
                    history stay here.
                  </p>
                ) : (
                  job.repo_url !== null && (
                    <a
                      href={job.repo_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="mt-1 inline-block text-xs text-accent underline"
                    >
                      Repo
                    </a>
                  )
                )}
                {notes[job.job_id] !== undefined && (
                  <p className="mt-1 text-xs text-ink-muted">{notes[job.job_id]}</p>
                )}
                {job.can_delete && job.repo_deleted_at === null && (
                  <div className="mt-2">
                    <RepoDeleteControl
                      jobId={job.job_id}
                      repo={job.repo}
                      onDeleted={(result) => handleDeleted(job.job_id, result)}
                    />
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </main>
    </div>
  );
}
